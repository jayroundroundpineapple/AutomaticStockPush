"""标题钩子与「AI 正文」门控的回归测试。

两件事必须锁住：
1. 标题里的「自选 N 项更新/命中」只在真命中时出现，没命中不能硬凑数字；
2. alt_body（AI 版正文）只发给 ai_analysis_enabled 的用户，未开通者拿规则版，
   且两版不会同时出现在一条消息里。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import unittest

from src.analyzer import SmartSignal
from src.saas.dispatcher import build_user_message
from src.saas.store import Subscriber

T0 = datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc)
EXP = "2027-01-01T00:00:00+00:00"


def _user(plan: str = "pro_19_9", watchlists: list[dict] | None = None, ai: bool = False) -> Subscriber:
    return Subscriber(
        id=1,
        sub_code="AP-TEST-0001",
        plan=plan,
        expires_at=EXP,
        status="active",
        channel_type="wecom",
        channel_target="https://example.com/hook",
        watchlists=watchlists or [],
        ai_analysis_enabled=ai,
    )


def _sig(ticker: str, is_watchlist: bool = False) -> SmartSignal:
    return SmartSignal(
        signal_type="RISK",
        source="SEC_FORM4",
        ticker=ticker,
        company=f"{ticker} Inc",
        actor="Khan Sabih (COO)",
        actor_tier="sec_form4_unplanned_sell",
        action_label="非计划卖出",
        source_label="SEC Form 4",
        summary="非 10b5-1 临时卖出 55,000 股。",
        event_date="2026-12-02",
        value_usd=19_594_300.0,
        is_watchlist=is_watchlist,
        score=88,
        source_id=f"{ticker}-form4",
        sec_url="",
    )


class DigestTitleTests(unittest.TestCase):
    def test_us_title_appends_hit_count(self):
        user = _user(watchlists=[{"market": "us", "symbol": "AAPL", "urgent": 1}])
        title, _ = build_user_message(
            user, "us", "daily", "📊 12-03 美股早报", [_sig("AAPL", True)], "规则正文", now=T0
        )
        self.assertEqual(title, "📊 12-03 美股早报｜自选 1 项更新")

    def test_us_title_clean_when_no_hit(self):
        user = _user(watchlists=[{"market": "us", "symbol": "AAPL", "urgent": 1}])
        title, _ = build_user_message(
            user, "us", "daily", "📊 12-03 美股早报", [_sig("MSFT")], "规则正文", now=T0
        )
        self.assertEqual(title, "📊 12-03 美股早报")

    def test_cn_title_uses_hit_word(self):
        user = _user(plan="basic_9_9", watchlists=[{"market": "cn", "symbol": "600312"}])
        title, _ = build_user_message(
            user, "cn", "daily", "📊 12-03 A股晚报", [_sig("600312", True)], "规则正文", now=T0
        )
        self.assertEqual(title, "📊 12-03 A股晚报｜自选 1 项命中")

    def test_no_watchlist_keeps_base_title(self):
        user = _user(plan="basic_9_9", watchlists=[])
        title, _ = build_user_message(user, "cn", "daily", "📊 12-03 A股晚报", [], "规则正文", now=T0)
        self.assertEqual(title, "📊 12-03 A股晚报")

    def test_weekly_title_appends_hit_count(self):
        user = _user(plan="basic_9_9", watchlists=[{"market": "cn", "symbol": "600312"}])
        title, _ = build_user_message(
            user, "cn", "weekly", "📈 11-30 ~ 12-05 A股周报", [_sig("600312", True)], "周报正文", now=T0
        )
        self.assertEqual(title, "📈 11-30 ~ 12-05 A股周报｜自选 1 项命中")


class AltBodyGateTests(unittest.TestCase):
    def _build(self, ai: bool) -> tuple[str, str]:
        user = _user(watchlists=[{"market": "us", "symbol": "AAPL", "urgent": 1}], ai=ai)
        built = build_user_message(
            user,
            "us",
            "daily",
            "📊 12-03 美股早报",
            [_sig("AAPL", True)],
            "规则正文",
            alt_body="AI 增强正文",
            now=T0,
        )
        self.assertIsNotNone(built)
        return built

    def test_without_ai_gets_rule_body(self):
        _, body = self._build(ai=False)
        self.assertIn("规则正文", body)
        self.assertNotIn("AI 增强正文", body)

    def test_with_ai_gets_alt_body(self):
        _, body = self._build(ai=True)
        self.assertIn("AI 增强正文", body)
        self.assertNotIn("规则正文", body)

    def test_empty_alt_body_never_breaks_rule_body(self):
        user = _user(watchlists=[{"market": "us", "symbol": "AAPL", "urgent": 1}], ai=True)
        _, body = build_user_message(
            user, "us", "daily", "📊 12-03 美股早报", [_sig("AAPL", True)], "规则正文", alt_body="", now=T0
        )
        self.assertIn("规则正文", body)

    def test_ai_body_does_not_leak_to_basic_cn_digest(self):
        """A 股侧同样的门控：9.9 未开通只能拿规则版。"""
        user = _user(plan="basic_9_9", watchlists=[{"market": "cn", "symbol": "600312"}], ai=False)
        _, body = build_user_message(
            user, "cn", "daily", "📊 12-03 A股晚报", [_sig("600312", True)], "规则正文",
            alt_body="AI 增强正文", now=T0,
        )
        self.assertIn("规则正文", body)
        self.assertNotIn("AI 增强正文", body)

    def test_ai_flag_is_per_user(self):
        same_watch = [{"market": "cn", "symbol": "600312"}]
        off = _user(plan="pro_19_9", watchlists=same_watch, ai=False)
        on = replace(off, ai_analysis_enabled=True)
        _, body_off = build_user_message(
            off, "cn", "daily", "📊 12-03 A股晚报", [_sig("600312", True)], "规则正文", alt_body="AI 增强正文", now=T0
        )
        _, body_on = build_user_message(
            on, "cn", "daily", "📊 12-03 A股晚报", [_sig("600312", True)], "规则正文", alt_body="AI 增强正文", now=T0
        )
        self.assertNotIn("AI 增强正文", body_off)
        self.assertIn("AI 增强正文", body_on)


if __name__ == "__main__":
    unittest.main()
