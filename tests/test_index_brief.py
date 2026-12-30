from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.dca_monitor import _fetch_us_close_fallback, evaluate_etf_dca, render_dca_brief_markdown
from src.market_sessions import is_trading_day
from src.notifier import Receipt
from src.providers.volatility import classify_volatility
from src.saas.dispatcher import build_user_message, dispatch_to_subscribers
from src.saas.runner import _due_index_brief_slots, _run_index_brief_once
from src.saas.store import SqliteSaasStore

CST = timezone(timedelta(hours=8))
ROOT_DIR = Path(__file__).resolve().parents[1]


def _load_etf_cfg(ticker: str) -> dict:
    data = json.loads((ROOT_DIR / "config" / "dca.json").read_text(encoding="utf-8"))
    for etf in data["etfs"]:
        if etf["ticker"] == ticker:
            return etf
    raise KeyError(ticker)


def _flat_series(end_day: str = "2026-12-02", count: int = 260, base_price: float = 100.0) -> list[list]:
    d = datetime.strptime(end_day, "%Y-%m-%d").date()
    rows: list[list] = []
    cur = d
    while len(rows) < count:
        if cur.weekday() < 5:
            rows.append([cur.isoformat(), round(base_price, 2)])
        cur -= timedelta(days=1)
    rows.reverse()
    return rows


class IndexBriefTests(unittest.TestCase):
    def test_is_trading_day_cn_and_us_weekends_and_holidays(self) -> None:
        self.assertTrue(is_trading_day("cn", datetime(2026, 12, 3, 9, 15, tzinfo=CST)))
        self.assertTrue(is_trading_day("us", datetime(2026, 12, 3, 22, 15, tzinfo=CST)))
        # Weekends
        self.assertFalse(is_trading_day("cn", datetime(2026, 12, 5, 9, 15, tzinfo=CST)))
        self.assertFalse(is_trading_day("us", datetime(2026, 12, 5, 22, 15, tzinfo=CST)))
        # CN National Day holiday (2026-10-01) vs US normal Thursday
        self.assertFalse(is_trading_day("cn", datetime(2026, 10, 1, 9, 15, tzinfo=CST)))
        self.assertTrue(is_trading_day("us", datetime(2026, 10, 1, 21, 15, tzinfo=CST)))
        # US Thanksgiving (2026-11-26 ET) vs CN normal day
        self.assertFalse(is_trading_day("us", datetime(2026, 11, 26, 22, 15, tzinfo=CST)))
        self.assertTrue(is_trading_day("cn", datetime(2026, 11, 26, 9, 15, tzinfo=CST)))

    def test_due_index_brief_slots_cn_and_us_dst(self) -> None:
        # CN pre-open 09:15 CST & post-close 15:30 CST
        self.assertEqual(
            _due_index_brief_slots(datetime(2026, 12, 3, 9, 15, tzinfo=CST)),
            [("cn", "pre_open", "2026-12-03")],
        )
        self.assertEqual(_due_index_brief_slots(datetime(2026, 12, 3, 9, 14, tzinfo=CST)), [])
        self.assertEqual(_due_index_brief_slots(datetime(2026, 12, 3, 9, 30, tzinfo=CST)), [])
        self.assertEqual(
            _due_index_brief_slots(datetime(2026, 12, 3, 15, 30, tzinfo=CST)),
            [("cn", "post_close", "2026-12-03")],
        )
        # US Winter (EST = UTC-5): 09:15 ET = 22:15 CST, 16:30 ET = next day 05:30 CST (ET date stays 2026-12-03)
        self.assertEqual(
            _due_index_brief_slots(datetime(2026, 12, 3, 22, 15, tzinfo=CST)),
            [("us", "pre_open", "2026-12-03")],
        )
        self.assertEqual(
            _due_index_brief_slots(datetime(2026, 12, 4, 5, 30, tzinfo=CST)),
            [("us", "post_close", "2026-12-03")],
        )
        # US Summer DST (EDT = UTC-4): 09:15 ET = 21:15 CST, 16:30 ET = next day 04:30 CST
        self.assertEqual(
            _due_index_brief_slots(datetime(2026, 7, 8, 21, 15, tzinfo=CST)),
            [("us", "pre_open", "2026-07-08")],
        )
        self.assertEqual(
            _due_index_brief_slots(datetime(2026, 7, 9, 4, 30, tzinfo=CST)),
            [("us", "post_close", "2026-07-08")],
        )
        # Holiday suppression
        self.assertEqual(_due_index_brief_slots(datetime(2026, 11, 26, 22, 15, tzinfo=CST)), [])
        self.assertEqual(_due_index_brief_slots(datetime(2026, 10, 1, 9, 15, tzinfo=CST)), [])

    def test_us_close_fallback_supports_am_suffix_and_preserves_completed_bar(self) -> None:
        calls: list[str] = []

        def fake_kline(sym: str, count: int = 15):
            calls.append(sym)
            if sym == "usQQQ.OQ":
                return [["2026-12-01", 670.0], ["2026-12-02", 666.26], ["2026-12-03", 672.0]]
            if sym == "usVOO.AM":
                return [["2026-12-01", 679.3], ["2026-12-02", 679.17]]
            return []

        fake_quotes = {
            "VOO": {"price": 679.55, "quote_day_et": "2026-12-02"},
        }
        with (
            patch("src.dca_monitor.fetch_tencent_kline", side_effect=fake_kline),
            patch("src.providers.price_anomaly.fetch_us_quotes_tencent", return_value=fake_quotes),
        ):
            qqq_rows = _fetch_us_close_fallback("QQQ", "2026-12-02", [])
            voo_rows = _fetch_us_close_fallback("VOO", "2026-12-02", [])

        self.assertEqual(qqq_rows, [["2026-12-01", 670.0], ["2026-12-02", 666.26]])
        self.assertEqual(voo_rows, [["2026-12-01", 679.3], ["2026-12-02", 679.17]])
        self.assertIn("usVOO.AM", calls)

    def test_render_dca_brief_and_plan_entitlements(self) -> None:
        cn_metric, _ = evaluate_etf_dca(_load_etf_cfg("sh000510"), _flat_series("2026-12-03", 260, 4900.0), {})
        us_metric, _ = evaluate_etf_dca(_load_etf_cfg("QQQ"), _flat_series("2026-12-02", 260, 666.26), {})
        self.assertEqual(cn_metric.current_level, 0)
        self.assertFalse(cn_metric.triggered_new_level)

        md_pre = render_dca_brief_markdown([cn_metric], session="cn", slot="pre_open")
        md_post = render_dca_brief_markdown([cn_metric], session="cn", slot="post_close")
        self.assertIn("开盘前", md_pre)
        self.assertIn("收盘后", md_post)
        self.assertIn("中证A500", md_pre)
        self.assertIn("MA120", md_pre)
        self.assertIn("RSI(14)", md_pre)

        calm_snaps = {
            "VIX": classify_volatility("VIX", [("2026-12-01", 16.0), ("2026-12-02", 16.5)]),
            "VXN": classify_volatility("VXN", [("2026-12-01", 21.0), ("2026-12-02", 21.5)]),
        }
        red_snaps = {
            "VIX": classify_volatility("VIX", [("2026-12-01", 26.0), ("2026-12-02", 28.5)]),
            "VXN": classify_volatility("VXN", [("2026-12-01", 31.0), ("2026-12-02", 34.0)]),
        }

        with tempfile.TemporaryDirectory() as td:
            store = SqliteSaasStore(Path(td) / "saas.db", secret_key="unit-test-secret")
            basic = store.redeem_code(store.generate_codes("basic_9_9", 30, 1)[0])
            pro = store.redeem_code(store.generate_codes("pro_19_9", 30, 1)[0])
            pro = store.set_dca_targets(pro.sub_code, ["QQQ", "sh000510"])
            pro = store.set_vol_monitor_enabled(pro.sub_code, True)

            cn_payload = {"metrics": [cn_metric, us_metric], "day": "2026-12-03", "session": "cn", "slot": "pre_open"}
            us_payload = {"metrics": [cn_metric, us_metric], "day": "2026-12-03", "session": "us", "slot": "pre_open"}

            # 9.9 basic gets CN tier-0 brief, never US brief
            msg_basic_cn = build_user_message(basic, "dca", "brief", "", [], "", dca_payload=cn_payload)
            self.assertIsNotNone(msg_basic_cn)
            assert msg_basic_cn is not None
            self.assertIn("中证A500", msg_basic_cn[1])
            self.assertNotIn("QQQ", msg_basic_cn[1])
            self.assertIsNone(
                build_user_message(
                    basic, "dca", "brief", "", [], "", dca_payload=us_payload, volatility_snapshots=red_snaps
                )
            )

            # 19.9 pro gets US ETFs + calm/red VIX/VXN card
            msg_pro_calm = build_user_message(
                pro, "dca", "brief", "", [], "", dca_payload=us_payload, volatility_snapshots=calm_snaps
            )
            self.assertIsNotNone(msg_pro_calm)
            assert msg_pro_calm is not None
            self.assertTrue(msg_pro_calm[0].startswith("🔔 "))
            self.assertIn("QQQ", msg_pro_calm[1])
            self.assertIn("VIX & VXN 波动率监测", msg_pro_calm[1])

            msg_pro_red = build_user_message(
                pro, "dca", "brief", "", [], "", dca_payload=us_payload, volatility_snapshots=red_snaps
            )
            self.assertIsNotNone(msg_pro_red)
            assert msg_pro_red is not None
            self.assertTrue(msg_pro_red[0].startswith("🔴 "))
            self.assertIn("VIX & VXN 波动率标红提醒", msg_pro_red[1])

            # 19.9 pro with no US ETFs selected still gets VIX/VXN if vol_monitor_enabled=True, or None if False
            pro_only_vol = store.set_dca_targets(pro.sub_code, ["sh000510"])
            msg_vol_only = build_user_message(
                pro_only_vol, "dca", "brief", "", [], "", dca_payload=us_payload, volatility_snapshots=calm_snaps
            )
            self.assertIsNotNone(msg_vol_only)
            assert msg_vol_only is not None
            self.assertNotIn("QQQ", msg_vol_only[1])
            self.assertIn("VIX & VXN", msg_vol_only[1])

            pro_none = store.set_vol_monitor_enabled(pro_only_vol.sub_code, False)
            self.assertIsNone(
                build_user_message(
                    pro_none, "dca", "brief", "", [], "", dca_payload=us_payload, volatility_snapshots=calm_snaps
                )
            )

    def test_brief_dedupe_per_slot_and_independent_from_trigger(self) -> None:
        cn_metric, _ = evaluate_etf_dca(_load_etf_cfg("sh000510"), _flat_series("2026-12-03", 260, 4900.0), {})
        cn_trig, _ = evaluate_etf_dca(
            _load_etf_cfg("sh000510"),
            _flat_series("2026-12-03", 259, 6000.0) + [["2026-12-03", 4800.0]],
            {},
        )
        with tempfile.TemporaryDirectory() as td:
            store = SqliteSaasStore(Path(td) / "saas.db", secret_key="unit-test-secret")
            u = store.redeem_code(store.generate_codes("basic_9_9", 30, 1)[0])
            store.bind_channel(u.sub_code, "pushplus", "tok-123")

            sent_titles: list[str] = []

            def fake_send(target, frag_title, frag_body, market):
                sent_titles.append(frag_title)
                return Receipt("accepted", "0")

            now_cst = datetime(2026, 12, 3, 9, 16, tzinfo=CST)
            with patch("src.saas.dispatcher.send_fragment", side_effect=fake_send):
                s1 = dispatch_to_subscribers(
                    store,
                    market="dca",
                    mode="brief",
                    batch_id="dca:brief:cn:pre_open:2026-12-03",
                    base_title="",
                    signals=[],
                    public_body="",
                    dca_payload={"metrics": [cn_metric], "day": "2026-12-03", "session": "cn", "slot": "pre_open"},
                    now=now_cst,
                )
                self.assertEqual(s1["sent_parts"], 1)

                # Same slot replay is deduplicated
                s2 = dispatch_to_subscribers(
                    store,
                    market="dca",
                    mode="brief",
                    batch_id="dca:brief:cn:pre_open:2026-12-03",
                    base_title="",
                    signals=[],
                    public_body="",
                    dca_payload={"metrics": [cn_metric], "day": "2026-12-03", "session": "cn", "slot": "pre_open"},
                    now=now_cst,
                )
                self.assertEqual(s2["skipped_locked"], 1)

                # Post-close slot on same day still sends
                s3 = dispatch_to_subscribers(
                    store,
                    market="dca",
                    mode="brief",
                    batch_id="dca:brief:cn:post_close:2026-12-03",
                    base_title="",
                    signals=[],
                    public_body="",
                    dca_payload={"metrics": [cn_metric], "day": "2026-12-03", "session": "cn", "slot": "post_close"},
                    now=datetime(2026, 12, 3, 15, 31, tzinfo=CST),
                )
                self.assertEqual(s3["sent_parts"], 1)

                # Regular DCA trigger on same day is NOT blocked by brief deliveries
                s4 = dispatch_to_subscribers(
                    store,
                    market="dca",
                    mode="trigger",
                    batch_id="dca:trigger:cn:2026-12-03",
                    base_title="",
                    signals=[],
                    public_body="",
                    dca_payload={"metrics": [cn_trig], "day": "2026-12-03", "session": "cn"},
                    now=datetime(2026, 12, 3, 15, 35, tzinfo=CST),
                )
                self.assertEqual(s4["sent_parts"], 1)

            self.assertEqual(len(sent_titles), 3)

    def test_run_index_brief_once_records_slot_heartbeat(self) -> None:
        us_metric, _ = evaluate_etf_dca(_load_etf_cfg("QQQ"), _flat_series("2026-12-02", 260, 666.26), {})
        calm_snaps = {"VIX": classify_volatility("VIX", [("2026-12-01", 16.0), ("2026-12-02", 16.5)])}
        with tempfile.TemporaryDirectory() as td:
            store = SqliteSaasStore(Path(td) / "saas.db", secret_key="unit-test-secret")
            pro = store.redeem_code(store.generate_codes("pro_19_9", 30, 1)[0])
            store.bind_channel(pro.sub_code, "pushplus", "tok-pro")
            store.set_dca_targets(pro.sub_code, ["QQQ"])
            store.set_vol_monitor_enabled(pro.sub_code, True)

            with (
                patch("src.saas.runner.evaluate_dca_report", return_value={"metrics_list": [us_metric]}),
                patch("src.saas.runner.collect_vix_vxn_snapshots", return_value=calm_snaps),
                patch("src.saas.dispatcher.send_fragment", return_value=Receipt("accepted", "0")),
            ):
                rc = _run_index_brief_once(
                    store=store,
                    role="primary",
                    session="us",
                    slot="post_close",
                    dry_run=False,
                    now=datetime(2026, 12, 4, 5, 32, tzinfo=CST),
                )
            self.assertEqual(rc, 0)
            hb = store.get_heartbeat("primary", "dca:brief:us:post_close")
            self.assertIsNotNone(hb)
            assert hb is not None
            self.assertEqual(hb["batch_id"], "dca:brief:us:post_close:2026-12-03")


if __name__ == "__main__":
    unittest.main()
