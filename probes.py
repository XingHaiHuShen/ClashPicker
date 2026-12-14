"""Bounded service checks through one local HTTP proxy. No cookies or credentials."""

import hashlib
import http.client
import json
import re
import socket
import ssl
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from urllib.parse import urlsplit


_SAMPLES = "71d3237a093b60a27601c20e9ee6c3e52154e8b1/samples/data/"
_RAW = "https://raw.githubusercontent.com/opencv/opencv/" + _SAMPLES
_IMAGE = {
    "url": _RAW + "tmpl.png",
    "sha256": "ddb26d749566bc8e9b686a733459a47b219640cb4cb39e77f47fe48af9a51072",
    "size": 5911,
}
_LARGE = {
    "url": "https://github.com/opencv/opencv/raw/" + _SAMPLES + "smarties.png",
    "sha256": "ad3f751c053fdcf432687c1bc0e56a61a9119d2bb2ae29365f8aa6534fc77417",
    "size": 90815,
}
_LARGE_RAW = _RAW + "smarties.png"
_AVATAR = "https://avatars.githubusercontent.com/u/9919?s=64&v=4"
_SMALL_AVATAR = "https://avatars.githubusercontent.com/u/6154722?s=32&v=4"
# Public, signed Camo URL from the psf/requests README. The SVG itself changes.
_BADGE = ("https://camo.githubusercontent.com/"
          "cb5e5ade01eda81d461b5c2ccd2c313f9c6f02bf0a7a6754dd9b3bdb2be0ca7e/"
          "68747470733a2f2f696d672e736869656c64732e696f2f6769746875622f636f"
          "6e7472696275746f72732f7073662f72657175657374732e737667")
_ICON_LIMIT = 16384
_SESSION_LIMIT = 32768
_PULSES = 3
_PAUSE = 5  # seconds between requests on the same TLS connection


@dataclass
class Result:
    ok: bool = False
    elapsed: float = 0.0   # Active milliseconds, excluding the deliberate idle period.
    size: int = 0          # Payload + approximate wire overhead.
    reason: str = ""
    status: int = 0
    tls_ms: float | None = None
    reused: bool | None = None
    primary_ms: float | None = None
    route_ok: bool | None = None
    stage: str = ""
    resource_status: int = 0
    retried: bool = False
    resource_ms: dict[str, float] = field(default_factory=dict)

    @property
    def detail(self):
        if not self.reason or not self.stage:
            return self.reason
        code = f"-{self.resource_status}" if self.resource_status else ""
        return f"{self.stage}-{self.reason}{code}"


def matches(status, expected):
    """Mihomo integer ranges, e.g. 200/204/300-303. Empty and * accept any."""
    if isinstance(expected, (tuple, list)):
        return not expected or any(matches(status, item) for item in expected)
    text = str(expected or "").strip()
    if text in ("", "*"):
        return True
    terms = [part.strip() for part in re.split(r"[,/]", text) if part.strip()]
    for part in terms:
        lo, _, hi = part.partition("-")
        if int(lo) <= status <= int(hi or lo):
            return True
    return not terms


def _https(u, host):
    # Match the entire origin without parsing a potentially invalid custom port.
    return u.scheme == "https" and u.netloc.lower() in (host, host + ":443")


def github_images(url):
    return _https(urlsplit(url), "github.com")


def _stages(url, extras, quick, only):
    """One ordered set of body limits for both planning and execution. Zero means HEAD."""
    u = urlsplit(url)
    session = (_https(u, "chatgpt.com") and u.path == "/api/auth/session"
               and not u.query and not u.fragment)
    stages = {"primary": _SESSION_LIMIT if session else 0}
    if github_images(url):
        stages["avatar"] = _ICON_LIMIT
        if not quick or only:
            stages["avatar64"] = _ICON_LIMIT
        stages["badge"] = _ICON_LIMIT
        stages["raw"] = _IMAGE["size"]
        if not quick or only:
            stages["large"] = _LARGE["size"]
    if (extras or {}).get(u.hostname):
        stages["file"] = 1048576
    if only and only not in stages:
        raise ValueError("stage")
    return {only: stages[only]} if only else stages


def enhanced(url, extras=None):
    """Only groups with a content check need our help beyond native delay testing."""
    try:
        stages = _stages(url, extras, False, "")
    except ValueError:
        return False
    return len(stages) > 1 or bool(stages["primary"])


def estimate(url, deep=False, extras=None, *, quick=False, only=""):
    """Planning allowance. Measurements use received bytes and estimated handshake overhead."""
    stages = _stages(url, extras, quick, only)
    total = sum(16384 + limit for limit in stages.values())
    if "large" in stages:  # Allow one exact redirect to raw.githubusercontent.com.
        total += 16384
    if deep and not only:
        total += _PULSES * (16384 + stages["primary"])
    return total


def _png(data):
    """Verify a bounded PNG's framing and checksums without decompressing its pixels."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    pos, pixels = 8, False
    while pos + 12 <= len(data):
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        end = pos + 8 + size
        if end + 4 > len(data) or zlib.crc32(data[pos + 4:end]) != int.from_bytes(data[end:end + 4], "big"):
            return False
        if pos == 8 and (kind != b"IHDR" or size != 13 or not all(
                int.from_bytes(data[i:i + 4], "big") for i in (16, 20))):
            return False
        if kind == b"IEND":
            return pixels and size == 0 and end + 4 == len(data)
        pixels |= kind == b"IDAT" and size > 0
        pos = end + 4
    return False


def _svg(data):
    # The public Shields badge uses plain UTF-8 XML. Never resolve DTDs or render scripts.
    if b"<!" in data or b"\0" in data:
        return False
    try:
        root = ET.fromstring(data.decode("utf-8"))
    except (ET.ParseError, UnicodeError, ValueError):
        return False
    return root.tag == "{http://www.w3.org/2000/svg}svg" and len(root) > 0


@cache
def _tls_context():
    return ssl.create_default_context()


class _Reject(Exception):
    """Only stable category names, never response text or addresses."""


class _Check:
    def __init__(self, port, timeout, route):
        self.port, self.route = port, route
        self.start = time.monotonic()
        self.timeout = timeout
        self.idle = 0
        self.result = Result()
        self.conn = self.sock = None

    @contextmanager
    def window(self, stage=""):
        """A fresh deadline per resource. Redirects share their resource's deadline."""
        self.result.stage, self.result.resource_status = stage, 0
        start = time.monotonic()
        self.deadline = start + self.timeout
        timer = threading.Timer(self.timeout, self.interrupt)
        timer.daemon = True
        timer.start()
        try:
            yield
            self.remaining()
            if stage:
                self.result.resource_ms[stage] = (time.monotonic() - start) * 1000
        except (OSError, http.client.HTTPException, _Reject):
            # shutdown() can surface as EOF or a truncated response.
            if self.result.route_ok is not False:
                self.remaining()
            raise
        finally:
            timer.cancel()
            # An expired callback must never reach a socket opened by a later check.
            timer.join()

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def interrupt(self):
        # Per-read timeouts alone would allow a slow trickle to run indefinitely.
        sock = self.sock or getattr(self.conn, "sock", None)
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def connect(self, u):
        self.result.route_ok = None
        if u.scheme not in ("http", "https") or not u.hostname or u.username is not None:
            raise _Reject("url")
        if self.conn:
            self.conn.close()
        self.sock = None
        secure = u.scheme == "https"
        c = self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.remaining())
        c.set_tunnel(u.hostname, u.port or (443 if secure else 80))
        self.result.size += 6144 if secure else 512
        c.connect()
        c.auto_open = False
        if secure:
            context = _tls_context()
            self.sock = c.sock = context.wrap_socket(c.sock, server_hostname=u.hostname,
                                                     do_handshake_on_connect=False)
            self.sock.settimeout(self.remaining())
            before = time.monotonic()
            self.sock.do_handshake()
            if self.result.tls_ms is None:
                self.result.tls_ms = (time.monotonic() - before) * 1000
        self.sock = c.sock
        if self.route:
            try:
                accepted = self.route(c.sock.getsockname()[1], u.hostname)
            except Exception:
                accepted = False
            self.result.route_ok = bool(accepted)
            if not accepted:
                raise _Reject("route")

    def request(self, url, limit=0, reuse=False):
        u = urlsplit(url)
        if not reuse:
            self.connect(u)
        if self.conn.sock is not self.sock:
            raise _Reject("reuse")
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        self.sock.settimeout(self.remaining())
        self.conn.request("GET" if limit else "HEAD", path,
                          headers={"Host": u.netloc, "User-Agent": "ClashPicker/1.0"})
        with self.conn.getresponse() as response:
            if self.result.stage:
                self.result.resource_status = response.status
            self.result.size += 256 + len(path) + len(str(response.headers))
            data = bytearray()
            if limit and response.status == 200:
                if (response.length or 0) > limit:
                    raise _Reject("limit")
                while True:
                    self.remaining()
                    chunk = response.read1(min(16384, limit + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    self.result.size += len(chunk)
                    if len(data) > limit:
                        raise _Reject("limit")
                if response.length:
                    raise _Reject("incomplete")
            return response.status, response.headers, data

    def icon(self, url, mime, validator, reuse=False):
        code, headers, body = self.request(url, _ICON_LIMIT, reuse=reuse)
        if code != 200:
            raise _Reject("status")
        if headers.get_content_type() != mime or not validator(body):
            raise _Reject("integrity")

    def primary(self, url, expected, limit, deep):
        result = self.result
        for pulse in range(1 + _PULSES if deep else 1):
            if pulse:
                # A server may explicitly close an idle connection. Never reconnect silently.
                if not self.conn.sock or result.status != 200:
                    break
                result.reused = False
                before = time.monotonic()
                time.sleep(_PAUSE)
                self.idle += time.monotonic() - before
            with self.window():
                status, headers, body = self.request(url, limit, bool(pulse))
                if not pulse:
                    result.status = status
                    result.primary_ms = (time.monotonic() - self.start) * 1000
                if not matches(status, expected) or (limit and status != 200):
                    raise _Reject("status")
                if limit:
                    try:
                        valid = (headers.get_content_type() == "application/json"
                                 and isinstance(json.loads(body), dict))
                    except (ValueError, RecursionError):
                        valid = False
                    if not valid:
                        raise _Reject("session")
                if pulse == _PULSES:
                    result.reused = True

    def file(self, file, limit):
        target = file["url"]
        if urlsplit(target).scheme != "https":
            raise _Reject("url")
        code, headers, body = self.request(target, limit)
        if file is _LARGE and code in (301, 302, 303, 307, 308):
            if headers.get("Location") != _LARGE_RAW:
                raise _Reject("redirect")
            self.result.resource_status = 0
            code, _, body = self.request(_LARGE_RAW, limit)
        if code != 200:
            raise _Reject("status")
        if hashlib.sha256(body).hexdigest() != file["sha256"].lower():
            raise _Reject("integrity")

    def run(self, url, expected, deep, extras, quick, only):
        for stage, limit in _stages(url, extras, quick, only).items():
            if stage == "primary":
                self.primary(url, expected, limit, deep and not only)
                continue
            with self.window(stage):
                if stage == "avatar":
                    self.icon(_SMALL_AVATAR, "image/png", _png)
                elif stage == "avatar64":
                    # In a full round the previous request used the same origin.
                    self.icon(_AVATAR, "image/png", _png, reuse=bool(not only and self.conn.sock))
                elif stage == "badge":
                    self.icon(_BADGE, "image/svg+xml", _svg)
                elif stage == "raw":
                    self.file(_IMAGE, limit)
                elif stage == "large":
                    self.file(_LARGE, limit)
                else:
                    self.file(extras[urlsplit(url).hostname], limit)
        self.result.ok = True


def probe(port: int, url: str, expected: str, timeout: float, *, deep=False, route=None,
          extras=None, quick=False, only="") -> Result:
    """Check a service or just the failed resource, attesting each CONNECT when requested."""
    check = _Check(port, timeout, route)
    result = check.result
    try:
        check.run(url, expected, deep, extras, quick, only)
    except _Reject as exc:
        result.reason = str(exc)
    except TimeoutError:
        result.reason = "timeout"
    except ssl.SSLError:
        result.reason = "tls"
    except (OSError, http.client.HTTPException):
        result.reason = "network"
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        result.reason = "invalid"
    finally:
        if check.conn:
            check.conn.close()
    end = time.monotonic()
    result.elapsed = (end - check.start - check.idle) * 1000
    return result
