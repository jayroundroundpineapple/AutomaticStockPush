"""Offline unit & HTTP tests for SaaS dispatcher, runner, web portal, and prompt env injection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from src.analyzer import AnalysisBundle, SmartSignal
from src.cn_commentary import Case, model_prompt
from src.llm_summarizer import summarize_with_fallback
from src.notifier import Receipt
from src.saas.dispatcher import build_user_message, dispatch_to_subscribers, merge_config_with_subscribers
from src.saas.runner import main as runner_main, should_fallback_takeover
from src.saas.store import SqliteSaasStore
from src.saas.web_portal import PortalApp, make_handler
from http.server import ThreadingHTTPServer

TEST_KEY = "test-saas-secret-key-2026"


def _sig(ticker: str = "NVDA", source: str = "FORM8K", sid: str = "acc-1", summary: str = "重大合同") -> SmartSignal:
    return SmartSignal(
        signal_type="OPPORTUNITY",
        source=source,
        ticker=ticker,
        company=f"{ticker} Corp",
        actor="CEO",
        actor_tier="insider",
        summary=summary,
        event_date="2026-12-02",
        filing_date="2026-12-02",
        action_label="重大披露",
        source_label="SEC 8-K",
        sec_url=f"https://www.sec.gov/Archives/{sid}",
        score=90,
        source_id=sid,
    )


class SaasDispatcherAndRunnerTests(unittest.TestCase):
    def test_tier_rendering_safe_markdown_excerpt_and_spotlight_merge(self):
        t0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)
            c_basic = store.generate_codes("basic_9_9", 30, 1, now=t0)[0]
            c_pro = store.generate_codes("pro_19_9", 30, 1, now=t0)[0]
            u_basic = store.redeem_code(c_basic, now=t0)
            u_pro = store.redeem_code(c_pro, now=t0)
            u_pro = store.set_watchlist(
                u_pro.sub_code,
                [{"market": "us", "symbol": "BRK.B", "urgent": True, "spotlight": True}],
                now=t0,
            )

            merged = merge_config_with_subscribers({"watchlist": {"core_tickers": ["NVDA"], "spotlight_tickers": ["NVDA"]}}, store, "us", now=t0)
            self.assertIn("BRK-B", merged["watchlist"]["core_tickers"])
            self.assertIn("BRK-B", merged["watchlist"]["spotlight_tickers"])

            # Long markdown with links near character 900 must never slice a link in half
            cards = "\n".join(
                f"- **TICK{i}**｜事项\n  - 详情：{'内容' * 45} · [查看原文](https://sec.gov/doc/{i})"
                for i in range(12)
            )
            # 9.9 标准版不再收到任何美股内容（连摘要也不发）
            self.assertIsNone(build_user_message(u_basic, "us", "daily", "美股早报", [_sig("BRK-B")], cards, now=t0))
            self.assertIsNone(build_user_message(u_basic, "us", "intraday", "", [_sig("BRK-B")], "", now=t0))
            # A 股日报仍然发，且不带美股升级提示
            cn_msg = build_user_message(u_basic, "cn", "daily", "A股晚汇", [], "正文", now=t0)
            self.assertIsNotNone(cn_msg)
            self.assertNotIn("19.9元美股+自选版", cn_msg[1])

            # Pro user matches BRK.B / BRK-B even when same signal appears twice in input list
            dup_sigs = [_sig("BRK.B", sid="acc-brk"), _sig("BRK-B", sid="acc-brk")]
            pro_msg = build_user_message(u_pro, "us", "daily", "美股早报", dup_sigs, "正文", renew_url="https://pay.example/renew", now=t0)
            self.assertIsNotNone(pro_msg)
            _, pro_body = pro_msg
            self.assertIn("命中 1 项", pro_body)

    def test_intraday_per_signal_dedup_and_failed_retry(self):
        t0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)
            c_pro = store.generate_codes("pro_19_9", 30, 1, now=t0)[0]
            u_pro = store.redeem_code(c_pro, now=t0)
            store.bind_channel(u_pro.sub_code, "feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/abc", now=t0)
            store.set_watchlist(u_pro.sub_code, [{"market": "us", "symbol": "NVDA", "urgent": True}], now=t0)

            s1 = _sig("NVDA", sid="s1", summary="新合同 1")
            s2 = _sig("NVDA", sid="s2", summary="新合同 2")

            sent_bodies: list[str] = []

            def flaky_send(target, title, body, market):
                sent_bodies.append(body)
                if len(sent_bodies) == 1:
                    return Receipt("failed", "500")
                return Receipt("accepted", "0")

            with patch("src.saas.dispatcher.send_fragment", side_effect=flaky_send):
                # 1st attempt fails -> marks failed
                r1 = dispatch_to_subscribers(store, "us", "intraday", "us:intraday:2026-12-02", "快讯", [s1], "", now=t0)
                self.assertEqual(r1["failed_parts"], 1)
                # 2nd attempt retries s1 and succeeds
                r2 = dispatch_to_subscribers(store, "us", "intraday", "us:intraday:2026-12-02", "快讯", [s1], "", now=t0)
                self.assertEqual(r2["sent_parts"], 1)
                # 3rd attempt with [s1, s2]: s1 is skipped, ONLY s2 is dispatched
                r3 = dispatch_to_subscribers(store, "us", "intraday", "us:intraday:2026-12-02", "快讯", [s1, s2], "", now=t0)
                self.assertEqual(r3["skipped_locked"], 1)
                self.assertEqual(r3["sent_parts"], 1)
                self.assertNotIn("新合同 1", sent_bodies[-1])
                self.assertIn("新合同 2", sent_bodies[-1])

    def test_runner_fallback_takeover_and_dca_trigger_skip(self):
        t0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "saas.db"
            store = SqliteSaasStore(db, secret_key=TEST_KEY)

            # No primary yet -> run
            act, _ = should_fallback_takeover(store, "us", "daily", "us:daily:2026-12-02", now=t0)
            self.assertEqual(act, "run")

            # Primary completed batch -> skip
            store.record_heartbeat("primary", "us", "us:daily:2026-12-02", "ok", now=t0)
            act, _ = should_fallback_takeover(store, "us", "daily", "us:daily:2026-12-02", now=t0)
            self.assertEqual(act, "skip")

            # Primary intraday stale > 45m during active CN trading session -> alert_only
            t_cn_open = datetime(2026, 12, 2, 2, 30, tzinfo=timezone.utc)  # 10:30 CST
            store.record_heartbeat("primary", "cn", "cn:intraday:2026-12-02", "ok", now=t_cn_open - timedelta(minutes=60))
            act, _ = should_fallback_takeover(store, "cn", "intraday", "cn:intraday:2026-12-02", stale_minutes=45, now=t_cn_open)
            self.assertEqual(act, "alert_only")

            # Outside trading hours (lunch break / evening / US post-close) -> skip without false ops alert
            t_cn_closed = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)  # 18:00 CST
            act, _ = should_fallback_takeover(store, "cn", "intraday", "cn:intraday:2026-12-02", stale_minutes=15, now=t_cn_closed)
            self.assertEqual(act, "skip")
            t_cn_lunch = datetime(2026, 12, 2, 4, 0, tzinfo=timezone.utc)  # 12:00 CST
            act, _ = should_fallback_takeover(store, "cn", "intraday", "cn:intraday:2026-12-02", stale_minutes=15, now=t_cn_lunch)
            self.assertEqual(act, "skip")
            # Opening-bell grace (< stale_minutes since 09:30 open) -> skip
            t_cn_opening = datetime(2026, 12, 2, 1, 35, tzinfo=timezone.utc)  # 09:35 CST
            act, _ = should_fallback_takeover(store, "cn", "intraday", "cn:intraday:2026-12-02", stale_minutes=15, now=t_cn_opening)
            self.assertEqual(act, "skip")

            # US active session stale -> alert_only; US post-close (08:00 CST) -> skip
            t_us_open = datetime(2026, 12, 2, 15, 30, tzinfo=timezone.utc)  # 10:30 EST
            store.record_heartbeat("primary", "us", "us:intraday:2026-12-02", "ok", now=t_us_open - timedelta(minutes=60))
            act, _ = should_fallback_takeover(store, "us", "intraday", "us:intraday:2026-12-02", stale_minutes=15, now=t_us_open)
            self.assertEqual(act, "alert_only")
            t_us_closed = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)  # 08:00 CST (19:00 EST)
            act, _ = should_fallback_takeover(store, "us", "intraday", "us:intraday:2026-12-02", stale_minutes=15, now=t_us_closed)
            self.assertEqual(act, "skip")

            # Policy active window (12:00 CST) stale -> alert_only; evening (19:00 CST) -> skip
            t_pol_open = datetime(2026, 12, 2, 4, 0, tzinfo=timezone.utc)  # 12:00 CST
            store.record_heartbeat("primary", "policy", "policy:wire:2026-12-02", "ok", now=t_pol_open - timedelta(minutes=30))
            act, _ = should_fallback_takeover(store, "policy", "intraday", "policy:wire:2026-12-02", stale_minutes=15, now=t_pol_open)
            self.assertEqual(act, "alert_only")
            t_pol_closed = datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc)  # 19:00 CST
            act, _ = should_fallback_takeover(store, "policy", "intraday", "policy:wire:2026-12-02", stale_minutes=15, now=t_pol_closed)
            self.assertEqual(act, "skip")

            # Runner skips sending when DCA trigger finds no breached level.
            # 说明：main() 会先 load_local_env() 读 .env，本机配了 Supabase 时会绕过 --db 直连生产库，
            # 所以这里把取库入口也一并 patch 成临时 SQLite，保证测试离线且不写生产心跳。
            with patch.dict(os.environ, {"SAAS_SECRET_KEY": TEST_KEY}, clear=False):
                with patch("src.saas.runner.load_local_env", lambda *a, **k: None), \
                        patch("src.saas.runner.open_saas_store", return_value=store), \
                        patch("src.saas.runner.evaluate_dca_report",
                              return_value={"title": "指数监控", "markdown": "无触发", "should_push": False}):
                    rc = runner_main(["--market", "dca", "--mode", "trigger", "--role", "primary", "--db", str(db)])
                    self.assertEqual(rc, 0)
                    self.assertIsNotNone(store.get_heartbeat("primary", "dca"))

    def test_runner_us_price_only_skips_sec_and_separates_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "saas.db"
            store = SqliteSaasStore(db, secret_key=TEST_KEY)
            c_pro = store.generate_codes("pro_19_9", 30, 1)[0]
            u_pro = store.redeem_code(c_pro)
            store.bind_channel(u_pro.sub_code, "feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/abc")
            store.set_watchlist(u_pro.sub_code, [{"market": "us", "symbol": "NVDA", "urgent": True}])

            move_sig = SmartSignal(
                signal_type="OPPORTUNITY",
                source="PRICE_ANOMALY",
                ticker="NVDA",
                company="NVIDIA",
                actor="盘中行情雷达（Yahoo Finance）",
                actor_tier="price_anomaly",
                summary="最新价 **$142.50**（昨收 $134.94，涨跌幅 **`+5.60%`**）",
                event_date="2026-12-03",
                filing_date="2026-12-03",
                action_label="盘中急涨 +5.60%",
                source_label="盘中价格异动",
                is_watchlist=True,
                score=86,
                source_id="price_move:us:NVDA:2026-12-03:UP",
            )
            sent: list[str] = []

            def fake_send(target, title, body, market):
                sent.append(title)
                return Receipt("accepted", "0")

            with patch.dict(os.environ, {"SAAS_SECRET_KEY": TEST_KEY}, clear=False), \
                    patch("src.saas.runner.load_local_env", lambda *a, **k: None), \
                    patch("src.saas.runner.open_saas_store", return_value=store), \
                    patch("src.saas.runner.SecClient", side_effect=AssertionError("price-only 不应访问 SEC")), \
                    patch("src.saas.runner.collect_price_anomaly_signals", return_value=[move_sig]) as mock_pa, \
                    patch("src.saas.dispatcher.send_fragment", side_effect=fake_send):
                rc = runner_main(["--market", "us", "--mode", "intraday", "--role", "primary", "--price-only", "--db", str(db)])
                self.assertEqual(rc, 0)
                mock_pa.assert_called_once()
                self.assertEqual(len(sent), 1)
                self.assertIn("NVDA", sent[0])
                # Separate heartbeat so Actions fallback keeps scanning SEC filings
                self.assertIsNotNone(store.get_heartbeat("primary", "us:price"))
                self.assertIsNone(store.get_heartbeat("primary", "us"))

                # Empty anomaly run still records us:price heartbeat cleanly
                with patch("src.saas.runner.collect_price_anomaly_signals", return_value=[]):
                    rc2 = runner_main(["--market", "us", "--mode", "intraday", "--role", "primary", "--price-only", "--db", str(db)])
                    self.assertEqual(rc2, 0)
                self.assertIsNotNone(store.get_heartbeat("primary", "us:price"))
                self.assertIsNone(store.get_heartbeat("primary", "us"))

    def test_price_anomaly_intraday_dedupes_across_price_ticks(self):
        t0 = datetime(2026, 12, 3, 15, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)
            c_pro = store.generate_codes("pro_19_9", 30, 1, now=t0)[0]
            u_pro = store.redeem_code(c_pro, now=t0)
            store.bind_channel(u_pro.sub_code, "wecom", "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k1", now=t0)
            store.set_watchlist(u_pro.sub_code, [{"market": "us", "symbol": "WYFI", "urgent": True}], now=t0)

            tick1 = SmartSignal(
                signal_type="OPPORTUNITY",
                source="PRICE_ANOMALY",
                ticker="WYFI",
                company="Whitefiber, Inc.",
                actor="盘中行情雷达（腾讯美股行情）",
                actor_tier="price_anomaly",
                summary="最新价 **$10.34**（昨收 $9.75，涨跌幅 **`+6.00%`**；行情时间 2026-12-03 23:30 CST）",
                event_date="2026-12-03",
                filing_date="2026-12-03",
                action_label="盘中急涨 +6.00%",
                source_label="盘中价格异动",
                is_watchlist=True,
                score=86,
                source_id="price_move:us:WYFI:2026-12-03:UP",
            )
            tick2 = SmartSignal(
                signal_type="OPPORTUNITY",
                source="PRICE_ANOMALY",
                ticker="WYFI",
                company="Whitefiber, Inc.",
                actor="盘中行情雷达（腾讯美股行情）",
                actor_tier="price_anomaly",
                summary="最新价 **$10.26**（昨收 $9.75，涨跌幅 **`+5.23%`**；行情时间 2026-12-03 23:39 CST）",
                event_date="2026-12-03",
                filing_date="2026-12-03",
                action_label="盘中急涨 +5.23%",
                source_label="盘中价格异动",
                is_watchlist=True,
                score=86,
                source_id="price_move:us:WYFI:2026-12-03:UP",
            )
            with patch("src.saas.dispatcher.send_fragment", return_value=Receipt("accepted", "0")):
                r1 = dispatch_to_subscribers(store, "us", "intraday", "us:intraday:2026-12-03", "快讯", [tick1], "", now=t0)
                r2 = dispatch_to_subscribers(store, "us", "intraday", "us:intraday:2026-12-03", "快讯", [tick2], "", now=t0 + timedelta(seconds=90))
            self.assertEqual(r1["sent_parts"], 1)
            self.assertEqual(r2["sent_parts"], 0)
            self.assertEqual(r2["skipped_locked"], 1)


class SaasWebPortalHttpTests(unittest.TestCase):
    def _post(self, base_url: str, path: str, payload: dict, headers: dict | None = None) -> tuple[int, dict]:
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(
            base_url + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_full_portal_http_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)
            sent_tests: list[tuple[str, str]] = []

            def fake_sender(target, title, body, market):
                sent_tests.append((target.channel, target.url or target.token))
                return Receipt("accepted", "200")

            app = PortalApp(
                store=store,
                admin_token="adm-secret-token-123",
                cache_dir=Path(tmp) / "dir_cache",
                sender_fn=fake_sender,
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                # 1) Static & health endpoints + security headers
                with urllib.request.urlopen(base_url + "/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("AutoPush", resp.read().decode("utf-8"))
                    self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                    self.assertIn("default-src 'self'", resp.headers.get("Content-Security-Policy", ""))

                with urllib.request.urlopen(base_url + "/healthz", timeout=5) as resp:
                    self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True, "backend": "sqlite"})

                # 2) Admin auth check & code generation
                code_401, _ = self._post(base_url, "/api/admin/overview", {})
                self.assertEqual(code_401, 401)

                code_200, gen_res = self._post(
                    base_url,
                    "/api/admin/gen-codes",
                    {"plan": "pro_19_9", "days": 30, "count": 2},
                    headers={"Authorization": "Bearer adm-secret-token-123"},
                )
                self.assertEqual(code_200, 200)
                redeem_code = gen_res["codes"][0]

                auth = {"Authorization": "Bearer adm-secret-token-123"}

                # 3) Buyer self-service endpoints must no longer exist (admin-only portal)
                for legacy in (
                    "/api/redeem",
                    "/api/login",
                    "/api/search-stocks",
                    "/api/watchlist",
                    "/api/channel",
                    "/api/status",
                    "/api/test-push",
                ):
                    rc_legacy, _ = self._post(base_url, legacy, {"code": redeem_code})
                    self.assertEqual(rc_legacy, 404, f"{legacy} 仍可访问，买家入口未彻底关闭")

                # 4) Admin activates the code on the customer's behalf
                rc, r_data = self._post(
                    base_url,
                    "/api/admin/activate-code",
                    {"code": redeem_code, "note": "张三-公司测试"},
                    headers=auth,
                )
                self.assertEqual(rc, 200)
                sub_code = r_data["subscriber"]["sub_code"]
                self.assertEqual(r_data["subscriber"]["plan"], "pro_19_9")

                # Bind Feishu channel and verify response never leaks full webhook
                rc, ch_data = self._post(
                    base_url,
                    "/api/admin/user-channel",
                    {
                        "sub_code": sub_code,
                        "channel_type": "feishu",
                        "channel_target": "https://open.feishu.cn/open-apis/bot/v2/hook/supersecrettoken99",
                    },
                    headers=auth,
                )
                self.assertEqual(rc, 200)
                self.assertTrue(ch_data["subscriber"]["channel_configured"])
                self.assertNotIn("supersecrettoken99", json.dumps(ch_data))
                self.assertTrue(ch_data["subscriber"]["channel_target_masked"].endswith("en99"))

                # Admin test push uses the saved encrypted channel
                rc, tp = self._post(base_url, "/api/admin/user-test-push", {"sub_code": sub_code}, headers=auth)
                self.assertEqual(rc, 200)
                self.assertTrue(tp["ok"])
                self.assertEqual(sent_tests[-1][0], "feishu")

                # Watchlist quota: 11 items rejected, 2 items accepted
                rc, _ = self._post(
                    base_url,
                    "/api/admin/user-watchlist",
                    {"sub_code": sub_code, "items": [{"market": "us", "symbol": f"T{i}"} for i in range(11)]},
                    headers=auth,
                )
                self.assertEqual(rc, 400)

                rc, wres = self._post(
                    base_url,
                    "/api/admin/user-watchlist",
                    {
                        "sub_code": sub_code,
                        "items": [
                            {"market": "us", "symbol": "NVDA", "urgent": True, "spotlight": True},
                            {"market": "cn", "symbol": "600519", "name": "贵州茅台", "urgent": True},
                        ],
                    },
                    headers=auth,
                )
                self.assertEqual(rc, 200)
                self.assertEqual(len(wres["subscriber"]["watchlists"]), 2)

                # Pause via admin status endpoint
                rc, p_res = self._post(
                    base_url,
                    "/api/admin/user-status",
                    {"sub_code": sub_code, "status": "paused"},
                    headers=auth,
                )
                self.assertEqual(rc, 200)
                self.assertEqual(p_res["subscriber"]["status"], "paused")
            finally:
                server.shutdown()
                server.server_close()


class PromptEnvInjectionTests(unittest.TestCase):
    def test_us_and_cn_llm_prompts_read_from_env(self):
        captured: list[str] = []

        def fake_gemini(prompt: str, api_key: str) -> str:
            captured.append(prompt)
            return "[1]"

        bundle = AnalysisBundle(generated_at="2026-12-02 10:00", watchlist_signals=[_sig("NVDA")])
        with patch.dict(os.environ, {"US_LLM_PROMPT": "SECRET_US_BUY_SIDE_GUIDANCE"}, clear=False):
            with patch("src.llm_summarizer._call_gemini", side_effect=fake_gemini):
                _, eng = summarize_with_fallback(bundle, gemini_key="k", enable_llm=True)
                self.assertEqual(eng, "gemini")
        self.assertIn("SECRET_US_BUY_SIDE_GUIDANCE", captured[0])

        c = Case("600519", "贵州茅台", True, "2026-12-02", 90, 5e7, "CN_LHB", "机构净买入", "净买入", "2026-12-02", ("偏利好",), "理由", "观察")
        with patch.dict(os.environ, {"CN_LLM_PROMPT": "SECRET_CN_BUY_SIDE_GUIDANCE"}, clear=False):
            p = model_prompt([c])
        self.assertIn("SECRET_CN_BUY_SIDE_GUIDANCE", p)


if __name__ == "__main__":
    unittest.main()
