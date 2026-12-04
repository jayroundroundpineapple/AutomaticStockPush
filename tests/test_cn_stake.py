"""A-share 举牌 / 权益变动 structure extraction and analyzer wiring."""

from __future__ import annotations

import unittest

from src.cn_analyzer import run_cn_analysis
from src.cn_stake import (
    classify_event,
    classify_holder,
    extract_equity_change,
    is_stake_notice,
    stake_summary,
)

# Trimmed from the real 川恒股份 简式权益变动报告书 (002895, 2026-12-03). Keeps the
# original line breaks and table row so the parser is exercised on real formatting.
INTERNAL_TRANSFER_TEXT = """
证券代码：002895 证券简称：川恒股份
 贵州川恒化工股份有限公司
 简式权益变动报告书
 信息披露义务人：四川川恒控股集团股份有限公司
 住所：四川什邡市双盛化工区
 股份变动性质：持股比例减少（同一控制下的协议转让）
 签署日期：2026年12月3日
 第三节 权益变动目的
 一、本次权益变动的目的
 本次权益变动系基于川恒集团持股架构优化及长期发展作出的内部持股结构调整。本次转让属于同一控制下不同主体之间的内部转让。
 二、信息披露义务人未来12个月内的持股计划
 截至本报告书签署之日，信息披露义务人未来12个月内无减持计划，不排除在未来12个月内增持川恒股份的股份计划。
 第四节 权益变动方式
 一、本次权益变动前信息披露义务人的持股情况
 本次权益变动前，信息披露义务人持有川恒股份无限售流通股277,634,700股，占川恒股份总股本的45.82%。
 二、本次权益变动的方式及数量
 信息披露义务人通过协议转让方式向其全资子公司什邡恒曜昌转让其持有的川恒股份无限售流通股 30,293,500 股。
 本次权益变动前 本次权益变动后
 股东名称 变动原因
 股数（股） 持股比例 股数（股） 持股比例
 川恒集团 协议转让 277,634,700 45.82% 247,341,200 40.82%
"""

GENUINE_STAKE_TEXT = """
证券代码：600000 证券简称：示例股份
 详式权益变动报告书
 信息披露义务人：中国平安人寿保险股份有限公司
 住所：深圳市福田区
 股份变动性质：持股比例增加
 第三节 权益变动目的
 一、本次权益变动的目的
 本次权益变动系基于对上市公司长期投资价值的认可，拟通过增持参与公司治理并提名董事，不排除在未来12个月内继续增持。
 二、信息披露义务人未来12个月内的持股计划
 不排除在未来12个月内继续增持上市公司股份。
 第四节 权益变动方式
 一、本次权益变动前信息披露义务人的持股情况
 本次权益变动前，信息披露义务人持有上市公司股份 4.90%。
 二、本次权益变动的方式及数量
 信息披露义务人以自有资金通过集中竞价交易方式增持上市公司股份。
 本次权益变动前 本次权益变动后
 股东名称 变动原因
 股数（股） 持股比例 股数（股） 持股比例
 平安人寿 集中竞价 49,000,000 4.90% 51,200,000 5.12%
"""

PASSIVE_DILUTION_TEXT = """
证券代码：300001 证券简称：示例科技
 简式权益变动报告书
 信息披露义务人：某某投资合伙企业（有限合伙）
 住所：杭州市
 股份变动性质：持股比例减少
 第三节 权益变动目的
 一、本次权益变动的目的
 本次权益变动系因公司回购注销限制性股票导致总股本减少，信息披露义务人持股数量未发生变化。
 第四节 权益变动方式
 本次权益变动前，信息披露义务人持股比例为 6.20%，本次权益变动后持股比例为 5.85%，系被动稀释所致。
"""

# Trimmed from the real 宁波方正 详式权益变动报告书 (300998). The filer's own cap table
# sits right next to the 变动 wording and must never be read as the listed-company stake.
INDIRECT_TRANSFER_TEXT = """
证券代码：300998 证券简称：宁波方正
 详式权益变动报告书
 上市公司名称：宁波方正汽车模具股份有限公司
 信息披露义务人：深圳泽曜控股有限公司
 住所：深圳市前海深港合作区
 权益变动性质：股份增加（间接转让）
 第一节 释义
 本次权益变动前 12
 二、本次权益变动方式 12
 第四节 权益变动方式
 一、本次权益变动前后信息披露义务人持有上市公司股份情况
 本次权益变动前，信息披露义务人未直接或间接持有宁波方正的股份或其表决权。
 二、信息披露义务人的控股股东、实际控制人基本情况
 企业名称 注册资本 持股比例 成立时间 经营范围
 深圳栖元智算科技有限公司 1,800 万元 60% 2026 年 5 月 技术服务
 江苏天垣科技有限公司 1,200 万元 40% 2026 年 6 月 企业管理咨询
 本次权益变动前，方永杰先生与王亚萍女士合计持有兴工控股 100%股权，通过兴工控股合计间接持有公司 20,075,200 股股份，占公司总股本的 14.64%。
 本次权益变动后，信息披露义务人持有兴工控股 100% 股权和金玘木 97.1875%财产份额，通过兴工控股和金玘木间接控制上市公司 28,475,200 股股份，占公司总股本的 20.76%。
"""


class StakeExtractionTests(unittest.TestCase):
    def test_title_gate(self):
        self.assertTrue(is_stake_notice("川恒股份:简式权益变动报告书(川恒集团)"))
        self.assertTrue(is_stake_notice("某某关于股东持股达到5%的提示性公告"))
        self.assertFalse(is_stake_notice("关于部分董事增持公司股份计划期限届满的公告"))
        self.assertFalse(is_stake_notice("2026年第三季度报告"))

    def test_internal_transfer_is_demoted(self):
        ev = extract_equity_change("川恒股份:简式权益变动报告书(川恒集团)", INTERNAL_TRANSFER_TEXT)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev.holder, "四川川恒控股集团股份有限公司")
        self.assertEqual(ev.method, "协议转让")
        self.assertAlmostEqual(ev.ratio_from or 0, 45.82)
        self.assertAlmostEqual(ev.ratio_to or 0, 40.82)
        self.assertAlmostEqual(ev.ratio_delta or 0, -5.0)
        self.assertEqual(ev.direction, "减持")
        self.assertTrue(ev.is_internal)
        self.assertFalse(ev.is_passive)
        self.assertEqual(ev.intent, "内部调整")
        self.assertEqual(ev.forward_plan, "不排除继续增持")
        sig_type, label, score = classify_event(ev)
        self.assertEqual(sig_type, "WATCHLIST_INFO")
        self.assertIn("内部转让", label)
        self.assertLess(score, 85)

    def test_genuine_stake_crosses_five(self):
        ev = extract_equity_change("示例股份:详式权益变动报告书", GENUINE_STAKE_TEXT)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev.holder, "中国平安人寿保险股份有限公司")
        self.assertEqual(ev.holder_kind, "险资")
        self.assertAlmostEqual(ev.ratio_from or 0, 4.90)
        self.assertAlmostEqual(ev.ratio_to or 0, 5.12)
        self.assertAlmostEqual(ev.crossed_at or 0, 5.0)
        self.assertEqual(ev.direction, "增持")
        self.assertEqual(ev.method, "集中竞价")
        self.assertEqual(ev.fund_source, "自有资金")
        self.assertEqual(ev.intent, "可能谋求控制权")
        self.assertFalse(ev.is_internal)
        sig_type, label, score = classify_event(ev)
        self.assertEqual(sig_type, "OPPORTUNITY")
        self.assertIn("举牌", label)
        self.assertGreaterEqual(score, 85)

    def test_passive_dilution_is_demoted(self):
        ev = extract_equity_change("示例科技:简式权益变动报告书", PASSIVE_DILUTION_TEXT)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertTrue(ev.is_passive)
        self.assertFalse(ev.is_internal)
        self.assertEqual(ev.method, "")
        sig_type, label, _score = classify_event(ev)
        self.assertEqual(sig_type, "WATCHLIST_INFO")
        self.assertIn("被动稀释", label)

    def test_negated_control_phrase_is_not_intent(self):
        text = GENUINE_STAKE_TEXT.replace(
            "拟通过增持参与公司治理并提名董事，不排除在未来12个月内继续增持",
            "不会导致上市公司控制权发生变更，系财务投资",
        )
        ev = extract_equity_change("示例股份:详式权益变动报告书", text)
        assert ev is not None
        self.assertEqual(ev.intent, "财务投资")

    def test_holder_kind_tiers(self):
        self.assertEqual(classify_holder("中国平安人寿保险股份有限公司"), "险资")
        self.assertEqual(classify_holder("中央汇金资产管理有限责任公司"), "国资")
        self.assertEqual(classify_holder("香港中央结算有限公司"), "外资")
        self.assertEqual(classify_holder("高毅邻山1号远望基金"), "私募/资管")
        self.assertEqual(classify_holder("张三"), "自然人")
        self.assertEqual(classify_holder("四川川恒控股集团股份有限公司"), "产业资本")

    def test_summary_is_single_line(self):
        ev = extract_equity_change("示例股份:详式权益变动报告书", GENUINE_STAKE_TEXT)
        assert ev is not None
        summary = stake_summary(ev)
        self.assertNotIn("\n", summary)
        self.assertIn("4.90% → 5.12%", summary)

    def test_missing_holder_returns_none(self):
        self.assertIsNone(extract_equity_change("某某权益变动报告书", "本报告书无正文。"))

    def test_indirect_transfer_ignores_filer_cap_table(self):
        """0% start, and the 100% / 60% rows in the filer's own cap table must be skipped."""
        ev = extract_equity_change("宁波方正:详式权益变动报告书(受让方)", INDIRECT_TRANSFER_TEXT)
        self.assertIsNotNone(ev)
        assert ev is not None
        self.assertEqual(ev.holder, "深圳泽曜控股有限公司")
        self.assertIsNotNone(ev.ratio_from)
        self.assertAlmostEqual(ev.ratio_from if ev.ratio_from is not None else -1.0, 0.0)
        self.assertAlmostEqual(ev.ratio_to if ev.ratio_to is not None else -1.0, 20.76)
        self.assertAlmostEqual(ev.crossed_at or 0, 5.0)
        sig_type, label, score = classify_event(ev)
        self.assertEqual(sig_type, "OPPORTUNITY")
        self.assertIn("举牌", label)
        self.assertIn("20.76%", label)
        self.assertGreaterEqual(score, 85)


class _StubClient:
    def __init__(self, notices, bodies):
        self._notices = notices
        self._bodies = bodies
        self.notice_watermark = ""
        self.notice_state: dict = {}
        self.next_notice_state: dict = {}
        self.source_dates: dict = {}
        self.completed_dates: dict = {}
        self.coverage: dict = {}
        self.text_calls: list[str] = []

    def fetch_major_notices(self, page_size: int = 60, pages: int = 1):
        return list(self._notices)

    def fetch_notice_text(self, art_code: str, max_pages: int = 2) -> str:
        self.text_calls.append(art_code)
        return self._bodies.get(art_code, "")

    def fetch_etf_snapshots(self, etf_cfgs):
        return {}

    def fetch_holder_changes(self, page_size: int = 60):
        return []

    def fetch_lhb_institution_stats(self, page_size: int = 80):
        return []

    def fetch_block_trades(self, page_size: int = 80):
        return []


def _notice(art: str, title: str, code: str = "600000", name: str = "示例股份") -> dict:
    return dict(id=art, code=code, name=name, title=title, notice_date="2026-12-03",
                published_at="2026-12-03 20:10:00 北京时间", url=f"https://example.invalid/{art}")


class AnalyzerStakeWiringTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "watchlist": {"core_stocks": [], "sector_etfs": []},
            "thresholds": {"max_stake_fetch": 6},
        }

    def test_stake_notice_becomes_structured_signal(self):
        notice = _notice("AN1", "示例股份:详式权益变动报告书", code="600000")
        client = _StubClient([notice], {"AN1": GENUINE_STAKE_TEXT})
        bundle, _seen, _snap = run_cn_analysis(client, self.cfg, set(), {}, mode="intraday")

        signals = bundle.opportunity_signals + bundle.market_news + bundle.watchlist_signals
        stake_sigs = [s for s in signals if s.source == "CN_STAKE"]
        self.assertEqual(len(stake_sigs), 1)
        sig = stake_sigs[0]
        self.assertEqual(sig.actor, "中国平安人寿保险股份有限公司")
        self.assertEqual(sig.ticker, "600000")
        self.assertIn("举牌", sig.action_label)
        self.assertIn("4.90% → 5.12%", sig.summary)
        self.assertEqual(sig.evidence["stake"]["crossed_at"], 5.0)
        self.assertIn("举牌/权益变动", client.coverage)

    def test_internal_transfer_does_not_raise_opportunity(self):
        notice = _notice("AN2", "示例股份:简式权益变动报告书(川恒集团)", code="002895", name="川恒股份")
        client = _StubClient([notice], {"AN2": INTERNAL_TRANSFER_TEXT})
        bundle, _seen, _snap = run_cn_analysis(client, self.cfg, set(), {}, mode="intraday")

        self.assertEqual(bundle.opportunity_signals, [])
        stake_sigs = [s for s in bundle.market_news if s.source == "CN_STAKE"]
        self.assertEqual(len(stake_sigs), 1)
        self.assertEqual(stake_sigs[0].signal_type, "WATCHLIST_INFO")

    def test_body_fetch_is_budget_capped(self):
        notices = [_notice(f"AN{i}", f"示例股份:简式权益变动报告书({i})") for i in range(8)]
        client = _StubClient(notices, {})
        run_cn_analysis(client, self.cfg, set(), {}, mode="intraday")
        self.assertEqual(len(client.text_calls), 6)

    def test_extraction_failure_falls_back_to_plain_notice(self):
        notice = _notice("AN3", "示例股份:简式权益变动报告书")
        client = _StubClient([notice], {"AN3": ""})
        bundle, _seen, _snap = run_cn_analysis(client, self.cfg, set(), {}, mode="intraday")
        plain = [s for s in bundle.opportunity_signals if s.source == "CN_NOTICE"]
        self.assertEqual(len(plain), 1)
        self.assertEqual(plain[0].summary, "示例股份:简式权益变动报告书")


if __name__ == "__main__":
    unittest.main()
