"""Unit tests for intraday price-anomaly provider, daily all-clear receipt, onboarding digest push, and CLI sim."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.notifier import Receipt
from src.providers.price_anomaly import collect_price_anomaly_signals, evaluate_price_anomaly
from src.saas.cli import main as saas_cli_main
from src.saas.dispatcher import build_user_message
from src.saas.store import SqliteSaasStore
from src.saas.web_portal import PortalApp


class PriceAnomalyAndOnboardingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_key = os.environ.get("SAAS_SECRET_KEY")
        os.environ["SAAS_SECRET_KEY"] = "test-secret-key-for-unit-tests"
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.db_path = self.tmp_path / "saas.db"
        self.store = SqliteSaasStore(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()
        if self._orig_key is None:
            os.environ.pop("SAAS_SECRET_KEY", None)
        else:
            os.environ["SAAS_SECRET_KEY"] = self._orig_key

    def test_price_anomaly_thresholds_and_dedupe_source_id(self) -> None:
        us_up = evaluate_price_anomaly(
            "us",
            {
                "symbol": "NVDA",
                "name": "NVIDIA Corp",
                "price": 148.0,
                "prev_close": 140.0,
                "change_pct": 5.71,
                "quote_day": "2026-12-03",
                "quote_at": "2026-12-03 23:10 CST",
                "url": "https://finance.yahoo.com/quote/NVDA",
                "provider": "Yahoo Finance",
            },
            threshold_pct=4.0,
        )
        self.assertIsNotNone(us_up)
        assert us_up is not None
        self.assertEqual(us_up.source, "PRICE_ANOMALY")
        self.assertEqual(us_up.source_id, "price_move:us:NVDA:2026-12-03:UP")
        self.assertEqual(us_up.score, 86)
        self.assertIn("盘中急涨", us_up.action_label)

        us_flat = evaluate_price_anomaly(
            "us",
            {"symbol": "AAPL", "price": 230.0, "prev_close": 228.0, "change_pct": 0.88, "quote_day": "2026-12-03"},
            threshold_pct=4.0,
        )
        self.assertIsNone(us_flat)

        fake_cn = {
            "300750": {"symbol": "300750", "name": "宁德时代", "price": 210.0, "prev_close": 200.0, "change_pct": 5.0, "quote_day": "2026-12-03", "url": "https://quote.eastmoney.com/sz300750.html"},
            "600519": {"symbol": "600519", "name": "贵州茅台", "price": 1420.0, "prev_close": 1500.0, "change_pct": -5.33, "quote_day": "2026-12-03", "url": "https://quote.eastmoney.com/sh600519.html"},
        }
        cn_sigs = collect_price_anomaly_signals("cn", ["300750", "600519"], cn_fetcher=lambda codes: fake_cn)
        self.assertEqual(len(cn_sigs), 1)
        self.assertEqual(cn_sigs[0].ticker, "600519")
        self.assertEqual(cn_sigs[0].source_id, "price_move:cn:600519:2026-12-03:DOWN")

    def test_daily_all_clear_receipt_for_pro_user_with_zero_matches(self) -> None:
        code = self.store.generate_codes(plan="pro_19_9", days=30, count=1)[0]
        user = self.store.redeem_code(code)
        user = self.store.set_watchlist(
            user.sub_code,
            [{"market": "us", "symbol": "NVDA", "urgent": 1}, {"market": "us", "symbol": "MU", "urgent": 0}],
        )
        built = build_user_message(
            user=user,
            market="us",
            mode="daily",
            base_title="📊 美股早报",
            signals=[],
            public_body="# 市场精选\n- 某机构披露",
        )
        self.assertIsNotNone(built)
        assert built is not None
        _, body = built
        self.assertIn("我的自选平安回执", body)
        self.assertIn("`NVDA`", body)
        self.assertIn("`MU`", body)

    def test_portal_first_channel_bind_auto_sends_latest_digest(self) -> None:
        reports_dir = self.tmp_path / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / "latest.md").write_text("# 📊 美股早报\n- 机构动态示例", encoding="utf-8")
        (reports_dir / "cn_latest.md").write_text("# 📊 A股晚报\n- 龙虎榜示例", encoding="utf-8")

        sent: list[tuple[str, str, str]] = []

        def fake_sender(target, title, body, market):
            sent.append((target.channel, title, body))
            return Receipt(status="accepted", code="200", reference="ok")

        code = self.store.generate_codes(plan="pro_19_9", days=30, count=1)[0]
        user = self.store.redeem_code(code)
        self.store.set_watchlist(user.sub_code, [{"market": "us", "symbol": "NVDA", "urgent": 1}])

        app = PortalApp(store=self.store, sender_fn=fake_sender, reports_dir=reports_dir)
        status, resp = app.handle_post(
            "/api/channel",
            {
                "sub_code": user.sub_code,
                "channel_type": "pushplus",
                "channel_target": "1111111111abcdef1111111111abcdef",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp["welcome_push"]["attempted"])
        self.assertEqual(resp["welcome_push"]["sent_markets"], ["US", "CN"])
        self.assertEqual(len(sent), 2)
        self.assertIn("我的自选平安回执", sent[0][2])

        # Re-saving channel should not spam welcome push again unless explicitly requested
        sent.clear()
        status2, resp2 = app.handle_post(
            "/api/channel",
            {
                "sub_code": user.sub_code,
                "channel_type": "pushplus",
                "channel_target": "2222222222abcdef2222222222abcdef",
            },
        )
        self.assertEqual(status2, 200)
        self.assertFalse(resp2["welcome_push"]["attempted"])
        self.assertEqual(len(sent), 0)

    def test_cli_test_intraday_simulation(self) -> None:
        code = self.store.generate_codes(plan="pro_19_9", days=30, count=1)[0]
        user = self.store.redeem_code(code)
        self.store.bind_channel(user.sub_code, "pushplus", "1234567890abcdef1234567890abcdef")
        self.store.set_watchlist(user.sub_code, [{"market": "us", "symbol": "NVDA", "urgent": 1}])

        rc_dry = saas_cli_main(
            ["--db", str(self.db_path), "test-intraday", "--sub-code", user.sub_code, "--market", "us", "--dry-run"]
        )
        self.assertEqual(rc_dry, 0)

        with patch("src.saas.cli.send_fragment", return_value=Receipt(status="accepted", code="200", reference="sim")) as mock_send:
            rc_live = saas_cli_main(
                [
                    "--db",
                    str(self.db_path),
                    "test-intraday",
                    "--sub-code",
                    user.sub_code,
                    "--market",
                    "us",
                    "--change-pct",
                    "-5.2",
                ]
            )
            self.assertEqual(rc_live, 0)
            self.assertEqual(mock_send.call_count, 1)
            _, sent_title, sent_body, _ = mock_send.call_args[0]
            self.assertIn("[模拟测试]", sent_title)
            self.assertIn("NVDA", sent_body)
            self.assertIn("-5.20%", sent_body)

    def test_admin_workbench_notes_activation_channel_watchlist_and_sim_push(self) -> None:
        sent: list[tuple[str, str, str]] = []

        def fake_sender(target, title, body, market):
            sent.append((target.channel, title, body))
            return Receipt(status="accepted", code="200", reference="ok")

        app = PortalApp(store=self.store, admin_token="secret-admin-tok", sender_fn=fake_sender)
        auth = "Bearer secret-admin-tok"

        # 1. Generate code with customer note
        st, gen = app.handle_post(
            "/api/admin/gen-codes",
            {"plan": "pro_19_9", "days": 30, "count": 1, "note": "张三-小红书"},
            auth_header=auth,
        )
        self.assertEqual(st, 200)
        code = gen["codes"][0]

        # 2. Update code note inline
        st, upd = app.handle_post("/api/admin/code-note", {"code": code, "note": "张三-VIP"}, auth_header=auth)
        self.assertEqual(st, 200)
        self.assertEqual(upd["note"], "张三-VIP")

        # 3. Admin activates code for customer -> note carries over to subscriber
        st, act = app.handle_post("/api/admin/activate-code", {"code": code}, auth_header=auth)
        self.assertEqual(st, 200)
        sub_code = act["subscriber"]["sub_code"]
        self.assertEqual(act["subscriber"]["note"], "张三-VIP")

        # 4. Admin updates user note, binds channel, sets watchlist, and triggers simulated intraday push
        st, unote = app.handle_post("/api/admin/user-note", {"sub_code": sub_code, "note": "张三-美股老客"}, auth_header=auth)
        self.assertEqual(st, 200)
        self.assertEqual(unote["subscriber"]["note"], "张三-美股老客")

        st, ch = app.handle_post(
            "/api/admin/user-channel",
            {"sub_code": sub_code, "channel_type": "pushplus", "channel_target": "abcdef1234567890abcdef1234567890"},
            auth_header=auth,
        )
        self.assertEqual(st, 200)
        self.assertTrue(ch["subscriber"]["channel_configured"])

        st, wl = app.handle_post(
            "/api/admin/user-watchlist",
            {"sub_code": sub_code, "items": [{"market": "us", "symbol": "NVDA", "urgent": 1}]},
            auth_header=auth,
        )
        self.assertEqual(st, 200)
        self.assertEqual(len(wl["subscriber"]["watchlists"]), 1)

        sent.clear()
        st, sim = app.handle_post(
            "/api/admin/user-test-push",
            {"sub_code": sub_code, "mode": "intraday", "market": "us"},
            auth_header=auth,
        )
        self.assertEqual(st, 200)
        self.assertTrue(sim["ok"])
        self.assertEqual(len(sent), 1)
        self.assertIn("[模拟测试]", sent[0][1])
        self.assertIn("NVDA", sent[0][2])

        # 5. Fast overview returns notes on both codes and users
        st, ov = app.handle_post("/api/admin/overview", {}, auth_header=auth)
        self.assertEqual(st, 200)
        self.assertEqual(ov["codes"][0]["note"], "张三-VIP")
        self.assertEqual(ov["users"][0]["note"], "张三-美股老客")
        self.assertTrue(ov["note_schema_ready"])


if __name__ == "__main__":
    unittest.main()
