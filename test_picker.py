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


GITHUB = "https://github.com/robots.txt"
SESSION = "https://chatgpt.com/api/auth/session"


class Fake:
    """Simulate native changes, manual writes and replacement profiles in memory."""
    def __init__(self):
        self.selected = []
        self.data = Snapshot("local", {}, {}, 12345)
        self.add("one", GITHUB)
        self.add("two", SESSION)
        self.add("three", "https://example.invalid/generate_204")
        self.add("four", "https://login.invalid/")

    def add(self, label, url):
        nodes = {n: Node(n, src, n, {}, d) for n, src, d in
                 (("x", "src1", 900), ("y", "src2", 65), ("z", "src3", 95))}
        self.data.services[label] = Service(label, label, "local", "v1", ((label, "parent"),),
                                            False, url, "200", 120, 4, "x", "", nodes)
        self.data.groups[label] = {"type": "URLTest", "fixed": "", "now": "x"}

    def snapshot(self):
        return copy.deepcopy(self.data)

    def select(self, label, node):
        self.selected.append((label, node))
        self.data.groups[label].update(fixed=node or "", now=node or "x")
        if label in self.data.services:
            self.data.services[label].fixed = node or ""
            self.data.services[label].now = node or "x"


@contextmanager
def dummy_core(core, nodes):
    yield {name: name for name in nodes}


def good():
    return Result(True, 300, 9000, route_ok=True, status=200)


def bad(stage="raw", reason="timeout", route=True):
    return Result(False, 300, 100, reason=reason, route_ok=route, stage=stage)


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.api = Fake()
        self.db = cp.History(":memory:")
        self.addCleanup(self.db.close)
        self.picker = cp.Picker(dict(daily_mib=20, candidates=3, poll_seconds=15, extras={}), self.db)
        self.core = self.enterContext(patch.object(cp, "isolated_core", side_effect=dummy_core))
        self.enterContext(patch.object(cp, "find_core", return_value="dummy"))
        self.enterContext(patch.object(cp.time, "sleep"))
        self.probe = self.enterContext(patch.object(cp.probes, "probe"))
        self.probe.side_effect = lambda *a, **kw: good()
        self.s = self.api.data.services["one"]
        self.start = 1_760_000_000
        self.clock = self.enterContext(patch.object(cp.time, "time", return_value=self.start))

    def advance(self, seconds=0):
        self.clock.return_value += seconds
        self.picker.step(self.api)

    def solo(self, name="one"):
        self.api.data.services = {name: self.api.data.services[name]}
        self.s = self.api.data.services[name]

    def broken(self, stage="raw", reason="timeout", route=True):
        """Only the current native x route is broken. All controls and other groups work."""
        def probe(port, url, *args, **kwargs):
            node = self.s.now if port == self.api.data.port else port
            if url == self.s.url and node == "x":
                return bad(stage, reason, route)
            return good()
        self.probe.side_effect = probe

    def pin(self, name, node="y", ttl=900):
        self.picker.activate("local")
        self.api.select(name, node)
        self.picker.owned[name] = dict(node=node, key=name, identity=node, profile="local",
                                       until=self.clock.return_value + ttl)
        self.picker.save()

    def test_healthy_routes_not_pinned_or_compared(self):
        for _ in range(4):
            self.advance()
        self.assertEqual(set(self.picker.plan), {"one", "two"})
        self.assertEqual(self.probe.call_count, 2)
        self.assertFalse(self.picker.owned or self.api.selected)
        self.core.assert_not_called()
        self.assertEqual(self.db.usage_by_source()["src1"]["raw_bytes"], 18000)
        self.assertEqual(self.db.raw_used(), 18000)

    def test_active_fifth_rename_removed_manual_and_native(self):
        self.advance()
        self.advance()
        self.api.add("five", GITHUB)
        self.advance()
        self.assertEqual(set(self.picker.plan), {"one", "two", "five"})
        self.pin("one")
        self.api.data.services.pop("one")  # Outer select manually changed to a node.
        self.api.data.services.pop("five")
        self.api.data.groups.pop("five")
        self.api.add("renamed", GITHUB)
        self.advance()
        self.assertEqual(set(self.picker.plan), {"two", "renamed"})
        self.assertEqual(self.api.selected, [("one", "y"), ("one", None)])
        self.api.data.services["renamed"].url = "https://other.invalid/generate_204"
        self.advance()
        self.assertEqual(set(self.picker.plan), {"two"})

    def test_explicit_extra_enables_unknown_service_only(self):
        self.picker.opt["extras"] = {"login.invalid": {"url": "https://cdn.invalid/p", "sha256": "0"*64}}
        for _ in range(4):
            self.advance()
        self.assertEqual(set(self.picker.plan), {"one", "two", "four"})
        self.assertEqual(self.probe.call_count, 3)
        self.assertFalse(self.api.selected)

    def test_changed_provider_rechecks_only_affected_group(self):
        self.advance()
        self.advance()
        self.api.data.services["two"].revision = "new-source"
        self.probe.reset_mock()
        self.advance()
        self.assertEqual(self.probe.call_count, 1)
        self.assertEqual(self.probe.call_args.args[1], SESSION)

    def test_unpinned_native_change_and_health_signal_checked_early(self):
        self.solo()
        self.advance()
        self.s.now = "z"
        self.advance(10)
        self.assertEqual(self.probe.call_count, 2)
        self.assertFalse(self.probe.call_args.kwargs["quick"])
        self.assertEqual(self.picker.plan["one"].node, "z")
        self.s.nodes["z"].failed = True
        self.advance(5)
        self.advance(5)
        self.assertEqual(self.probe.call_count, 3)
        self.assertFalse(self.api.selected)

    def test_github_content_every_90_seconds_large_every_30_minutes(self):
        self.solo()
        self.advance()
        for _ in range(19):
            self.advance(89)
            self.advance(1)
        self.advance(90)
        self.assertEqual(self.probe.call_count, 21)
        self.assertEqual([c.kwargs["quick"] for c in self.probe.call_args_list],
                         [False] + [True]*19 + [False])
        self.assertFalse(self.api.selected)
        self.core.assert_not_called()

    def test_gpt_uses_service_interval(self):
        self.solo("two")
        self.s.interval = 170
        for t in (0, 120, 45, 5):
            self.advance(t)
        self.assertEqual(self.probe.call_count, 2)
        self.assertFalse(self.api.selected)

    def test_transient_immediately_retries_only_the_bad_resource(self):
        self.solo()
        self.probe.side_effect = [bad("badge"), good(), good()]
        self.advance()
        self.assertEqual(self.probe.call_args.kwargs["only"], "badge")
        self.assertEqual(self.probe.call_count, 2)
        self.assertFalse(self.api.selected)
        self.core.assert_not_called()
        self.assertFalse(self.db.blocked("one"))
        self.assertEqual(self.db.summary("one", "x")["24h"]["count"], 0)
        self.advance(60)
        self.assertEqual(self.probe.call_count, 3)
        self.assertFalse(self.probe.call_args.kwargs["quick"])

    def test_isolated_incumbent_recovers(self):
        self.solo()
        self.probe.side_effect = [bad("avatar"), bad("avatar"), good()]
        self.advance()
        self.assertEqual([c.kwargs["only"] for c in self.probe.call_args_list], ["", "avatar", "avatar"])
        self.assertFalse(self.api.selected or self.db.blocked("one"))

    def test_confirmed_image_failure_replaced_after_live_verification(self):
        self.broken("avatar64")
        self.advance()
        self.assertEqual(self.api.selected, [("one", "y")])
        self.assertEqual(self.probe.call_count, 6)
        self.assertEqual(self.probe.call_args_list[1].kwargs["only"], "avatar64")
        self.assertEqual(self.probe.call_args_list[2].kwargs["only"], "avatar64")
        self.assertEqual({c.args[0] for c in self.probe.call_args_list[3:5]}, {"y", "z"})
        self.assertFalse(self.probe.call_args.kwargs["quick"])
        self.assertEqual(self.probe.call_args.args[0], self.api.data.port)
        self.assertEqual(self.db.blocked("one"), {"x": self.start + 900})
        self.assertFalse(self.db.blocked("two"))
        self.assertEqual(self.picker.owned["one"]["until"], self.start + 900)
        self.assertEqual(self.db.raw_used(), 27300)
        self.assertEqual(set(self.db.usage_by_source()), {"src1", "src2", "src3"})
        self.assertEqual(self.db.summary("one", "x")["24h"]["success_rate"], 0)
        old, new, why = self.db.db.execute("SELECT old_node,new_node,reason FROM switches").fetchone()
        self.assertEqual((old, new), ("x", "y"))
        self.assertIn("avatar64", why)

    def test_gpt_anonymous_json_failure_changes_only_affected_group(self):
        self.s = self.api.data.services["two"]
        self.broken("", "session")
        self.advance()
        self.advance()
        self.assertEqual(self.api.selected, [("two", "y")])
        self.assertFalse(self.db.blocked("one"))
        self.assertIn("x", self.db.blocked("two"))
        self.assertEqual(self.probe.call_args_list[2].kwargs["only"], "primary")

    def test_shared_outage_avoids_penalties_and_rotates_controls(self):
        self.solo()
        self.pin("one", "x")
        self.s.nodes["slow"] = Node("slow", "src4", "slow", {}, 500)
        self.picker.opt["candidates"] = 2
        self.probe.side_effect = lambda port, *a, **kw: (
            good() if port == "slow" or self.s.now == "slow" else bad("badge", "status"))
        self.advance()
        self.assertEqual(self.api.selected, [("one", "x")])
        self.assertFalse(self.db.blocked("one"))
        self.assertEqual(self.db.summary("one", "x")["24h"]["count"], 0)
        self.assertEqual(self.db.raw_used(), 500)
        self.advance(60)
        self.assertEqual(self.api.selected[-1], ("one", "slow"))
        self.assertEqual(set(self.core.call_args.args[1]), {"x", "slow"})
        self.assertEqual(set(self.db.blocked("one")), {"x"})

    def test_shared_session_failure_does_not_punish_every_node(self):
        self.solo("two")
        self.probe.side_effect = lambda *a, **kw: bad("", "status")
        self.advance()
        self.assertEqual(self.probe.call_count, 5)
        self.assertFalse(self.api.selected or self.db.blocked("two"))
        self.assertTrue(all(self.db.summary("two", n)["24h"]["count"] == 0 for n in self.s.nodes))

    def test_tls_before_route_attribution_must_fail_in_isolation(self):
        self.solo()
        self.broken("badge", "tls", None)
        self.advance()
        self.assertEqual(self.probe.call_args_list[2].args[0], "x")
        self.assertEqual(self.api.selected, [("one", "y")])

    def test_wrong_chain_is_never_a_content_failure(self):
        self.solo()
        self.api.chain = lambda *args: ("DIRECT",)
        def bypass(*args, route, **kwargs):
            return bad("badge", "route", route(123, "badge.invalid"))
        self.probe.side_effect = bypass
        self.advance()
        self.assertEqual(self.probe.call_count, 1)
        self.core.assert_not_called()
        self.assertFalse(self.api.selected or self.db.blocked("one"))
        self.assertEqual(self.db.summary("one", "x")["24h"]["count"], 0)

    def test_no_proxy_port_or_no_attribution(self):
        self.solo()
        self.api.data.port = 0
        self.advance()
        self.probe.assert_not_called()
        self.api.data.port = 12345
        self.probe.side_effect = lambda *a, **kw: Result(True, 300, 100)
        self.advance()
        self.assertEqual(self.db.summary("one", "x")["24h"]["count"], 0)
        self.assertFalse(self.api.selected)

    def test_failed_postcheck_tries_next_then_cools_confirmed_failures(self):
        self.solo()
        self.probe.side_effect = lambda port, *a, **kw: (
            bad("raw") if port == "x" or (port == self.api.data.port and self.s.now in ("x", "y"))
            else good())
        self.advance()
        self.assertEqual(self.api.selected, [("one", "y"), ("one", "z")])
        self.assertEqual(set(self.db.blocked("one")), {"x", "y"})
        self.assertTrue(self.picker.owned["one"])

    def test_failed_live_verification_releases_and_backs_off(self):
        self.solo()
        self.probe.side_effect = lambda port, *a, **kw: (
            bad("badge") if port in ("x", self.api.data.port) else good())
        self.advance()
        self.assertEqual(self.api.selected, [("one", "y"), ("one", "z"), ("one", None)])
        self.assertFalse(self.db.blocked("one") or self.picker.owned)
        self.advance(15)
        self.assertEqual(len(self.api.selected), 3)

    def test_recovered_postcheck_requires_all_stages(self):
        self.solo()
        outcomes = iter([bad(), bad(), bad("badge"), good(), good()])
        self.probe.side_effect = lambda port, *a, **kw: (
            next(outcomes) if port == self.api.data.port else bad() if port == "x" else good())
        self.advance()
        self.assertEqual(self.probe.call_count, 8)
        self.assertEqual(self.probe.call_args_list[-2].kwargs["only"], "badge")
        self.assertFalse(self.probe.call_args.kwargs["only"])
        self.assertEqual(self.api.selected, [("one", "y")])

    def test_manual_fixed_and_manual_outer_branch(self):
        self.api.select("one", "y")
        self.pin("two", "z")
        self.advance()
        self.assertNotIn("one", self.picker.plan)
        self.api.data.services.pop("two")
        self.advance()
        self.assertEqual(self.api.selected[-1], ("two", None))
        self.picker.clean(self.api, self.api.snapshot(), stopping=True)
        self.assertEqual(self.s.fixed, "y")

    def test_user_changes_while_downloading_or_during_final_check(self):
        self.solo()
        self.picker.activate("local")
        before = self.api.snapshot().services["one"]
        self.api.select("one", "z")
        self.picker.apply(self.api, before, ["y"], "raw")
        self.assertEqual(self.api.selected, [("one", "z")])
        self.api.select("one", None)
        def intervene(*args, **kw):
            self.api.select("one", "x")
            return good()
        self.probe.side_effect = intervene
        self.picker.apply(self.api, before, ["y", "z"], "raw")
        self.picker.clean(self.api, self.api.snapshot(), stopping=True)
        self.assertEqual(self.s.fixed, "x")
        self.assertFalse(self.db.blocked("one"))

    def test_switch_races_with_profile_revision_or_native_change(self):
        self.picker.activate("local")
        before = self.api.snapshot().services["one"]
        self.s.revision = "v2"
        self.picker.apply(self.api, before, ["y"], "primary")
        self.s.revision = "v1"
        self.s.now = "z"
        self.picker.apply(self.api, before, ["y"], "primary")
        self.s.now = "x"
        self.api.data.profile = "elsewhere"
        self.picker.apply(self.api, before, ["y"], "primary")
        self.assertFalse(self.api.selected)

    def test_manual_unfix_grace_period(self):
        self.solo()
        self.pin("one")
        self.api.select("one", None)
        self.advance()
        self.advance(90)
        self.probe.assert_not_called()
        self.advance(30)
        self.assertEqual(self.probe.call_count, 1)
        self.assertFalse(self.picker.owned)

    def test_cleanup_legacy_and_delegated_groups_only(self):
        self.pin("one")
        self.picker.owned["one"].pop("until")
        self.pin("two")
        self.api.select("two", "z")  # Replaced by a manual pin.
        self.pin("three")
        self.api.select("four", "y")  # Manual on a native-only group.
        self.api.selected.clear()
        self.advance()
        self.assertEqual(self.api.selected, [("one", None), ("three", None)])
        self.assertFalse(self.picker.owned)
        self.assertEqual(self.api.data.services["two"].fixed, "z")
        self.assertEqual(self.api.data.services["four"].fixed, "y")

    def test_deletion_and_recreation_cannot_clear_a_new_manual_choice(self):
        self.pin("one")
        self.api.data.services.pop("one")
        self.api.data.groups.pop("one")
        self.advance()
        self.api.add("one", GITHUB)
        self.api.select("one", "y")
        self.picker.clean(self.api, self.api.snapshot(), stopping=True)
        self.assertEqual(self.api.data.services["one"].fixed, "y")

    def test_native_move_off_our_pin_releases_it(self):
        self.pin("one")
        self.s.now = "z"
        self.advance()
        self.assertEqual(self.api.selected[-1], ("one", None))
        self.assertNotIn("one", self.picker.owned)

    def test_stop_only_releases_matching_profile_after_restart(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            state = Path(d) / "state.json"
            self.picker.path = state
            self.pin("one")
            other = cp.Picker(self.picker.opt, self.db, state)
            self.api.data.profile = "different"
            other.clean(self.api, self.api.snapshot(), stopping=True)
            self.assertEqual(self.s.fixed, "y")
            self.api.data.profile = "local"
            other.clean(self.api, self.api.snapshot(), stopping=True)
            self.assertFalse(cp.read_json(state)["profiles"]["local"])
            self.assertFalse(self.s.fixed)

    def test_lease_expiry_and_repeated_cooldown(self):
        self.solo()
        self.broken()
        for seconds in (900, 1800, 3600):
            self.advance()
            self.assertEqual(self.picker.owned["one"]["until"], self.clock.return_value + seconds)
            self.advance(seconds - 1)
            self.assertEqual(self.s.fixed, "y")
            self.advance(1)
            self.assertFalse(self.s.fixed)
            self.assertFalse(self.db.blocked("one"))

    def test_quota_and_dry_run_no_writes(self):
        self.solo()
        self.broken()
        snap = self.api.snapshot()
        self.picker.cycle(self.api, snap, snap.services["one"], cp.Watch("v1", "x", False), dry=True)
        self.assertTrue(self.probe.called)
        self.assertFalse(self.api.selected)
        self.picker.limit = self.db.used()
        self.probe.reset_mock()
        self.advance()
        self.probe.assert_not_called()
        self.assertFalse(self.api.selected)
        self.pin("one")
        self.advance()
        self.assertEqual(self.api.selected[-1], ("one", None))
        self.assertFalse(self.picker.owned)

    def test_quota_reserves_confirmation_and_no_unverified_displacement(self):
        self.solo()
        self.broken()
        self.picker.limit = 400000
        self.advance()
        self.assertEqual(self.probe.call_count, 2)
        self.core.assert_not_called()
        self.assertFalse(self.api.selected or self.db.blocked("one"))

    def test_faster_lower_cost_candidate_does_not_displace_healthy_incumbent(self):
        self.solo()
        self.s.nodes["x"].name = "x 3×"
        self.s.nodes["x 3×"] = self.s.nodes.pop("x")
        self.s.now = "x 3×"
        self.advance()
        self.assertFalse(self.api.selected)
        self.assertEqual(self.db.used(), 27000)
        self.assertEqual(self.probe.call_count, 1)
        self.assertEqual(cp.preference({"x 2×": 1, "y": 1.08})[0], "y")
        self.assertEqual(cp.preference({"x 2×": 1, "y": 1.2})[0], "x 2×")

    def test_healthy_alternatives_diverse_and_skip_blocked(self):
        for name, src, delay in (("FR-a", "one", 40), ("FR-b", "one", 43), ("ES", "two", 68)):
            self.s.nodes[name] = Node(name, src, name, {}, delay)
        self.s.nodes["y"].failed = True
        self.assertEqual([n.name for n in cp.candidates(self.s, {"z"}, 2)], ["FR-a", "ES"])
        self.assertEqual([n.name for n in cp.candidates(self.s, {"z", "ES"}, 9)], ["FR-a", "FR-b"])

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
