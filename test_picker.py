"""Simulated controller. No test is allowed to update the user's live selections."""

import copy
import os
import logging
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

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

    def github(self):
        self.api.data.services = {"one": self.api.data.services["one"]}
        self.api.data.services["one"].url = "https://github.com/robots.txt"
        return self.api.snapshot().services["one"]

    def test_github_resource_route_cannot_fall_back_to_main_head(self):
        s = self.github()
        s.general = True
        self.api.chain = lambda *args: ("DIRECT",)
        self.api.check_group = Mock(return_value=True)

        def bypass(*args, route, **kwargs):
            return Result(False, reason="route", stage="badge", route_ok=route(1, "camo.example"))

        self.probe.side_effect = bypass
        snap = self.api.snapshot()
        for port in (12345, 0):
            snap.port = port
            outcome = cp.Picker.verify(self.picker, self.api, snap, s, s.nodes["x"])
            self.assertEqual(outcome, "unverified")
        self.assertEqual(self.probe.call_count, 1)
        self.api.check_group.assert_not_called()
        self.assertEqual(self.db.summary("one", "x")["24h"]["count"], 0)

    def test_shared_badge_failure_preserves_pin_and_cooldowns(self):
        s = self.github()
        self.picker.apply(self.api, s, ["x"])
        s = self.api.snapshot().services["one"]
        self.probe.side_effect = lambda *a, **k: Result(
            False, 350, 1234, "status", stage="badge", resource_status=429)
        self.assertEqual(self.picker.cycle(self.api, s), (60, 0))
        self.assertEqual(self.probe.call_count, 6)
        self.assertEqual(self.api.selected, [("one", "x")])
        self.assertFalse(self.db.blocked("one"))
        self.assertEqual(self.db.raw_used(), 6 * 1234)
        self.assertEqual(self.db.summary("one", "x")["24h"]["count"], 0)

    def test_one_broken_avatar_is_cooled_and_replaced(self):
        s = self.github()

        def check(port, *args, **kwargs):
            if port == 0:  # dummy_core assigns the incumbent port zero.
                return Result(False, 1700, 100, "timeout", stage="avatar")
            return Result(True, 500, 100)

        self.probe.side_effect = check
        self.picker.cycle(self.api, s)
        self.assertEqual(self.probe.call_count, 4)
        self.assertEqual(self.api.selected, [("one", "y")])
        self.assertEqual(set(self.db.blocked("one")), {"x"})
        self.assertFalse(self.db.blocked("two"))
        reasons = self.db.db.execute("SELECT reason FROM samples WHERE node='x'").fetchall()
        self.assertEqual(reasons, [("avatar-timeout",)] * 2)

    def test_first_pass_beats_flaky_node_without_cooldown(self):
        s = self.github()
        first = [True]

        def check(port, *args, **kwargs):
            if port == 0 and first:
                first.pop()
                return Result(False, 1700, 100, "network", stage="badge")
            return Result(True, 50 if port == 0 else 1800, 100)

        self.probe.side_effect = check
        self.picker.cycle(self.api, s)
        self.assertEqual(self.api.selected, [("one", "y")])
        self.assertFalse(self.db.blocked("one"))

    def test_image_verification_cooldown_requires_verified_alternative(self):
        s = self.github()
        self.check.side_effect = ["image-failed", "image-failed"]
        self.picker.apply(self.api, s, ["y", "x"])
        self.assertFalse(self.db.blocked("one"))
        self.check.side_effect = ["image-failed", "ok"]
        self.picker.apply(self.api, s, ["y", "x"])
        self.assertEqual(set(self.db.blocked("one")), {"y"})

    def test_shared_image_failures_rotate_to_untried_slower_candidate(self):
        self.github()
        live = self.api.data.services["one"]
        live.nodes["slow"] = Node("slow", "source", "slow", {}, 500)
        self.picker.apply(self.api, self.api.snapshot().services["one"], ["x"])
        seen = []

        @contextmanager
        def named_core(core, nodes):
            seen.append(set(nodes))
            yield {name: name for name in nodes}

        def check(port, *args, **kwargs):
            if port == "slow":
                return Result(True, 2000, 1000)
            return Result(False, 1800, 100, "timeout", stage="avatar")

        self.probe.side_effect = check
        with patch.object(cp, "isolated_core", named_core):
            for _ in range(2):
                self.picker.cycle(self.api, self.api.snapshot().services["one"])
        self.assertEqual(seen, [{"x", "y", "z"}, {"x", "slow"}])
        self.assertEqual(self.api.selected, [("one", "x"), ("one", "slow")])
        self.assertNotIn("one", self.picker.image_tried)
        self.assertEqual(set(self.db.blocked("one")), {"x"})

    def test_pre_attestation_image_tls_failure_tries_next_without_penalty(self):
        s = self.github()
        self.check.side_effect = lambda *args: cp.Picker.verify(self.picker, *args)
        self.probe.side_effect = [
            Result(False, 1400, 100, "tls", stage="badge"),
            Result(False, 1300, 100, "tls", stage="badge"),
            Result(True, 400, 100, route_ok=True)]
        self.picker.apply(self.api, s, ["y", "z"])
        self.assertEqual(self.api.selected, [("one", "y"), ("one", "z")])
        self.assertFalse(self.db.blocked("one"))
        self.assertEqual(self.db.summary("one", "y")["24h"]["count"], 0)

    def test_image_watch_uses_current_route_and_expedites_on_failure(self):
        self.github()
        self.picker.step(self.api)
        self.assertIn("one", self.picker.image_due)
        plan = self.picker.plan["one"]
        self.picker.image_due["one"] = 0
        self.probe.reset_mock()
        self.picker.step(self.api)
        self.probe.assert_not_called()
        self.assertTrue(self.check.call_args.kwargs["quick"])
        self.assertEqual(self.picker.plan["one"], plan)
        self.picker.image_due["one"] = 0
        self.check.return_value = "image-failed"
        self.picker.step(self.api)
        self.assertEqual(self.picker.plan["one"][1:], (0, 0))
        self.assertEqual(self.api.selected, [("one", "x")])
        self.assertFalse(self.db.blocked("one"))
        self.api.select("one", "z")
        self.picker.step(self.api)
        self.probe.assert_not_called()
        self.assertNotIn("one", self.picker.image_due)
        self.assertEqual(self.api.selected[-1], ("one", "z"))

    def test_image_watch_reserves_budget_for_full_check(self):
        self.github()
        self.picker.step(self.api)
        self.picker.image_due["one"] = 0
        self.check.reset_mock()
        self.picker.limit = self.db.used() + 100000
        self.picker.step(self.api)
        self.check.assert_not_called()
        self.assertEqual(self.api.selected, [("one", "x")])

    def test_github_current_route_every_90s_and_full_every_15min(self):
        self.github()
        start = 1_760_000_000
        with patch.object(cp.time, "time", return_value=start) as now:
            self.picker.step(self.api)
            self.assertEqual(self.picker.plan["one"][1:], (start + 900, 1))
            self.assertEqual(self.picker.image_due["one"], start + 90)
            self.probe.reset_mock()
            self.check.reset_mock()
            for second in range(1, 900):
                now.return_value = start + second
                self.picker.step(self.api)
            self.probe.assert_not_called()
            self.assertEqual(self.check.call_count, 9)
            self.assertTrue(all(call.kwargs.get("quick") for call in self.check.call_args_list))
            now.return_value = start + 900
            self.picker.step(self.api)
            self.assertEqual(self.probe.call_count, 3)
            self.assertEqual(self.check.call_count, 9)
            self.assertEqual(self.picker.plan["one"][1:], (start + 1800, 2))
            self.assertEqual(self.picker.image_due["one"], start + 990)
            self.assertEqual(self.api.selected, [("one", "x")])

    def test_verified_github_switch_gets_light_watch_not_repeated_batches(self):
        self.github()
        self.api.data.services["one"].nodes["x"].delay = 1200
        with patch.object(cp.time, "time", return_value=1_760_000_000) as now:
            self.picker.step(self.api)
            self.assertEqual(self.api.selected, [("one", "y")])
            self.assertEqual(self.probe.call_count, 3)
            self.assertFalse(self.check.call_args.kwargs.get("quick"))
            self.assertEqual(self.picker.plan["one"][1:], (now.return_value + 900, 1))
            now.return_value += 90
            self.picker.step(self.api)
            self.assertTrue(self.check.call_args.kwargs["quick"])
            self.assertEqual(self.probe.call_count, 3)

    def test_image_anomaly_forces_new_full_check_before_next_timer(self):
        self.github()
        with patch.object(cp.time, "time", return_value=1_760_000_000) as now:
            self.picker.step(self.api)
            self.probe.reset_mock()
            now.return_value += 90
            self.check.side_effect = ["image-failed", "ok"]
            self.picker.step(self.api)
            self.probe.assert_not_called()
            self.picker.step(self.api)
            self.assertEqual(self.probe.call_count, 3)
            self.assertFalse(self.check.call_args.kwargs.get("quick"))
            self.assertEqual(self.picker.plan["one"][1], now.return_value + 900)

    def test_github_revision_and_failed_node_interrupt_long_interval(self):
        self.github()
        self.picker.step(self.api)
        self.probe.reset_mock()
        self.api.data.services["one"].revision = "v2"
        self.picker.step(self.api)
        self.assertEqual(self.probe.call_count, 3)
        self.probe.reset_mock()
        self.api.data.services["one"].nodes["x"].failed = True
        self.picker.step(self.api)
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(self.api.selected[-1], ("one", "y"))

    def test_unverified_github_choice_does_not_wait_15_minutes(self):
        s = self.github()
        self.check.return_value = "unverified"
        self.assertEqual(self.picker.cycle(self.api, s), (60, 0))
        self.assertNotIn("one", self.picker.owned)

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
