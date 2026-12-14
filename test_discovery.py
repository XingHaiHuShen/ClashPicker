"""Exercise live graph changes with in-memory snapshots and private temporary caches."""

import hashlib
import tempfile
import unittest
from pathlib import Path

import yaml

from mihomo import definitions, discover, routes


def proxy(name, port=1):
    return {"name": name, "type": "http", "server": "proxy.invalid", "port": port}


def selector(*choices):
    return {"type": "Selector", "all": list(choices), "now": choices[0]}


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profile = "one"
        self.live = {"mode": "rule", "mixed-port": 9876}
        self.groups = {"local": proxy("local"), "GLOBAL": selector("alpha")}
        self.providers = {"source": {"proxies": [proxy("blue")], "updatedAt": "v1"}}
        self.cfg = {"proxy-groups": [], "proxies": [proxy("local")],
                    "proxy-providers": {"source": {"type": "inline", "payload": [proxy("blue")]}}}
        self.rules = []
        for name in ("alpha", "beta", "gamma", "delta"):
            self.add_group(name)

    def add_group(self, name):
        url = f"https://{name}.invalid/check"
        self.cfg["proxy-groups"].append({"name": name, "type": "url-test", "url": url,
                                        "interval": 120, "timeout": 5000, "expected-status": 204})
        self.groups[name] = dict(type="URLTest", all=["blue", "local"], now="blue",
                                 testUrl=url, expectedStatus="204")
        self.groups[name + "-select"] = selector(name, "local")
        self.rules.append({"type": "Domain", "proxy": name + "-select"})

    def services(self):
        return discover(self.profile, self.cfg, self.groups, self.providers,
                        self.live, self.rules, root=self.root, now=1000).services

    def test_add_rename_remove_and_reload_profile(self):
        initial = self.services()
        self.assertEqual(set(initial), {"alpha", "beta", "gamma", "delta"})
        self.add_group("epsilon")
        fifth = self.services()["epsilon"]
        self.cfg["proxy-groups"][-1]["name"] = "new"
        self.groups["new"] = self.groups.pop("epsilon")
        self.groups["epsilon-select"] = selector("new")
        current = self.services()
        self.assertNotIn("epsilon", current)
        self.assertNotEqual(current["new"].key, fifth.key)
        self.assertEqual(current["beta"].revision, initial["beta"].revision)
        self.cfg["proxy-groups"].pop()
        self.assertEqual(self.services().keys(), initial.keys())
        self.profile = "two"
        self.assertNotEqual(self.services()["beta"].key, initial["beta"].key)
        self.live["mode"] = "global"
        self.assertFalse(self.services())

    def test_nested_and_manual_routes(self):
        self.groups["root"] = selector("alpha-select", "local")
        self.rules[0] = {"type": "Match", "proxy": "root"}
        self.groups["beta-select"]["now"] = "local"
        self.groups["gamma-select"]["type"] = "Fallback"
        self.groups["delta-select"]["type"] = "LoadBalance"
        self.rules.append({"proxy": "GLOBAL"})
        self.groups["loop"] = selector("loop")
        self.rules.append({"proxy": "loop"})
        paths, general = routes(self.groups, self.rules)
        self.assertEqual(paths, {"alpha": {("alpha", "alpha-select", "root")}})
        self.assertEqual(general, {"alpha"})
        self.groups["root"]["now"] = "local"
        self.assertFalse(self.services())  # Even if GLOBAL still points at alpha.
        self.rules.append({"type": "Domain", "proxy": "beta"})
        self.assertEqual(self.services()["beta"].paths, (("beta",),))

    def test_timing_and_per_url_health(self):
        spec, live = self.cfg["proxy-groups"][0], self.groups["alpha"]
        old = self.services()["alpha"]
        spec.update(interval=45, timeout=2500)
        updated = self.services()["alpha"]
        self.assertNotEqual(updated.revision, old.revision)
        self.assertEqual((updated.interval, updated.timeout), (45, 2.5))
        spec["expected-status"] = live["expectedStatus"] = "200/302"
        self.assertNotEqual(updated.key, self.services()["alpha"].key)
        spec["url"] = "https://alternate.invalid/ok"
        self.assertNotIn("alpha", self.services())  # Config has changed before the running core.
        live["testUrl"] = spec["url"]
        self.providers["source"]["proxies"][0]["extra"] = {
            old.url: {"alive": False, "history": [{"time": "1970-01-01T00:16:00Z", "delay": 0}]},
            spec["url"]: {"alive": True, "history": [{"time": "1970-01-01T00:16:00Z", "delay": 82}]}}
        current = self.services()
        self.assertNotEqual(current["alpha"].key, updated.key)
        self.assertEqual(current["alpha"].expected, "200/302")
        self.assertEqual(current["alpha"].nodes["blue"].delay, 82)
        self.assertIsNone(current["beta"].nodes["blue"].delay)

    def test_add_source_to_one_group_then_remove(self):
        before = self.services()
        self.cfg["proxy-providers"]["extra"] = {"payload": [proxy("red")]}
        self.providers["extra"] = {"proxies": [proxy("red")]}
        self.groups["gamma"]["all"].append("red")
        after = self.services()
        self.assertEqual(after["gamma"].nodes["red"].source, "extra")
        self.assertNotEqual(before["gamma"].revision, after["gamma"].revision)
        self.assertEqual(before["delta"].revision, after["delta"].revision)
        self.groups["gamma"]["all"].remove("red")
        self.assertNotIn("red", self.services()["gamma"].nodes)

    def test_subscription_refresh_cache_and_member_changes(self):
        original = self.services()["alpha"]
        self.providers["source"]["updatedAt"] = "v2"
        refreshed = self.services()["alpha"]
        self.assertNotEqual(refreshed.revision, original.revision)
        self.assertEqual(refreshed.nodes["blue"].key, original.nodes["blue"].key)
        self.providers = {"replacement": {"proxies": [proxy("blue"), proxy("green")]}}
        self.cfg["proxy-providers"] = {"replacement": {"path": "data.yaml", "type": "file"}}
        cache = self.root / "data.yaml"
        cache.write_text(yaml.safe_dump({"proxies": [proxy("blue"), proxy("green")]}))
        replaced = self.services()["alpha"]
        self.assertNotEqual(replaced.nodes["blue"].key, original.nodes["blue"].key)
        self.assertNotIn("green", replaced.nodes)
        self.groups["alpha"]["all"] = ["green", "blue"]
        self.assertEqual(set(self.services()["alpha"].nodes), {"green", "blue"})
        cache.write_text(yaml.safe_dump({"proxies": [proxy("blue", port=2)]}))
        last = self.services()["alpha"]
        self.assertEqual(set(last.nodes), {"blue"})
        self.assertNotEqual(last.nodes["blue"].key, replaced.nodes["blue"].key)
        self.assertNotEqual(last.revision, replaced.revision)
        cache.write_text("proxies: [")
        self.assertNotIn("alpha", self.services())
        self.assertEqual(set(self.services()["beta"].nodes), {"local"})

    def test_mapping_ignores_ambiguous_and_unsupported_entries(self):
        self.cfg["proxy-providers"]["source"]["override"] = {
            "proxy-name": [{"pattern": "^bl(ue)$", "target": "label-${1}"}],
            "additional-prefix": "A "}
        self.providers["source"]["proxies"] = [proxy("A label-ue")]
        self.cfg["proxies"] += [proxy("local"), {**proxy("chain"), "dialer-proxy": "local"}]
        self.groups["chain"] = proxy("chain")
        pool = definitions(self.cfg, self.providers, self.groups, self.root)
        self.assertEqual(set(pool), {"A label-ue"})
        self.cfg["proxy-providers"]["source"]["override"]["udp"] = False
        self.assertFalse(definitions(self.cfg, self.providers, self.groups, self.root))

    def test_default_cache_path_and_invalid_sibling(self):
        url = "https://example.invalid/anonymous-feed"
        name = hashlib.md5(url.encode(), usedforsecurity=False).hexdigest()
        self.cfg["proxy-providers"]["source"] = {"type": "http", "url": url}
        directory = self.root / "proxies"
        directory.mkdir()
        (directory / name).write_text(yaml.safe_dump({"proxies": [proxy("blue")]}))
        self.cfg["proxy-groups"][0]["url"] = self.groups["alpha"]["testUrl"] = "https://[broken"
        active = self.services()
        self.assertNotIn("alpha", active)
        self.assertEqual(set(active["beta"].nodes), {"local", "blue"})
        self.rules[1]["type"] = "Match"
        self.assertNotEqual(active["beta"].revision, self.services()["beta"].revision)


if __name__ == "__main__":
    unittest.main()
