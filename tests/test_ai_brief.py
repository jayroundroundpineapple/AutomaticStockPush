"""Unit tests for structured AI brief v2 fact packs, numeric whitelists, and per-section validation."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from src.ai_brief import (
    build_brief_prompt,
    build_cn_fact_pack,
    build_rule_sections,
    build_us_fact_pack,
    configured_gemini_models,
    json_allowed_numbers,
    validate_brief_sections,
)
from src.analyzer import AnalysisBundle, SmartSignal
from src.cn_analyzer import CnAnalysisBundle, CnEtfFlow
from src.cn_summarizer import summarize_cn_with_fallback
from src.llm_summarizer import summarize_with_fallback


class AiBriefV2Tests(unittest.TestCase):
    def test_us_fact_pack_and_unit_conversion_whitelist(self):
        sig1 = SmartSignal(
            signal_type="CONSENSUS",
            source="CLUSTER_BUY",
            ticker="NVDA",
            company="NVIDIA Corp",
            actor="3位高管集群买入",
            actor_tier="cluster_buy",
            summary="合计买入 $12,400,000（2026-12-02）",
            event_date="2026-12-02",
            filing_date="2026-12-03",
            action_label="集群买入",
            value_usd=12_400_000.0,
            is_watchlist=True,
            score=96,
        )
        sig2 = SmartSignal(
            signal_type="RISK",
            source="FORM144",
            ticker="TSLA",
            company="Tesla Inc",
            actor="Director",
            actor_tier="insider",
            summary="拟减持 $5,000,000",
            event_date="2026-12-03",
            action_label="拟减持",
            value_usd=5_000_000.0,
            is_watchlist=False,
            score=88,
        )
        bundle = AnalysisBundle(
            generated_at="2026-12-04 08:00 CST",
            watchlist_signals=[sig1],
            risk_signals=[sig2],
            non_watchlist_consensus=[sig1],
            vix_snapshot={"close": 16.5, "day_change_pct": -2.1, "regime": "平静", "date": "2026-12-03"},
        )
        pack = build_us_fact_pack(bundle)
        self.assertEqual(pack["tickers"][0]["ticker"], "NVDA")
        self.assertEqual(pack["tickers"][0]["total_value_text"], "$1240万")
        allowed = json_allowed_numbers(pack)
        # Unit-converted monetary figures are allowed
        self.assertTrue({"1240", "12.4", "0.12", "500"}.issubset(allowed))
        # Arbitrary fabricated figures and timestamps are NOT allowed
        self.assertNotIn("99.9", allowed)
        self.assertNotIn("20260000", allowed)

        # Good response passes all 3 sections
        good = json.dumps(
            {
                "market_theme": "美股聚焦 NVDA 约1240万美元集群买入与 TSLA 500万美元拟减持。",
                "cross_signals": ["NVDA 出现 CLUSTER_BUY 集群信号，总金额约0.12亿美元。"],
                "watchlist_briefs": [{"ticker": "NVDA", "summary": "3位高管合计买入约1240万美元，待跟踪后续披露。"}],
            },
            ensure_ascii=False,
        )
        sec, used = validate_brief_sections(good, pack)
        self.assertIsNotNone(sec)
        self.assertTrue(all(used.values()))

    def test_per_section_independent_fallback_on_partial_hallucination(self):
        sig = SmartSignal(
            signal_type="OPPORTUNITY",
            source="FORM4",
            ticker="NVDA",
            company="NVIDIA Corp",
            actor="CEO",
            actor_tier="insider",
            summary="买入 $2,000,000",
            event_date="2026-12-02",
            action_label="买入",
            value_usd=2_000_000.0,
            is_watchlist=True,
            score=90,
        )
        bundle = AnalysisBundle("2026-12-04 08:00 CST", watchlist_signals=[sig])
        pack = build_us_fact_pack(bundle)
        rules = build_rule_sections(pack)

        # market_theme & watchlist_briefs valid, cross_signals contains compliance ban + fake price -> only cross_signals falls back
        mixed = json.dumps(
            {
                "market_theme": "美股本期核实 NVDA 买入约200万美元。",
                "cross_signals": ["NVDA 目标价 987 美元，建议买入"],
                "watchlist_briefs": [{"ticker": "NVDA", "summary": "高管买入约200万美元，需跟踪后续披露。"}],
            },
            ensure_ascii=False,
        )
        sec, used = validate_brief_sections(mixed, pack, rules)
        self.assertIsNotNone(sec)
        self.assertTrue(used["market_theme"])
        self.assertFalse(used["cross_signals"])
        self.assertTrue(used["watchlist_briefs"])
        self.assertEqual(sec["cross_signals"], rules["cross_signals"])
        self.assertIn("200万", sec["market_theme"])

        # Unknown ticker, fabricated time, and invalid cross_signal all fail -> returns None
        bad_all = json.dumps(
            {
                "market_theme": "今天 09:58 成交",
                "cross_signals": ["FAKE 目标价 999 美元"],
                "watchlist_briefs": [{"ticker": "FAKE", "summary": "不存在标的"}],
            },
            ensure_ascii=False,
        )
        sec2, _ = validate_brief_sections(bad_all, pack, rules)
        self.assertIsNone(sec2)

    def test_cn_fact_pack_includes_etf_and_rich_amounts(self):
        lhb = SmartSignal(
            signal_type="OPPORTUNITY",
            source="CN_LHB",
            ticker="600312",
            company="平高电气",
            actor="机构专用席位",
            actor_tier="cn_lhb_day",
            summary="机构净买入 1.2 亿元，外资席位协同。",
            event_date="2026-12-03",
            action_label="机构席位净买入",
            value_usd=120_000_000.0,
            is_watchlist=True,
            score=92,
        )
        bundle = CnAnalysisBundle(
            generated_at="2026-12-03 17:30 CST",
            watchlist_signals=[lhb],
            opportunity_signals=[lhb],
            etf_flows=[
                CnEtfFlow(
                    code="510300",
                    name="沪深300ETF",
                    role="宽基基准",
                    date="2026-12-03",
                    price=4.12,
                    change_pct=0.85,
                    delta_shares=1e8,
                    est_flow_cny=412_000_000.0,
                    turnover_cny=2_500_000_000.0,
                )
            ],
        )
        pack = build_cn_fact_pack(bundle)
        self.assertEqual(pack["etf_net_flow_text"], "4.12亿元")
        self.assertIn("1.2 亿元", json.dumps(pack, ensure_ascii=False))

        ai_json = json.dumps(
            {
                "market_theme": "沪深300ETF估算净申购约4.12亿元，平高电气获机构净买入1.2亿元。",
                "cross_signals": ["510300 净流入4.12亿元，与 600312 机构买盘共振。"],
                "watchlist_briefs": [{"ticker": "600312", "summary": "机构席位净买入1.2亿元，后续跟踪席位持续性。"}],
            },
            ensure_ascii=False,
        )
        with patch("src.cn_summarizer._call_gemini", return_value=ai_json):
            md, engine = summarize_cn_with_fallback(bundle, mode="daily", gemini_key="fake-g", deep=True)
        self.assertEqual(engine, "gemini")
        self.assertIn("4.12亿元", md)
        self.assertIn("## 买方行动总结（AI · Gemini）", md)

    def test_us_v2_json_integration_and_gemini_model_env(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_MODELS", None)
            os.environ.pop("GEMINI_MODEL", None)
            self.assertEqual(configured_gemini_models(), ["gemini-2.5-flash", "gemini-2.5-flash-lite"])

        with patch.dict(os.environ, {"GEMINI_MODELS": "gemini-2.5-pro, gemini-2.5-flash"}, clear=False):
            self.assertEqual(configured_gemini_models(), ["gemini-2.5-pro", "gemini-2.5-flash"])

        sig = SmartSignal(
            signal_type="CONSENSUS",
            source="CLUSTER_BUY",
            ticker="NVDA",
            company="NVIDIA",
            actor="3 insiders",
            actor_tier="cluster_buy",
            summary="买入 $3,000,000",
            value_usd=3_000_000.0,
            is_watchlist=True,
            score=95,
        )
        bundle = AnalysisBundle("2026-12-04 09:00 CST", watchlist_signals=[sig])
        v2_resp = json.dumps(
            {
                "market_theme": "NVDA 获内部人买入约300万美元。",
                "cross_signals": ["NVDA 触发 CLUSTER_BUY 集群买入信号。"],
                "watchlist_briefs": [{"ticker": "NVDA", "summary": "合计买入300万美元，持续跟踪。"}],
            },
            ensure_ascii=False,
        )
        with patch("src.llm_summarizer._call_gemini", side_effect=RuntimeError("g down")), \
                patch("src.llm_summarizer._call_deepseek", return_value=v2_resp):
            md, engine = summarize_with_fallback(bundle, gemini_key="g", deepseek_key="d")
        self.assertEqual(engine, "deepseek")
        self.assertIn("AI 结构化总结 · DeepSeek", md)
        self.assertIn("约300万美元", md)
        self.assertIn("持续跟踪", md)


if __name__ == "__main__":
    unittest.main()
