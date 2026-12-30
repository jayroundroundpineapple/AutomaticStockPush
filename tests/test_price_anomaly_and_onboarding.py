"""Unit tests for intraday price-anomaly provider, daily all-clear receipt, onboarding digest push, and CLI sim."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.notifier import Receipt
from src.providers.policy_wire import PolicyWireItem, run_policy_cycle
from src.providers.price_anomaly import (
    collect_price_anomaly_signals,
    evaluate_price_anomaly,
    fetch_us_quotes_tencent,
    market_is_open,
    market_session,
    quote_age_minutes,
)
from src.providers.volatility import classify_volatility, render_volatility_card
from src.saas.cli import main as saas_cli_main
from src.saas.dispatcher import build_user_message
from src.saas.store import SqliteSaasStore
from src.saas.web_portal import PortalApp, PortalError

ADMIN_TOKEN = "test-admin-token-for-unit-tests"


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
            threshold_pct=4.0, now=datetime.fromisoformat("2026-12-03T23:11:00+08:00"),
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
            "300750": {"symbol": "300750", "name": "宁德时代", "price": 210.0, "prev_close": 200.0, "change_pct": 5.0, "quote_day": "2026-12-03", "quote_at": "2026-12-03 10:29 CST", "url": "https://quote.eastmoney.com/sz300750.html"},
            "600519": {"symbol": "600519", "name": "贵州茅台", "price": 1420.0, "prev_close": 1500.0, "change_pct": -5.33, "quote_day": "2026-12-03", "quote_at": "2026-12-03 10:29 CST", "url": "https://quote.eastmoney.com/sh600519.html"},
        }
        session_now = datetime(2026, 12, 3, 10, 30, tzinfo=timezone(timedelta(hours=8)))
        cn_sigs = collect_price_anomaly_signals(
            "cn", ["300750", "600519"], cn_fetcher=lambda codes: fake_cn, now=session_now
        )
        self.assertEqual(len(cn_sigs), 1)
        self.assertEqual(cn_sigs[0].ticker, "600519")
        self.assertEqual(cn_sigs[0].source_id, "price_move:cn:600519:2026-12-03:DOWN")
        self.assertIn("盘中急跌", cn_sigs[0].action_label)

    def test_market_session_gate_cn_and_us(self) -> None:
        cst = timezone(timedelta(hours=8))

        def at(day: int, hour: int, minute: int) -> datetime:
            return datetime(2026, 12, day, hour, minute, tzinfo=cst)

        # A 股：09:30-11:30、13:00-15:00；午休与收盘后一律 closed
        self.assertFalse(market_is_open("cn", at(3, 9, 29)))
        self.assertTrue(market_is_open("cn", at(3, 9, 30)))
        self.assertTrue(market_is_open("cn", at(3, 11, 30)))
        self.assertFalse(market_is_open("cn", at(3, 11, 31)))
        self.assertFalse(market_is_open("cn", at(3, 12, 0)))
        self.assertTrue(market_is_open("cn", at(3, 13, 0)))
        self.assertTrue(market_is_open("cn", at(3, 15, 0)))
        self.assertFalse(market_is_open("cn", at(3, 15, 1)))
        self.assertFalse(market_is_open("cn", at(3, 16, 18)))
        self.assertFalse(market_is_open("cn", at(5, 10, 30)))  # 周六

        # 美股：09:30-16:00 美东（冬令时 ET = CST - 13h）
        self.assertFalse(market_is_open("us", at(3, 21, 0)))   # 08:00 ET 盘前
        self.assertTrue(market_is_open("us", at(3, 22, 30)))   # 09:30 ET 开盘
        self.assertTrue(market_is_open("us", at(4, 4, 59)))    # 15:59 ET 收盘前
        self.assertFalse(market_is_open("us", at(4, 5, 1)))    # 16:01 ET 收盘后
        self.assertEqual(market_session("cn", at(3, 16, 18)), "closed")

    def test_closed_session_never_emits_intraday_alert(self) -> None:
        cst = timezone(timedelta(hours=8))
        after_close = datetime(2026, 12, 3, 16, 18, tzinfo=cst)
        quotes = {
            "603893": {
                "symbol": "603893",
                "name": "瑞芯微",
                "price": 220.0,
                "prev_close": 233.0,
                "change_pct": -5.58,
                "quote_day": "2026-12-03",
                "quote_at": "2026-12-03 15:00 CST",
                "url": "https://quote.eastmoney.com/sh603893.html",
            }
        }

        # 盘中模式：收盘后一律静默，不把收盘价冒充成盘中急跌
        self.assertEqual(
            collect_price_anomaly_signals("cn", ["603893"], cn_fetcher=lambda c: quotes, now=after_close),
            [],
        )

        # 日报模式：允许并入，但必须改称「收盘异动」
        closed_sigs = collect_price_anomaly_signals(
            "cn", ["603893"], cn_fetcher=lambda c: quotes, now=after_close, allow_closed=True
        )
        self.assertEqual(len(closed_sigs), 1)
        self.assertIn("收盘异动", closed_sigs[0].action_label)
        self.assertIn("收盘价", closed_sigs[0].summary)
        self.assertNotIn("盘中", closed_sigs[0].action_label)
        self.assertEqual(closed_sigs[0].source_label, "收盘价格异动")

    def test_quote_freshness_gate_drops_stale_snapshot(self) -> None:
        cst = timezone(timedelta(hours=8))
        now = datetime(2026, 12, 3, 10, 40, tzinfo=cst)

        def quote(quote_at: str) -> dict:
            return {
                "symbol": "603893",
                "name": "瑞芯微",
                "price": 220.0,
                "prev_close": 233.0,
                "change_pct": -5.58,
                "quote_day": "2026-12-03",
                "quote_at": quote_at,
            }

        self.assertGreater(quote_age_minutes(quote("2026-12-03 10:00 CST"), now), 10)
        self.assertEqual(
            collect_price_anomaly_signals(
                "cn", ["603893"], cn_fetcher=lambda c: {"603893": quote("2026-12-03 10:00 CST")}, now=now
            ),
            [],
        )
        fresh = collect_price_anomaly_signals(
            "cn", ["603893"], cn_fetcher=lambda c: {"603893": quote("2026-12-03 10:35 CST")}, now=now
        )
        self.assertEqual(len(fresh), 1)

        # 无法解析行情时间 -> 视为过期丢弃，避免拿未知新鲜度的数据推给付费用户
        self.assertIsNone(quote_age_minutes(quote("2026-12-03")))
        self.assertEqual(
            collect_price_anomaly_signals(
                "cn", ["603893"], cn_fetcher=lambda c: {"603893": quote("2026-12-03")}, now=now
            ),
            [],
        )

    def test_us_tencent_batch_quote_parsing_and_fallback(self) -> None:
        raw_payload = (
            'v_usWYFI="200~Whitefiber~WYFI.OQ~10.34~9.75~9.67~358252~'
            + "~" * 23
            + '2026-12-03 10:28:57~0.59~6.00~10.37~9.60~USD";\n'
            'v_usBRK.B="200~伯克希尔B~BRK.B.N~569.49~575.96~571.40~673763~'
            + "~" * 23
            + '2026-12-03 10:28:57~-6.47~-1.12~573.30~568.80~USD";\n'
        ).encode("gbk")

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return raw_payload

        with patch("src.providers.price_anomaly.urllib.request.urlopen", return_value=_Resp()):
            quotes = fetch_us_quotes_tencent(["WYFI", "BRK-B"])
        self.assertIn("WYFI", quotes)
        self.assertIn("BRK-B", quotes)
        # 2026-12-03 10:28:57 EST = 2026-12-03 23:28 CST
        self.assertEqual(quotes["WYFI"]["quote_at"], "2026-12-03 23:28 CST")
        self.assertEqual(quotes["WYFI"]["change_pct"], 6.0)
        self.assertEqual(quotes["BRK-B"]["price"], 569.49)

        # In-session collection converts Tencent batch quote into SmartSignal without hitting Yahoo
        now_cst = datetime(2026, 12, 3, 23, 30, tzinfo=timezone(timedelta(hours=8)))
        with patch("src.providers.price_anomaly.fetch_us_quotes_tencent", return_value=quotes), \
                patch("src.providers.price_anomaly.fetch_us_quote", side_effect=AssertionError("should not call Yahoo")):
            sigs = collect_price_anomaly_signals("us", ["WYFI", "BRK-B"], now=now_cst)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].ticker, "WYFI")
        self.assertIn("盘中急涨", sigs[0].action_label)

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
        self.assertIn("本报告未匹配", body)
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

        app = PortalApp(store=self.store, admin_token=ADMIN_TOKEN, sender_fn=fake_sender, reports_dir=reports_dir)
        status, resp = app.handle_post(
            "/api/admin/user-channel",
            {
                "sub_code": user.sub_code,
                "channel_type": "pushplus",
                "channel_target": "1111111111abcdef1111111111abcdef",
            },
            auth_header=f"Bearer {ADMIN_TOKEN}",
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp["welcome_push"]["attempted"])
        self.assertEqual(resp["welcome_push"]["sent_markets"], ["US", "CN"])
        self.assertEqual(len(sent), 2)
        self.assertIn("公共归档", sent[0][2])
        self.assertIn("待当期扫描核实", sent[0][2])
        self.assertNotIn("我的自选平安回执", sent[0][2])
        self.assertNotIn(user.sub_code, sent[0][2])

        # Re-saving channel should not spam welcome push again unless explicitly requested
        sent.clear()
        status2, resp2 = app.handle_post(
            "/api/admin/user-channel",
            {
                "sub_code": user.sub_code,
                "channel_type": "pushplus",
                "channel_target": "2222222222abcdef2222222222abcdef",
            },
            auth_header=f"Bearer {ADMIN_TOKEN}",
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

    def test_dca_entitlements_cn_gifted_and_us_pro_opt_in(self) -> None:
        app = PortalApp(store=self.store, admin_token="secret-admin-tok")
        auth = "Bearer secret-admin-tok"

        basic_code = self.store.generate_codes(plan="basic_9_9", days=30, count=1)[0]
        pro_code = self.store.generate_codes(plan="pro_19_9", days=30, count=1)[0]
        basic_user = self.store.redeem_code(basic_code)
        pro_user = self.store.redeem_code(pro_code)

        # Basic user cannot enable US DCA
        with self.assertRaises(PortalError) as ctx:
            app.handle_post(
                "/api/admin/user-entitlements",
                {"sub_code": basic_user.sub_code, "us_dca_enabled": True},
                auth_header=auth,
            )
        self.assertEqual(ctx.exception.status, 400)

        # Before enabling US DCA: CN-only payload goes to both, US-only payload goes to neither
        cn_only_payload = {
            "markdown": "# 全市场",
            "cn_should_push": True,
            "cn_title": "A股回撤触发",
            "cn_markdown": "# A股核心指数\n- 中证A500 回撤 -8%",
            "us_should_push": False,
            "us_title": "",
            "us_markdown": "",
        }
        us_only_payload = {
            "markdown": "# 全市场",
            "cn_should_push": False,
            "cn_title": "",
            "cn_markdown": "",
            "us_should_push": True,
            "us_title": "美股回撤触发",
            "us_markdown": "# 美股核心指数\n- QQQ 回撤 -10%",
        }
        self.assertIn("中证A500", build_user_message(basic_user, "dca", "trigger", "指数监控", [], "", dca_payload=cn_only_payload)[1])
        self.assertIn("中证A500", build_user_message(pro_user, "dca", "trigger", "指数监控", [], "", dca_payload=cn_only_payload)[1])
        self.assertIsNone(build_user_message(basic_user, "dca", "trigger", "指数监控", [], "", dca_payload=us_only_payload))
        self.assertIsNone(build_user_message(pro_user, "dca", "trigger", "指数监控", [], "", dca_payload=us_only_payload))

        # Admin enables US DCA for pro user -> now pro user receives US drawdown alerts
        st_ok, res = app.handle_post(
            "/api/admin/user-entitlements",
            {"sub_code": pro_user.sub_code, "us_dca_enabled": True},
            auth_header=auth,
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(res["subscriber"]["us_dca_enabled"])
        pro_updated = self.store.get_user_by_sub_code(pro_user.sub_code)
        assert pro_updated is not None
        built_us = build_user_message(pro_updated, "dca", "trigger", "指数监控", [], "", dca_payload=us_only_payload)
        self.assertIsNotNone(built_us)
        self.assertIn("QQQ", built_us[1])

    def test_vix_vxn_classification_entitlement_and_red_pinning(self) -> None:
        calm_vix = classify_volatility("VIX", [("2026-12-01", 15.5), ("2026-12-02", 16.0)])
        self.assertFalse(calm_vix["is_red"])
        self.assertEqual(calm_vix["icon"], "🟢")

        high_vix = classify_volatility("VIX", [("2026-12-01", 24.0), ("2026-12-02", 26.5)])
        self.assertTrue(high_vix["is_red"])
        self.assertEqual(high_vix["icon"], "🔴")

        low_vix = classify_volatility("VIX", [("2026-12-01", 12.4), ("2026-12-02", 11.8)])
        self.assertTrue(low_vix["is_red"])
        self.assertEqual(low_vix["regime"], "极低波动警戒")

        high_vxn = classify_volatility("VXN", [("2026-12-01", 28.0), ("2026-12-02", 31.2)])
        self.assertTrue(high_vxn["is_red"])

        low_vxn = classify_volatility("VXN", [("2026-12-01", 15.6), ("2026-12-02", 14.5)])
        self.assertTrue(low_vxn["is_red"])

        spike_vxn = classify_volatility("VXN", [("2026-12-01", 20.0), ("2026-12-02", 23.5)])
        self.assertTrue(spike_vxn["is_red"])
        self.assertTrue(any("单日飙升" in r for r in spike_vxn["reasons"]))

        calm_md, calm_red = render_volatility_card({"VIX": calm_vix})
        self.assertFalse(calm_red)
        self.assertIn("🌡️ VIX & VXN 波动率监测", calm_md)

        app = PortalApp(store=self.store, admin_token="secret-admin-tok")
        auth = "Bearer secret-admin-tok"
        basic_user = self.store.redeem_code(self.store.generate_codes(plan="basic_9_9", days=30, count=1)[0])
        pro_user = self.store.redeem_code(self.store.generate_codes(plan="pro_19_9", days=30, count=1)[0])

        with self.assertRaises(PortalError) as ctx:
            app.handle_post(
                "/api/admin/user-entitlements",
                {"sub_code": basic_user.sub_code, "vol_monitor_enabled": True},
                auth_header=auth,
            )
        self.assertEqual(ctx.exception.status, 400)

        red_snaps = {"VIX": high_vix, "VXN": high_vxn}
        built_off = build_user_message(
            user=pro_user,
            market="us",
            mode="daily",
            base_title="📊 美股早报",
            signals=[],
            public_body="# 市场精选\n- 示例",
            volatility_snapshots=red_snaps,
        )
        self.assertIsNotNone(built_off)
        assert built_off is not None
        self.assertEqual(built_off[0], "📊 美股早报")
        self.assertNotIn("VIX & VXN", built_off[1])

        st_ok, res = app.handle_post(
            "/api/admin/user-entitlements",
            {"sub_code": pro_user.sub_code, "vol_monitor_enabled": True},
            auth_header=auth,
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(res["subscriber"]["vol_monitor_enabled"])

        pro_on = self.store.get_user_by_sub_code(pro_user.sub_code)
        assert pro_on is not None
        built_red = build_user_message(
            user=pro_on,
            market="us",
            mode="daily",
            base_title="📊 美股早报",
            signals=[],
            public_body="# 市场精选\n- 示例",
            volatility_snapshots=red_snaps,
        )
        self.assertIsNotNone(built_red)
        assert built_red is not None
        self.assertTrue(built_red[0].startswith("🔴 "))
        self.assertTrue(built_red[1].startswith("## 🔴 VIX & VXN 波动率标红提醒"))

    def test_policy_wire_two_stage_and_admin_entitlement_toggle(self) -> None:
        cst = timezone(timedelta(hours=8))
        rules_path = Path(__file__).resolve().parents[1] / "config" / "policy_rules.json"
        state_path = self.tmp_path / "policy_state.json"

        midday = datetime(2026, 11, 27, 11, 52, tzinfo=cst)
        sample_item = PolicyWireItem(
            source="eastmoney",
            source_id="em-1127",
            title="中央金融办与证监会部署五条稳市举措",
            body="完善稳市机制，实施存量政策、谋划增量政策；加力发挥国家队稳市作用，优化中央汇金类平准基金功能；完善保险、企业年金、社保基金入市支持政策；推动加大分红回购力度；查处财务造假、违规减持。",
            published_at="2026-11-27 11:50:00",
        )

        # Stage 1 at 11:52 CST -> triggers flash & schedules Stage 2 for 13:30 CST
        evs1 = run_policy_cycle(rules_path, state_path, now=midday, wire_items=[sample_item])
        self.assertEqual(len(evs1), 1)
        self.assertEqual(evs1[0]["stage"], "flash")
        self.assertIn("券商 / 大金融", evs1[0]["markdown"])
        self.assertIn("13:30 CST", evs1[0]["markdown"])

        # Same-day dedupe: repeating at 12:10 produces 0 events
        evs_dup = run_policy_cycle(rules_path, state_path, now=datetime(2026, 11, 27, 12, 10, tzinfo=cst), wire_items=[sample_item])
        self.assertEqual(evs_dup, [])

        # Stage 2 at 13:32 CST -> fires capital confirmation with ETF volume ratio & breadth
        def fake_etf(_url: str) -> str:
            def row(code: str, name: str, price: str, prev: str, chg: str, amt_wan: str, vr: str) -> str:
                fields = ["0"] * 55
                fields[1], fields[2], fields[3], fields[4] = name, code, price, prev
                fields[32], fields[37], fields[49] = chg, amt_wan, vr
                return f'v_sh{code}="' + "~".join(fields) + '";'
            return "\n".join([
                row("512000", "券商ETF", "1.150", "1.105", "4.07", "320000", "5.7"),
                row("510300", "沪深300ETF", "4.120", "4.047", "1.80", "580000", "3.2"),
            ])

        def fake_breadth(_url: str) -> str:
            return json.dumps({"data": {"diff": [{"f104": 1800, "f105": 400, "f106": 50}, {"f104": 2012, "f105": 494, "f106": 60}]}})

        evs2 = run_policy_cycle(
            rules_path,
            state_path,
            now=datetime(2026, 11, 27, 13, 32, tzinfo=cst),
            wire_items=[],
            etf_fetcher=fake_etf,
            breadth_fetcher=fake_breadth,
        )
        self.assertEqual(len(evs2), 1)
        self.assertEqual(evs2[0]["stage"], "confirm")
        self.assertIn("券商ETF", evs2[0]["markdown"])
        self.assertIn("观察窗样本不足", evs2[0]["markdown"])
        self.assertNotIn("获资金确认", evs2[0]["markdown"])
        self.assertIn("3812", evs2[0]["markdown"])

        # Admin can toggle policy_alert_enabled for BOTH 9.9 and 19.9 users
        app = PortalApp(store=self.store, admin_token="secret-admin-tok")
        auth = "Bearer secret-admin-tok"
        basic_user = self.store.redeem_code(self.store.generate_codes(plan="basic_9_9", days=30, count=1)[0])
        pro_user = self.store.redeem_code(self.store.generate_codes(plan="pro_19_9", days=30, count=1)[0])

        # Disabled by default -> neither receives
        self.assertIsNone(build_user_message(basic_user, "cn", "policy", evs1[0]["title"], [], evs1[0]["markdown"]))
        self.assertIsNone(build_user_message(pro_user, "cn", "policy", evs1[0]["title"], [], evs1[0]["markdown"]))

        st_b, res_b = app.handle_post(
            "/api/admin/user-entitlements",
            {"sub_code": basic_user.sub_code, "policy_alert_enabled": True},
            auth_header=auth,
        )
        self.assertEqual(st_b, 200)
        self.assertTrue(res_b["subscriber"]["policy_alert_enabled"])

        basic_on = self.store.get_user_by_sub_code(basic_user.sub_code)
        assert basic_on is not None
        built_pol = build_user_message(basic_on, "cn", "policy", evs1[0]["title"], [], evs1[0]["markdown"])
        self.assertIsNotNone(built_pol)
        assert built_pol is not None
        self.assertIn("政策速报", built_pol[0])

        from src.saas.runner import _in_policy_trading_window
        self.assertTrue(_in_policy_trading_window(datetime(2026, 11, 27, 11, 50, tzinfo=cst)))
        self.assertTrue(_in_policy_trading_window(datetime(2026, 11, 27, 20, 0, tzinfo=cst)))
        self.assertFalse(_in_policy_trading_window(datetime(2026, 11, 27, 21, 31, tzinfo=cst)))
        self.assertFalse(_in_policy_trading_window(datetime(2026, 11, 28, 11, 50, tzinfo=cst)))


    def test_admin_delete_user_cascades_all_data(self) -> None:
        app = PortalApp(store=self.store, admin_token="secret-admin-tok")
        auth = "Bearer secret-admin-tok"

        code1 = self.store.generate_codes(plan="pro_19_9", days=30, count=1, note="待删测试号")[0]
        code2 = self.store.generate_codes(plan="basic_9_9", days=30, count=1, note="保留号")[0]
        u1 = self.store.redeem_code(code1)
        u2 = self.store.redeem_code(code2)
        self.store.bind_channel(u1.sub_code, "pushplus", "1111111111abcdef1111111111abcdef")
        self.store.set_watchlist(u1.sub_code, [{"market": "us", "symbol": "NVDA", "urgent": 1}])
        self.store.claim_delivery_lock(u1.id, "us:daily:2026-12-03", "us", "hash-u1")
        self.store.claim_delivery_lock(u2.id, "us:daily:2026-12-03", "us", "hash-u2")

        st, res = app.handle_post("/api/admin/user-delete", {"sub_code": u1.sub_code}, auth_header=auth)
        self.assertEqual(st, 200)
        self.assertEqual(res["sub_code"], u1.sub_code)
        self.assertEqual(res["deleted_watchlists"], 1)
        self.assertEqual(res["deleted_deliveries"], 1)
        self.assertEqual(res["deleted_codes"], 1)

        # User 1 and all their data are completely gone; User 2 remains intact
        self.assertIsNone(self.store.get_user_by_sub_code(u1.sub_code))
        self.assertEqual(self.store.list_recent_deliveries(user_id=u1.id), [])
        remaining_codes = {c["code"] for c in self.store.list_redeem_codes()}
        self.assertNotIn(code1, remaining_codes)
        self.assertIn(code2, remaining_codes)
        self.assertIsNotNone(self.store.get_user_by_sub_code(u2.sub_code))
        self.assertEqual(len(self.store.list_recent_deliveries(user_id=u2.id)), 1)


if __name__ == "__main__":
    unittest.main()
