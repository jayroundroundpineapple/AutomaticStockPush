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

    def test_compact_us_cn_digests_drop_routine_noise_and_keep_top5(self):
        from src.cn_summarizer import summarize_cn_with_fallback

        # 60 条 routine 13D/G 微调噪音 + 2 条高价值共振/避雷
        noise = [
            SmartSignal(
                signal_type="OPPORTUNITY",
                source="SC13D",
                ticker=f"T{i}",
                company=f"Corp {i}",
                actor="Fund X",
                actor_tier="sc13d",
                summary="常规微调",
                action_label="微调",
                value_usd=100_000.0,
                score=60,
            )
            for i in range(60)
        ]
        top_opp = SmartSignal(
            signal_type="CONSENSUS",
            source="CLUSTER_BUY",
            ticker="NVDA",
            company="NVIDIA",
            actor="3位高管",
            actor_tier="cluster_buy",
            summary="买入 $10,000,000",
            action_label="集群买入",
            value_usd=10_000_000.0,
            score=96,
        )
        top_risk = SmartSignal(
            signal_type="RISK",
            source="CLUSTER_SELL",
            ticker="TSLA",
            company="Tesla",
            actor="3位高管",
            actor_tier="cluster_sell",
            summary="卖出 $8,000,000",
            action_label="集群卖出",
            value_usd=8_000_000.0,
            score=95,
        )
        us_bundle = AnalysisBundle(
            generated_at="2026-12-04 15:00 CST",
            opportunity_signals=noise + [top_opp],
            risk_signals=[top_risk],
            non_watchlist_consensus=[top_opp],
        )
        compact_us, _ = summarize_with_fallback(us_bundle, mode="daily", enable_llm=False, compact_digest=True)
        self.assertIn("## 🎯 机会 Top 5", compact_us)
        self.assertIn("## ⚠️ 避雷 Top 5", compact_us)
        self.assertIn("数据窗口：", compact_us)
        self.assertIn("引擎：规则", compact_us)
        self.assertIn("## 🧭 买方行动总结", compact_us)
        self.assertIn("本简报基于公开数据自动整理", compact_us)
        self.assertNotIn("近期", compact_us)
        self.assertNotIn("今日", compact_us)
        self.assertIn("NVDA", compact_us)
        self.assertIn("TSLA", compact_us)
        self.assertIn("已自动精简折叠 `60` 条", compact_us)
        self.assertLess(len(compact_us.encode()), 4500)

        cn_noise = [
            SmartSignal("WATCHLIST_INFO", "CN_NOTICE", f"6000{i:02d}", f"公司{i}", f"公司{i}", "cn_notice", f"进展{i}", action_label="事项进展（进展）", score=55, source_id=f"n{i}")
            for i in range(50)
        ]
        cn_opp = SmartSignal("OPPORTUNITY", "CN_LHB", "600312", "平高电气", "机构+北向", "cn_lhb_day", "净买入 1.2亿元", action_label="机构席位净买入", value_usd=120_000_000, score=94, source_id="l1")
        cn_risk = SmartSignal("RISK", "CN_NOTICE", "000001", "示例风险", "示例风险", "cn_notice", "收到立案告知书", action_label="风险公告（立案调查）", score=96, source_id="r1")
        cn_bundle = CnAnalysisBundle(
            generated_at="2026-12-04 15:00 CST",
            opportunity_signals=[cn_opp],
            risk_signals=[cn_risk],
            market_news=cn_noise,
            stats={"notices_scanned": 500, "lhb_rows": 20},
        )
        compact_cn, _ = summarize_cn_with_fallback(cn_bundle, mode="daily", enable_llm=False, deep=True, compact_digest=True)
        self.assertIn("## 🎯 机会 Top 5", compact_cn)
        self.assertIn("## ⚠️ 避雷 Top 5", compact_cn)
        self.assertIn("数据窗口：", compact_cn)
        self.assertIn("引擎：规则", compact_cn)
        self.assertIn("## 🧭 买方行动总结", compact_cn)
        self.assertIn("本简报基于公开数据自动整理", compact_cn)
        self.assertNotIn("近期", compact_cn)
        self.assertNotIn("今日", compact_cn)
        self.assertNotIn("其余市场记录", compact_cn)
        self.assertIn("平高电气", compact_cn)
        self.assertIn("收到立案告知书", compact_cn)
        self.assertLess(len(compact_cn.encode()), 4500)

    def test_per_user_watchlist_ai_analysis_with_compliance_filter(self):
        from types import SimpleNamespace
        from src.ai_brief import generate_watchlist_analyses
        from src.saas.dispatcher import build_user_message

        u1 = SimpleNamespace(
            id=101,
            sub_code="AP-U1",
            plan="pro_19_9",
            expires_at="2099-01-01T00:00:00+00:00",
            days_remaining=lambda now=None: 30,
            ai_analysis_enabled=True,
            policy_alert_enabled=True,
            vol_monitor_enabled=False,
            us_dca_enabled=False,
            watchlists=[
                {"market": "cn", "symbol": "600312", "name": "平高电气"},
                {"market": "cn", "symbol": "002156", "name": "通富微电"},
            ],
        )
        sig = SmartSignal(
            signal_type="OPPORTUNITY",
            source="CN_HOLDER",
            ticker="600312",
            company="平高电气",
            actor="控股股东",
            actor_tier="cn_holder_buy",
            summary="二级市场增持 200万股（估算 4,000 万元）",
            event_date="2026-12-03",
            filing_date="2026-12-04",
            filing_at="2026-12-03 16:51:41 北京时间",
            action_label="股东增持",
            value_usd=40_000_000.0,
            score=90,
        )
        good_ai = json.dumps(
            {
                "items": [
                    {
                        "ticker": "600312",
                        "verdict": "偏多",
                        "analysis": "2026-12-03控股股东增持200万股约4000万元，16:51披露，留意后续持续增持进度。",
                    }
                ]
            },
            ensure_ascii=False,
        )
        res = generate_watchlist_analyses(
            "cn",
            [u1],
            [sig],
            enable_llm=True,
            gemini_key="g",
            call_gemini=lambda p, k: good_ai,
        )
        self.assertIn(101, res)
        self.assertIn("AI · Gemini", res[101])
        self.assertIn("2026-12-03", res[101])

        built = build_user_message(
            user=u1,
            market="cn",
            mode="daily",
            base_title="📊 A股精选晚报",
            signals=[sig],
            public_body="# A股精选晚报\n\n精选内容",
            watchlist_ai_note=res[101],
        )
        self.assertIsNotNone(built)
        _, body = built  # type: ignore[misc]
        self.assertIn("我的自选关注与专属解读", body)
        self.assertIn("AI · Gemini", body)
        self.assertIn("其余自选（002156）在本报告中没有匹配条目", body)
        self.assertNotIn("暂未触发重大公告", body)

    def test_v1_header_stays_on_first_fragment_and_disclaimer_on_last(self):
        from types import SimpleNamespace
        from src.notifier import fragments
        from src.saas.dispatcher import build_user_message

        u1 = SimpleNamespace(
            id=102,
            sub_code="AP-U2",
            plan="pro_19_9",
            expires_at="2099-01-01T00:00:00+00:00",
            days_remaining=lambda now=None: 30,
            ai_analysis_enabled=False,
            policy_alert_enabled=True,
            vol_monitor_enabled=False,
            us_dca_enabled=False,
            watchlists=[{"market": "us", "symbol": "NVDA"}],
        )
        sig = SmartSignal(
            signal_type="OPPORTUNITY",
            source="CLUSTER_BUY",
            ticker="NVDA",
            company="NVIDIA",
            actor="3位高管",
            actor_tier="cluster_buy",
            summary="集群买入 $10,000,000",
            event_date="2026-12-03",
            action_label="集群买入",
            value_usd=10_000_000.0,
            score=96,
        )
        long_opp = "\n".join(
            f"- 🧾 **[增持 · 证据{i}]** **`T{i}`**\n  - 主体：机构{i}｜时间：2026-12-03\n  - 变动：买入 ${100 + i}M" + ("x" * 180)
            for i in range(25)
        )
        public_v1 = (
            "# 📊 12-04 美股聪明钱早报｜NVDA集群买入\n"
            "数据窗口：2026-12-02 ~ 2026-12-04 ｜ 生成：2026-12-04 09:00 CST ｜ 引擎：规则\n"
            "覆盖：美股聪明钱核心池\n"
            "一句话：NVDA 获机构集群增持。\n\n"
            f"## 🎯 机会 Top 5（本窗口高置信度）\n\n{long_opp}\n\n"
            "> ⚠️ 本简报基于公开数据自动整理，仅为信息效率工具，不构成任何投资建议；数据存在滞后与口径误差，据此操作风险自担。"
        )
        built = build_user_message(
            user=u1,
            market="us",
            mode="daily",
            base_title="📊 12-04 美股聪明钱早报｜NVDA集群买入",
            signals=[sig],
            public_body=public_v1,
        )
        self.assertIsNotNone(built)
        title, body = built  # type: ignore[misc]
        self.assertEqual(title, "📊 12-04 美股聪明钱早报｜NVDA集群买入 · 自选 1 项更新")
        self.assertLess(body.index("数据窗口："), body.index("## 🎯 我的自选关注与专属解读"))
        parts = fragments("wecom", title, body)
        self.assertGreater(len(parts), 1)
        self.assertIn("(1/", parts[0][0])
        self.assertIn("数据窗口：", parts[0][1])
        self.assertIn("本简报基于公开数据自动整理", parts[-1][1])


if __name__ == "__main__":
    unittest.main()
