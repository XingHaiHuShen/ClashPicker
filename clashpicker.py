"""Background routing for live, selected Mihomo URLTest groups on Windows."""

import argparse
import json
import logging
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path

import probes
from history import History, multiplier, region
from mihomo import Controller, isolated_core

BASE = Path(__file__).resolve().parent
RUN = BASE / "runtime"
STATE = RUN / "state.json"
STOP = RUN / "stop"
LOG = logging.getLogger("ClashPicker")
MATCH_CHECK = "https://cp.cloudflare.com/generate_204"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def settings():
    opt = read_json(BASE / "config.json") | read_json(BASE / "config.local.json")
    if (not 1 <= opt["candidates"] <= 8 or not 0 <= opt["switch_gain"] < 1
            or not 5 <= opt["poll_seconds"] <= 300 or opt["daily_mib"] < 0):
        raise ValueError("config.json")
    return opt


def find_core(opt):
    exe = "verge-mihomo.exe"
    candidates = [opt["core"], shutil.which(exe), BASE / exe,
                  Path(os.getenv("ProgramFiles", ".")) / "Clash Verge" / exe,
                  Path(os.getenv("LOCALAPPDATA", ".")) / "Programs" / "Clash Verge" / exe]
    if os.name == "nt":
        import winreg
        key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Clash Verge"
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, key) as reg:
                    candidates.append(Path(winreg.QueryValueEx(reg, "InstallLocation")[0].strip('"')) / exe)
            except OSError:
                pass
    for p in candidates:
        if p and Path(p).is_absolute() and Path(p).is_file():
            return str(p)
    raise FileNotFoundError("Mihomo")


def candidates(service, blocked, count):
    """Keep the fastest, diversify the rest, and always compare a healthy incumbent."""
    pool = [n for n in service.nodes.values() if not n.failed and n.key not in blocked]
    selected = []
    while pool and len(selected) < count:
        sources = {n.source for n in selected}
        regions = {region(n.name) for n in selected}

        def priority(n):
            delay = n.delay if n.delay is not None else 500
            return delay * (1 + 0.9 * (n.source in sources) + 1.1 * (region(n.name) in regions))

        node = min(pool, key=priority)
        selected.append(node)
        pool.remove(node)
    return selected + [n for n in pool if n.name == service.now]


def preference(scores, current, gain):
    """Prefer cheaper nodes within 10%, without switching for small timing differences."""
    ordered = sorted(scores, key=scores.get)
    if not ordered:
        return []
    near = [n for n in ordered if scores[n] <= scores[ordered[0]] * 1.10]
    best = min(near, key=multiplier)
    if current in scores and scores[best] > scores[current] * (1 - gain):
        cheaper = multiplier(best) < multiplier(current) and scores[best] <= scores[current] * 1.10
        if not cheaper:
            best = current
    ordered.remove(best)
    return [best] + ordered


class Picker:
    def __init__(self, opt, history, state_path=None):
        self.opt = opt
        self.history = history
        self.path = state_path
        self.profiles = (read_json(state_path).get("profiles", {}) if state_path else {})
        self.profile = None
        self.owned = {}
        self.plan = {}
        self.limit = opt["daily_mib"] * 1024 ** 2
        self.stopping = lambda: False

    def activate(self, profile):
        if self.profile != profile:
            self.profile = profile
            self.owned = self.profiles.setdefault(profile, {})
            self.plan.clear()

    def save(self):
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"profiles": self.profiles}, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.path)

    def clean(self, api, snap, stopping=False):
        """Reconcile ownership with the current profile. Never touch a foreign fixed choice."""
        self.activate(snap.profile)
        for name, record in list(self.owned.items()):
            live = snap.groups.get(name) or {}
            if not live:
                # No controller target exists until the group or profile is restored.
                continue
            mine = (record["profile"] == snap.profile and live.get("type") == "URLTest"
                    and live.get("fixed") == record["node"])
            group = snap.services.get(name)
            if mine and not stopping and group and record["node"] in group.nodes:
                continue
            if mine:
                self.release(api, name, "停止" if stopping else "配置或选择关系变化")
            else:
                self.owned.pop(name)
                self.save()
                # A manual unfix gets a grace period before automatic selection resumes.
                if group and not group.fixed:
                    self.plan[name] = (group.revision, time.time() + group.interval, 0)
        for name in set(self.plan) - snap.services.keys():
            self.plan.pop(name)

    def release(self, api, name, reason):
        record = self.owned.get(name)
        if not record:
            return
        snap = api.snapshot()
        live = snap.groups.get(name) or {}
        if snap.profile != record["profile"] or not live:
            return
        if (live.get("type") == "URLTest"
                and live.get("fixed") == record["node"]):
            api.select(name, None)
            self.history.switch(record["key"], record["node"], "", reason)
            LOG.info("%s 释放优选，%s", name, reason)
        self.owned.pop(name)
        self.save()

    def remaining(self):
        return self.limit - max(self.history.used(), self.history.raw_used())

    def estimate(self, n, url, deep=False):
        return max(1, multiplier(n.name)) * probes.estimate(url, deep, self.opt["extras"])

    def record(self, s, n, r, kind):
        self.history.record(s.key, n.key, ok=r.ok, latency=n.delay or r.primary_ms,
                            elapsed=r.elapsed, size=r.size, cost=multiplier(n.name),
                            kind="usage" if r.reason == "route" else kind, reason=r.reason)
        LOG.info("%s %s %s  HTTP %s  TLS %s  %.0f ms  复用 %s  %s", s.name, n.name, kind,
                 r.status or "-", f"{r.tls_ms:.0f} ms" if r.tls_ms is not None else "-",
                 r.elapsed, r.reused if r.reused is not None else "-", r.reason or "通过")

    def measure(self, s, nodes, deep):
        """Pre-reserve the batch's estimated traffic, including a post-switch check."""
        if not nodes:
            return {}, False
        budget = self.remaining()
        reserve = 0
        pending = []
        # Budget first for the current node to avoid untested displacement.
        for n in sorted(nodes, key=lambda n: n.name != s.now):
            amount = self.estimate(n, s.url, deep)
            need = max(reserve, self.estimate(n, s.url))
            if budget >= amount + need:
                pending.append(n)
                budget -= amount
                reserve = need
            elif n.name == s.now:
                return {}, True
        if not pending:
            return {}, True
        results = {}
        limited = False
        with isolated_core(find_core(self.opt), {n.name: n.raw for n in pending}) as ports:
            for attempt in range(2):
                if attempt:
                    if not pending or self.stopping():
                        break
                    time.sleep(1)
                with ThreadPoolExecutor(max_workers=len(pending)) as pool:
                    tasks = [(n, pool.submit(probes.probe, ports[n.name], s.url, s.expected,
                                             s.timeout, deep=deep and not attempt, extras=self.opt["extras"]))
                             for n in pending]
                    pending = []
                    for n, future in tasks:
                        result = future.result()
                        self.record(s, n, result, "deep" if deep and not attempt else "probe")
                        if result.ok:
                            results[n.name] = result
                        elif attempt:
                            self.history.failure(s.key, n.key)
                        elif budget >= reserve + self.estimate(n, s.url):
                            pending.append(n)
                            budget -= self.estimate(n, s.url)
                        elif n.name == s.now:
                            limited = True
        return results, limited

    def verify(self, api, snap, s, n):
        """Attest the real CONNECT chain. A bypass is not a failure by this node."""
        bypass = False

        def route(source_port, host):
            nonlocal bypass
            chain = api.chain(snap.port, source_port, host)
            bypass = bool(chain) and s.name not in chain
            return any(chain == (n.name, *path) for path in s.paths)

        url, expected = s.url, s.expected
        result = probes.Result(reason="route")
        for attempt in range(2):
            if self.remaining() < self.estimate(n, url):
                return "unverified"
            if not snap.port:
                bypass = True
                break
            bypass = False
            result = probes.probe(snap.port, url, expected, s.timeout, route=route,
                                  extras=self.opt["extras"])
            self.record(s, n, result, "verify" if result.route_ok else "usage")
            if result.ok:
                return "ok"
            if result.reason == "route" or not result.route_ok:
                if bypass and s.general and url != MATCH_CHECK:
                    url, expected = MATCH_CHECK, "204"
                    continue
                break
        if bypass and self.remaining() >= max(1, multiplier(n.name)) * 16384:
            ok = api.check_group(s, n.name)
            self.history.record(s.key, n.key, ok=ok, size=16384, cost=multiplier(n.name),
                                kind="usage", reason="group-check")
            LOG.info("%s 端口未覆盖测速地址，内核指定组复核 %s", s.name, ok)
            return "group" if ok else "unverified"
        if result.reason == "route" or not result.route_ok:
            return "unverified"
        return "failed"

    def apply(self, api, s, ordered, recheck=False):
        """Read, compare and read back for every attempt, including fallback candidates."""
        self.activate(s.profile)
        expected = s.fixed
        switched = False
        for index, name in enumerate(ordered):
            live = api.snapshot().services.get(s.name)
            if self.stopping() or not live or live.revision != s.revision or live.fixed != expected:
                LOG.info("%s 已变化，放弃本轮选择", s.name)
                return False
            n = live.nodes[name]
            if n.failed:
                continue
            if live.fixed == name and live.now == name and not index and not recheck:
                return True
            if self.remaining() < self.estimate(n, s.url):
                break
            if live.fixed != name:
                reason = "验证失败后换线" if switched else (
                    "原节点不健康" if s.now not in ordered else
                    "保持当前节点" if name == s.now else "综合表现或倍率更优")
                api.select(s.name, name)
                self.owned[s.name] = dict(profile=s.profile, node=name, key=s.key)
                self.save()
                self.history.switch(s.key, live.now, name, reason)
                LOG.info("%s %s → %s  %s", s.name, live.now, name, reason)
                expected, switched = name, True
            after = api.snapshot()
            seen = after.services.get(s.name)
            if not seen or seen.revision != s.revision or seen.fixed != name:
                return False
            result = self.verify(api, after, seen, n) if seen.now == name else "failed"
            final = api.snapshot().services.get(s.name)
            if not final or final.revision != s.revision or final.fixed != name:
                return False
            if result in {"ok", "group"} and final.now == name:
                self.history.success(s.key, n.key)
                if result == "ok":
                    LOG.info("%s 已确认优选和实际连接链", s.name)
                return not switched or name == s.now
            if result == "unverified":
                # Repeating with another node cannot repair a route outside the selected group.
                break
            self.history.failure(s.key, n.key)
        self.release(api, s.name, "验证未通过，恢复原生选择")
        return False

    def cycle(self, api, s, stable=0, dry=False):
        blocked = self.history.blocked(s.key)
        count = self.opt["candidates"]
        nodes = candidates(s, blocked, min(2, count) if stable >= 2 else count)
        results, limited = self.measure(s, nodes, deep=stable % 3 == 1)
        if limited and any(n.name == s.now for n in nodes):
            LOG.info("%s 预算不足，本轮不换线", s.name)
            return max(300, s.interval), 0
        if not results:
            if not dry:
                self.release(api, s.name, "预算不足" if limited else "暂无通过检测的节点")
            return (max(300, s.interval) if limited else 60), 0

        scores = {}
        for name, r in results.items():
            n = s.nodes[name]
            latency = n.delay or r.primary_ms or r.elapsed
            scores[name] = self.history.score(s.key, n.key, latency, r.elapsed)
        ordered = preference(scores, s.now, self.opt["switch_gain"])
        if dry:
            LOG.info("%s 试跑推荐 %s", s.name, ordered[0])
            return s.interval, 0
        steady = self.apply(api, s, ordered, recheck=not stable)
        still_blocked = self.history.blocked(s.key)
        for name in results:
            key = s.nodes[name].key
            if key not in still_blocked:
                self.history.success(s.key, key)
        if not steady or s.now not in results:
            return min(60, s.interval), 0
        stable += 1
        return min(3, 1 + stable // 2) * s.interval, stable

    def step(self, api):
        snap = api.snapshot()
        self.clean(api, snap)
        now = time.time()
        due = []
        for name, group in snap.services.items():
            if group.fixed and name not in self.owned:
                self.plan.pop(name, None)
                continue
            revision, when, steady = self.plan.get(name, (None, 0, 0))
            if revision != group.revision:
                when, steady = 0, 0
                LOG.info("同步 %s，候选 %s，测速周期 %s 秒", name, len(group.nodes), group.interval)
            current = group.nodes.get(group.now)
            if steady and (not current or current.failed or (group.fixed and group.now != group.fixed)):
                when, steady = 0, 0
            self.plan[name] = group.revision, when, steady
            due.append((when, name, steady))
        if not due:
            return self.opt["poll_seconds"]
        when, name, steady = min(due)
        if when > now:
            return min(self.opt["poll_seconds"], when - now)
        group = snap.services[name]
        try:
            wait, steady = self.cycle(api, group, steady)
        except Exception as exc:
            LOG.warning("%s 暂停本轮 (%s)", name, type(exc).__name__)
            wait, steady = 60, 0
            self.plan[name] = group.revision, time.time() + wait, steady
            self.release(api, name, "检测异常")
        self.plan[name] = group.revision, time.time() + wait, steady
        return 0.2


def run(opt, stop):
    import msvcrt

    RUN.mkdir(exist_ok=True)
    handler = RotatingFileHandler(RUN / "picker.log", maxBytes=512000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    LOG.addHandler(handler)
    with (RUN / "instance.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            if stop:
                STOP.touch()
            return
        history = History(RUN / "history.sqlite3")
        picker = Picker(opt, history, STATE)
        start = time.time_ns()

        def stopped():
            return stop or (STOP.exists() and STOP.stat().st_mtime_ns >= start)

        picker.stopping = stopped
        try:
            LOG.info("ClashPicker 启动，等待 Clash 就绪")
            waiting = False
            while not stopped():
                try:
                    wait = picker.step(Controller())
                    waiting = False
                except Exception as exc:
                    # Logs must never contain controller secrets, URLs or raw YAML.
                    if not waiting:
                        LOG.warning("等待配置或控制器 (%s)", type(exc).__name__)
                    waiting, wait = True, 10
                deadline = time.monotonic() + wait
                while not stopped() and (left := deadline - time.monotonic()) > 0:
                    time.sleep(min(1, left))
        except KeyboardInterrupt:
            pass
        finally:
            if any(picker.profiles.values()):
                try:
                    api = Controller()
                    picker.clean(api, api.snapshot(), stopping=True)
                except Exception:
                    LOG.warning("无法连接 Clash，保留优选归属记录")
            history.close()
            LOG.info("ClashPicker 已停止")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--dry-run", action="store_true", help="check without selecting nodes")
    flags.add_argument("--stop", action="store_true", help="stop and release our preferences")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        options = {} if args.stop else settings()
        if args.dry_run:
            api = Controller()
            db = History(":memory:")
            try:
                picker = Picker(options, db)
                for service in api.snapshot().services.values():
                    if not service.fixed:
                        picker.cycle(api, service, dry=True)
            finally:
                db.close()
        else:
            run(options or {"daily_mib": 0}, args.stop)
    except Exception as exc:
        LOG.error("操作失败 (%s)", type(exc).__name__)
        raise SystemExit(1) from None
