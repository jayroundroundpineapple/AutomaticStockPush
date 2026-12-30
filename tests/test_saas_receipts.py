"""Offline tests for quiet receipts（无事回执）: gating, content, idempotency."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.notifier import Receipt
from src.saas.receipts import (
    build_quiet_receipt,
    dispatch_quiet_receipts,
    in_policy_night_receipt_window,
    in_policy_receipt_window,
    in_receipt_window,
    session_close_cst,
)
from src.saas.store import SqliteSaasStore, _iso

TEST_KEY = "test-saas-secret-key-2026"
CST = timezone(timedelta(hours=8))


def _store(tmp: str) -> SqliteSaasStore:
    return SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)


def _pro_user(store: SqliteSaasStore, now: datetime, watchlists=None, policy: bool = True, channel: bool = True):
    code = store.generate_codes("pro_19_9", 30, 1, now=now)[0]
    user = store.redeem_code(code, now=now)
    user = store.set_watchlist(
        user.sub_code,
        watchlists
        if watchlists is not None
        else [
            {"market": "cn", "symbol": "600312", "urgent": False},
            {"market": "us", "symbol": "NVDA", "urgent": True},
        ],
        now=now,
    )
    if channel:
        user = store.bind_channel(user.sub_code, "wecom", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test", now=now)
    if policy:
        user = store.set_policy_alert_enabled(user.sub_code, True, now=now)
    return user


class QuietReceiptTests(unittest.TestCase):
    def test_session_close_and_window(self):
        # 2026-12-03 is a Thursday
        thu_1505 = datetime(2026, 12, 3, 15, 5, tzinfo=CST)
        close = session_close_cst("cn", thu_1505)
        self.assertEqual((close.hour, close.minute), (15, 0))
        self.assertEqual(close.date(), thu_1505.date())
        self.assertTrue(in_receipt_window("cn", thu_1505))
        self.assertFalse(in_receipt_window("cn", datetime(2026, 12, 3, 14, 40, tzinfo=CST)))
        self.assertFalse(in_receipt_window("cn", datetime(2026, 12, 3, 18, 30, tzinfo=CST)))

        # 周六回执窗口应回退到周五收盘，且周六早上不属于任何窗口
        sat = datetime(2026, 12, 5, 9, 0, tzinfo=CST)
        self.assertEqual(session_close_cst("cn", sat).weekday(), 4)
        self.assertFalse(in_receipt_window("cn", sat))

        # 美股：美东 16:00 收盘 → CST 05:00（冬令时）
        us_close = session_close_cst("us", datetime(2026, 12, 3, 5, 20, tzinfo=CST))
        self.assertIsNotNone(us_close)
        self.assertTrue(in_receipt_window("us", datetime(2026, 12, 3, 5, 20, tzinfo=CST)))
        self.assertFalse(in_receipt_window("us", datetime(2026, 12, 3, 9, 17, tzinfo=CST)))

    def test_policy_receipt_window(self):
        self.assertTrue(in_policy_receipt_window(datetime(2026, 12, 3, 15, 45, tzinfo=CST)))
        self.assertFalse(in_policy_receipt_window(datetime(2026, 12, 3, 15, 10, tzinfo=CST)))
        self.assertFalse(in_policy_receipt_window(datetime(2026, 12, 5, 15, 45, tzinfo=CST)))  # Saturday

    def test_content_asserts_quiet_only_with_verified_evidence(self):
        t0 = datetime(2026, 12, 3, 15, 10, tzinfo=CST)
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            user = _pro_user(store, t0)
            title, body = build_quiet_receipt(user, "close_cn", now=t0)
            self.assertIn("A股收盘回执", title)
            self.assertIn("600312", body)
            self.assertIn("目前无法确认", body)
            self.assertIn("扫描覆盖待核验", title)

            # 美股自选只有 NVDA → 美股回执命中该自选，A 股回执不含它
            us_title, us_body = build_quiet_receipt(user, "close_us", now=t0)
            self.assertIn("美股收盘回执", us_title)
            self.assertIn("NVDA", us_body)
            self.assertNotIn("600312", us_body)

            p_title, p_body = build_quiet_receipt(user, "policy_day", now=t0,evidence="quiet")
            self.assertIn("日间无一级政策", p_title)
            self.assertIn("没有匹配到提醒条件", p_body)

            no_watch = _pro_user(store, t0, watchlists=[])
            self.assertIsNone(build_quiet_receipt(no_watch, "close_cn", now=t0))

    def test_policy_receipt_respects_flag(self):
        t0 = datetime(2026, 12, 3, 15, 40, tzinfo=CST)
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            off = _pro_user(store, t0, policy=False)
            self.assertIsNone(build_quiet_receipt(off, "policy_day", now=t0))

    def test_dispatch_skips_users_already_notified_and_is_idempotent(self):
        t0 = datetime(2026, 12, 3, 15, 10, tzinfo=CST)
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            silent = _pro_user(store, t0)  # 什么都没收到
            notified = _pro_user(store, t0)  # 今天已收到真实盘中信号

            store.claim_delivery_lock(notified.id, "cn:intraday:2026-12-03", "cn", "sig:abc", now=t0)
            store.update_delivery_status(notified.id, "cn:intraday:2026-12-03", "cn", "sig:abc", "accepted", "0", now=t0)

            sent: list[tuple[int, str]] = []

            def fake_send(target, title, body, market):
                sent.append((1, title))
                return Receipt(status="accepted", code="200")

            with patch("src.saas.receipts.send_fragment", side_effect=fake_send):
                stats = dispatch_quiet_receipts(store, "close_cn", now=t0)
                self.assertEqual(stats["sent_parts"], 1)
                self.assertGreaterEqual(stats["skipped_quiet"], 1)
                self.assertEqual(len(sent), 1)

                # 第二次触发（cron 重试）不得重复发送
                again = dispatch_quiet_receipts(store, "close_cn", now=t0)
                self.assertEqual(again["sent_parts"], 0)
                self.assertEqual(again["skipped_locked"], 1)
                self.assertEqual(len(sent), 1)

            # 回执本身不应被当成「已收到真实消息」
            self.assertFalse(
                store.has_delivery_since(
                    silent.id, "cn", _iso(t0.replace(hour=0, minute=0, second=0, microsecond=0)), batch_not_like="*:receipt*"
                )
            )
            self.assertTrue(store.has_delivery_since(notified.id, "cn", _iso(t0.replace(hour=0, minute=0, second=0, microsecond=0))))

    def test_policy_night_receipt_once_per_window(self):
        # 晚间 18:00-21:30 有七个检查点，但「没有新政策」只在 21:40 后发一次
        self.assertTrue(in_policy_night_receipt_window(datetime(2026, 12, 3, 21, 45, tzinfo=CST)))
        self.assertFalse(in_policy_night_receipt_window(datetime(2026, 12, 3, 19, 0, tzinfo=CST)))

        t0 = datetime(2026, 12, 3, 21, 45, tzinfo=CST)
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            morning_policy = _pro_user(store, t0)  # 早间收到过政策快讯，晚间仍应收到夜间回执
            evening_policy = _pro_user(store, t0)  # 晚间已收到政策，不应再说「今晚无政策」

            for user, when, batch in (
                (morning_policy, t0.replace(hour=10), "policy:evt-morning"),
                (evening_policy, t0.replace(hour=19, minute=5), "policy:evt-evening"),
            ):
                store.claim_delivery_lock(user.id, batch, "cn", "p:1", now=when)
                store.update_delivery_status(user.id, batch, "cn", "p:1", "accepted", "0", now=when)

            sent: list[str] = []

            def fake_send(target, title, body, market):
                sent.append(title)
                return Receipt(status="accepted", code="0")

            with patch("src.saas.receipts.send_fragment", side_effect=fake_send):
                stats = dispatch_quiet_receipts(store, "policy_night", now=t0)
                self.assertEqual(stats["sent_parts"], 1)
                self.assertEqual(len(sent), 1)
                self.assertIn("扫描覆盖待核验", sent[0])

                # 重复触发（22:10 重试）不得再发
                again = dispatch_quiet_receipts(store, "policy_night", now=t0.replace(minute=50))
                self.assertEqual(again["sent_parts"], 0)

            title, body = build_quiet_receipt(morning_policy, "policy_night", now=t0)
            self.assertIn("18:00–21:30", body)
            self.assertIn("目前无法确认", body)

    def test_no_channel_counts(self):
        t0 = datetime(2026, 12, 3, 15, 10, tzinfo=CST)
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            _pro_user(store, t0, channel=False)
            stats = dispatch_quiet_receipts(store, "close_cn", now=t0)
            self.assertEqual(stats["no_channel"], 1)
            self.assertEqual(stats["sent_parts"], 0)


if __name__ == "__main__":
    unittest.main()
