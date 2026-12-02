"""Raw facts supplied to A-share interpretations retain unit, actor and period."""
from unittest import TestCase
from unittest.mock import Mock

from src.analyzer import SmartSignal
from src.cn_analyzer import run_cn_analysis, _lhb_period
from src.cn_client import CnMarketClient


class CnEvidenceTest(TestCase):
    def test_block_seats_signed_net_and_notice_stage(self):
        client = Mock(spec=CnMarketClient)
        client.coverage = {}
        client.fetch_etf_snapshots.return_value = {}
        common = {"code": "300750", "name": "示例", "url": ""}
        client.fetch_major_notices.return_value = [
            dict(common, id=str(i), title=s, notice_date="2026-12-01") for i, s in enumerate((
                "股东减持计划预披露", "股东减持计划期限届满", "关于可能被终止上市的风险提示"))
        ]
        client.fetch_holder_changes.return_value = [
            dict(common, holder="某股东", direction="减持", shares=100,
                 est_value_cny=None, after_ratio_pct=None, change_ratio_pct=None,
                 start_date="2026-11-26", event_date="2026-11-30", notice_date="2026-12-01")
        ]
        block = dict(common, buyer="机构专用", seller="机构专用", deal_price=220.0, close_price=220.0,
                     premium_pct=0.0, amount_cny=352000000, trade_date="2026-12-01")
        client.fetch_block_trades.return_value = [
            dict(block, daily_rank=1), dict(block, daily_rank=2, buyer="证券营业部", seller="")
        ]
        client.fetch_lhb_institution_stats.return_value = [
            dict(common, trade_date="2026-11-30", reason="连续三个交易日跌幅累计", buy_seats=1, sell_seats=3,
                 buy_amt_cny=20000000, sell_amt_cny=150000000, net_buy_cny=-130000000)
        ]
        cfg = {"watchlist": {"core_stocks": [common]}}
        bundle, _, _ = run_cn_analysis(client, cfg, set(), {})
        facts = {s.source_id: s.evidence for s in bundle.watchlist_signals}
        self.assertEqual([facts[f"notice:{i}"]["stage"] for i in range(3)], ["plan", "progress", "disclosure"])
        by_source = {s.source: s.evidence for s in bundle.watchlist_signals}
        self.assertEqual(by_source["CN_HOLDER"]["stage"], "reported_change")
        self.assertEqual(by_source["CN_HOLDER"]["direction"], "减持")
        self.assertIsNone(by_source["CN_HOLDER"]["est_value_cny"])
        self.assertEqual(by_source["CN_LHB"]["period_kind"], "multi_day")
        self.assertEqual(by_source["CN_LHB"]["net_buy_cny"], -130000000)
        both, unknown = (facts[f"block:300750:2026-12-01:{i}"] for i in (1, 2))
        self.assertTrue(both["buyer_is_institution"] and both["seller_is_institution"])
        self.assertEqual((both["amount_cny"], both["premium_pct"]), (352000000, 0.0))
        self.assertFalse(unknown["buyer_is_institution"])
        self.assertIsNone(unknown["seller_is_institution"])

    def test_no_invented_period_or_legacy_fields(self):
        self.assertEqual(_lhb_period("日换手率达到20%"), "day")
        self.assertEqual(_lhb_period(""), "unknown")
        s = SmartSignal(signal_type="WATCHLIST_INFO", source="CN_BLOCK", ticker="300750", company="示例",
                        actor="机构专用", actor_tier="cn_block_inst_buy", summary="大宗成交")
        self.assertEqual(s.evidence, {})

    def test_block_trade_direction_labels_and_flat_cross_filter(self):
        client = Mock(spec=CnMarketClient)
        client.coverage = {}
        client.fetch_major_notices.return_value = []
        client.fetch_holder_changes.return_value = []
        client.fetch_lhb_institution_stats.return_value = []
        client.fetch_etf_snapshots.return_value = {}
        client.fetch_block_trades.return_value = [
            {"code": "300750", "name": "宁德时代", "trade_date": "2026-12-01", "deal_price": 220.0,
             "close_price": 220.0, "premium_pct": 0.0, "amount_cny": 352000000, "buyer": "机构专用",
             "seller": "机构专用", "daily_rank": 1, "url": ""},
            {"code": "688256", "name": "寒武纪", "trade_date": "2026-11-30", "deal_price": 1127.98,
             "close_price": 1145.0, "premium_pct": -1.49, "amount_cny": 166000000,
             "buyer": "瑞银证券上海花园石桥路", "seller": "机构专用", "daily_rank": 2, "url": ""},
            {"code": "300308", "name": "中际旭创", "trade_date": "2026-12-01", "deal_price": 150.0,
             "close_price": 150.0, "premium_pct": 0.0, "amount_cny": 90000000,
             "buyer": "机构专用", "seller": "普通证券营业部", "daily_rank": 3, "url": ""},
            {"code": "000999", "name": "测试折价", "trade_date": "2026-12-01", "deal_price": 40.0,
             "close_price": 45.0, "premium_pct": -11.11, "amount_cny": 60000000,
             "buyer": "普通证券营业部", "seller": "大股东席位", "daily_rank": 4, "url": ""},
        ]
        cfg = {
            "watchlist": {"core_stocks": [{"code": "300750"}, {"code": "688256"}, {"code": "300308"}]},
            "thresholds": {"filter_inst_flat_cross": True, "inst_flat_cross_max_abs_pct": 0.5, "min_block_discount_pct": 8.0},
        }
        bundle, _, _ = run_cn_analysis(client, cfg, set(), {})
        self.assertEqual(bundle.stats["block_inst_cross_filtered"], 1)
        by_code = {s.ticker: s for s in bundle.watchlist_signals + bundle.risk_signals}
        self.assertNotIn("300750", by_code)
        self.assertEqual(by_code["688256"].action_label, "大宗交易【中性换手】")
        self.assertIn("解读：", by_code["688256"].summary)
        self.assertEqual(by_code["300308"].action_label, "大宗交易【偏多接盘】")
        self.assertEqual(by_code["300308"].signal_type, "OPPORTUNITY")
        self.assertEqual(by_code["000999"].action_label, "大宗交易【折价出货避雷】")
        self.assertEqual(by_code["000999"].signal_type, "RISK")
