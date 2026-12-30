"""Unit tests for the threshold market radar (NVDA/tech/QQQ/VOO) and ANT (Anthropic) monitoring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest

from src.etf_tracker import EtfHoldingDelta
from src.providers.market_radar import (
    apply_live_quote,
    collect_market_radar_signals,
    compute_metrics,
    evaluate_ant_signals,
    evaluate_radar_signals,
    parse_tencent_kline,
)
from src.saas.store import SqliteSaasStore
from src.saas.web_portal import PortalApp
from src.watchlist_config import fast_alert_enabled

CST = timezone(timedelta(hours=8))
ADMIN_TOKEN = "radar-admin-token-for-tests"


def make_history(closes, *, price=None, prev_close=None, volume=100.0, last_volume=None, market_time=None):
    if market_time is None:
        # 2026-12-16 22:55 CST (14:55 UTC) -> 5 minutes before session_now()
        market_time = datetime(2026, 12, 16, 14, 55, tzinfo=timezone.utc).timestamp()
    bars = []
    for idx, close in enumerate(closes):
        bars.append({
            "date": f"2026-{1 + idx // 28:02d}-{1 + idx % 28:02d}",
            "close": float(close),
            "high": float(close),
            "volume": float(last_volume if (last_volume is not None and idx == len(closes) - 1) else volume),
        })
    return {
        "symbol": "TEST",
        "meta": {
            "price": float(price if price is not None else closes[-1]),
            "previous_close": float(prev_close if prev_close is not None else (closes[-2] if len(closes) >= 2 else closes[-1])),
            "regular_market_time": market_time or None,
            "fifty_two_week_high": None,
            "currency": "USD",
            "exchange_timezone": "America/New_York",
        },
        "bars": bars,
    }


def radar_cfg():
    return {
        "enabled": True,
        "universe": {
            "NVDA": {"name": "英伟达", "group": "core"},
            "QQQ": {"name": "纳指100 ETF", "group": "etf"},
        },
        "groups": {
            "core": {"intraday_pct": 3.0, "five_day_pct": 8.0, "drawdown_levels": [10.0, 15.0, 20.0], "reset_pct": 2.0, "score": 90},
            "etf": {"intraday_pct": 2.0, "five_day_pct": 5.0, "drawdown_levels": [5.0, 8.0, 12.0], "reset_pct": 1.0, "score": 86},
        },
        "ant": {
            "enabled": True,
            "ticker": "ANT",
            "name": "Anthropic · AI大模型",
            "min_flow_usd": 250000,
            "resonance_min_funds": 2,
            "resonance_min_flow_usd": 300000,
            "score": 88,
        },
    }


def session_now(day: int = 16, hour: int = 23) -> datetime:
    # 2026-12-16 23:00 CST = 10:00 ET, US session open.
    return datetime(2026, 12, day, hour, 0, tzinfo=CST)


def snapshot_for(symbols: dict) -> dict:
    return {"symbols": symbols, "last_session_day": "2026-12-16"}


class ComputeMetricsTests(unittest.TestCase):
    def test_metrics_from_flat_series_with_live_quote(self) -> None:
        history = make_history([100.0] * 200, price=110.0, prev_close=100.0, volume=100.0, last_volume=250.0)
        metrics = compute_metrics("NVDA", history, now=session_now())
        self.assertEqual(metrics["price"], 110.0)
        self.assertEqual(metrics["change_pct"], 10.0)
        self.assertEqual(metrics["change_5d_pct"], 10.0)
        self.assertEqual(metrics["change_20d_pct"], 10.0)
        self.assertEqual(metrics["drawdown_pct"], 0.0)
        self.assertEqual(metrics["ma200"], 100.05)
        self.assertEqual(metrics["rsi14"], 100.0)
        self.assertEqual(metrics["volume_ratio"], 2.5)
        self.assertEqual(metrics["url"], "https://finance.yahoo.com/quote/NVDA")

    def test_metrics_drawdown_from_high(self) -> None:
        closes = [100.0] * 199 + [95.0]
        history = make_history(closes, price=80.0, prev_close=100.0)
        metrics = compute_metrics("NVDA", history, now=session_now())
        self.assertEqual(metrics["drawdown_pct"], -20.0)
        self.assertEqual(metrics["high_52w"], 100.0)
        self.assertEqual(metrics["change_pct"], -20.0)

    def test_metrics_none_for_empty_history(self) -> None:
        self.assertIsNone(compute_metrics("NVDA", {"bars": []}, now=session_now()))


class RadarSignalTests(unittest.TestCase):
    def _metrics(self, **overrides):
        base = {
            "symbol": "NVDA", "price": 120.0, "prev_close": 116.0, "change_pct": 3.45,
            "change_5d_pct": 4.0, "change_20d_pct": 5.0, "high_52w": 140.0, "drawdown_pct": -5.0,
            "rsi14": 55.0, "currency": "USD", "as_of": "2026-12-16 22:55 CST",
            "quote_day": "2026-12-16", "age_minutes": 5.0, "url": "https://finance.yahoo.com/quote/NVDA",
        }
        base.update(overrides)
        return base

    def test_intraday_threshold_fires_once_per_day(self) -> None:
        cfg = radar_cfg()
        snap = snapshot_for({"NVDA": self._metrics()})
        signals, state = evaluate_radar_signals(snap, cfg, {}, day="2026-12-16", now=session_now())
        self.assertEqual(len(signals), 1)
        sig = signals[0]
        self.assertEqual(sig.source, "MARKET_RADAR")
        self.assertEqual(sig.ticker, "NVDA")
        self.assertEqual(sig.source_id, "radar:us:NVDA:2026-12-16:intraday:UP")
        self.assertEqual(sig.score, 90)
        self.assertEqual(sig.signal_type, "OPPORTUNITY")
        self.assertIn("盘中上涨", sig.action_label)
        self.assertTrue(sig.sec_url)

        # Same day second scan: deduplicated by notified state.
        again, _ = evaluate_radar_signals(snap, cfg, state, day="2026-12-16", now=session_now())
        self.assertEqual(again, [])
        # A new exchange session requires a fresh quote from that same session.
        snap["symbols"]["NVDA"].update(as_of="2026-12-17 22:55 CST", quote_day="2026-12-17")
        next_day, _ = evaluate_radar_signals(snap, cfg, state, day="2026-12-17", now=session_now(day=17))
        self.assertEqual(len(next_day), 1)

    def test_intraday_gated_outside_session_unless_allow_closed(self) -> None:
        cfg = radar_cfg()
        snap = snapshot_for({"NVDA": self._metrics()})
        closed_now = session_now(hour=10)  # 10:00 CST -> US market closed
        signals, _ = evaluate_radar_signals(snap, cfg, {}, day="2026-12-16", now=closed_now)
        self.assertEqual(signals, [])
        self.assertEqual(evaluate_radar_signals(snap, cfg, {}, now=closed_now, allow_closed=True)[0], [])
        snap["symbols"]["NVDA"].update(as_of="2026-12-16 05:00 CST", quote_day="2026-12-15")
        signals, _ = evaluate_radar_signals(snap, cfg, {}, day="2026-12-16", now=closed_now, allow_closed=True)
        self.assertEqual(len(signals), 1)
        self.assertIn("收盘上涨", signals[0].action_label)

    def test_stale_quote_dropped_during_session(self) -> None:
        cfg = radar_cfg()
        for attrs in [{"age_minutes":45.0},{"quote_day":"2026-12-15"}]:
            snap = snapshot_for({"NVDA": self._metrics(**attrs)})
            self.assertEqual(evaluate_radar_signals(snap, cfg, {}, now=session_now())[0], [])
        snap = snapshot_for({"NVDA": self._metrics(age_minutes=45.0, as_of="2026-12-16 22:15 CST")})
        signals, _ = evaluate_radar_signals(snap, cfg, {}, day="2026-12-16", now=session_now())
        self.assertEqual(signals, [])

    def test_five_day_threshold_and_down_direction(self) -> None:
        cfg = radar_cfg()
        snap = snapshot_for({"NVDA": self._metrics(change_pct=-1.0, change_5d_pct=-9.5)})
        signals, _ = evaluate_radar_signals(snap, cfg, {}, day="2026-12-16", now=session_now())
        self.assertEqual(len(signals), 1)
        self.assertIn("5d", signals[0].source_id)
        self.assertEqual(signals[0].signal_type, "RISK")
        self.assertIn("5日下跌", signals[0].action_label)

    def test_drawdown_level_hysteresis(self) -> None:
        cfg = radar_cfg()

        def run(dd: float, day: str, state: dict):
            snap = snapshot_for({"NVDA": self._metrics(change_pct=0.5, change_5d_pct=1.0, drawdown_pct=dd)})
            snap["symbols"]["NVDA"].update(as_of=f"{day} 22:55 CST", quote_day=day)
            return evaluate_radar_signals(snap, cfg, state, day=day, now=session_now(day=int(day[-2:])))

        sigs, state = run(-12.0, "2026-12-16", {})
        self.assertEqual(len(sigs), 1)
        self.assertIn("drawdown:L1", sigs[0].source_id)
        self.assertEqual(sigs[0].signal_type, "RISK")

        sigs, state = run(-16.0, "2026-12-17", state)
        self.assertEqual(len(sigs), 1)
        self.assertIn("drawdown:L2", sigs[0].source_id)

        # Shallower but not enough to reset (threshold 15 - reset 2 = 13).
        sigs, state = run(-13.5, "2026-12-18", state)
        self.assertEqual(sigs, [])
        self.assertEqual(state["drawdown"]["NVDA"]["level"], 2)

        # Recover below 13 -> reset, no alert.
        sigs, state = run(-12.5, "2026-12-21", state)
        self.assertEqual(sigs, [])
        self.assertEqual(state["drawdown"]["NVDA"]["level"], 1)

        # Breaching L2 again re-alerts.
        sigs, state = run(-15.5, "2026-12-22", state)
        self.assertEqual(len(sigs), 1)
        self.assertIn("drawdown:L2", sigs[0].source_id)

    def test_etf_symbol_uses_etf_group_thresholds(self) -> None:
        cfg = radar_cfg()
        qqq = self._metrics(symbol="QQQ", change_pct=2.2, change_5d_pct=1.0, drawdown_pct=-3.0, url="https://finance.yahoo.com/quote/QQQ")
        snap = snapshot_for({"QQQ": qqq})
        signals, _ = evaluate_radar_signals(snap, cfg, {}, day="2026-12-16", now=session_now())
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0].ticker, "QQQ")
        self.assertEqual(signals[0].score, 86)


class AntMonitoringTests(unittest.TestCase):
    @staticmethod
    def _delta(etf: str, shares: float, flow: float) -> EtfHoldingDelta:
        return EtfHoldingDelta(
            etf=etf, date="2026-12-15", ticker="ANT", company="ANTHROPIC PBC", action="DECREASE" if shares < 0 else "INCREASE",
            shares_prev=10000.0, shares_curr=10000.0 + shares, delta_shares=shares, share_price=120.0,
            est_flow_usd=flow, weight_curr=1.9, previous_date="2026-12-14",
        )

    def test_resonance_sell_triggers_ant_signal(self) -> None:
        cfg = radar_cfg()
        deltas = [self._delta("ARKK", -1000, -200000), self._delta("ARKG", -500, -150000)]
        signals, state, changes = evaluate_ant_signals(deltas, cfg, {}, day="2026-12-16")
        self.assertEqual(len(signals), 1)
        sig = signals[0]
        self.assertEqual(sig.ticker, "ANT")
        self.assertEqual(sig.source, "ANT_RADAR")
        self.assertEqual(sig.signal_type, "RISK")
        self.assertEqual(sig.score, 88)
        self.assertEqual(sig.value_usd, 350000)
        self.assertIn("ARK 减持 ANT", sig.action_label)
        self.assertTrue(sig.sec_url)
        self.assertTrue(changes["changes"][0]["resonance"])
        self.assertTrue(changes["changes"][0]["qualified"])

        again, _, _ = evaluate_ant_signals(deltas, cfg, state, day="2026-12-16")
        self.assertEqual(again, [])

    def test_single_large_buy_triggers_lower_score(self) -> None:
        cfg = radar_cfg()
        deltas = [self._delta("ARKW", 3000, 360000)]
        signals, _, _ = evaluate_ant_signals(deltas, cfg, {}, day="2026-12-16")
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0].signal_type, "OPPORTUNITY")
        self.assertEqual(signals[0].score, 86)
        self.assertIn("ARK 增持 ANT", signals[0].action_label)

    def test_small_move_below_threshold_is_not_alerted(self) -> None:
        cfg = radar_cfg()
        deltas = [self._delta("ARKK", -400, -60000), self._delta("ARKG", -300, -45000)]
        signals, _, changes = evaluate_ant_signals(deltas, cfg, {}, day="2026-12-16")
        self.assertEqual(signals, [])
        self.assertFalse(changes["changes"][0]["qualified"])


class CollectAndRoutingTests(unittest.TestCase):
    def test_collect_builds_snapshot_alerts_and_ant_holdings(self) -> None:
        cfg = radar_cfg()
        histories = {
            "NVDA": make_history([100.0] * 199 + [100.0], price=104.5, prev_close=100.0),
            "QQQ": make_history([100.0] * 199 + [100.0], price=100.5, prev_close=100.0),
        }
        etf_snapshot = {
            "ARKK": {"ANT": {"shares": 10000.0, "market_value": 1200000.0, "weight": 1.9, "date": "2026-12-15"}},
            "ARKG": {"ANT": {"shares": 5000.0, "market_value": 600000.0, "weight": 1.2, "date": "2026-12-15"}},
        }
        deltas = [EtfHoldingDelta(
            etf="ARKK", date="2026-12-15", ticker="ANT", company="ANTHROPIC PBC", action="DECREASE",
            shares_prev=11000.0, shares_curr=10000.0, delta_shares=-1000.0, share_price=120.0,
            est_flow_usd=-200000.0, weight_curr=1.9, previous_date="2026-12-14",
        ), EtfHoldingDelta(
            etf="ARKG", date="2026-12-15", ticker="ANT", company="ANTHROPIC PBC", action="DECREASE",
            shares_prev=5500.0, shares_curr=5000.0, delta_shares=-500.0, share_price=120.0,
            est_flow_usd=-150000.0, weight_curr=1.2, previous_date="2026-12-14",
        )]
        signals, snapshot, state = collect_market_radar_signals(
            cfg, prev_state={"initialized": "2026-12-15"}, now=session_now(), etf_snapshot=etf_snapshot, etf_deltas=deltas,
            history_fetcher=lambda sym: histories.get(sym),
        )
        by_ticker = {s.ticker: s for s in signals}
        self.assertIn("NVDA", by_ticker)
        self.assertIn("ANT", by_ticker)
        self.assertNotIn("QQQ", by_ticker)
        self.assertEqual(snapshot["updated_at"], "2026-12-16 23:00 CST")
        self.assertEqual(snapshot["universe"]["NVDA"]["name"], "英伟达")
        self.assertEqual(snapshot["symbols"]["NVDA"]["change_pct"], 4.5)
        self.assertEqual(snapshot["ant"]["total_shares"], 15000.0)
        self.assertEqual(snapshot["ant"]["total_market_value"], 1800000.0)
        self.assertEqual(len(snapshot["ant"]["holdings"]), 2)
        self.assertEqual(len(snapshot["alerts_today"]), 2)
        self.assertEqual(len(state["alert_log"]), 2)

    def test_first_run_only_records_baseline_without_flooding(self) -> None:
        cfg = radar_cfg()
        histories = {
            "NVDA": make_history([100.0] * 199 + [100.0], price=80.0, prev_close=100.0),
        }
        signals, snapshot, state = collect_market_radar_signals(
            cfg, prev_state={}, now=session_now(), history_fetcher=lambda sym: histories.get(sym),
        )
        self.assertEqual(signals, [])
        self.assertTrue(snapshot["baseline_initialized"])
        self.assertTrue(any("首次运行" in note for note in snapshot["coverage_notes"]))
        self.assertEqual(state["initialized"], "2026-12-16")
        self.assertEqual(state["drawdown"]["NVDA"]["level"], 3)  # -20% crosses 10/15/20
        self.assertEqual(snapshot["alerts_today"], [])

        # Same day re-run: already recorded, still no duplicate alert.
        signals2, snapshot2, state2 = collect_market_radar_signals(
            cfg, prev_state=state, now=session_now(), history_fetcher=lambda sym: histories.get(sym),
        )
        self.assertEqual(signals2, [])
        self.assertFalse(snapshot2["baseline_initialized"])

        # Next day: intraday / 5d re-arm per day, but the already-known drawdown level L3 does not re-alert.
        next_histories = {
            "NVDA": make_history(
                [100.0] * 199 + [100.0], price=80.0, prev_close=100.0,
                market_time=datetime(2026, 12, 17, 14, 55, tzinfo=timezone.utc).timestamp(),
            ),
        }
        signals3, _, _ = collect_market_radar_signals(
            cfg, prev_state=state2, now=session_now(day=17), history_fetcher=lambda sym: next_histories.get(sym),
        )
        self.assertEqual([s for s in signals3 if "drawdown" in s.source_id], [])
        self.assertTrue(any(s.source_id == "radar:us:NVDA:2026-12-17:intraday:DOWN" for s in signals3))

    def test_tencent_kline_parser_and_live_quote_overlay(self) -> None:
        rows = [
            ["2026-12-14", "120.00", "121.50", "122.00", "119.00", "1000000.000"],
            ["2026-12-15", "123.14", "119.22", "123.57", "119.11", "304348375"],
        ]
        history = parse_tencent_kline("NVDA", rows)
        self.assertIsNotNone(history)
        self.assertEqual(len(history["bars"]), 2)
        self.assertEqual(history["bars"][-1]["close"], 119.22)
        self.assertEqual(history["bars"][-1]["high"], 123.57)
        self.assertEqual(history["bars"][-1]["volume"], 304348375.0)
        self.assertIsNone(history["meta"]["price"])

        apply_live_quote(history, {"price": 119.22, "prev_close": 123.62, "quote_at": "2026-12-16 05:00 CST"})
        self.assertEqual(history["meta"]["price"], 119.22)
        self.assertEqual(history["meta"]["previous_close"], 123.62)
        # 2026-12-16 05:00 CST == 2026-12-15 16:00 ET
        from datetime import datetime as _dt
        self.assertEqual(_dt.fromtimestamp(history["meta"]["regular_market_time"], CST).strftime("%Y-%m-%d %H:%M"),
                         "2026-12-16 05:00")
        metrics = compute_metrics("NVDA", history, now=session_now())
        self.assertEqual(metrics["change_pct"], -3.56)

    def test_radar_symbols_and_ant_always_route_to_fast_alerts(self) -> None:
        cfg = {
            "watchlist": {
                "core_tickers": ["NVDA"],
                "admin_entries": [
                    {"symbol": "NVDA", "enabled": True, "urgent": True},
                    {"symbol": "QQQ", "enabled": False, "urgent": False},
                    {"symbol": "ANT", "enabled": False, "urgent": False},
                ],
            },
            "market_radar": radar_cfg(),
        }
        self.assertTrue(fast_alert_enabled(cfg, "NVDA"))
        self.assertTrue(fast_alert_enabled(cfg, "QQQ"))
        self.assertTrue(fast_alert_enabled(cfg, "VOO"))
        self.assertTrue(fast_alert_enabled(cfg, "ANT"))
        # Non-radar symbol still follows the admin entry (disabled -> no fast alert).
        cfg["watchlist"]["admin_entries"].append({"symbol": "AAPL", "enabled": False, "urgent": False})
        self.assertFalse(fast_alert_enabled(cfg, "AAPL"))


class PortalMarketRadarTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_key = os.environ.get("SAAS_SECRET_KEY")
        os.environ["SAAS_SECRET_KEY"] = "test-secret-key-for-radar-tests"
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.store = SqliteSaasStore(self.tmp_path / "saas.db")
        self.radar_path = self.tmp_path / "market_radar.json"

    def tearDown(self) -> None:
        if self._orig_key is None:
            os.environ.pop("SAAS_SECRET_KEY", None)
        else:
            os.environ["SAAS_SECRET_KEY"] = self._orig_key
        self.tmp.cleanup()

    def test_market_radar_endpoint_requires_admin_and_returns_snapshot(self) -> None:
        self.radar_path.write_text(json.dumps({
            "updated_at": "2026-12-16 23:00 CST",
            "session": "open",
            "universe": {"NVDA": {"name": "英伟达", "group": "core"}},
            "symbols": {"NVDA": {"price": 104.5, "change_pct": 4.5}},
            "alerts_today": [{"ticker": "NVDA", "action": "盘中上涨 +4.50%"}],
            "ant": {"holdings": [], "changes": []},
        }, ensure_ascii=False), encoding="utf-8")
        app = PortalApp(store=self.store, admin_token=ADMIN_TOKEN, market_radar_path=self.radar_path)

        from src.saas.web_portal import PortalError
        with self.assertRaises(PortalError):
            app.handle_post("/api/admin/market-radar", {}, auth_header="Bearer wrong-token")

        status, payload = app.handle_post("/api/admin/market-radar", {}, auth_header=f"Bearer {ADMIN_TOKEN}")
        self.assertEqual(status, 200)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["snapshot"]["symbols"]["NVDA"]["price"], 104.5)
        self.assertEqual(len(payload["snapshot"]["alerts_today"]), 1)

    def test_market_radar_endpoint_without_snapshot_is_graceful(self) -> None:
        app = PortalApp(store=self.store, admin_token=ADMIN_TOKEN, market_radar_path=self.radar_path)
        status, payload = app.handle_post("/api/admin/market-radar", {}, auth_header=f"Bearer {ADMIN_TOKEN}")
        self.assertEqual(status, 200)
        self.assertFalse(payload["available"])
        self.assertIn("暂无市场监控快照", payload["message"])
        self.assertEqual(payload["snapshot"], {})


if __name__ == "__main__":
    unittest.main()
