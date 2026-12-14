"""Background routing for live, selected Mihomo URLTest groups on Windows."""

import argparse
import json
import logging
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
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
IMAGE_INTERVAL = 90
GITHUB_FULL_INTERVAL = 30 * 60


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def settings():
    opt = read_json(BASE / "config.json") | read_json(BASE / "config.local.json")
    if (not 1 <= opt["candidates"] <= 8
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
    """Shortlist diverse alternatives only after a reproducible active-route fault."""
    pool = [n for n in service.nodes.values()
            if n.name != service.now and not n.failed and n.key not in blocked]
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
    return selected


def preference(scores):
    """Use price only to break a near tie between working replacements."""
    ordered = sorted(scores, key=scores.get)
    if ordered:
        near = [n for n in ordered if scores[n] <= scores[ordered[0]] * 1.10]
        best = min(near, key=multiplier)
        ordered.remove(best)
        ordered.insert(0, best)
    return ordered


@dataclass
class Watch:
    revision: str
    node: str
    failed: bool
    due: float = 0
    full_due: float = 0
    tried: set = field(default_factory=set)


def unchanged(snap, s, fixed, current):
    live = snap.services.get(s.name)
    return (snap.profile == s.profile and live is not None and live.revision == s.revision
            and live.fixed == fixed and live.now == current)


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

    def enhanced(self, s):
        return probes.enhanced(s.url, self.opt["extras"])

    def remaining(self):
        return self.limit - max(self.history.used(), self.history.raw_used())

    def estimate(self, n, s, *, quick=False, only=""):
        return max(1, multiplier(n.name)) * probes.estimate(
            s.url, extras=self.opt["extras"], quick=quick, only=only)

    def release(self, api, name, reason):
        """Only clear a matching, still-owned override. Re-read after DELETE."""
        record = self.owned.get(name)
        if not record:
            return
        snap = api.snapshot()
        live = snap.groups.get(name) or {}
        if snap.profile != record["profile"] or not live:
            return
        if live.get("type") == "URLTest" and live.get("fixed") == record["node"]:
            api.select(name, None)
            after = api.snapshot()
            if after.profile != snap.profile:
                return
            actual = after.groups.get(name) or {}
            if actual.get("fixed") == record["node"]:
                LOG.warning("%s 等待确认释放优选", name)
                return
            self.history.switch(record["key"], record["node"], actual.get("now", ""), reason)
            LOG.info("%s 释放优选，%s", name, reason)
        self.owned.pop(name)
        # A failed cutover must keep its watch and retry delay until the next poll.
        self.save()

    def clean(self, api, snap, stopping=False):
        """Reconcile persisted overrides, including pins made by pre-lease versions."""
        self.activate(snap.profile)
        for name in set(self.plan) - snap.services.keys():
            self.plan.pop(name)
        for name, record in list(self.owned.items()):
            live = snap.groups.get(name) or {}
            if not live:
                # A later group with this name could be a different user's selection.
                self.owned.pop(name)
                self.plan.pop(name, None)
                self.save()
                continue
            s = snap.services.get(name)
            if (record["profile"] != snap.profile or live.get("type") != "URLTest"
                    or live.get("fixed") != record["node"]):
                self.owned.pop(name)
                self.plan.pop(name, None)
                self.save()
                if s and not s.fixed and s.now in s.nodes:
                    # A manual unfix should not be undone by the next poll.
                    self.plan[name] = Watch(s.revision, s.now, s.nodes[s.now].failed,
                                            time.time() + s.interval)
                continue
            if stopping:
                reason = "停止"
            elif (not s or not self.enhanced(s) or s.key != record["key"]
                  or s.now != record["node"] or s.now not in s.nodes
                  or s.nodes[s.now].key != record.get("identity") or not snap.port):
                reason = "配置或实际线路变化"
            elif time.time() >= record.get("until", 0):
                reason = "临时优选到期"
            elif self.remaining() < self.estimate(s.nodes[s.now], s, quick=True):
                reason = "检测预算不足"
            else:
                continue
            self.release(api, name, reason)
            self.plan.pop(name, None)

    def record(self, s, n, r, kind):
        self.history.record(s.key, n.key, ok=r.ok, latency=n.delay or r.primary_ms,
                            elapsed=r.elapsed, size=r.size, cost=multiplier(n.name), source=n.source,
                            kind=kind, reason=r.detail)
        timings = "".join(f"  {stage} {ms:.0f} ms" for stage, ms in r.resource_ms.items())
        LOG.info("%s %s %s  HTTP %s  TLS %s  %.0f ms%s  %s", s.name, n.name, kind,
                 r.status or "-", f"{r.tls_ms:.0f} ms" if r.tls_ms is not None else "-",
                 r.elapsed, timings, r.detail or "通过")

    def live_check(self, api, snap, s, n, *, quick=False, only=""):
        """Attest every production connection, including the unpinned native route."""
        def route(source_port, host):
            chain = api.chain(snap.port, source_port, host)
            return any(chain == (n.name, *path) for path in s.paths)

        if not snap.port or self.stopping():
            return probes.Result(reason="route")
        if self.remaining() < self.estimate(n, s, quick=quick, only=only):
            return probes.Result(reason="budget")
        r = probes.probe(snap.port, s.url, s.expected, s.timeout, route=route,
                         extras=self.opt["extras"], quick=quick, only=only)
        if r.ok and not r.route_ok:
            r.ok, r.reason = False, "route"
        kind = "watch" if quick else "verify"
        self.record(s, n, r, kind if r.ok and not only else "usage")
        return r

    def verify(self, api, snap, s, n, *, quick=False):
        """Retry the exact failed resource once, on a fresh connection."""
        r = self.live_check(api, snap, s, n, quick=quick)
        if r.ok or r.reason in {"route", "budget", "invalid", "url"}:
            return r
        if not unchanged(api.snapshot(), s, s.fixed, n.name):
            return probes.Result(reason="route")
        time.sleep(1)
        check = self.live_check(api, snap, s, n, only=r.stage or "primary")
        check.retried = True
        if check.ok:
            LOG.info("%s %s 单项复测恢复", s.name, r.stage or "primary")
        return check

    def alternatives(self, s, n, stage, watch):
        """Use an isolated control for the failed resource and full checks for replacements."""
        blocked = self.history.blocked(s.key)
        pool = candidates(s, blocked.keys() | watch.tried, self.opt["candidates"])
        if not pool and watch.tried:
            watch.tried.clear()
            pool = candidates(s, blocked, self.opt["candidates"])
        if not pool:
            return [], "empty"
        budget = self.remaining() - self.estimate(n, s, only=stage)
        reserve, pending = 0, []
        for alt in pool:
            cost = self.estimate(alt, s)
            if budget >= cost + max(reserve, cost):
                pending.append(alt)
                budget -= cost
                reserve = max(reserve, cost)
        if not pending:
            return [], "budget"

        raw = {node.name: node.raw for node in [n, *pending]}
        scores = {}
        with isolated_core(find_core(self.opt), raw) as ports:
            # A failed TLS handshake may disappear from /connections before attribution.
            # Reproduce it on the exact node before blaming a route or changing a selection.
            repeat = probes.probe(ports[n.name], s.url, s.expected, s.timeout,
                                  extras=self.opt["extras"], only=stage)
            if repeat.ok or self.stopping():
                self.record(s, n, repeat, "usage")
                return [], "recovered"
            with ThreadPoolExecutor(max_workers=len(pending)) as pool:
                jobs = [(alt, pool.submit(probes.probe, ports[alt.name], s.url, s.expected,
                                         s.timeout, extras=self.opt["extras"])) for alt in pending]
                for alt, task in jobs:
                    r = task.result()
                    # A full pass necessarily includes the failing stage. Without a passing
                    # control, no route should be cooled or penalized for a shared outage.
                    self.record(s, alt, r, "probe" if r.ok else "usage")
                    if r.ok:
                        latency = alt.delay or r.primary_ms or r.elapsed
                        scores[alt.name] = self.history.score(s.key, alt.key, latency, r.elapsed)
                    else:
                        watch.tried.add(alt.key)
            self.record(s, n, repeat, "confirmed" if scores else "usage")
        return preference(scores), "ok" if scores else "inconclusive"

    def apply(self, api, s, ordered, cause):
        """Try only verified alternatives. Keep a temporary pin after live confirmation."""
        expected, current = s.fixed, s.now
        if expected and self.owned.get(s.name, {}).get("node") != expected:
            return None
        changed = False
        suspects = [s.nodes[s.now]]
        for name in ordered:
            before = api.snapshot()
            if self.stopping() or not unchanged(before, s, expected, current):
                break
            alt = before.services[s.name].nodes.get(name)
            if not alt or alt.failed or name == s.now:
                continue
            if self.remaining() < self.estimate(alt, s):
                break
            reason = "验证失败后换线" if changed else "重复失败 " + cause
            api.select(s.name, name)
            expected = current = name
            changed = True
            # Persist a short provisional lease before any slow network operation.
            self.owned[s.name] = dict(profile=s.profile, node=name, identity=alt.key,
                                      key=s.key, until=time.time() + 120)
            self.save()
            self.history.switch(s.key, before.services[s.name].now, name, reason)
            LOG.info("%s %s → %s  %s", s.name, before.services[s.name].now, name, reason)
            after = api.snapshot()
            if not unchanged(after, s, name, name):
                break
            live = after.services[s.name]
            r = self.verify(api, after, live, alt)
            if r.ok and r.retried:
                # A single resource recovering does not attest the rest of the chain.
                r = self.live_check(api, after, live, alt)
            if self.stopping() or not unchanged(api.snapshot(), s, name, name):
                break
            if r.ok:
                until = max(self.history.failure(s.key, x.key) for x in suspects)
                self.history.success(s.key, alt.key)
                self.owned[s.name]["until"] = until
                self.save()
                LOG.info("%s 已核对实际出口，临时优选约 %.0f 分钟", s.name, (until - time.time()) / 60)
                return name
            if r.reason in {"route", "budget", "url", "invalid"}:
                break
            if r.route_ok and r.retried:
                suspects.append(alt)
        if changed:
            if s.name in self.plan:
                self.plan[s.name].tried.update(s.nodes[name].key for name in ordered)
            self.release(api, s.name, "验证未通过，恢复原生选择")
        return None

    def cycle(self, api, snap, s, watch, *, dry=False):
        """Healthy incumbents need neither an isolated core nor any controller writes."""
        n = s.nodes[s.now]
        images = probes.github_images(s.url)
        interval = IMAGE_INTERVAL if images else s.interval
        quick = images and time.time() < watch.full_due
        result = self.verify(api, snap, s, n, quick=quick)
        if dry or self.stopping() or not unchanged(api.snapshot(), s, s.fixed, s.now):
            return 0
        if result.ok:
            watch.tried.clear()
            if result.retried:
                # A fail-fast round might have skipped later resources.
                watch.full_due = 0
                return min(60, interval)
            if not quick:
                watch.full_due = time.time() + GITHUB_FULL_INTERVAL
                if n.key not in self.history.blocked(s.key):
                    self.history.success(s.key, n.key)
            return interval

        if result.reason == "budget":
            self.release(api, s.name, "检测预算不足")
            return 300
        if not result.retried or result.reason in {"route", "url", "invalid"}:
            return min(60, interval)

        ordered, outcome = self.alternatives(s, n, result.stage or "primary", watch)
        if outcome == "budget":
            self.release(api, s.name, "复核预算不足")
            return 300
        if not ordered:
            LOG.info("%s 保持线路，复核结果 %s", s.name, outcome)
            return min(60, interval)
        chosen = self.apply(api, s, ordered, result.detail)
        if chosen:
            watch.node, watch.failed = chosen, False
            watch.full_due = time.time() + GITHUB_FULL_INTERVAL
            watch.tried.clear()
            return interval
        return min(60, interval)

    def step(self, api):
        snap = api.snapshot()
        self.clean(api, snap)
        now = time.time()
        due = []
        for name, s in snap.services.items():
            current = s.nodes.get(s.now)
            if (not self.enhanced(s) or not current or not snap.port
                    or (s.fixed and name not in self.owned)):
                self.plan.pop(name, None)
                continue
            watch = self.plan.get(name)
            if not watch or watch.revision != s.revision:
                watch = self.plan[name] = Watch(s.revision, s.now, current.failed)
                LOG.info("同步 %s，候选 %s，原生组周期 %s 秒", name, len(s.nodes), s.interval)
            elif watch.node != s.now or (current.failed and not watch.failed):
                # Detect native moves even when URLTest.fixed is empty.
                LOG.info("%s 实际出口或健康状态变化，立即核验", name)
                watch.node, watch.due, watch.full_due = s.now, 0, 0
                watch.tried.clear()
            watch.failed = current.failed
            due.append((watch.due, name))
        if not due:
            return self.opt["poll_seconds"]
        when, name = min(due)
        if when > now:
            return min(self.opt["poll_seconds"], when - now)
        watch = self.plan[name]
        try:
            wait = self.cycle(api, snap, snap.services[name], watch)
        except Exception as exc:
            LOG.warning("%s 暂停本轮 (%s)", name, type(exc).__name__)
            wait = 60
            self.release(api, name, "检测异常")
        watch.due = time.time() + wait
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
                snap = api.snapshot()
                for s in snap.services.values():
                    if not s.fixed and picker.enhanced(s) and s.now in s.nodes:
                        picker.cycle(api, snap, s, Watch(s.revision, s.now, False), dry=True)
            finally:
                db.close()
        else:
            run(options or {"daily_mib": 0}, args.stop)
    except Exception as exc:
        LOG.error("操作失败 (%s)", type(exc).__name__)
        raise SystemExit(1) from None
