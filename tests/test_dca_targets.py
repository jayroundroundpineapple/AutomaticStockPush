"""按指数勾选「回撤加仓提醒」的单元测试：目录解析、双档位权限、逐用户渲染过滤。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from src.dca_monitor import EtfDcaMetrics, WindowDrawdown
from src.saas.dispatcher import build_user_message, build_user_messages
from src.saas.store import (
    DCA_TARGET_NONE,
    SqliteSaasStore,
    Subscriber,
    resolve_dca_targets,
    serialize_dca_targets,
)

TEST_KEY = "test-saas-secret-key-2026"
CN_ALL = ["sh000510", "sh000300", "sz399006", "sh000688"]


def _metric(ticker: str, market: str, triggered: bool) -> EtfDcaMetrics:
    window = WindowDrawdown(label="3个月", peak_price=100.0, peak_date="2026-08-27", drawdown_pct=-9.5)
    return EtfDcaMetrics(
        ticker=ticker,
        display_ticker=ticker,
        name=f"{ticker} 指数",
        market=market,
        unit="点" if market == "CN" else "$",
        trigger_anchor="3m",
        role="测试标的",
        latest_date="2026-12-02",
        latest_price=100.0,
        day_change_pct=-0.5,
        windows={"1m": window, "3m": window, "6m": window, "1y": window, "ath": window},
        ma120=100.0,
        ma120_diff_pct=-3.0,
        ma200=100.0,
        ma200_diff_pct=-4.0,
        ma200_cross="",
        rsi14=45.0,
        current_level=3,
        multiplier="3.0x",
        level_label="深幅回撤",
        triggered_new_level=triggered,
        trigger_reasons=["回撤进入新档：第 2 档 → 第 3 档"] if triggered else [],
        sample_count=300,
    )


def _user(plan: str, dca_targets: str = "", us_dca: bool = False) -> Subscriber:
    return Subscriber(
        id=1,
        sub_code="AP-TEST-0001",
        plan=plan,
        expires_at="2099-01-01T00:00:00+00:00",
        channel_type="pushplus",
        channel_target="tok",
        status="active",
        watchlists=[],
        us_dca_enabled=us_dca,
        dca_targets=dca_targets,
    )


class DcaTargetResolutionTests(unittest.TestCase):
    def test_default_is_all_cn_for_both_plans(self):
        for plan in ("basic_9_9", "pro_19_9"):
            self.assertEqual(resolve_dca_targets("", plan, False), CN_ALL)

    def test_legacy_us_switch_only_opens_us_for_pro(self):
        self.assertEqual(resolve_dca_targets("", "pro_19_9", True), ["QQQ", "VOO"] + CN_ALL)
        self.assertEqual(resolve_dca_targets("", "basic_9_9", True), CN_ALL)

    def test_explicit_picks_and_none_sentinel(self):
        self.assertEqual(resolve_dca_targets("sh000300,QQQ", "pro_19_9"), ["QQQ", "sh000300"])
        # 9.9 勾了美股也会被目录权限过滤掉
        self.assertEqual(resolve_dca_targets("sh000300,QQQ", "basic_9_9"), ["sh000300"])
        self.assertEqual(resolve_dca_targets(DCA_TARGET_NONE, "pro_19_9"), [])

    def test_serialize_keeps_catalog_order_and_none(self):
        self.assertEqual(serialize_dca_targets([]), "none")
        self.assertEqual(serialize_dca_targets(["sh000300", "QQQ", "VOO"]), "QQQ,VOO,sh000300")
        self.assertEqual(serialize_dca_targets(["unknown"]), "none")


class DcaTargetStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SqliteSaasStore(Path(self._tmp.name) / "saas.db", secret_key=TEST_KEY)
        t0 = datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)
        pro_code = self.store.generate_codes("pro_19_9", days=30, count=1, now=t0)[0]
        basic_code = self.store.generate_codes("basic_9_9", days=30, count=1, now=t0)[0]
        self.pro = self.store.redeem_code(pro_code, now=t0)
        self.basic = self.store.redeem_code(basic_code, now=t0)

    def test_pro_can_pick_us_and_cn_indices(self):
        updated = self.store.set_dca_targets(self.pro.sub_code, ["QQQ", "sh000688"])
        self.assertEqual(updated.dca_targets, "QQQ,sh000688")
        self.assertEqual(updated.dca_selected(), ["QQQ", "sh000688"])
        self.assertTrue(updated.us_dca_enabled)

    def test_unchecking_everything_sticks(self):
        updated = self.store.set_dca_targets(self.pro.sub_code, [])
        self.assertEqual(updated.dca_targets, "none")
        self.assertEqual(updated.dca_selected(), [])
        self.assertFalse(updated.us_dca_enabled)

    def test_basic_plan_cannot_gain_us_indices(self):
        updated = self.store.set_dca_targets(self.basic.sub_code, ["QQQ", "VOO", "sh000300"])
        self.assertEqual(updated.dca_selected(), ["sh000300"])
        self.assertFalse(updated.us_dca_enabled)

    def test_list_users_exposes_selection(self):
        self.store.set_dca_targets(self.pro.sub_code, ["VOO"])
        row = next(r for r in self.store.list_users() if r["sub_code"] == self.pro.sub_code)
        self.assertEqual(row["dca_selected"], ["VOO"])


class DcaDispatchFilterTests(unittest.TestCase):
    def _payload(self, session: str = "cn") -> dict:
        return {
            "metrics": [
                _metric("QQQ", "US", True),
                _metric("sh000300", "CN", True),
                _metric("sz399006", "CN", True),
            ],
            "day": "2026-12-03",
            "session": session,
        }

    def test_only_selected_indices_render(self):
        user = _user("pro_19_9", dca_targets="sh000300")
        built = build_user_message(
            user=user,
            market="dca",
            mode="trigger",
            base_title="兜底标题",
            signals=[],
            public_body="",
            dca_payload=self._payload("cn"),
        )
        self.assertIsNotNone(built)
        title, body = built
        self.assertIn("sh000300", body)
        self.assertNotIn("sz399006", body)
        self.assertNotIn("QQQ", body)
        self.assertTrue(title.startswith("🚨 12-03 A股回撤加仓｜"))
        self.assertIn("引擎：规则", body)
        self.assertIn("本简报基于公开数据自动整理", body)

    def test_basic_plan_never_gets_us_session_digest(self):
        user = _user("basic_9_9", dca_targets="QQQ,sh000300")
        built = build_user_message(
            user=user,
            market="dca",
            mode="trigger",
            base_title="兜底标题",
            signals=[],
            public_body="",
            dca_payload=self._payload("us"),
        )
        self.assertIsNone(built)

    def test_no_trigger_on_selected_index_means_silence(self):
        payload = {
            "metrics": [_metric("sh000300", "CN", False), _metric("sz399006", "CN", True)],
            "day": "2026-12-03",
            "session": "cn",
        }
        user = _user("basic_9_9", dca_targets="sh000300")
        self.assertIsNone(
            build_user_message(
                user=user,
                market="dca",
                mode="trigger",
                base_title="兜底标题",
                signals=[],
                public_body="",
                dca_payload=payload,
            )
        )

    def test_weekly_sends_even_without_new_level(self):
        payload = {
            "metrics": [_metric("sh000300", "CN", False)],
            "day": "2026-12-07",
            "session": "cn",
        }
        user = _user("basic_9_9", dca_targets="sh000300")
        built = build_user_message(
            user=user,
            market="dca",
            mode="weekly",
            base_title="兜底标题",
            signals=[],
            public_body="",
            dca_payload=payload,
        )
        self.assertIsNotNone(built)
        self.assertTrue(built[0].startswith("🌡️ 12-07 A股定投体温｜"))

    def test_weekly_splits_us_and_cn_into_separate_messages(self):
        payload = {
            "metrics": [
                _metric("QQQ", "US", False),
                _metric("sh000300", "CN", False),
            ],
            "day": "2026-12-07",
            "session": "",
        }
        pro = _user("pro_19_9", dca_targets="QQQ,sh000300", us_dca=True)
        msgs = build_user_messages(
            user=pro,
            market="dca",
            mode="weekly",
            base_title="兜底标题",
            signals=[],
            public_body="",
            dca_payload=payload,
        )
        self.assertEqual(len(msgs), 2)
        self.assertTrue(msgs[0][0].startswith("🌡️ 12-07 美股定投体温｜"))
        self.assertTrue(msgs[1][0].startswith("🌡️ 12-07 A股定投体温｜"))
        self.assertIn("QQQ", msgs[0][1])
        self.assertNotIn("sh000300", msgs[0][1])
        self.assertIn("sh000300", msgs[1][1])
        self.assertNotIn("QQQ", msgs[1][1])
        for _, mbody in msgs:
            self.assertIn("引擎：规则", mbody)
            self.assertIn("本简报基于公开数据自动整理", mbody)

    def test_morning_us_trigger_does_not_block_afternoon_cn_trigger(self):
        from src.notifier import Receipt
        from src.saas.dispatcher import dispatch_to_subscribers
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            store = SqliteSaasStore(Path(td) / "saas.db", secret_key=TEST_KEY)
            t0 = datetime(2026, 12, 4, 0, 30, tzinfo=timezone.utc)  # 08:30 CST
            t1 = datetime(2026, 12, 4, 7, 35, tzinfo=timezone.utc)  # 15:35 CST
            code = store.generate_codes("pro_19_9", days=30, count=1, now=t0)[0]
            pro = store.redeem_code(code, now=t0)
            store.bind_channel(pro.sub_code, "pushplus", "tok-split")
            store.set_dca_targets(pro.sub_code, ["QQQ", "sh000300"])

            sent_titles: list[str] = []

            def fake_send(target, frag_title, frag_body, market):
                sent_titles.append(frag_title)
                return Receipt("accepted", "0")

            with patch("src.saas.dispatcher.send_fragment", side_effect=fake_send):
                s_us = dispatch_to_subscribers(
                    store=store,
                    market="dca",
                    mode="trigger",
                    batch_id="dca:trigger:us:2026-12-04",
                    base_title="",
                    signals=[],
                    public_body="",
                    now=t0,
                    dca_payload={"metrics": [_metric("QQQ", "US", True), _metric("sh000300", "CN", True)], "day": "2026-12-04", "session": "us"},
                )
                s_cn = dispatch_to_subscribers(
                    store=store,
                    market="dca",
                    mode="trigger",
                    batch_id="dca:trigger:cn:2026-12-04",
                    base_title="",
                    signals=[],
                    public_body="",
                    now=t1,
                    dca_payload={"metrics": [_metric("QQQ", "US", True), _metric("sh000300", "CN", True)], "day": "2026-12-04", "session": "cn"},
                )
            self.assertEqual(s_us["sent_parts"], 1)
            self.assertEqual(s_cn["sent_parts"], 1)
            self.assertTrue(sent_titles[0].startswith("🚨 12-04 美股回撤加仓｜"))
            self.assertTrue(sent_titles[1].startswith("🚨 12-04 A股回撤加仓｜"))


if __name__ == "__main__":
    unittest.main()
