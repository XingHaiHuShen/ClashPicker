"""ClashPicker: check a real file through candidates of a Clash Verge URLTest group."""

import argparse
import hashlib
import http.client
import io
import json
import logging
import os
import re
import shutil
import socket
import statistics
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

import yaml

BASE = Path(__file__).resolve().parent
RUN = BASE / "runtime"
STATE = RUN / "state.json"
STOP = RUN / "stop"
VERGE = Path(os.getenv("APPDATA", ".")) / "io.github.clash-verge-rev.clash-verge-rev"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
LOG = logging.getLogger("ClashPicker")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def settings():
    opt = read_json(BASE / "config.json") | read_json(BASE / "config.local.json")
    if (not opt["probe_url"].startswith("https://") or not re.fullmatch("[a-f0-9]{64}", opt["sha256"])
            or not 1 <= opt["candidates"] <= 10 or not 0 <= opt["switch_gain"] < 1
            or opt["interval"] < 30 or not 1 <= opt["timeout"] <= 60 or opt["cooldown"] < 0):
        raise ValueError("config.json")
    return opt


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
                    raise ConnectionError(resp.status)
                return json.loads(raw) if raw else {}

    def select(self, group, name):
        path = "/proxies/" + quote(group, safe="")
        if name:
            self.call(path, "PUT", {"name": name})
        else:
            self.call(path, "DELETE")


def latencies(group, providers, now):
    """Recent successful HEAD latency, only for the actual group test URL."""
    names = set(group["all"])
    result = {}
    for provider in providers.values():
        for node in provider.get("proxies") or []:
            name = node["name"]
            if name not in names:
                continue
            test = node.get("extra", {}).get(group["testUrl"], {})
            hist = test.get("history", [])[-3:]
            if not test.get("alive") or not hist or not hist[-1]["delay"]:
                continue
            if now - datetime.fromisoformat(hist[-1]["time"]).timestamp() > 420:
                continue
            result[name] = statistics.median(r["delay"] for r in hist if r["delay"] > 0)
    return result


def candidates(delays, current, blocked, count):
    ordered = [n for n in sorted(delays, key=delays.get) if n not in blocked]
    picked = ordered[:count]
    if current in ordered and current not in picked:
        picked.append(current)
    return picked


def winner(delays, downloads, current, gain):
    # Normalize milliseconds separately. Lower is better.
    scores = {n: 0.4 * delays[n] / 100 + 0.6 * ms / 1000
              for n, ms in downloads.items() if ms is not None and n in delays}
    if not scores:
        return None
    best = min(scores, key=scores.get)
    if current in scores and scores[best] > (1 - gain) * scores[current]:
        return current
    return best


def renamed(name, override):
    for rule in override.get("proxy-name", []):
        replacement = re.sub(r"\$\{?(\d+)\}?", r"\\g<\1>", rule["target"])
        name = re.sub(rule["pattern"], replacement, name)
    return override.get("additional-prefix", "") + name + override.get("additional-suffix", "")


def definitions(names):
    """Read cached YAML only. Never request a subscription or persist node credentials."""
    cfg = read_yaml(VERGE / "clash-verge.yaml")
    result = {}
    for provider in cfg["proxy-providers"].values():
        path = (VERGE / provider.get("path", "")).resolve()
        if not path.is_file():
            continue
        if not path.is_relative_to(VERGE.resolve()):
            continue
        override = provider.get("override", {})
        for node in read_yaml(path)["proxies"]:
            if provider.get("exclude-filter") and re.search(provider["exclude-filter"], node["name"]):
                continue
            name = renamed(node["name"], override)
            if name in names:
                if (name in result or node.get("dialer-proxy") or provider.get("dialer-proxy")
                        or provider.get("override-expr")
                        or override.keys() - {"additional-prefix", "additional-suffix", "proxy-name"}):
                    raise ValueError("ambiguous or unsupported provider")
                result[name] = dict(node, name=name)
    if set(result) != set(names):
        raise ValueError("provider mapping")
    return result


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


def download(port, opt):
    curl = Path(os.environ["SystemRoot"]) / "System32" / "curl.exe"
    cmd = [curl, "-q", "-fsSL", "--max-redirs", "3", "--proto", "=https",
           "--proxy", f"http://127.0.0.1:{port}", "--noproxy", "",
           "--max-time", str(opt["timeout"]), "--max-filesize", "1048576",
           "-w", "%{http_code}", opt["probe_url"]]
    for attempt in range(2):
        if attempt:
            time.sleep(1)
        start = time.monotonic()
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=opt["timeout"] + 2, creationflags=HIDDEN)
        except subprocess.TimeoutExpired:
            continue
        if (r.returncode == 0 and r.stdout[-3:] == b"200"
                and hashlib.sha256(r.stdout[:-3]).hexdigest() == opt["sha256"]):
            return round((time.monotonic() - start) * 1000)
    return None


def measure(names, opt):
    core = opt["core"] or shutil.which("verge-mihomo.exe")
    if not core or not Path(core).is_absolute() or not Path(core).is_file():
        raise FileNotFoundError("Set core in config.local.json")
    with isolated_core(core, definitions(names)) as ports:
        with ThreadPoolExecutor(max_workers=len(ports)) as pool:
            return dict(zip(ports, pool.map(lambda p: download(p, opt), ports.values())))


def save(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE)


def release(api, state):
    """Never clear a preference we did not set."""
    owned = state.get("owned")
    if owned:
        group = state["auto_group"]
        live = api.call("/proxies")["proxies"].get(group)
        if live is None:
            return
        if live.get("fixed") == owned:
            api.select(group, None)
            LOG.info("已恢复 %s 原生自动选择", group)
        state["owned"] = None
        save(state)


def eligible(groups, opt, state):
    auto = groups.get(opt["auto_group"], {})
    outer = groups.get(opt["group"], {})
    return (outer.get("now") == opt["auto_group"] and auto.get("type") == "URLTest"
            and (auto.get("fixed") or None) == state.get("owned"))


def cycle(api, opt, state, dry=False):
    group = opt["auto_group"]
    groups = api.call("/proxies")["proxies"]
    if not eligible(groups, opt, state) or api.call("/configs")["mode"] != "rule":
        LOG.info("当前为手动选择、其他配置或非规则模式，暂停")
        if not dry:
            release(api, state)
        return 60

    auto = groups[group]
    now = time.time()
    blocked = {n: t for n, t in state.get("blocked", {}).items() if t > now}
    delays = latencies(auto, api.call("/providers/proxies")["providers"], now)
    names = candidates(delays, auto["now"], blocked, opt["candidates"])
    results = measure(names, opt) if names else {}
    for n, ms in results.items():
        LOG.info("%s  主站 %.0f ms  资源 %s", n, delays[n], f"{ms} ms" if ms else "连续两次失败")

    best = winner(delays, results, auto["now"], opt["switch_gain"])
    if dry:
        LOG.info("试跑推荐 %s", best or "无合适候选")
        return opt["interval"]

    # Recheck both selectors after downloads, including any manual choice made meanwhile.
    groups = api.call("/proxies")["proxies"]
    live = groups.get(group, {})
    if (not eligible(groups, opt, state) or api.call("/configs")["mode"] != "rule"
            or live.get("fixed") != auto.get("fixed") or live.get("testUrl") != auto.get("testUrl")
            or set(live["all"]) != set(auto["all"])):
        LOG.info("检测期间选项已变化，跳过写入")
        return 60
    blocked.update({n: time.time() + opt["cooldown"] for n, ms in results.items() if ms is None})
    state.update(auto_group=group, blocked=blocked)
    if not best:
        LOG.warning("没有通过双测的候选，先恢复原生选择，稍后尝试其他节点")
        release(api, state)
        save(state)
        return 60
    LOG.info("本轮优选 %s", best)
    if live.get("fixed") != best:
        api.select(group, best)
    state["owned"] = best
    save(state)
    return opt["interval"]


def run(opt, stop):
    import msvcrt

    RUN.mkdir(exist_ok=True)
    handler = RotatingFileHandler(RUN / "picker.log", maxBytes=256000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    LOG.addHandler(handler)
    with (RUN / "instance.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if stop:
                STOP.touch()
                LOG.info("收到停止请求")
            else:
                LOG.info("已有实例在运行")
            return

        state = read_json(STATE)
        if stop or state.get("auto_group", opt["auto_group"]) != opt["auto_group"]:
            if state.get("owned"):
                release(Controller(), state)
            if stop:
                return
            state = {}
        start = time.time_ns()
        LOG.info("ClashPicker 启动，每 %s 秒检查 %s", opt["interval"], opt["group"])
        try:
            while not STOP.exists() or STOP.stat().st_mtime_ns < start:
                try:
                    wait = cycle(Controller(), opt, state)
                except Exception as error:
                    # YAML and child-process errors can contain secrets. Log types only.
                    LOG.warning("本轮跳过 (%s)，60 秒后重试", type(error).__name__)
                    if state.get("owned"):
                        try:
                            release(Controller(), state)
                        except Exception:
                            LOG.warning("暂时无法连接 Clash")
                    wait = 60
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    if STOP.exists() and STOP.stat().st_mtime_ns >= start:
                        return
                    time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            if state.get("owned"):
                release(Controller(), state)
            LOG.info("ClashPicker 已停止")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--dry-run", action="store_true", help="measure once without changing Clash")
    flags.add_argument("--stop", action="store_true", help="stop and release our preference")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    options = settings()
    if args.dry_run:
        cycle(Controller(), options, read_json(STATE), dry=True)
    else:
        run(options, args.stop)
