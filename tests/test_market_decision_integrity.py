from datetime import datetime, timedelta
import json
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src import dca_monitor as dca, market_sessions
from src.cn_analyzer import run_cn_analysis
from src.report_pipeline import is_cn_delisting_notice
from src.providers import market_radar, policy_wire, price_anomaly

ET = ZoneInfo("America/New_York")
CN = ZoneInfo("Asia/Shanghai")


class DecisionIntegrityTests(unittest.TestCase):
    def test_daily_move_uses_previous_session_not_range_anchor(self):
        stamp = datetime(2026, 12, 24, 11, tzinfo=ET)
        payload = {"chart": {"result": [{
            "meta": {"regularMarketPrice": 101, "chartPreviousClose": 60, "regularMarketTime": stamp.timestamp()},
            "timestamp": [(stamp - timedelta(days=1)).timestamp(), stamp.timestamp()],
            "indicators": {"quote": [{"close": [100, 101]}]},
        }]}}
        parsed = market_radar.parse_yahoo_chart(payload, "TEST")
        self.assertEqual(market_radar.compute_metrics("TEST", parsed, stamp)["change_pct"], 1.0)
        payload["chart"]["result"][0]["timestamp"][0] -= 86400
        stale = market_radar.parse_yahoo_chart(payload, "TEST")
        self.assertIsNone(market_radar.compute_metrics("TEST", stale, stamp)["change_pct"])

    def test_holidays_early_close_future_and_unknown(self):
        for when in [datetime(2026, 12, 25, 11, tzinfo=ET), datetime(2026, 12, 24, 14, tzinfo=ET),
                     datetime(2030, 9, 3, 11, tzinfo=ET)]:
            self.assertNotEqual(price_anomaly.market_session("us", when), "open")
        now = datetime(2026, 12, 24, 10, tzinfo=CN)
        quote = {"symbol": "TEST", "change_pct": -10, "prev_close": 100, "price": 90,
                 "quote_at": "2026-12-25 10:00 CST"}
        self.assertIsNone(price_anomaly.evaluate_price_anomaly("cn", quote, now=now, max_quote_age_minutes=10))

    def test_no_snapshot_replaces_verified_daily_close(self):
        with patch.object(dca, "fetch_tencent_kline", return_value=[["2026-12-24", 100]]), \
             patch("src.providers.price_anomaly.fetch_us_quotes_tencent", side_effect=AssertionError("no intraday data")):
            self.assertEqual(dca._fetch_us_close_fallback("QQQ", "2026-12-24", []), [["2026-12-24", 100]])

    def test_late_policy_respects_exchange_schedule(self):
        start = datetime(2026, 9, 24, 14, 59, tzinfo=CN)
        self.assertEqual(policy_wire.compute_confirm_time(start), datetime(2026, 9, 28, 9, 59, tzinfo=CN))

    def test_close_uses_exchange_day_and_rejects_after_hours_future_and_old(self):
        ref = datetime(2026, 12, 26, 11, tzinfo=CN)
        base = {"price": 90, "prev_close": 100, "change_pct": -10, "symbol": "ABC"}
        for stamp, expected in [("2026-12-25 02:00 CST", True), ("2026-12-25 03:00 CST", False),
                                ("2026-12-24 05:00 CST", False), ("", False)]:
            signal = price_anomaly.evaluate_price_anomaly("US", dict(base, quote_at=stamp), now=ref, closed_session=True)
            self.assertEqual(signal is not None, expected, stamp)
            if signal:
                self.assertEqual(signal.event_date, "2026-12-24")

    def test_import_verified_year_calendar_with_early_close(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "calendar.json")
            path.write_text(json.dumps({"version": 1, "markets": {"CN": {"2030": {
                "source": "offline test fixture", "closed": ["2030-09-04"], "early_closes": {"2030-09-03": "11:00"}
            }}}}))
            with patch.dict(os.environ, AUTOPUSH_MARKET_CALENDAR=str(path)):
                market_sessions._calendar.cache_clear()
                try:
                    self.assertEqual(price_anomaly.market_session("CN", datetime(2030, 9, 3, 10, tzinfo=CN)), "open")
                    self.assertEqual(price_anomaly.market_session("CN", datetime(2030, 9, 3, 12, tzinfo=CN)), "closed")
                    self.assertEqual(price_anomaly.market_session("CN", datetime(2030, 9, 4, 10, tzinfo=CN)), "closed")
                finally:
                    market_sessions._calendar.cache_clear()

    def test_full_watchlist_batches_keep_coverage_for_missing_symbol(self):
        codes = [str(600000 + n) for n in range(123)]
        batches, coverage = [], {}
        def fetch(batch):
            batches.append(len(batch))
            return {c: {"symbol": c, "price": 101, "prev_close": 100, "change_pct": 1,
                        "quote_at": "2026-12-24 10:00 CST"} for c in batch if c != codes[-1]}
        now = datetime(2026, 12, 24, 10, tzinfo=CN)
        price_anomaly.collect_price_anomaly_signals("cn", codes, cn_fetcher=fetch, now=now, coverage=coverage)
        self.assertEqual(batches, [60, 60, 3])
        self.assertEqual(set(coverage), set(codes))
        self.assertEqual(coverage[codes[-2]]["status"], "ok")
        self.assertEqual(coverage[codes[-1]]["status"], "partial")

    def test_quote_contradictions_cannot_count_towards_coverage(self):
        now = datetime(2026, 12, 24, 10, tzinfo=CN)
        quoted = dict(symbol="600001", price=101, prev_close=100, change_pct=68.33,
                      quote_at="2026-12-24 10:00 CST")
        for item in (quoted, dict(quoted,price=-10), dict(quoted,symbol="600002",change_pct=1)):
            coverage = {}
            signals = price_anomaly.collect_price_anomaly_signals(
                "cn",["600001"],cn_fetcher=lambda _:{"600001":item},now=now,coverage=coverage)
            self.assertEqual(signals,[])
            self.assertEqual(coverage["600001"]["status"],"partial")

    def test_scoped_dca_and_saas_hysteresis_are_replay_safe(self):
        def config(ticker, market):
            return {"ticker": ticker, "market": market, "name": ticker, "role": "fixture",
                    "source": "tencent" if market == "CN" else "tiingo", "trigger_anchor": "ath",
                    "levels": [{"level": 2, "drawdown_pct": 5, "multiplier": "2.0x", "label": "L2"}]}
        cfg = {"etfs": [config("CN1", "CN"), config("US1", "US")]}
        def load(path, default):
            return cfg if path == dca.DCA_CONFIG_PATH else {}
        with patch.object(dca, "_load_json", side_effect=load), patch.dict(os.environ, {}, clear=True), \
             patch.object(dca, "LOCAL_CONFIG_PATH", "/dev/null/fixture"):
            state = {}
            for day in (21, 22, 23):
                now = datetime(2026, 12, day, 18, tzinfo=ET)
                rows = [["2026-12-18", 100], [now.date().isoformat(), 92]]
                with patch.object(dca, "_fetch_us_close_fallback", return_value=rows) as us, \
                     patch.object(dca, "fetch_tencent_kline", return_value=rows):
                    cn = dca.evaluate_dca_report("trigger", now=now, market="cn", prior_state=state)
                    self.assertFalse(us.called)
                    self.assertEqual(cn["cn_should_push"], day == 21)
                    self.assertEqual(cn["updated_state"].get("US1"), state.get("US1"))
                    result = dca.evaluate_dca_report("trigger", now=now, market="us", prior_state=cn["updated_state"], ignore_state=True)
                    self.assertEqual(result["us_should_push"], day == 21)
                    self.assertEqual(result["updated_state"]["CN1"], cn["updated_state"]["CN1"])
                    state = result["updated_state"]
                    self.assertIn("腾讯", result["us_markdown"])
                    self.assertNotIn("Tiingo", result["us_markdown"])
            with patch.object(dca, "fetch_tencent_kline", return_value=rows):
                stale = dca.evaluate_dca_report("weekly", now=datetime(2026,12,24,18,tzinfo=ET), market="cn", prior_state=state)
                self.assertNotRegex(stale["markdown"], r"[0-9]+[.]?[0-9]*x")
                self.assertEqual(stale["updated_state"], state)

    def test_policy_compares_window_only_and_reports_missing_sources(self):
        start = datetime(2026, 12, 23, 10, tzinfo=CN)
        due = start + timedelta(minutes=30)
        pending = {"title": "test", "etf_codes": ["510300"], "start_at": start.isoformat(), "confirm_at": due.isoformat(),
                   "baseline": [{"code": "510300", "quote_at": start.isoformat(), "price": 100, "amount_yi": 25}]}
        row = {"code": "510300", "name": "ETF", "price": 101, "amount_yi": 28, "vol_ratio": 9,
               "change_pct": 15, "quote_at": due.isoformat()}
        _, md = policy_wire.render_capital_confirmation_card(pending, [row], now=due)
        self.assertIn("+1.00%", md)
        self.assertIn("3.00 亿元", md)
        self.assertNotIn("获资金确认", md)
        for stamp in ["", (start - timedelta(days=4)).isoformat(), (due + timedelta(minutes=1)).isoformat()]:
            _, md = policy_wire.render_capital_confirmation_card(pending, [dict(row, quote_at=stamp)], now=due)
            self.assertIn("待核验", md)
            self.assertNotIn("区间价格", md)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "rules.json")
            path.write_text("{}")
            coverage = {}
            with patch.object(policy_wire, "fetch_eastmoney_724", side_effect=OSError), patch.object(
                policy_wire, "fetch_sina_724", return_value=[]):
                result = policy_wire.run_policy_cycle(path, Path(temp, "state"), now=due, save_state=False, coverage=coverage)
            self.assertEqual(result, [])
            self.assertEqual([r["status"] for r in coverage.values()], ["failed", "partial"])

    def test_risk_stage_and_related_bond_precede_delisting_filter(self):
        from unittest.mock import Mock
        title = "关于公司股票被叠加实施其他风险警示和可能被实施退市风险警示的进展公告"
        def notice(id, code, name, text):
            return dict(id=id, code=code, name=name, title=text, notice_date="2026-12-24", url="")
        client = Mock()
        client.coverage = {}
        client.fetch_major_notices.return_value = [
            notice("A", "002000", "发行人", title), notice("A", "127093", "关联转债", title),
            notice("B", "002000", "发行人", "关于申请撤销退市风险警示的公告"),
            notice("C", "002000", "发行人", "关于撤销退市风险警示的公告")]
        bundle, _, _ = run_cn_analysis(client, {"watchlist": {"core_stocks": [{"code": "002000"}]}}, set(), {}, mode="intraday")
        self.assertEqual({s.ticker for s in bundle.risk_signals}, {"002000", "127093"})
        for sig in bundle.risk_signals:
            self.assertTrue(is_cn_delisting_notice(vars(sig)))
            self.assertEqual(sig.evidence["stage"], "additional")
        bond = next(s for s in bundle.risk_signals if s.ticker == "127093")
        self.assertEqual(bond.evidence["issuer_code"], "002000")
        stages = set(s.evidence["stage"] for s in bundle.watchlist_signals)
        self.assertEqual(stages, {"additional", "relief_requested", "relieved"})
