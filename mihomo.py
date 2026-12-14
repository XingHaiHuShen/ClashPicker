"""Read the live rule graph and resolve only unambiguous local node definitions."""

import hashlib
import http.client
import io
import json
import os
import re
import socket
import statistics
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import yaml

VERGE = Path(os.getenv("APPDATA", ".")) / "io.github.clash-verge-rev.clash-verge-rev"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def digest(*values):
    return hashlib.sha256(json.dumps(values, default=str, sort_keys=True).encode()).hexdigest()[:20]


@dataclass
class Node:
    name: str
    source: str
    key: str
    raw: dict = field(repr=False)
    delay: float | None = None
    failed: bool = False


@dataclass
class Service:
    name: str
    key: str
    profile: str
    revision: str
    paths: tuple
    general: bool
    url: str = field(repr=False)
    expected: str
    interval: int
    timeout: float
    now: str
    fixed: str
    nodes: dict[str, Node]


@dataclass
class Snapshot:
    profile: str
    groups: dict = field(repr=False)
    services: dict[str, Service]
    port: int


def read_yaml(path):
    return yaml.load(path.read_bytes(), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


class Controller:
    """Use the local Windows named pipe only. No HTTP control port or token required."""

    def __init__(self):
        pipes = [p for p in os.listdir("\\\\.\\pipe\\") if p.startswith("verge-mihomo-production-")]
        if len(pipes) != 1:
            raise ConnectionError("Clash Verge")
        self.path = "\\\\.\\pipe\\" + pipes[0]

    def call(self, path, method="GET", body=None):
        for i in range(3):
            try:
                return self._request(path, method, body)
            except OSError:
                if method != "GET" or i == 2:
                    raise
                time.sleep(0.05)

    def _request(self, path, method, body):
        data = json.dumps(body).encode() if body else b""
        header = (f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
                  f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n")
        with open(self.path, "r+b", buffering=0) as pipe:
            class Reader:
                def makefile(self, *args):
                    return io.BufferedReader(pipe)

            pipe.write(header.encode("ascii") + data)
            with http.client.HTTPResponse(Reader()) as resp:
                resp.begin()
                raw = resp.read()
                if not 200 <= resp.status < 300:
                    raise http.client.HTTPException(resp.status)
                return json.loads(raw) if raw else {}

    def select(self, group, name):
        path = "/proxies/" + quote(group, safe="")
        if name:
            self.call(path, "PUT", {"name": name})
        else:
            self.call(path, "DELETE")

    def check_group(self, service, name):
        """Test the selected proxy via Mihomo if another rule owns the service's test URL."""
        path = "/proxies/" + quote(service.name, safe="")
        query = urlencode(dict(url=service.url, timeout=int(service.timeout * 1000),
                               expected=service.expected))
        try:
            reply = self.call(path + "/delay?" + query)
            live = self.call(path)
        except (OSError, http.client.HTTPException):
            return False
        health = (live.get("extra") or {}).get(service.url) or {}
        return (live.get("now") == name == live.get("fixed") and bool(reply.get("delay"))
                and health.get("alive") is True)


    def snapshot(self):
        profile = read_yaml(VERGE / "profiles.yaml")["current"]
        cfg = read_yaml(VERGE / "clash-verge.yaml")
        general = self.call("/configs")
        groups = self.call("/proxies")["proxies"]
        providers = self.call("/providers/proxies")["providers"]
        rules = self.call("/rules")["rules"]
        if profile != read_yaml(VERGE / "profiles.yaml")["current"]:
            raise ConnectionError("profile changed")
        return discover(profile, cfg, groups, providers, general, rules)

    def chain(self, port, source_port, host):
        for attempt in range(3):
            for conn in self.call("/connections").get("connections") or []:
                m = conn["metadata"]
                if (str(m.get("sourcePort")) == str(source_port)
                        and str(m.get("inboundPort") or port) == str(port)
                        and m.get("host", "").lower() == host.lower()):
                    return tuple(conn.get("chains", []))
            if attempt < 2:
                time.sleep(0.07)
        return ()


def renamed(name, override):
    for rule in override.get("proxy-name", []):
        replacement = re.sub(r"\$\{?(\d+)\}?", r"\\g<\1>", rule["target"])
        name = re.sub(rule["pattern"], replacement, name)
    return override.get("additional-prefix", "") + name + override.get("additional-suffix", "")


def definitions(cfg, providers, groups, root):
    """No subscription fetches. Ignore ambiguous, chained or unsupported entries."""
    result = {}
    ambiguous = set()

    def add(raw, name, source, live, stamp):
        if not name or not live or name in ambiguous or raw.get("dialer-proxy"):
            return
        if name in result:
            ambiguous.add(name)
            result.pop(name)
            return
        if str(raw.get("type", "")).lower() in {"direct", "reject", "dns", "pass", ""}:
            return
        node = dict(raw, name=name)
        key = name + "@" + digest(source, node)
        result[name] = (source, node, key, live, stamp)

    for raw in cfg.get("proxies") or []:
        name = raw.get("name")
        add(raw, name, "", groups.get(name), "")
    for source, spec in (cfg.get("proxy-providers") or {}).items():
        provider = providers.get(source) or {}
        live = {n["name"]: n for n in provider.get("proxies") or []}
        override = spec.get("override") or {}
        if (not live or spec.get("dialer-proxy") or spec.get("override-expr")
                or override.keys() - {"additional-prefix", "additional-suffix", "proxy-name"}):
            continue
        try:
            entries = spec.get("payload") or []
            path = (root / (spec.get("path") or "")).resolve()
            if not spec.get("path") and spec.get("type") == "http" and spec.get("url"):
                # Mihomo's default local cache file name, not a security digest.
                cache = hashlib.md5(spec["url"].encode(), usedforsecurity=False).hexdigest()
                path = (root / "proxies" / cache).resolve()
            if path.is_relative_to(root.resolve()) and path.is_file():
                entries = read_yaml(path)["proxies"]
            for raw in entries:
                if spec.get("exclude-filter") and re.search(spec["exclude-filter"], raw["name"]):
                    continue
                name = renamed(raw["name"], override)
                add(raw, name, source, live.get(name), provider.get("updatedAt"))
        except (OSError, KeyError, TypeError, re.error, yaml.YAMLError, AttributeError):
            # A provider may be in the middle of an update. Other providers stay available.
            continue
    return result


def routes(groups, rules):
    """Trace actual rule roots through selected branches, never through GLOBAL/fallback/balancers."""
    paths, general = {}, set()
    for rule in rules:
        name = rule.get("proxy")
        chain = []
        while name in groups and name != "GLOBAL" and name not in chain:
            item = groups[name]
            chain.append(name)
            if item.get("type") == "URLTest":
                paths.setdefault(name, set()).add(tuple(reversed(chain)))
                if rule.get("type", "").lower() == "match":
                    general.add(name)
                break
            if item.get("type") != "Selector" or item.get("now") not in item.get("all", ()):
                break
            name = item["now"]
    return paths, general


def latency(live, url, ttl, now):
    sample = (live.get("extra") or {}).get(url) or {}
    rows = (sample.get("history") or [])[-3:]
    if not rows:
        return None, False
    try:
        if now - datetime.fromisoformat(rows[-1]["time"]).timestamp() > ttl:
            return None, False
    except (ValueError, KeyError, TypeError):
        return None, False
    if not sample.get("alive") or not rows[-1].get("delay"):
        return None, True
    return statistics.median(h["delay"] for h in rows if h.get("delay", 0) > 0), False


def discover(profile, cfg, groups, providers, general, rules, root=VERGE, now=None):
    """Only runtime members with a matching URLTest declaration can be managed."""
    snap = Snapshot(digest(profile), groups, {}, general.get("mixed-port") or general.get("port") or 0)
    if general.get("mode", "").lower() != "rule" or not profile:
        return snap
    paths, fallback = routes(groups, rules)
    pool = definitions(cfg, providers, groups, root)
    specs = {g["name"]: g for g in cfg.get("proxy-groups") or [] if g.get("type") == "url-test"}
    now = time.time() if now is None else now
    for name, active in paths.items():
        group, spec = groups[name], specs.get(name)
        if not spec:
            continue
        url = group.get("testUrl") or spec.get("url") or ""
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None:
                continue
            period = max(30, int(spec.get("interval") or 300))
            timeout = min(30, max(1, int(spec.get("timeout") or 5000) / 1000))
        except (TypeError, ValueError):
            continue
        if spec.get("url") and url != spec["url"]:
            continue
        expected = str(group.get("expectedStatus") or spec.get("expected-status") or "")
        nodes, revisions = {}, {}
        for member in group.get("all", []):
            if member not in pool:
                continue
            source, raw, key, live, stamp = pool[member]
            delay, failed = latency(live, url, max(180, 3 * period), now)
            nodes[member] = Node(member, source, key, raw, delay, failed)
            revisions[key] = stamp
        if not nodes:
            continue
        service_key = name + "@" + digest(profile, url, expected)
        paths_here = tuple(sorted(active))
        revision = digest(service_key, spec, group.get("all"), revisions, paths_here,
                          name in fallback, snap.port)
        snap.services[name] = Service(name, service_key, snap.profile, revision, paths_here,
                                      name in fallback, url, expected, period, timeout,
                                      group.get("now", ""), group.get("fixed") or "", nodes)
    return snap


def free_ports(names):
    ports = {}
    with ExitStack() as stack:
        for name in names:
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports[name] = sock.getsockname()[1]
    return ports


@contextmanager
def isolated_core(core, nodes):
    """Independent loopback listeners. Send only shortlisted definitions on stdin."""
    ports = free_ports(nodes)
    config = {
        "mode": "rule", "log-level": "silent", "ipv6": True,
        "proxies": list(nodes.values()), "rules": ["MATCH,REJECT"],
        "listeners": [{"name": f"check-{p}", "type": "http", "listen": "127.0.0.1",
                       "port": p, "proxy": n} for n, p in ports.items()],
    }
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("CLASH_")}
    with tempfile.TemporaryDirectory(prefix="ClashPicker-", ignore_cleanup_errors=True) as tmp:
        proc = subprocess.Popen([core, "-d", tmp, "-f", "-"], cwd=tmp, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=HIDDEN)
        try:
            with proc.stdin:
                proc.stdin.write(json.dumps(config, ensure_ascii=False).encode())
            pending = set(ports.values())
            deadline = time.monotonic() + 5
            while pending:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("probe core")
                time.sleep(0.08)
                for port in list(pending):
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                            pending.remove(port)
                    except OSError:
                        pass
            yield ports
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=5)
