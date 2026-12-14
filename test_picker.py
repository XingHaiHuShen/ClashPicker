"""Offline checks. No real proxy or configuration required."""

import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import clashpicker as cp


class PickerTests(unittest.TestCase):
    def setUp(self):
        self.opt = dict(group="Site", auto_group="Auto", candidates=2, switch_gain=0.25,
                        cooldown=900, interval=300)
        auto = dict(now="a", type="URLTest", fixed="", all=["a", "b", "c"], testUrl="test")
        self.groups = {"Auto": auto, "Site": {"now": "Auto"}}
        now = datetime.now(timezone.utc).isoformat()
        nodes = [dict(name=name, extra={"test": {"alive": True, "history": [
            {"time": now, "delay": delay}]}}) for name, delay in zip("abc", [70, 80, 90])]
        self.replies = {"/configs": {"mode": "rule"}, "/proxies": {"proxies": self.groups},
                        "/providers/proxies": {"providers": {"sub": {"proxies": nodes}}}}
        self.api = Mock()
        self.api.call.side_effect = self.replies.__getitem__
        self.state = {}

    def run_cycle(self, result, dry=False):
        with patch.object(cp, "measure", return_value=result) as measure, patch.object(cp, "save"):
            cp.cycle(self.api, self.opt, self.state, dry=dry)
            return measure

    def test_gain_threshold_and_failure(self):
        times = {"a": 100, "b": 100}
        self.assertEqual(cp.winner(times, {"a": 1000, "b": 800}, "a", 0.25), "a")
        self.assertEqual(cp.winner(times, {"a": 1000, "b": 500}, "a", 0.25), "b")
        self.assertEqual(cp.winner(times, {"a": None, "b": 1500}, "a", 0.25), "b")

    def test_block_and_recover(self):
        self.run_cycle({"a": None, "b": 2000})
        self.api.select.assert_called_once_with("Auto", "b")
        self.groups["Auto"].update(fixed="b", now="b")
        self.assertEqual(self.run_cycle({"b": 1234}).call_args.args[0], ["b", "c"])
        self.state["blocked"]["a"] = 0
        self.assertEqual(self.run_cycle({"b": 1234}).call_args.args[0], ["a", "b"])

    def test_all_failed_advances_to_other_candidates(self):
        self.run_cycle({"a": None, "b": None})
        self.api.select.assert_not_called()
        self.assertEqual(self.run_cycle({"c": 900}).call_args.args[0], ["c"])

    def test_manual_choice(self):
        self.groups["Site"]["now"] = "b"
        self.run_cycle({}).assert_not_called()
        self.groups["Site"]["now"] = "Auto"
        self.groups["Auto"]["fixed"] = "c"
        self.run_cycle({}).assert_not_called()
        self.api.select.assert_not_called()

    def test_manual_change_during_download(self):
        def switch(*_):
            self.groups["Site"]["now"] = "b"
            return {"a": 750}
        with patch.object(cp, "measure", side_effect=switch), patch.object(cp, "save"):
            cp.cycle(self.api, self.opt, self.state)
        self.api.select.assert_not_called()

    def test_only_release_own_preference(self):
        self.groups["Auto"]["fixed"] = "b"
        with patch.object(cp, "save"):
            cp.release(self.api, dict(owned="a", auto_group="Auto"))
            self.api.select.assert_not_called()
            cp.release(self.api, dict(owned="b", auto_group="Auto"))
            self.api.select.assert_called_once_with("Auto", None)

    def test_dry_run(self):
        self.run_cycle({"a": None, "b": 1000}, dry=True)
        self.api.select.assert_not_called()
        self.assertEqual(self.state, {})

    def test_http_200_with_incomplete_file(self):
        opt = dict(timeout=6, probe_url="https://example.org/image", sha256="a" * 64)
        result = Mock(returncode=0, stdout=b"partial200")
        with patch.dict(cp.os.environ, SystemRoot="."), patch.object(cp.time, "sleep"), \
                patch.object(cp.subprocess, "run", return_value=result) as call:
            self.assertIsNone(cp.download(12345, opt))
            self.assertEqual(call.call_count, 2)


if __name__ == "__main__":
    unittest.main()
