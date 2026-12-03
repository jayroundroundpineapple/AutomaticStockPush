"""A 股日报深度版（逐股定性 / 避雷机会 / AI 总结）与 AI 加购开关的分发测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.analyzer import SmartSignal
from src.cn_analyzer import CnAnalysisBundle
from src.cn_summarizer import _stance, summarize_cn_with_fallback
from src.notifier import Receipt
from src.saas.dispatcher import dispatch_to_subscribers
from src.saas.store import SqliteSaasStore

TEST_KEY = "test-saas-secret-key-2026"
CST = timezone(timedelta(hours=8))


def _sig(ticker, source, tier, label, summary, type_="OPPORTUNITY", score=88, watch=True):
    return SmartSignal(
        signal_type=type_,
        source=source,
        ticker=ticker,
        company=f"{ticker}股份",
        actor="买方：机构专用 ／ 卖方：某营业部",
        actor_tier=tier,
        summary=summary,
        event_date="2026-12-03",
        action_label=label,
        source_label={"CN_LHB": "龙虎榜", "CN_BLOCK": "大宗交易", "CN_HOLDER": "股东变动", "CN_NOTICE": "公告"}.get(source, source),
        score=score,
        is_watchlist=watch,
        value_usd=1.2e8,
        source_id=f"{ticker}-{source}",
    )


def _bundle() -> CnAnalysisBundle:
    buy = _sig("600312", "CN_LHB", "cn_lhb_day", "机构席位净买入", "机构席位净买入 1.2 亿。")
    add = _sig("600312", "CN_HOLDER", "cn_holder_buy", "股东增持", "增持 200 万股。")
    discount = _sig("603893", "CN_BLOCK", "cn_block_discount", "大宗交易【折价出货避雷】", "成交金额 3.52 亿元，折价 -9.1%。", "RISK")
    probe = _sig("000001", "CN_NOTICE", "cn_notice", "收到立案告知书", "收到立案告知书", "RISK", 90, watch=False)
    return CnAnalysisBundle(
        "2026-12-03 17:30 CST",
        watchlist_signals=[buy, add, discount],
        risk_signals=[discount, probe],
        opportunity_signals=[buy],
    )


class DeepDigestTests(unittest.TestCase):
    def test_stance_weights(self):
        self.assertEqual(_stance([_sig("600312", "CN_HOLDER", "cn_holder_buy", "股东增持", "")])[0], "偏多")
        self.assertEqual(_stance([_sig("603893", "CN_BLOCK", "cn_block_discount", "折价", "", "RISK")])[0], "偏谨慎")
        self.assertEqual(_stance([_sig("000001", "CN_NOTICE", "cn_notice", "立案", "", "RISK", watch=False)])[0], "偏谨慎")
        mixed = [
            _sig("600312", "CN_HOLDER", "cn_holder_buy", "增持", ""),
            _sig("600312", "CN_BLOCK", "cn_block_discount", "折价", "", "RISK"),
        ]
        self.assertEqual(_stance(mixed)[0], "分歧/中性")

    def test_deep_sections_render_without_llm(self):
        md, engine = summarize_cn_with_fallback(_bundle(), mode="daily", enable_llm=False, deep=True)
        self.assertEqual(engine, "template")
        self.assertIn("## 一、自选池现状深度解读（买方版）", md)
        self.assertIn("## 二、今日避雷 Top3", md)
        self.assertIn("## 三、今日机会 Top3", md)
        self.assertIn("## 买方行动总结（规则版）", md)
        self.assertIn("定性：**偏多**", md)
        self.assertIn("定性：**偏谨慎**", md)
        # 深度区块不重复堆原始金额，避免和逐项证据重复刷屏
        self.assertEqual(md.count("成交金额 3.52 亿元"), 1)

    def test_ai_summary_rejects_untraceable_numbers(self):
        with patch("src.cn_summarizer._call_gemini", return_value="- 目标价 12.5 元，建议加仓"):
            md, _ = summarize_cn_with_fallback(_bundle(), mode="daily", gemini_key="fake", deep=True)
        self.assertIn("## 买方行动总结（规则版）", md)
        self.assertNotIn("12.5", md)

    def test_ai_summary_used_when_traceable(self):
        with patch("src.cn_summarizer._call_gemini", return_value="- 机构席位净买与股东增持同向，属偏多信号\n- 折价大宗需继续观察后续承接"):
            md, _ = summarize_cn_with_fallback(_bundle(), mode="daily", gemini_key="fake", deep=True)
        self.assertIn("## 买方行动总结（AI · Gemini）", md)
        self.assertIn("属偏多信号", md)


class AiEntitlementDispatchTests(unittest.TestCase):
    def _store(self, tmp, now):
        store = SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)
        users = []
        for ai in (False, True):
            code = store.generate_codes("pro_19_9", 30, 1, now=now)[0]
            user = store.redeem_code(code, now=now)
            user = store.bind_channel(user.sub_code, "wecom", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=t", now=now)
            if ai:
                user = store.set_ai_analysis_enabled(user.sub_code, True, now=now)
            users.append(user)
        return store, users

    def test_alt_body_only_reaches_entitled_user(self):
        now = datetime(2026, 12, 3, 17, 30, tzinfo=CST)
        with tempfile.TemporaryDirectory() as tmp:
            store, users = self._store(tmp, now)
            bodies: dict[int, str] = {}

            def fake_send(target, title, body, market):
                bodies[len(bodies)] = body
                return Receipt(status="accepted", code="0")

            with patch("src.saas.dispatcher.send_fragment", side_effect=fake_send):
                stats = dispatch_to_subscribers(
                    store=store,
                    market="cn",
                    mode="daily",
                    batch_id="cn:daily:2026-12-03",
                    base_title="A股晚汇",
                    signals=[],
                    public_body="规则正文 RULE-ONLY",
                    alt_body="AI 正文 AI-ENHANCED",
                    now=now,
                )
            self.assertEqual(stats["sent_parts"], 2)
            joined = "\n".join(bodies.values())
            self.assertIn("AI-ENHANCED", joined)
            self.assertIn("RULE-ONLY", joined)


if __name__ == "__main__":
    unittest.main()
