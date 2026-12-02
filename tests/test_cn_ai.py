"""The delivered opinion is written by the model and tied to a concrete evidence card."""

import json
import unittest
from unittest.mock import patch

from src.analyzer import SmartSignal
from src.cn_analyzer import CnAnalysisBundle, CnEtfFlow
from src.cn_commentary import choose_cases, group_cases, parse_analysis
from src.cn_summarizer import compact_cn_intraday, summarize_cn_with_fallback


def block(i, amount, day="2026-12-01"):
    return SmartSignal("WATCHLIST_INFO", "CN_BLOCK", "300750", "宁德时代",
                       "买方：机构专用 ／ 卖方：机构专用", "cn_block_inst_buy", f"记录{i}",
                       event_date=day, value_usd=amount, is_watchlist=True, source_id=str(i),
                       evidence={"buyer":"机构专用", "seller":"机构专用", "deal_price":220})


def lhb(ticker, direction, amount):
    return SmartSignal("CONSENSUS" if direction == "净买入" else "RISK", "CN_LHB", ticker,
                       "示例机构席位", "机构", "cn_lhb_period", "连续三个交易日", event_date="2026-12-01",
                       value_usd=abs(amount), action_label=direction, source_id=ticker,
                       evidence={"net_buy_cny":amount, "period_kind":"multi_day"})


class ChineseCommentaryTests(unittest.TestCase):
    def test_distinct_dates_and_comparison_samples(self):
        rows = [block(1,352e6), block(2,330e6), block(3,350e6,"2026-11-30"),
                lhb("002222","净买入",483e6), lhb("000530","净卖出",-291e6)]
        cases = choose_cases(rows, CnAnalysisBundle("date"))
        self.assertEqual([c.allowed[0] for c in cases], ["中性", "偏利空", "偏利好"])
        self.assertIn("6.82 亿元", cases[0].action)
        self.assertIn("买方和卖方", cases[0].action)
        self.assertIn("多日累计", cases[1].when)

    def test_free_text_survives_with_real_model_badge_and_receipt(self):
        first = block(1,352e6)
        second = block(2,330e6)
        bundle = CnAnalysisBundle("date",watchlist_signals=[first,second])
        def response(prompt,key):
            self.assertIn("6.82 亿元", prompt)
            return json.dumps([{"id":1,"impact":"中性","reason":"买卖两边都有机构出现，这组交易只能看出机构之间在换手。",
                                "watch":"观察接下来大宗成交是否连续出现折价。"}],ensure_ascii=False)
        with patch("src.cn_summarizer._call_gemini",side_effect=response):
            md,provider=summarize_cn_with_fallback(bundle,gemini_key="fixture-key",deepseek_key="")
        self.assertEqual(provider,"gemini")
        front,_,raw=md.partition("## 逐项证据")
        self.assertIn("## AI 解读（Gemini）",front)
        self.assertIn("这组交易只能看出机构之间在换手",front)
        self.assertIn("6.82 亿元",front)
        self.assertIn("记录1",raw)
        self.assertIn("记录2",raw)

    def test_reject_wrong_direction_invented_time_or_unfounded_motive(self):
        cases=group_cases([block(1,1e8)])
        for label,reason in [("偏利好","换手方向还要观察。"),("中性","上午 09:31 有明显变化。"),
                             ("中性","主力正在抢筹。")]:
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    parse_analysis(json.dumps([dict(id=1,impact=label,reason=reason,watch="观察后续披露情况。")]),cases)

    def test_fallback_and_intraday(self):
        rows=[block(1,352e6),block(2,330e6)]
        bundle=CnAnalysisBundle("date",watchlist_signals=rows)
        with patch("src.cn_summarizer._call_gemini",return_value="[1]"), patch(
                "src.cn_summarizer._call_deepseek",return_value="unsupported"):
            md,provider=summarize_cn_with_fallback(bundle,gemini_key="fake",deepseek_key="fake")
        self.assertEqual(provider,"template")
        self.assertIn("## 规则解读", md)
        md,_=compact_cn_intraday(rows,enable_llm=False)
        self.assertIn("2 笔合计 6.82 亿元", md)
        self.assertIn("记录2", md)

    def test_plan_and_missing_etf_baseline_stay_unknown(self):
        n=SmartSignal("OPPORTUNITY","CN_NOTICE","000001","甲","甲","cn_notice","关于股东增持计划的公告",
                      filing_date="2026-12-02", evidence={"stage":"plan"})
        etf=CnEtfFlow("510300","沪深300ETF","","",4,0,None,None,20)
        cases=choose_cases([n],CnAnalysisBundle("date",etf_flows=[etf]))
        self.assertTrue(all(c.allowed[0]=="待确认" for c in cases))
        self.assertIn("无法确认具体买方",cases[0].action)
        self.assertIn("缺少可比份额",cases[1].action)
