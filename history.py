"""Local, per-service probe history. All timestamps are Unix seconds, durations ms."""

import math
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta

DAY = 86400


def multiplier(name):
    # Prefer a prefix to avoid reading the node index in “02 倍率 1.5”.
    name = unicodedata.normalize("NFKC", name).lower()
    name = re.sub(r"(?<![a-z0-9])x(?:64|86)\b", " ", name)
    match = (re.search(r"(?:倍率\s*[:=]?|(?<![a-z0-9])[×x])\s*(\d+(?:\.\d+)?)(?![\d.])", name)
             or re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:倍|[×x](?![a-z0-9]))", name))
    value = float(match[1]) if match else 1.0
    return value if math.isfinite(value) else 1.0


def region(name):
    flag = re.search(r"[\U0001f1e6-\U0001f1ff]{2}", name)
    if flag:
        return "".join(chr(ord(c) - 0x1f1e6 + ord("A")) for c in flag[0])
    word = re.search(r"[\u4e00-\u9fff]+|[a-zA-Z]{2,}", re.sub(r"\[[^]]*]", "", name))
    return word[0].upper() if word else ""


def _now(now):
    return time.time() if now is None else now


def _peak(ts):
    return 19 <= datetime.fromtimestamp(ts).hour < 23


class History:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS samples (
                ts REAL, service TEXT, node TEXT, ok INTEGER, latency REAL, elapsed REAL,
                size INTEGER, cost REAL, kind TEXT, reason TEXT, peak INTEGER);
            CREATE INDEX IF NOT EXISTS samples_time ON samples(ts);
            CREATE INDEX IF NOT EXISTS samples_node ON samples(service,node,ts);
            CREATE TABLE IF NOT EXISTS source_usage (
                day TEXT NOT NULL, source TEXT NOT NULL, count INTEGER NOT NULL,
                raw_bytes INTEGER NOT NULL, weighted_bytes REAL NOT NULL, PRIMARY KEY(day,source));
            CREATE TABLE IF NOT EXISTS cooldown (
                service TEXT, node TEXT, strikes INTEGER, until REAL, PRIMARY KEY(service,node));
            CREATE TABLE IF NOT EXISTS switches (
                ts REAL, service TEXT, old_node TEXT, new_node TEXT, reason TEXT);
        """)
        self.prune_at = 0

    def close(self):
        self.db.close()

    def _prune(self, now):
        if now >= self.prune_at:
            cutoff = (now - 30 * DAY,)
            self.db.execute("DELETE FROM samples WHERE ts < ?", cutoff)
            self.db.execute("DELETE FROM switches WHERE ts < ?", cutoff)
            self.db.execute("DELETE FROM cooldown WHERE until < ?", cutoff)
            first_day = datetime.fromtimestamp(now).date() - timedelta(days=29)
            self.db.execute("DELETE FROM source_usage WHERE day < ?", (first_day.isoformat(),))
            self.prune_at = now + 3600

    def record(self, service, node, *, ok, latency=None, elapsed=None, size=0, cost=1.0,
               kind="probe", reason="", source="", now=None):
        now = _now(now)
        size, cost = max(0, size), max(0, cost)
        day = datetime.fromtimestamp(now).date().isoformat()
        with self.db:
            self._prune(now)
            # Keep the original samples layout so older releases can still write to this DB.
            self.db.execute("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (now, service, node, int(ok), latency, elapsed, size,
                             cost, kind, reason, _peak(now)))
            self.db.execute("""
                INSERT INTO source_usage(day,source,count,raw_bytes,weighted_bytes)
                VALUES (?,?,1,?,?)
                ON CONFLICT(day,source) DO UPDATE SET count=count+1,
                    raw_bytes=raw_bytes+excluded.raw_bytes,
                    weighted_bytes=weighted_bytes+excluded.weighted_bytes""",
                (day, source or "", size, size * cost))

    def switch(self, service, old, new, reason, now=None):
        now = _now(now)
        with self.db:
            self._prune(now)
            self.db.execute("INSERT INTO switches VALUES (?,?,?,?,?)", (now, service, old, new, reason))

    def failure(self, service, node, now=None):
        now = _now(now)
        with self.db:
            self._prune(now)
            row = self.db.execute("SELECT strikes FROM cooldown WHERE service=? AND node=?",
                                  (service, node)).fetchone()
            strikes = min(3, row[0] + 1) if row else 1
            until = now + 900 * 2 ** (strikes - 1)
            self.db.execute("INSERT OR REPLACE INTO cooldown VALUES (?,?,?,?)",
                            (service, node, strikes, until))
        return until

    def success(self, service, node):
        with self.db:
            self.db.execute("DELETE FROM cooldown WHERE service=? AND node=?", (service, node))

    def blocked(self, service, now=None):
        return dict(self.db.execute("SELECT node,until FROM cooldown WHERE service=? AND until>?",
                                    (service, _now(now))))

    def _usage(self, now):
        now = _now(now)
        midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.db.execute("""SELECT COALESCE(sum(size*cost),0), COALESCE(sum(size),0)
                                  FROM samples WHERE ts BETWEEN ? AND ?""",
                               (midnight.timestamp(), now)).fetchone()

    def used(self, now=None):
        return self._usage(now)[0]

    def raw_used(self, now=None):
        return self._usage(now)[1]

    def usage_by_source(self, now=None):
        """Totals for this local date. Legacy samples lack sources and are not backfilled."""
        day = datetime.fromtimestamp(_now(now)).date().isoformat()
        rows = self.db.execute("SELECT source,count,raw_bytes,weighted_bytes FROM source_usage WHERE day=?",
                               (day,))
        return {source: dict(count=count, raw_bytes=raw, weighted_bytes=weighted)
                for source, count, raw, weighted in rows}

    def summary(self, service, node, now=None):
        now = _now(now)
        out = {}
        for period, days in (("24h", 1), ("7d", 7), ("30d", 30), ("peak", 30)):
            # Only successful samples contribute timings. Retries billed as usage do not vote.
            count, rate, lat, lat2, ms, ms2, speed = self.db.execute("""
                SELECT count(*), avg(ok), avg(latency) FILTER (WHERE ok),
                       avg(latency*latency) FILTER (WHERE ok), avg(elapsed) FILTER (WHERE ok),
                       avg(elapsed*elapsed) FILTER (WHERE ok),
                       1000.0 * sum(size) FILTER (WHERE ok AND size>0 AND elapsed>0) /
                           sum(elapsed) FILTER (WHERE ok AND size>0 AND elapsed>0)
                FROM samples WHERE service=? AND node=? AND ts BETWEEN ? AND ?
                    AND kind!='usage' AND peak>=?""",
                (service, node, now - days * DAY, now, period == "peak")).fetchone()
            # Relative standard deviation of timing. Both latency and transfer can fluctuate.
            jitter = max((math.sqrt(max(0, square - mean**2)) / mean
                          for mean, square in ((lat, lat2), (ms, ms2)) if mean), default=0.0)
            out[period] = dict(count=count, success_rate=rate, latency_ms=lat,
                               elapsed_ms=ms, bytes_per_second=speed, jitter=jitter)
        return out

    def score(self, service, node, latency, elapsed, now=None):
        """Lower is better. Historical influence grows with evidence, up to 30% of timing."""
        now = _now(now)
        current = 0.4 * latency / 100 + 0.6 * elapsed / 1000
        weights = (0.40, 0.20, 0.10, 0.30) if _peak(now) else (0.55, 0.30, 0.15, 0)
        score = current
        for stat, weight in zip(self.summary(service, node, now).values(), weights):
            n = stat["count"]
            if not n or not weight:
                continue
            lat, ms = stat["latency_ms"] or latency, stat["elapsed_ms"] or elapsed
            speed = stat["bytes_per_second"]
            # For large fixed bodies, also compare time to transfer a standard 64 KiB.
            if speed and speed * ms / 1000 >= 32768:
                ms = 0.75 * ms + 0.25 * 65536 * 1000 / speed
            historical = 0.4 * lat / 100 + 0.6 * ms / 1000
            penalty = 2 * (1 - stat["success_rate"]) + 0.4 * min(2, stat["jitter"])
            score += weight * n / (n + 3) * (0.3 * (historical - current) + penalty)
        return score
