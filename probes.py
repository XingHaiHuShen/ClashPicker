"""Bounded service checks through one local HTTP proxy. No cookies or credentials."""

import hashlib
import http.client
import json
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from functools import cache
from urllib.parse import urlsplit


_IMAGE = {
    "url": "https://github.com/opencv/opencv/raw/71d3237a093b60a27601c20e9ee6c3e52154e8b1/samples/data/smarties.png",
    "sha256": "ad3f751c053fdcf432687c1bc0e56a61a9119d2bb2ae29365f8aa6534fc77417",
}
_RAW = _IMAGE["url"].replace("github.com/", "raw.githubusercontent.com/").replace("/raw/", "/")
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


def _checks(url, extras):
    u = urlsplit(url)
    session = u.scheme == "https" and u.hostname == "chatgpt.com" and u.path == "/api/auth/session"
    file = (extras or {}).get(u.hostname, _IMAGE if u.hostname == "github.com" else None)
    return session, file


def estimate(url, deep=False, extras=None):
    """Planning allowance. Measurements use received bytes and estimated handshake overhead."""
    session, file = _checks(url, extras)
    total = (1 + _PULSES if deep else 1) * (16384 + (_SESSION_LIMIT if session else 0))
    if file:
        total += 32768 + (90815 if file == _IMAGE else 1048576)
    return total


@cache
def _tls_context():
    return ssl.create_default_context()


class _Reject(Exception):
    """Only stable category names, never response text or addresses."""


class _Check:
    def __init__(self, port, timeout, route):
        self.port, self.route = port, route
        self.start = time.monotonic()
        self.deadline = self.start + timeout
        self.idle = 0
        self.result = Result()
        self.conn = self.sock = None
        self.timer = None

    def arm(self):
        if self.timer:
            self.timer.cancel()
        self.timer = threading.Timer(max(0, self.deadline - time.monotonic()), self.interrupt)
        self.timer.daemon = True
        self.timer.start()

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

    def run(self, url, expected, deep, extras):
        result = self.result
        session, file = _checks(url, extras)
        for pulse in range(1 + _PULSES if deep else 1):
            if pulse:
                # A server may explicitly close an idle connection. Never reconnect silently.
                if not self.conn.sock or result.status != 200 or self.remaining() < 1:
                    break
                result.reused = False
                self.deadline += _PAUSE
                self.arm()
                before = time.monotonic()
                time.sleep(_PAUSE)
                self.idle += time.monotonic() - before
            status, headers, body = self.request(url, _SESSION_LIMIT if session else 0, bool(pulse))
            if not pulse:
                result.status = status
                result.primary_ms = (time.monotonic() - self.start) * 1000
            if not matches(status, expected):
                raise _Reject("status")
            if session and status == 200:
                try:
                    valid = headers.get_content_type() == "application/json" and isinstance(json.loads(body), dict)
                except (ValueError, RecursionError):
                    valid = False
                if not valid:
                    raise _Reject("session")
            if pulse == _PULSES:
                result.reused = True
        if file and (result.status == 200 or urlsplit(url).hostname in (extras or {})):
            target = file["url"]
            if urlsplit(target).scheme != "https":
                raise _Reject("url")
            limit = 90815 if file == _IMAGE else 1048576
            code, headers, body = self.request(target, limit)
            if target == _IMAGE["url"] and code in (301, 302, 303, 307, 308):
                if headers.get("Location") != _RAW:
                    raise _Reject("redirect")
                code, _, body = self.request(_RAW, limit)
            if code != 200 or hashlib.sha256(body).hexdigest() != file["sha256"].lower():
                raise _Reject("integrity")
        self.remaining()
        result.ok = True


def probe(port: int, url: str, expected: str, timeout: float, *, deep=False, route=None, extras=None) -> Result:
    """Check a target and optionally attest each CONNECT via route(source_port, host)."""
    check = _Check(port, timeout, route)
    check.arm()
    result = check.result
    try:
        check.run(url, expected, deep, extras)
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
        check.timer.cancel()
        if check.conn:
            check.conn.close()
    end = time.monotonic()
    if end >= check.deadline and result.reason != "route":
        result.ok, result.reason = False, "timeout"
    result.elapsed = (end - check.start - check.idle) * 1000
    return result
