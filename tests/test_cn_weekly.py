"""A 股周报聚合 / 渲染 / 9.9 档位自选额度测试（全部离线，不依赖网络）。"""

import unittest
from datetime import date, datetime, timedelta, timezone
from dataclasses import replace

from src.cn_weekly import (
    aggregate_blocks,
    aggregate_holders,
    aggregate_lhb,
    pick_risky_notices,
    render_weekly,
    week_range,
)
from src.analyzer import SmartSignal
from src.saas.dispatcher import build_user_message
from src.saas.store import Subscriber, _validate_watchlist_quota

CST = timezone(timedelta(hours=8))


def _lhb(code, day, net, seats=2, change=1.0, reason="日涨幅偏离值达 7%"):
    return {
        "code": code,
        "name": f"{code}股份",
        "trade_date": day,
        "net_buy_cny": net,
        "buy_seats": seats if net > 0 else 0,
        "sell_seats": seats if net < 0 else 0,
        "change_pct": change,
        "reason": reason,
        "url": f"https://data.eastmoney.com/lhb/{code}",
    }


class WeekRangeTests(unittest.TestCase):
    def test_friday_returns_this_week(self):
        start, end = week_range(datetime(2026, 12, 4, 18, 0, tzinfo=CST))  # 周五
        self.assertEqual(start, date(2026, 11, 30))
        self.assertEqual(end, date(2026, 12, 4))

    def test_saturday_looks_back_to_friday(self):
        start, end = week_range(datetime(2026, 12, 5, 9, 0, tzinfo=CST))  # 周六
        self.assertEqual(end, date(2026, 12, 4))
        self.assertEqual(start, date(2026, 11, 30))

    def test_monday_is_single_day(self):
        start, end = week_range(datetime(2026, 11, 30, 17, 45, tzinfo=CST))  # 周一
        self.assertEqual(start, date(2026, 11, 30))
        self.assertEqual(end, date(2026, 11, 30))


class AggregateTests(unittest.TestCase):
    def setUp(self):
        self.start = date(2026, 11, 30)
        self.end = date(2026, 12, 4)

    def test_lhb_merges_multi_day_and_filters_window(self):
        rows = [
            _lhb("600312", "2026-11-30", 80_000_000),
            _lhb("600312", "2026-12-02", 100_000_000, seats=3),
            _lhb("603893", "2026-12-03", -120_000_000),
            _lhb("000001", "2026-11-20", 500_000_000),  # 上周，必须剔除
        ]
        out = aggregate_lhb(rows, self.start, self.end)
        self.assertEqual(set(out), {"600312", "603893"})
        self.assertAlmostEqual(out["600312"]["net"], 180_000_000)
        self.assertEqual(out["600312"]["times"], 2)
        self.assertEqual(out["600312"]["last_date"], "2026-12-02")
        self.assertEqual(out["600312"]["seats"], 3)
        self.assertLess(out["603893"]["net"], 0)

    def test_holders_grouped_by_direction(self):
        rows = [
            {"code": "600312", "name": "国投中鲁", "direction": "增持", "est_value_cny": 60_000_000,
             "event_date": "2026-12-01", "holder": "国投集团", "url": ""},
            {"code": "600312", "name": "国投中鲁", "direction": "增持", "est_value_cny": 40_000_000,
             "event_date": "2026-12-03", "holder": "国投集团", "url": ""},
            {"code": "603893", "name": "瑞芯微", "direction": "减持", "est_value_cny": 500_000_000,
             "event_date": "2026-12-04", "holder": "某创投", "url": ""},
        ]
        out = aggregate_holders(rows, self.start, self.end)
        self.assertAlmostEqual(out[("600312", "增持")]["value"], 100_000_000)
        self.assertEqual(out[("600312", "增持")]["times"], 2)
        self.assertEqual(out[("600312", "增持")]["holders"], ["国投集团"])
        self.assertIn(("603893", "减持"), out)

    def test_blocks_keep_worst_discount(self):
        rows = [
            {"code": "603893", "name": "瑞芯微", "trade_date": "2026-12-02", "amount_cny": 200_000_000,
             "premium_pct": -5.0, "buyer": "A", "seller": "B", "url": ""},
            {"code": "603893", "name": "瑞芯微", "trade_date": "2026-12-04", "amount_cny": 300_000_000,
             "premium_pct": -9.5, "buyer": "C", "seller": "D", "url": ""},
            {"code": "600312", "name": "国投中鲁", "trade_date": "2026-12-04", "amount_cny": 30_000_000,
             "premium_pct": None, "buyer": "", "seller": "", "url": ""},  # 金额不可核对，忽略
        ]
        out = aggregate_blocks(rows, self.start, self.end)
        self.assertEqual(set(out), {"603893"})
        self.assertAlmostEqual(out["603893"]["amount"], 500_000_000)
        self.assertAlmostEqual(out["603893"]["worst_premium"], -9.5)
        self.assertEqual(out["603893"]["times"], 2)

    def test_risky_notices_dedupe_and_filter(self):
        rows = [
            {"code": "000001", "name": "平安银行", "title": "关于收到立案告知书的公告", "notice_date": "2026-12-01"},
            {"code": "000001", "name": "平安银行", "title": "关于收到立案告知书的进展公告", "notice_date": "2026-12-02"},
            {"code": "600312", "name": "国投中鲁", "title": "关于回购注销部分限制性股票的公告", "notice_date": "2026-12-02"},
            {"code": "603893", "name": "瑞芯微", "title": "关于退市风险警示的公告", "notice_date": "2026-11-10"},
        ]
        out = pick_risky_notices(rows, self.start, self.end)
        self.assertEqual([r["code"] for r in out], ["000001"])  # 同票去重 + 窗口过滤 + 只留硬风险


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.start = date(2026, 11, 30)
        self.end = date(2026, 12, 4)
        self.lhb = {
            "600312": {"code": "600312", "name": "国投中鲁", "net": 180_000_000.0, "times": 2,
                       "last_date": "2026-12-04", "last_change": 3.2, "reasons": ["日涨幅偏离值达 7%"],
                       "url": "", "seats": 3},
            "603893": {"code": "603893", "name": "瑞芯微", "net": -120_000_000.0, "times": 1,
                       "last_date": "2026-12-03", "last_change": -4.1, "reasons": ["日跌幅偏离值达 7%"],
                       "url": "", "seats": 2},
        }
        self.holders = {
            ("600312", "增持"): {"code": "600312", "name": "国投中鲁", "direction": "增持", "value": 100_000_000.0,
                              "times": 2, "holders": ["国投集团"], "last_date": "2026-12-03", "url": ""},
            ("603893", "减持"): {"code": "603893", "name": "瑞芯微", "direction": "减持", "value": 500_000_000.0,
                              "times": 1, "holders": ["某创投"], "last_date": "2026-12-04", "url": ""},
        }
        self.blocks = {
            "603893": {"code": "603893", "name": "瑞芯微", "amount": 300_000_000.0, "worst_premium": -9.5,
                       "times": 2, "last_date": "2026-12-04", "url": "", "buyer": "C", "seller": "D"},
        }
        self.risky = [{"code": "000001", "name": "平安银行", "title": "关于收到立案告知书的公告",
                       "notice_date": "2026-12-02", "url": ""}]

    def test_full_report_contains_all_sections(self):
        md = render_weekly(
            start=self.start, end=self.end, lhb=self.lhb, holders=self.holders, blocks=self.blocks,
            risky=self.risky, coverage={"RPT_ORGANIZATION_TRADE_DETAILS": "312 条"},
            scanned={"lhb": 312, "block": 88, "holder": 96, "notice": 540},
        )
        for key in ("本周资金面", "机构净买入 Top 5", "机构净卖出 Top 3", "大宗折价出货 Top 3",
                    "本周大股东动作", "本周风险公告", "下周关注", "覆盖说明"):
            self.assertIn(key, md)
        self.assertIn("600312 国投中鲁", md)
        self.assertIn("1.80 亿元", md)
        self.assertIn("机构连续净买入", md)
        self.assertIn("折价大宗 + 股东减持同时出现", md)

    def test_small_discount_block_is_noise(self):
        blocks = dict(self.blocks)
        blocks["920171"] = {"code": "920171", "name": "志晟信息", "amount": 16_630_000.0, "worst_premium": -31.76,
                            "times": 3, "last_date": "2026-12-04", "url": "", "buyer": "", "seller": ""}
        md = render_weekly(
            start=self.start, end=self.end, lhb=self.lhb, holders=self.holders, blocks=blocks,
            risky=[], coverage={}, scanned={},
        )
        # 成交 1663 万的 -31% 折价不进 Top3（金额太小，属噪音）
        self.assertNotIn("920171", md.split("## 五")[0])

    def test_holder_without_price_shows_undisclosed(self):
        holders = dict(self.holders)
        holders[("603215", "减持")] = {"code": "603215", "name": "比依股份", "direction": "减持", "value": 0.0,
                                   "times": 1, "holders": ["比依集团"], "last_date": "2026-12-04", "url": ""}
        md = render_weekly(
            start=self.start, end=self.end, lhb=self.lhb, holders=holders, blocks=self.blocks,
            risky=[], coverage={}, scanned={},
        )
        self.assertIn("金额未披露", md)
        self.assertNotIn("减持 **0 元**", md)

    def test_empty_week_still_renders(self):
        md = render_weekly(
            start=self.start, end=self.end, lhb={}, holders={}, blocks={}, risky=[],
            coverage={}, scanned={},
        )
        self.assertIn("本周未出现达到阈值的机构席位", md)
        self.assertIn("本周没有形成连续性的资金主线", md)
        # 空白周也要给出结论，不能只剩标题
        self.assertGreater(len(md.splitlines()), 12)


class BasicPlanWatchlistTests(unittest.TestCase):
    def test_basic_allows_three_cn_symbols(self):
        rows = _validate_watchlist_quota(
            "basic_9_9",
            [
                {"market": "cn", "symbol": "600312", "name": "国投中鲁"},
                {"market": "cn", "symbol": "603893", "name": "瑞芯微"},
                {"market": "cn", "symbol": "000001", "name": "平安银行"},
            ],
        )
        self.assertEqual(len(rows), 3)

    def test_basic_rejects_fourth_symbol(self):
        with self.assertRaises(ValueError) as ctx:
            _validate_watchlist_quota(
                "basic_9_9",
                [{"market": "cn", "symbol": f"60000{i}"} for i in range(1, 5)],
            )
        self.assertIn("最多收藏 3 只", str(ctx.exception))

    def test_basic_rejects_us_symbol(self):
        with self.assertRaises(ValueError) as ctx:
            _validate_watchlist_quota("basic_9_9", [{"market": "us", "symbol": "NVDA"}])
        self.assertIn("仅支持 A 股自选", str(ctx.exception))

    def test_pro_still_allows_us(self):
        rows = _validate_watchlist_quota("pro_19_9", [{"market": "us", "symbol": "NVDA"}])
        self.assertEqual(rows[0]["symbol"], "NVDA")


class WeeklyDispatchTests(unittest.TestCase):
    def _user(self, plan="basic_9_9", watchlists=None):
        return Subscriber(
            id=1,
            sub_code="AP-TEST-0001",
            plan=plan,
            expires_at="2027-01-01T00:00:00+00:00",
            status="active",
            channel_type="wecom",
            channel_target="https://example.com/hook",
            watchlists=watchlists or [],
        )

    def _sig(self):
        return SmartSignal(
            signal_type="OPPORTUNITY", source="CN_LHB", ticker="600312", company="国投中鲁",
            actor="机构席位（一周上榜 2 次）", actor_tier="cn_lhb_period", action_label="本周机构净买入",
            source_label="龙虎榜", summary="本周累计净买入 1.80 亿元，上榜 2 次。",
            event_date="11-30~12-04", value_usd=1.8e8, is_watchlist=True, score=92,
            source_id="weekly:lhb:600312", sec_url="",
        )

    def test_basic_user_gets_weekly_with_personal_hit(self):
        user = self._user(watchlists=[{"market": "cn", "symbol": "600312", "name": "国投中鲁", "urgent": 0}])
        out = build_user_message(
            user, "cn", "weekly", "📈 A股聪明钱周报", [self._sig()], "正文",
            now=datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
        )
        self.assertIsNotNone(out)
        title, body = out
        self.assertIn("周报", title)
        self.assertIn("我的自选关注", body)
        self.assertIn("600312", body)

    def test_basic_user_without_watchlist_gets_hint(self):
        out = build_user_message(
            self._user(), "cn", "weekly", "📈 A股聪明钱周报", [], "正文",
            now=datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
        )
        self.assertIn("3 只 A 股自选", out[1])

    def test_basic_user_never_gets_us_weekly(self):
        self.assertIsNone(
            build_user_message(
                self._user(plan="basic_9_9"), "us", "weekly", "美股周报", [self._sig()], "正文",
                now=datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
            )
        )

    def test_pro_user_gets_weekly_too(self):
        user = self._user(plan="pro_19_9", watchlists=[{"market": "cn", "symbol": "600312", "urgent": 1}])
        out = build_user_message(
            user, "cn", "weekly", "📈 A股聪明钱周报", [self._sig()], "正文",
            now=datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
        )
        self.assertIsNotNone(out)


if __name__ == "__main__":
    unittest.main()
