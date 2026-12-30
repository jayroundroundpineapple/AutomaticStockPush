from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from src.admin_directory import find, parse_directory
from src.admin_store import Store
from src.watchlist_config import fast_alert_enabled, memberships, record_scan, write_json


class DirectoryTests(unittest.TestCase):
    def test_mainland_market_and_leading_zero(self):
        payload = {"stockList": [
            dict(code="000001", zwjc="平安银行", category="A股"),
            dict(code="000001", zwjc="上证指数", category="指数"),
            dict(code="600519", zwjc="贵州茅台", category="A股"),
            dict(code="920001", zwjc="纬达光电", category="A股"),
        ]}
        rows = parse_directory("cn", payload)
        self.assertEqual([(r["symbol"], r["exchange"]) for r in rows],
                         [("000001", "SZSE"), ("600519", "SSE"), ("920001", "BSE")])
        self.assertEqual(find(rows,"平安")[0]["symbol"], "000001")

    def test_direct_config_edits_match_scanner_membership(self):
        cfg = {"watchlist":{"core_tickers":["NEW","OLD"], "spotlight_tickers":["OLD"],
                             "admin_entries":[{"symbol":"OLD","name":"Example","exchange":"NYSE",
                                               "enabled":False,"urgent":True,"spotlight":False},
                                              {"symbol":"GONE","name":"Former","exchange":"NYSE",
                                               "enabled":True,"urgent":True,"spotlight":False}]}}
        rows = {r["symbol"]: r for r in memberships(cfg, "us")}
        self.assertEqual(set(rows), {"NEW","OLD"})
        self.assertTrue(rows["OLD"]["enabled"] and rows["OLD"]["spotlight"])
        self.assertTrue(fast_alert_enabled(cfg, "OLD"))
        self.assertFalse(fast_alert_enabled(cfg, "GONE"))

    def test_share_classes_and_alias(self):
        rows = us_catalog()["rows"]
        self.assertEqual(find(rows, "brk.b"), find(rows, "BRK-B"))
        self.assertEqual(len(find(rows, "Alphabet")), 2)
        self.assertEqual(find(rows, "goog")[0]["cik"], find(rows, "googl")[0]["cik"])


def us_catalog():
    rows = parse_directory("us", {"fields": ["cik", "name", "ticker", "exchange"], "data": [
        [1, "Alphabet", "GOOGL", "Nasdaq"], [1, "Alphabet", "GOOG", "Nasdaq"],
        [2, "Berkshire", "BRK-B", "NYSE"],
    ]})
    return {"rows": rows, "updated": "2026-01-01T08:00:00+00:00"}


def run(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.work = root / "work"
        self.work.mkdir()
        origin = root / "origin.git"
        run(root, "init", "--bare", "-b", "main", str(origin))
        run(self.work, "init", "-b", "main")
        run(self.work, "config", "user.name", "Local Test")
        run(self.work, "config", "user.email", "offline@example.invalid")
        self.initial = {"sec_user_agent":"test a@example.invalid", "threshold": 7,
                        "watchlist":{"core_tickers":["NVDA"], "spotlight_tickers":["NVDA"], "qqq_proxy_components":["GOOG"]}}
        write_json(self.work / "config/watchlist.json", self.initial)
        write_json(self.work / "config/cn_watchlist.json", {"watchlist":{"core_stocks":[]}})
        run(self.work, "add", "config")
        run(self.work, "commit", "-m", "baseline")
        run(self.work, "remote", "add", "origin", str(origin))
        run(self.work, "push", "-u", "origin", "main")
        self.store = Store(self.work, "main")
        self.lookup = patch.object(self.store, "lookup", return_value=us_catalog())
        self.lookup.start()
        self.addCleanup(self.lookup.stop)

    def edit(self, action, **values):
        self.store.edit("us", dict(action=action, revision=self.store.state("us")["revision"], **values))

    def test_offline_draft_cannot_be_published_or_refresh_catalog(self):
        offline = Store(self.work, "main", offline=True)
        self.assertNotEqual(offline.cache, self.store.cache)
        offline.edit("us", dict(action="preferences", start="22:30", end="05:30", gap=45,
                                revision=offline.state("us")["revision"]))
        self.assertTrue(offline.state("us")["dirty"])
        self.assertFalse(self.store.state("us")["dirty"])
        with self.assertRaisesRegex(ValueError, "离线"):
            offline.edit("us", dict(action="publish", revision=offline.state("us")["revision"]))
        with self.assertRaisesRegex(ValueError, "离线"):
            offline.preview("us", ["NVDA"])
        self.assertTrue(offline.state("us")["dirty"])

    def test_publish_scope_pause_restore_and_receipt(self):
        head = run(self.work, "rev-parse", "HEAD")
        (self.work / "unrelated").write_text("work in progress")
        run(self.work, "add", "unrelated")
        self.assertEqual(self.store.preview("us", ["brk.b"])["results"][0]["status"], "可新增")
        picks = us_catalog()["rows"] + us_catalog()["rows"]
        self.edit("add", picks=picks)
        self.edit("update", symbol="GOOG", flag="spotlight", value=True)
        self.edit("update", symbol="GOOG", flag="urgent", value=True)
        self.edit("publish")
        cfg = self.store.config("us")
        self.assertEqual(cfg["watchlist"]["core_tickers"], ["BRK-B","GOOG","GOOGL","NVDA"])
        self.assertEqual(cfg["watchlist"]["spotlight_tickers"], ["GOOG","NVDA"])
        self.assertFalse(fast_alert_enabled(cfg, "brk.b"))
        self.assertTrue(fast_alert_enabled(cfg, "GOOG"))
        self.assertEqual(cfg["threshold"], 7)
        self.assertEqual(run(self.work, "rev-parse", "HEAD"), head)
        self.assertEqual(run(self.work, "diff", "--cached", "--name-only"), "unrelated")
        self.assertEqual(run(self.work, "diff", "--name-only", head, self.store.ref), "config/watchlist.json")
        record_scan(self.work, "us", cfg)
        self.assertTrue(self.store.state("us")["scanned_at"])
        self.assertTrue(self.store.state("us")["history"])
        self.edit("update", symbol="GOOG", flag="enabled", value=False)
        self.edit("publish")
        cfg = self.store.config("us")
        self.assertFalse(fast_alert_enabled(cfg, "GOOG"))
        self.assertNotIn("GOOG",cfg["watchlist"]["core_tickers"])
        self.assertTrue("GOOG" in self.store.state("us")["proxies"])
        self.assertIsNone(self.store.state("us")["scanned_at"])
        self.edit("restore")
        self.edit("publish")
        self.assertTrue(fast_alert_enabled(self.store.config("us"),"GOOG"))

    def test_stale_browser_conflict_and_rebase(self):
        stale_revision = self.store.state("us")["revision"]
        self.edit("add", picks=[us_catalog()["rows"][0]])
        with self.assertRaisesRegex(ValueError, "草稿已更新"):
            self.store.edit("us", {"action":"discard", "revision":stale_revision})
        changed = self.initial
        changed["watchlist"]["core_tickers"].append("MU")
        write_json(self.work / "config/watchlist.json", changed)
        run(self.work, "commit", "-am", "another editor")
        run(self.work, "push")
        with self.assertRaisesRegex(ValueError, "远端名单已更新"):
            self.edit("publish")
        self.assertTrue(self.store.state("us")["dirty"])
        self.edit("rebase")
        self.edit("publish")
        self.assertEqual(self.store.config("us")["watchlist"]["core_tickers"], ["GOOGL","MU","NVDA"])

    def test_unknown_security_is_not_accepted(self):
        with self.assertRaisesRegex(ValueError, "找不到"):
            self.edit("add", picks=[{"symbol":"INVALID","exchange":"NYSE"}])
        self.assertFalse(self.store.state("us")["dirty"])
