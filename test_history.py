"""Offline policy tests. No network or running Clash instance."""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from history import DAY, History, multiplier, region


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.h = History(":memory:")
        self.addCleanup(self.h.close)
        self.now = datetime(2026, 6, 17, 20).timestamp()

    def test_multiplier_and_region(self):
        for text, expected in (("[A] Example · 2×", 2), ("B [1.7x]", 1.7), ("示例 0.5 倍", .5),
                               ("03 倍率：1.25", 1.25), ("03 × 1.5", 1.5), ("x64", 1),
                               ("x2", 2), ("0×", 0), ("Example 01", 1), ("０．５Ｘ", 0.5)):
            self.assertEqual(multiplier(text), expected)
        self.assertEqual(region("[X] 🇮🇸 Island 02"), "IS")
        self.assertEqual(region("[X] [protocol] IS 03"), "IS")
        self.assertEqual(region("[Y] 冰岛 01"), "冰岛")

    def test_local_budget_across_services(self):
        midnight = datetime(2026, 6, 17).timestamp()
        for t, service, cost in [(midnight - 1, "A", 1), (midnight, "A", .5),
                                 (self.now, "B", 2), (self.now + 1, "A", 3)]:
            self.h.record(service, "N", ok=False, kind="usage", size=200, cost=cost, now=t)
        self.assertEqual(self.h.used(self.now), 500)
        self.assertEqual(self.h.raw_used(self.now), 400)
        self.assertEqual(self.h.summary("A", "N", self.now)["30d"]["count"], 0)
        self.assertEqual(self.h.blocked("A", self.now), {})

    def test_delayed_recovery_and_group_independence(self):
        now = self.now
        for minutes in [15, 30, 60, 60]:
            end = self.h.failure("A", "N", now)
            self.assertEqual(end - now, minutes * 60)
            self.assertEqual(self.h.blocked("A", now), {"N": end})
            self.assertNotIn("N", self.h.blocked("B", now))
            self.assertNotIn("N", self.h.blocked("A", end))
            now = end
        self.h.success("A", "N")
        self.assertEqual(self.h.failure("A", "N", now), now + 900)

    def test_restart_keeps_usage_and_cooldown(self):
        with tempfile.TemporaryDirectory(prefix="ClashPicker-test-", ignore_cleanup_errors=True) as d:
            db = Path(d) / "stats.db"
            first = History(db)
            try:
                first.record("A", "N", ok=False, size=256, cost=1.5, now=self.now)
                first.failure("A", "N", self.now)
            finally:
                first.close()
            second = History(db)
            try:
                self.assertEqual(second.used(self.now + 1), 384)
                self.assertEqual(second.blocked("A", self.now + 1), {"N": self.now + 900})
                self.assertEqual(second.failure("A", "N", self.now + 900), self.now + 2700)
            finally:
                second.close()

    def test_windows_and_retention(self):
        self.h.switch("A", "n1", "n2", "faster", self.now - 31 * DAY)
        for age in (31 * DAY, 10 * DAY, 2 * DAY, 2 * 3600, 0):
            self.h.record("A", "N", ok=True, latency=100, elapsed=500, size=1024, now=self.now - age)
        stats = self.h.summary("A", "N", self.now)
        self.assertEqual([stats[k]["count"] for k in ["24h", "7d", "30d", "peak"]], [2, 3, 4, 3])
        self.assertEqual(stats["30d"]["bytes_per_second"], 2048)
        self.assertEqual(stats["30d"]["jitter"], 0)
        self.h.switch("B", "n2", "n3", "rollback", self.now)
        self.assertEqual(self.h.db.execute("SELECT * FROM switches").fetchall(),
                         [(self.now, "B", "n2", "n3", "rollback")])
        self.assertEqual(self.h.db.execute("SELECT count(*) FROM samples").fetchone()[0], 4)

    def test_score_distinguishes_reliability_speed_and_jitter(self):
        for i in range(6):
            for name, ok, elapsed, size in [
                ("stable", True, 1000, 65536), ("slow", True, 1000, 32768),
                ("failed", False, 0, 0), ("variable", True, 500 + (i % 2) * 1000, 65536),
            ]:
                self.h.record("A", name, ok=ok, elapsed=elapsed, latency=100, size=size, now=self.now)
        self.assertEqual(self.h.score("B", "failed", 100, 1000, self.now), 1)
        self.assertAlmostEqual(self.h.score("A", "stable", 100, 1000, self.now), 1)
        for name in ["failed", "slow", "variable"]:
            self.assertGreater(self.h.score("A", name, 100, 1000, self.now), 1)

    def test_peak_changes_preference(self):
        for peak, offpeak in [("A", "B"), ("B", "A")]:
            self.h.record("svc", peak, ok=peak == "A", now=self.now - DAY)
            self.h.record("svc", offpeak, ok=offpeak == "B", now=self.now - DAY - 7200)
        def difference(ts):
            return self.h.score("svc", "A", 100, 1000, ts) - self.h.score("svc", "B", 100, 1000, ts)
        self.assertLess(difference(self.now), 0)
        self.assertAlmostEqual(difference(self.now + 4 * 3600), 0)

    def test_peak_boundaries(self):
        for hour in [18, 19, 22, 23]:
            self.h.record("A", "N", ok=hour in (19, 22), now=self.now + (hour - 20) * 3600)
        stats = self.h.summary("A", "N", self.now + 4 * 3600)
        self.assertEqual(stats["peak"]["count"], 2)
        self.assertEqual(stats["peak"]["success_rate"], 1.0)
        self.assertEqual(stats["24h"]["success_rate"], .5)
