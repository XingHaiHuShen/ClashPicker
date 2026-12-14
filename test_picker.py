"""Simulated controller. No test is allowed to update the user's live selections."""

import copy
import os
import logging
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import clashpicker as cp
from mihomo import Node, Service, Snapshot
from probes import Result


class Fake:
    def __init__(self):
        self.selected = []
        self.data = Snapshot("local", {}, {}, 12345)
        for label in ("one", "two", "three", "four"):
            self.add(label)

    def add(self, label):
        nodes = {n: Node(n, "source", n, {}, d) for n, d in (("x", 80), ("y", 77), ("z", 95))}
        self.data.services[label] = Service(label, label, "local", "v1", ((label, "parent"),),
                                            False, "https://example.invalid/", "200",
                                            120, 4, "x", "", nodes)
        self.data.groups[label] = {"type": "URLTest", "fixed": ""}

    def snapshot(self):
        return copy.deepcopy(self.data)

    def select(self, label, node):
        self.selected.append((label, node))
        self.data.groups[label]["fixed"] = node or ""
        if label in self.data.services:
            self.data.services[label].fixed = node or ""
            self.data.services[label].now = node or "x"


@contextmanager
def dummy_core(core, nodes):
    yield {n: i for i, n in enumerate(nodes)}


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.api = Fake()
        self.db = cp.History(":memory:")
        self.addCleanup(self.db.close)
        self.picker = cp.Picker(dict(daily_mib=20, candidates=3, switch_gain=.25,
                                     poll_seconds=15, extras={}), self.db)
        self.s = self.api.snapshot().services["one"]
        self.check = self.enterContext(patch.object(self.picker, "verify", return_value="ok"))
        self.enterContext(patch.object(cp, "isolated_core", dummy_core))
        self.enterContext(patch.object(cp, "find_core", return_value="dummy"))
        self.enterContext(patch.object(cp.time, "sleep"))
        self.probe = self.enterContext(patch.object(cp.probes, "probe"))
        self.probe.return_value = Result(True, 300, 9000)

    def test_active_fifth_group_and_manual_release(self):
        for _ in range(4):
            self.picker.step(self.api)
        self.assertEqual(len(self.picker.owned), 4)
        self.api.add("five")
        self.picker.step(self.api)
        self.assertEqual(len(self.picker.owned), 5)
        del self.api.data.services["two"]  # User now selects a node on this outer branch.
        self.api.data.services.pop("one")
        del self.api.data.groups["one"]  # Removed, must not DELETE a different group.
        self.api.add("new")
        self.picker.step(self.api)
        self.assertEqual(set(self.picker.plan), {"three", "four", "five", "new"})
        self.assertIn("one", self.picker.owned)  # Dormant until a cached preference reappears.
        self.assertEqual(self.api.selected[-2:], [("two", None), ("new", "x")])

    def test_changed_provider_rechecks_only_affected_group(self):
        for _ in range(4):
            self.picker.step(self.api)
        self.api.data.services["two"].revision = "new-source"
        with patch.object(self.picker, "cycle", return_value=(60, 0)) as check:
            self.picker.step(self.api)
            self.assertEqual(check.call_args.args[1].name, "two")

    def test_respect_fixed_and_stop_only_our_own(self):
        self.api.select("one", "y")
        self.picker.step(self.api)
        self.assertNotIn("one", self.picker.owned)
        self.api.select("four", "z")  # Replaces an owned choice.
        self.picker.apply(self.api, self.api.snapshot().services["two"], ["x"])
        self.picker.clean(self.api, self.api.snapshot(), stopping=True)
        self.assertEqual(self.api.data.groups["one"]["fixed"], "y")
        self.assertEqual(self.api.data.groups["four"]["fixed"], "z")
        self.assertFalse(self.api.data.groups["two"]["fixed"])

    def test_user_change_during_download_and_readback(self):
        self.api.select("one", "z")
        self.picker.apply(self.api, self.s, ["y"])
        self.assertEqual(self.api.selected, [("one", "z")])
        self.api.select("one", None)
        self.check.side_effect = lambda *_: self.api.select("one", "x")
        self.picker.apply(self.api, self.s, ["y", "z"])
        self.picker.clean(self.api, self.api.snapshot(), stopping=True)
        self.assertEqual(self.api.data.groups["one"]["fixed"], "x")

    def test_revision_or_profile_race(self):
        self.api.data.services["one"].revision = "changed-during-probe"
        self.picker.apply(self.api, self.s, ["x", "y"])
        self.assertEqual(self.api.selected, [])
        self.api.data.services["one"].revision = "v1"
        self.picker.apply(self.api, self.s, ["x"])
        self.api.data.profile = "different-profile"
        self.picker.clean(self.api, self.api.snapshot(), stopping=True)
        self.assertEqual(self.api.selected, [("one", "x")])
        self.api.data.profile = "local"
        self.picker.clean(self.api, self.api.snapshot(), stopping=True)
        self.assertEqual(self.api.selected[-1], ("one", None))

    def test_readback_failure_tries_next_and_keeps_groups_separate(self):
        self.check.side_effect = ["failed", "ok"]
        self.picker.apply(self.api, self.s, ["y", "x"])
        self.assertEqual(self.api.selected, [("one", "y"), ("one", "x")])
        self.assertIn("y", self.db.blocked("one"))
        self.assertNotIn("y", self.db.blocked("two"))
        self.assertEqual(self.db.db.execute("SELECT COUNT(*) FROM switches").fetchone()[0], 2)

    def test_no_valid_route_releases_pin(self):
        self.check.return_value = "unverified"
        self.picker.apply(self.api, self.s, ["y", "x"])
        self.assertEqual(self.api.selected, [("one", "y"), ("one", None)])
        self.assertFalse(self.db.blocked("one"))

    def test_persistent_ownership_and_restart(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            state = Path(d) / "state.json"
            self.picker.path = state
            self.picker.apply(self.api, self.s, ["x"])
            other = cp.Picker(self.picker.opt, self.db, state)
            other.clean(self.api, self.api.snapshot(), stopping=True)
            self.assertFalse(cp.read_json(state)["profiles"]["local"])
            self.assertEqual(self.api.selected[-1], ("one", None))

    def test_quota_and_dry_run(self):
        self.picker.cycle(self.api, self.s, dry=True)
        self.assertTrue(self.probe.called)
        self.assertFalse(self.api.selected)
        self.picker.limit = self.db.used()
        self.probe.reset_mock()
        self.picker.cycle(self.api, self.s)
        self.probe.assert_not_called()
        self.assertFalse(self.api.selected)

    def test_expensive_incumbent_not_displaced_by_missing_budget(self):
        x = self.s.nodes.pop("x")
        self.s.now = x.name = "x 3×"
        self.s.nodes[x.name] = x
        self.picker.limit = 40000
        self.picker.cycle(self.api, self.s)
        self.probe.assert_not_called()
        self.assertFalse(self.db.blocked("one"))
        self.assertFalse(self.api.selected)

    def test_readback_cannot_claim_route_without_evidence(self):
        self.probe.return_value = Result(False, reason="tls")
        snap = self.api.snapshot()
        self.assertEqual(cp.Picker.verify(self.picker, self.api, snap, self.s, self.s.nodes["x"]),
                         "unverified")
        self.assertEqual(self.db.summary("one", "x")["24h"]["count"], 0)

    def test_bypassed_default_group_uses_alternate_attested_destination(self):
        self.s.general = True
        self.api.chain = lambda port, src, host: (("DIRECT",) if host == "unrelated"
                                                   else ("x", "one", "parent"))

        def simulate(port, url, expected, timeout, route, **kw):
            ok = route(3456, "right" if url == cp.MATCH_CHECK else "unrelated")
            return Result(ok, status=204, route_ok=ok, reason="" if ok else "route")

        self.probe.side_effect = simulate
        self.assertEqual(cp.Picker.verify(self.picker, self.api, self.api.snapshot(),
                                          self.s, self.s.nodes["x"]), "ok")
        self.assertEqual(self.probe.call_count, 2)

    def test_unrelated_url_uses_verified_inner_group_as_fallback(self):
        self.api.chain = lambda *args: ("y", "another")
        self.api.check_group = lambda s, name: s.name == "one" and name == "x"

        def simulate(*args, route, **kwargs):
            return Result(False, reason="route", route_ok=route(3456, "unrelated"))

        self.probe.side_effect = simulate
        self.assertEqual(cp.Picker.verify(self.picker, self.api, self.api.snapshot(),
                                          self.s, self.s.nodes["x"]), "group")

    def test_retry_and_cooldown(self):
        self.probe.return_value = Result(False, 100, 100, "timeout")
        self.picker.cycle(self.api, self.s)
        self.assertEqual(self.probe.call_count, 6)
        self.assertEqual(set(self.db.blocked("one")), {"x", "y", "z"})
        self.picker.cycle(self.api, self.s)
        self.assertEqual(self.probe.call_count, 6)
        self.assertFalse(self.db.blocked("two"))

    def test_steady_backoff_and_quick_failure_recheck(self):
        self.assertEqual(self.picker.cycle(self.api, self.s), (120, 1))
        s = self.api.snapshot().services["one"]
        self.assertEqual(self.picker.cycle(self.api, s, stable=1), (240, 2))
        self.assertEqual(self.picker.cycle(self.api, s, stable=4), (360, 5))
        self.probe.return_value = Result(False, reason="timeout")
        self.assertEqual(self.picker.cycle(self.api, s, stable=5), (60, 0))

    def test_diversity_price_and_hysteresis(self):
        for name, src, delay in (("FR-a", "one", 40), ("FR-b", "one", 43), ("ES", "two", 68)):
            self.s.nodes[name] = Node(name, src, name, {}, delay)
        chosen = cp.candidates(self.s, {}, 2)
        self.assertEqual([n.name for n in chosen], ["FR-a", "ES", "x"])
        self.assertEqual(cp.preference({"x 2×": 1, "y": 1.08}, "x 2×", .25)[0], "y")
        self.assertEqual(cp.preference({"x": 1, "y": .8}, "x", .25)[0], "x")
        self.assertEqual(cp.preference({"x": 1, "y": .7}, "x", .25)[0], "y")

    @unittest.skipUnless(os.name == "nt", "Windows instance lock")
    def test_wait_for_clash_then_normal_shutdown(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            root = Path(d)
            opts = self.picker.opt
            logger = logging.getLogger("ClashPicker.fixture")
            logger.propagate = False

            def ready(*args):
                (root / "stop").touch()
                return 1

            with patch.multiple(cp, RUN=root, STOP=root / "stop", STATE=root / "state.json",
                                LOG=logger), patch.object(cp, "Controller",
                                side_effect=[ConnectionError(), self.api]) as controller, \
                    patch.object(cp.Picker, "step", side_effect=ready) as step, \
                    patch.object(cp.time, "time_ns", return_value=0), \
                    patch.object(cp.time, "monotonic", side_effect=range(0, 300, 12)):
                try:
                    cp.run(opts, stop=False)
                    self.assertEqual(controller.call_count, 2)
                    step.assert_called_once_with(self.api)
                finally:
                    for handler in logger.handlers[:]:
                        handler.close()
                        logger.removeHandler(handler)


if __name__ == "__main__":
    unittest.main()
