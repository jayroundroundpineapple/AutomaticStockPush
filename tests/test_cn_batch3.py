"""Unit tests for Batch 3: A-share exec changes, LHB top-5 seats, and hour/day time precision."""

from __future__ import annotations

import unittest

from src.ai_brief import build_cn_fact_pack, json_allowed_times, validate_ai_text
from src.cn_analyzer import run_cn_analysis
from src.cn_client import CnMarketClient
from src.cn_summarizer import render_cn_fallback_markdown


class CnBatch3Tests(unittest.TestCase):
    def test_executive_hold_details_parse_noise_filter_and_multi_exec_consensus(self):
        client = CnMarketClient(endpoints={"datacenter_api": "https://dc.example/api"}, min_interval_sec=0)

        def fake_dc(report_name, columns, sort_cols, sort_types, page_size):
            if report_name != "RPT_EXECUTIVE_HOLD_DETAILS":
                return []
            return [
                {
                    "SECURITY_CODE": "600519",
                    "SECURITY_NAME": "贵州茅台",
                    "CHANGE_DATE": "2026-12-03 00:00:00",
                    "DSE_PERSON_NAME": "张高管",
                    "POSITION_NAME": "董事",
                    "PERSON_DSE_RELATION": "本人",
                    "CHANGE_SHARES": 20000,
                    "AVERAGE_PRICE": 1500.0,
                    "CHANGE_AMOUNT": 30_000_000.0,
                    "CHANGE_RATIO": 0.0016,
                    "END_HOLD_NUM": 50000,
                    "CHANGE_REASON": "竞价交易",
                },
                {
                    "SECURITY_CODE": "600519",
                    "SECURITY_NAME": "贵州茅台",
                    "CHANGE_DATE": "2026-12-03 00:00:00",
                    "DSE_PERSON_NAME": "李高管",
                    "POSITION_NAME": "副总经理",
                    "PERSON_DSE_RELATION": "本人",
                    "CHANGE_SHARES": 5000,
                    "AVERAGE_PRICE": 1500.0,
                    "CHANGE_AMOUNT": 7_500_000.0,
                    "CHANGE_RATIO": 0.0004,
                    "END_HOLD_NUM": 15000,
                    "CHANGE_REASON": "竞价交易",
                },
                {
                    "SECURITY_CODE": "002475",
                    "SECURITY_NAME": "立讯精密",
                    "CHANGE_DATE": "2026-12-03 00:00:00",
                    "DSE_PERSON_NAME": "钱继文",
                    "POSITION_NAME": "副总经理",
                    "PERSON_DSE_RELATION": "本人",
                    "CHANGE_SHARES": 100000,
                    "AVERAGE_PRICE": 29.31,
                    "CHANGE_AMOUNT": 2_931_000.0,
                    "CHANGE_RATIO": 0.0014,
                    "END_HOLD_NUM": 200000,
                    "CHANGE_REASON": "股权激励",
                },
            ]

        client._datacenter_get = fake_dc  # type: ignore[method-assign]
        client.fetch_major_notices = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_etf_snapshots = lambda *args, **kwargs: {}  # type: ignore[method-assign]

        cfg = {
            "watchlist": {"core_stocks": [{"code": "600519", "name": "贵州茅台"}]},
            "thresholds": {"min_exec_increase_cny": 500_000, "min_exec_decrease_cny": 5_000_000},
        }
        bundle, _, _ = run_cn_analysis(client, cfg, set(), {}, mode="daily")
        exec_sigs = [s for s in bundle.watchlist_signals if s.source == "CN_EXEC_HOLDER"]
        self.assertEqual(len(exec_sigs), 2)
        self.assertEqual(exec_sigs[0].signal_type, "CONSENSUS")
        self.assertIn("已有 2 位董监高买入", exec_sigs[0].summary)
        # 股权激励被排除
        self.assertFalse(any(s.ticker == "002475" for s in bundle.opportunity_signals + bundle.watchlist_signals))

        md = render_cn_fallback_markdown(bundle)
        self.assertIn("增持日期 2026-12-03（精确到日，盘中具体成交时刻未披露）", md)

    def test_holder_eitime_surfaces_hour_level_disclosure_and_whitelists_minute(self):
        client = CnMarketClient(endpoints={"datacenter_api": "https://dc.example/api"}, min_interval_sec=0)
        client.fetch_major_notices = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_executive_changes = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_lhb_institution_stats = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_lhb_seat_details = lambda **kwargs: {}  # type: ignore[method-assign]
        client.fetch_block_trades = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_etf_snapshots = lambda *args, **kwargs: {}  # type: ignore[method-assign]
        client._datacenter_get = lambda *args, **kwargs: [  # type: ignore[method-assign]
            {
                "SECURITY_CODE": "000777",
                "SECURITY_NAME_ABBR": "中核科技",
                "HOLDER_NAME": "中国核电工程有限公司",
                "DIRECTION": "增持",
                "CHANGE_NUM": 122.37,
                "AFTER_CHANGE_RATE": 0.32,
                "HOLD_RATIO": 9.99,
                "TRADE_AVERAGE_PRICE": 14.0,
                "START_DATE": "2026-12-03 00:00:00",
                "END_DATE": "2026-12-03 00:00:00",
                "NOTICE_DATE": "2026-12-04 00:00:00",
                "EITIME": "2026-12-03 16:51:41",
                "MARKET": "二级市场",
            }
        ]

        cfg = {"watchlist": {"core_stocks": [{"code": "000777", "name": "中核科技"}]}}
        bundle, _, _ = run_cn_analysis(client, cfg, set(), {}, mode="daily")
        sig = bundle.watchlist_signals[0]
        self.assertEqual(sig.filing_at, "2026-12-03 16:51:41 北京时间")

        md = render_cn_fallback_markdown(bundle)
        self.assertIn("买入日期 2026-12-03", md)
        self.assertIn("数据披露 2026-12-03 16:51:41 北京时间", md)

        pack = build_cn_fact_pack(bundle)
        allowed_times = json_allowed_times(pack)
        self.assertIn("16:51:41", allowed_times)
        self.assertIn("16:51", allowed_times)
        self.assertTrue(validate_ai_text("中核科技于 2026-12-03 增持（16:51 披露）", set(["2026", "12", "03", "16", "51"]), allowed_times))
        self.assertFalse(validate_ai_text("中核科技于 09:58 买入", set(["09", "58"]), allowed_times))

    def test_lhb_top5_seats_enrich_institution_and_surface_northbound(self):
        client = CnMarketClient(endpoints={"datacenter_api": "https://dc.example/api"}, min_interval_sec=0)
        client.fetch_major_notices = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_holder_changes = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_executive_changes = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_block_trades = lambda **kwargs: []  # type: ignore[method-assign]
        client.fetch_etf_snapshots = lambda *args, **kwargs: {}  # type: ignore[method-assign]

        def fake_dc(report_name, columns, sort_cols, sort_types, page_size):
            if report_name == "RPT_ORGANIZATION_TRADE_DETAILS":
                return [
                    {
                        "SECURITY_CODE": "688146",
                        "SECURITY_NAME_ABBR": "中石科技",
                        "TRADE_DATE": "2026-12-03 00:00:00",
                        "CLOSE_PRICE": 50.0,
                        "CHANGE_RATE": 12.0,
                        "BUY_TIMES": 2,
                        "SELL_TIMES": 0,
                        "BUY_AMT": 80_000_000,
                        "SELL_AMT": 0,
                        "NET_BUY_AMT": 80_000_000,
                        "EXPLANATION": "日涨幅偏离",
                    }
                ]
            if report_name == "RPT_BILLBOARD_DAILYDETAILSBUY":
                return [
                    # 688146 机构 + 北向共振
                    {
                        "SECURITY_CODE": "688146",
                        "TRADE_DATE": "2026-12-03 00:00:00",
                        "OPERATEDEPT_NAME": "机构专用",
                        "BUY": 80_000_000,
                        "SELL": 0,
                        "NET": 80_000_000,
                        "EXPLANATION": "日涨幅偏离",
                        "CHANGE_RATE": 12.0,
                    },
                    {
                        "SECURITY_CODE": "688146",
                        "TRADE_DATE": "2026-12-03 00:00:00",
                        "OPERATEDEPT_NAME": "沪股通专用",
                        "BUY": 45_000_000,
                        "SELL": 5_000_000,
                        "NET": 40_000_000,
                        "EXPLANATION": "日涨幅偏离",
                        "CHANGE_RATE": 12.0,
                    },
                    # 000034 无机构专席，纯北向席位净买
                    {
                        "SECURITY_CODE": "000034",
                        "TRADE_DATE": "2026-12-03 00:00:00",
                        "OPERATEDEPT_NAME": "深股通专用",
                        "BUY": 60_000_000,
                        "SELL": 10_000_000,
                        "NET": 50_000_000,
                        "EXPLANATION": "日换手率达到20%",
                        "CHANGE_RATE": 10.0,
                    },
                ]
            if report_name == "RPT_BILLBOARD_DAILYDETAILSSELL":
                return [
                    {
                        "SECURITY_CODE": "000034",
                        "TRADE_DATE": "2026-12-03 00:00:00",
                        "OPERATEDEPT_NAME": "东方财富证券拉萨东环路第一营业部",
                        "BUY": 2_000_000,
                        "SELL": 20_000_000,
                        "NET": -18_000_000,
                        "EXPLANATION": "日换手率达到20%",
                    }
                ]
            if report_name == "RPT_DAILYBILLBOARD_DETAILSNEW":
                return [
                    {"SECURITY_CODE": "000034", "SECURITY_NAME_ABBR": "神州数码", "TRADE_DATE": "2026-12-03 00:00:00"}
                ]
            return []

        client._datacenter_get = fake_dc  # type: ignore[method-assign]
        cfg = {"watchlist": {"core_stocks": []}, "thresholds": {"min_lhb_northbound_cny": 30_000_000}}
        bundle, _, _ = run_cn_analysis(client, cfg, set(), {}, mode="daily")

        cons = [s for s in bundle.non_watchlist_consensus if s.ticker == "688146"]
        self.assertEqual(len(cons), 1)
        self.assertEqual(cons[0].evidence["seat_mix"], "机构+北向共振买")
        self.assertIn("机构+北向共振买", cons[0].summary)

        nb_sigs = [s for s in bundle.opportunity_signals if s.ticker == "000034"]
        self.assertEqual(len(nb_sigs), 1)
        self.assertEqual(nb_sigs[0].company, "神州数码")
        self.assertEqual(nb_sigs[0].action_label, "北向席位净买入")


if __name__ == "__main__":
    unittest.main()
