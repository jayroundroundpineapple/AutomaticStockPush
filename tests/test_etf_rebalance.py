"""Tests for proportional ARK rebalance detection and its annotation on signals/briefs."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from src.ai_brief import build_brief_prompt, build_rule_sections, build_us_fact_pack
from src.analyzer import AnalysisBundle, SmartSignal, run_sec_analysis
from src.etf_tracker import (
    EtfHoldingDelta,
    detect_ark_rebalance,
    diff_etf_snapshots,
    rebalance_note,
    rebalance_role,
    rebalance_ticker_summary,
)
from src.providers.market_radar import collect_market_radar_signals, evaluate_ant_signals
from tests.test_market_radar import radar_cfg
from tests.test_pipeline import FakeSecClient

CST = timezone(timedelta(hours=8))


def make_delta(etf: str, ticker: str, delta_shares: float, shares_prev: float, price: float = 100.0,
               date: str = "2026-12-28", previous_date: str = "2026-12-24") -> EtfHoldingDelta:
    action = "INCREASE" if delta_shares > 0 else "DECREASE"
    return EtfHoldingDelta(
        etf=etf, date=date, ticker=ticker, company=ticker, action=action,
        shares_prev=shares_prev, shares_curr=shares_prev + delta_shares, delta_shares=delta_shares,
        share_price=price, est_flow_usd=delta_shares * price, weight_curr=2.0, previous_date=previous_date,
    )


def uniform_arkk_deltas() -> list[EtfHoldingDelta]:
    """ARKK trims 6 tickers by ~0.47%, doubles TSLA, and buys a little CRSP (mirrors 2026-12-28 data)."""
    tickers = ["AAPL", "MSFT", "NVDA", "AMD", "META", "NOW"]
    deltas = [make_delta("ARKK", tk, -4_700, 1_000_000) for tk in tickers]
    deltas.append(make_delta("ARKK", "TSLA", -9_900, 1_000_000, price=400.0))
    deltas.append(make_delta("ARKK", "CRSP", 2_600, 1_000_000))
    return deltas


class DetectRebalanceTests(unittest.TestCase):
    def test_uniform_sell_is_flagged_with_exceptions(self) -> None:
        result = detect_ark_rebalance(uniform_arkk_deltas())
        self.assertIn("ARKK", result)
        info = result["ARKK"]
        self.assertEqual(info["direction"], "SELL")
        self.assertEqual(info["ratio_pct"], -0.47)
        self.assertEqual(info["matched"], 6)
        self.assertEqual(info["changed"], 8)
        self.assertIn("等比例减仓", info["label"])
        exceptions = {e["ticker"]: e for e in info["exceptions"]}
        self.assertEqual(set(exceptions), {"TSLA", "CRSP"})
        self.assertEqual(exceptions["TSLA"]["ratio_pct"], -0.99)
        self.assertAlmostEqual(exceptions["TSLA"]["multiple"], 2.11, places=2)
        self.assertEqual(exceptions["CRSP"]["direction"], "BUY")

        nvda_role = rebalance_role(result, "ARKK", "NVDA")
        self.assertEqual(nvda_role["role"], "component")
        self.assertIn("非针对单只标的", rebalance_note(nvda_role))
        tsla_role = rebalance_role(result, "ARKK", "TSLA")
        self.assertEqual(tsla_role["role"], "exception")
        self.assertIn("2.1 倍", rebalance_note(tsla_role))
        self.assertIn("方向与 ARKK", rebalance_note(rebalance_role(result, "ARKK", "CRSP")))
        self.assertIn("ARKK 例外", rebalance_ticker_summary(result, "TSLA"))
        self.assertIn("ARKK 等比例减仓", rebalance_ticker_summary(result, "NVDA"))

    def test_heterogeneous_moves_are_not_flagged(self) -> None:
        deltas = [
            make_delta("ARKK", "AAA", -50_000, 1_000_000),   # -5%
            make_delta("ARKK", "BBB", -30_000, 1_000_000),   # -3%
            make_delta("ARKK", "CCC", -10_000, 1_000_000),   # -1%
            make_delta("ARKK", "DDD", -8_000, 1_000_000),
            make_delta("ARKK", "EEE", -2_000, 1_000_000),
            make_delta("ARKK", "FFF", -1_000, 1_000_000),
        ]
        self.assertEqual(detect_ark_rebalance(deltas), {})

    def test_too_few_positions_are_not_flagged(self) -> None:
        deltas = [make_delta("ARKW", "AAA", -4_700, 1_000_000), make_delta("ARKW", "BBB", -4_700, 1_000_000)]
        self.assertEqual(detect_ark_rebalance(deltas), {})

    def test_uniform_buy_is_flagged_as_accumulation(self) -> None:
        deltas = [make_delta("ARKG", tk, 5_170, 1_000_000) for tk in ["AAA", "BBB", "CCC", "DDD", "EEE"]]
        info = detect_ark_rebalance(deltas)["ARKG"]
        self.assertEqual(info["direction"], "BUY")
        self.assertIn("等比例加仓", info["label"])


class AntRebalanceCopyTests(unittest.TestCase):
    def _ant_deltas(self) -> list[EtfHoldingDelta]:
        deltas = [make_delta("ARKK", tk, -4_700, 1_000_000) for tk in ["AAPL", "MSFT", "NVDA", "AMD", "META"]]
        deltas.append(make_delta("ARKK", "ANT", -7_455, 1_571_804, price=157.05))
        return deltas

    def test_ant_signal_notes_proportional_rebalance(self) -> None:
        signals, _, changes = evaluate_ant_signals(self._ant_deltas(), radar_cfg(), {}, day="2026-12-29")
        self.assertEqual(len(signals), 1)
        sig = signals[0]
        self.assertIn("等比例调仓", sig.action_label)
        self.assertIn("减持 ANT", sig.action_label)
        self.assertIn("非针对单只标的", sig.summary)
        self.assertIn("ARKK 全组合约 -0.47%", sig.summary)
        self.assertTrue(changes["changes"][0]["rebalance"])
        self.assertIn("等比例减仓", changes["changes"][0]["rebalance_note"])

    def test_isolated_ant_trade_keeps_original_label(self) -> None:
        deltas = [make_delta("ARKK", "ANT", -7_455, 1_571_804, price=157.05)]
        signals, _, changes = evaluate_ant_signals(deltas, radar_cfg(), {}, day="2026-12-29")
        self.assertEqual(signals[0].action_label, "ARK 减持 ANT")
        self.assertFalse(changes["changes"][0]["rebalance"])


class AnalyzerAndBriefTests(unittest.TestCase):
    def test_analyzer_annotates_etf_diff_components_and_exceptions(self) -> None:
        cfg = {
            "watchlist": {"core_tickers": ["NVDA", "TSLA"], "qqq_proxy_components": []},
            "elite_ciks": [], "passive_giant_keywords": [],
            "thresholds": {"min_insider_buy_usd": 50000, "etf_consensus_min_funds": 2},
        }
        prev = {"ARKK": {tk: {"ticker": tk, "company": tk, "shares": 1_000_000.0, "share_price": 100.0,
                              "weight": 2.0, "date": "2026-12-24"} for tk in ["AAPL", "MSFT", "NVDA", "AMD", "META", "TSLA"]}}
        curr = {"ARKK": {}}
        for tk, row in prev["ARKK"].items():
            delta = -9_900 if tk == "TSLA" else -4_700
            curr["ARKK"][tk] = {**row, "shares": row["shares"] + delta, "date": "2026-12-28"}
        deltas = diff_etf_snapshots(prev, curr, "2026-12-28")
        bundle, _, _ = run_sec_analysis(FakeSecClient(), cfg, set(), {}, deltas, [], days_back=2, mode="daily")
        self.assertIn("ARKK", bundle.etf_rebalance)
        by_ticker = {s.ticker: s for s in bundle.watchlist_signals if s.source == "ETF_DIFF"}
        self.assertIn("等比例减仓的一部分", by_ticker["NVDA"].summary)
        self.assertIn("属额外调整", by_ticker["TSLA"].summary)
        self.assertIn("2.1 倍", by_ticker["TSLA"].summary)

    def test_fact_pack_and_prompt_carry_rebalance_context(self) -> None:
        rebalance = detect_ark_rebalance(uniform_arkk_deltas())
        sig = SmartSignal(
            signal_type="RISK", source="ETF_DIFF", ticker="NVDA", company="NVIDIA", actor="主动ETF ARKK",
            actor_tier="active_etf", summary="持股数减少 -4,700 股", event_date="2026-12-28",
            action_label="持股数减少", is_watchlist=True, score=78,
        )
        bundle = AnalysisBundle(generated_at="2026-12-29 16:00 CST", watchlist_signals=[sig], etf_rebalance=rebalance)
        pack = build_us_fact_pack(bundle)
        notes = pack["rebalance_notes"]
        self.assertTrue(notes)
        self.assertIn("ARKK 全组合约 -0.47% 等比例减仓", notes[0])
        self.assertIn("TSLA -0.99%（约 2.1 倍）", notes[0])
        self.assertIn("CRSP +0.26%（反向）", notes[0])
        self.assertIn("等比例减仓", pack["tickers"][0]["ark_rebalance"])
        rules = build_rule_sections(pack)
        self.assertIn("组合调仓识别", rules["cross_signals"][0])
        self.assertIn("等比例减仓", rules["watchlist_briefs"][0]["summary"])
        prompt = build_brief_prompt(pack)
        self.assertIn("等比例调仓的一部分", prompt)
        self.assertIn("rebalance_notes", prompt)


class AntCarryForwardTests(unittest.TestCase):
    def test_intraday_keeps_previous_daily_ant_snapshot(self) -> None:
        cfg = radar_cfg()
        histories = {"NVDA": {"meta": {"price": 100.0, "prev_close": 100.0, "day": "2026-12-15", "volume": 100.0},
                              "closes": [100.0] * 220, "highs": [100.0] * 220, "lows": [100.0] * 220, "volumes": [100.0] * 220}}
        etf_snapshot = {"ARKK": {"ANT": {"shares": 10000.0, "market_value": 1_200_000.0, "weight": 1.9, "date": "2026-12-15"}}}
        deltas = [make_delta("ARKK", "ANT", -4_700, 1_000_000, price=157.0, date="2026-12-15", previous_date="2026-12-14")]
        _, daily_snap, state = collect_market_radar_signals(
            cfg, prev_state={"initialized": "2026-12-14"},
            now=datetime(2026, 12, 16, 16, 0, tzinfo=CST),
            etf_snapshot=etf_snapshot, etf_deltas=deltas,
            history_fetcher=lambda sym: histories.get(sym), prev_snapshot={},
        )
        self.assertEqual(len(daily_snap["ant"]["holdings"]), 1)
        self.assertNotIn("carried_forward", daily_snap["ant"])

        # Intraday round: no ARK holdings fetched -> carry forward the daily snapshot instead of blanking.
        _, intraday_snap, _ = collect_market_radar_signals(
            cfg, prev_state=state,
            now=datetime(2026, 12, 17, 1, 0, tzinfo=CST),
            history_fetcher=lambda sym: histories.get(sym),
            prev_snapshot=daily_snap,
        )
        self.assertEqual(intraday_snap["ant"]["holdings"], daily_snap["ant"]["holdings"])
        self.assertEqual(intraday_snap["ant"]["total_shares"], 10000.0)
        self.assertTrue(intraday_snap["ant"]["carried_forward"])
        self.assertEqual(intraday_snap["ant"]["carried_from"], daily_snap["updated_at"])
        self.assertEqual(len(intraday_snap["ant"]["changes"]), 1)

        # A fresh daily run with no ANT rows available must not invent holdings.
        _, empty_snap, _ = collect_market_radar_signals(
            cfg, prev_state=state,
            now=datetime(2026, 12, 17, 16, 0, tzinfo=CST),
            etf_snapshot={}, history_fetcher=lambda sym: histories.get(sym), prev_snapshot={},
        )
        self.assertEqual(empty_snap["ant"]["holdings"], [])


if __name__ == "__main__":
    unittest.main()
