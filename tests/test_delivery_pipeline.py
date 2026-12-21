"""Exercise the actual report coordinator and channel state machine without contacting subscribers."""
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.analyzer import SmartSignal
from src.cn_analyzer import CnAnalysisBundle
from src.cn_summarizer import summarize_cn_with_fallback
from src.delivery import DeliveryQueue, archive_path, notification_body, read_json
from src.notifier import Receipt, Target, fragments, send_fragment
from src.report_pipeline import process_bundle

DAY = "2026-12-01"
WATCH = {"watchlist": {"core_stocks": [{"code": "300750", "name": "宁德时代"}]}}
WECOM = Target("wecom", "https://qyapi.weixin.qq.com/example")


def notice(key, score=82):
    return SmartSignal("OPPORTUNITY", "CN_NOTICE", "000001", "示例公司", "示例公司", "cn_notice",
                       f"公告事项 {key}", source_id=key, filing_date=DAY, action_label="重大合同",
                       sec_url=f"https://example.org/{key}", score=score)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.reports = self.root / "reports"
        clear = patch.dict(os.environ, {}, clear=True)
        clear.start()
        self.addCleanup(clear.stop)
        self.targets = {"wecom": WECOM}
        patcher = patch("src.delivery.configured_targets", return_value=self.targets)
        patcher.start()
        self.addCleanup(patcher.stop)

    def collect(self, mode, *signals, day=DAY, preview=False):
        bundle = CnAnalysisBundle(generated_at=day, opportunity_signals=list(signals))
        with contextlib.redirect_stdout(io.StringIO()):
            return process_bundle("cn", mode, WATCH, bundle, self.state, self.reports,
                                  None, summarize_cn_with_fallback, preview=preview,
                                  enable_llm=False, day=day)

    def test_late_digest_replay_and_revision(self):
        self.collect("intraday", notice("82"))
        self.assertFalse((self.state / "outbox").exists())
        q = self.collect("daily")
        body = (self.reports / "cn_latest.md").read_text()
        _, evidence_heading, evidence = body.partition("\n## 逐项证据\n")
        self.assertTrue(evidence_heading)
        self.assertEqual(evidence.count("公告事项 82"), 1)
        self.collect("daily", notice("new"))
        self.assertEqual(body, (self.reports / "cn_latest.md").read_text())
        self.assertEqual(len(list(q.dir.glob("*.json"))), 1)
        self.collect("daily", day="2026-12-02")
        self.assertIn("公告事项 new", (self.reports / "cn_latest.md").read_text())
        self.assertNotIn("公告事项 82", (self.reports / "cn_latest.md").read_text())
        changed = notice("82")
        changed.summary = "公告有实质修订"
        self.collect("daily", changed, day="2026-12-03")
        self.assertIn("资料更新", (self.reports / "cn_latest.md").read_text())

    def test_fast_intent_recovery_with_an_additional_event(self):
        a, b = notice("a", 96), notice("b", 96)
        with patch("src.report_pipeline.archive_report", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.collect("intraday", a)
        queue = self.collect("intraday", b)
        self.collect("daily")
        fast = [read_json(p, {}) for p in queue.dir.glob("*.json") if read_json(p, {})["kind"] == "intraday"]
        self.assertEqual(sum("公告事项 a" in r["metadata"]["report"] for r in fast), 1)
        cached = (self.reports / "cn_latest.md").read_text()
        self.assertIn("公告事项 a", cached)
        self.assertIn("公告事项 b", cached)
        self.assertTrue(list((self.reports / "cn" / DAY).glob("intraday-*.md")))

    def test_preview_does_not_change_files(self):
        self.collect("daily", notice("extra"), preview=True)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.reports.exists())

    def test_required_ai_is_checked_before_enqueuing_and_survives_a_restart(self):
        bundle = CnAnalysisBundle(generated_at=DAY, opportunity_signals=[notice("proof")])
        def build(provider, strict):
            return process_bundle("cn", "daily", WATCH, bundle, self.state, self.reports, None,
                                  lambda current, **kwargs: ("测试解读正文", provider),
                                  day=DAY, require_ai=strict)

        with self.assertRaisesRegex(RuntimeError, "未取得有效的 AI 解读"):
            build("template", True)
        self.assertFalse((self.state / "outbox").exists())
        q = build("gemini", True)
        meta = read_json(q.path("cn:daily:" + DAY), {})["metadata"]
        self.assertEqual(meta["summary_engine"], "gemini")
        build("template", True)  # immutable prepared AI batch
        self.assertEqual(len(list(q.dir.glob("*.json"))), 1)

    def test_existing_template_is_ineligible_for_ai_only_send(self):
        self.collect("daily", notice("old"))
        with self.assertRaisesRegex(RuntimeError, "已有批次"):
            process_bundle("cn", "daily", WATCH, CnAnalysisBundle(DAY), self.state, self.reports,
                           None, summarize_cn_with_fallback, day=DAY, require_ai=True)

    def test_fragments_and_failed_channel_resume(self):
        self.targets["pushplus"] = Target("pushplus", "https://example.org/test", "unused")
        q = DeliveryQueue(self.state, "cn")
        content = "上市📅" * 1100 + "\n- 原文 [交易记录](https://example.org/id)\n"
        rec = q.enqueue("current", "A股快讯", content, "intraday")
        wc = [p for p in rec["parts"] if p["channel"] == "wecom"]
        self.assertGreater(len(wc), 1)
        self.assertEqual("".join(p["body"] for p in wc), content)
        self.assertTrue(all(len(f"### {p['title']}\n{p['body']}".encode()) <= 4096 for p in wc))
        attempts = []
        def fake(target, title, body, market):
            attempts.append((target.channel, title))
            return Receipt("failed", "93000") if target == WECOM and "(2/" in title else Receipt("accepted", "0")
        with patch("src.delivery.send_fragment", side_effect=fake):
            self.assertEqual(q.drain(), 1)
            count = len(attempts)
            # 历史失败分片不再阻塞后续分片，也不会让之后每轮运行永久标红
            self.assertEqual(q.drain(), 0)
            self.assertEqual(len(attempts), count)
        with patch("src.delivery.send_fragment", return_value=Receipt("accepted", "0")) as post:
            self.assertEqual(q.drain(batch="current", channel="wecom", retry_failed=True), 0)
            self.assertEqual(post.call_count, 1)
        with self.assertRaises(ValueError):
            q.drain(batch="current", channel="telegram", retry_failed=True)

    def test_crash_after_submit_never_resends_blindly(self):
        q = DeliveryQueue(self.state, "cn")
        q.enqueue("crash", "title", "fact", "intraday")
        with patch("src.delivery.send_fragment", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                q.drain()
        with patch("src.delivery.send_fragment") as post:
            self.assertEqual(q.drain(), 1)
            post.assert_not_called()
        self.assertEqual(read_json(q.path("crash"), {})["parts"][0]["status"], "unknown")
        q.resolve("crash", "wecom", 1, "confirmed")
        with patch("src.delivery.send_fragment") as post:
            self.assertEqual(q.drain(), 0)
            post.assert_not_called()

    def test_business_rejection_and_pushplus_ack(self):
        with patch("src.notifier._post_json", return_value='{"errcode":93000}'):
            self.assertEqual(send_fragment(WECOM, "title", "body", "cn").status, "failed")
        with patch("src.notifier._post_json", return_value='{"code":200,"data":"reference"}'):
            r = send_fragment(Target("pushplus", "https://example.org", "token"), "title", "body", "cn")
            self.assertEqual(r, Receipt("accepted", "200", "reference"))
        with patch("src.notifier._post_json", side_effect=TimeoutError):
            self.assertEqual(send_fragment(WECOM, "t", "b", "cn").status, "unknown")

    def test_compact_body_preserves_card_and_links_to_full_report(self):
        card = "- **标的**\n  - 交易日期 2026-12-01\n  - [原文](https://example.org/evidence)\n"
        body = "# 日报\n" + card * 60
        with patch.dict(os.environ, AUTOPUSH_REPORT_BASE_URL="https://example.org/reports"):
            brief = notification_body(body, "cn", DAY, "daily", "batch")
        self.assertIn("\n\n[完整报告", brief)
        self.assertIn(str(archive_path("cn", DAY, "daily", "batch")), brief)
        self.assertEqual(brief.count("交易日期"), brief.count("[原文]"))
        self.assertLess(len(brief.encode()), len(body.encode()))
        self.assertEqual(notification_body(body, "cn", DAY, "daily", "batch"), body)

    def test_cn_mobile_digest_keeps_interpretations_and_stops_before_evidence(self):
        cards = []
        for name, direction, impact in (
            ("宁德时代", "买卖双方均为机构专用席位", "中性"),
            ("示例甲", "上榜机构买入金额较大", "短期偏利好"),
            ("示例乙", "上榜机构卖出金额较大", "短期偏利空"),
        ):
            context = "仅覆盖这次公开披露的交易。" * 14
            cards.append(f"- **{name}｜{impact}**\n  - {DAY}，{direction}。\n  - 解读：{context}")
        front = "# A股晚报\n\n## AI 解读（Gemini）\n\n" + "\n\n".join(cards)
        full = front + "\n\n## 逐项证据\n\n- 唯一的原始明细\n"
        self.assertGreater(len(front.encode()), 1800)
        with patch.dict(os.environ, AUTOPUSH_REPORT_BASE_URL="https://example.org/reports"):
            brief = notification_body(full, "cn", DAY, "daily", "evening")
            self.assertEqual(brief.split("\n\n[完整报告与逐笔时间]", 1)[0], front)
            self.assertNotIn("唯一的原始明细", brief)
            self.assertTrue(brief.endswith(f"/{archive_path('cn', DAY, 'daily', 'evening')})"))
            pushplus = fragments("pushplus", "A股晚报", brief)
            self.assertEqual(len(pushplus), 1)
            self.assertTrue(all(card in pushplus[0][1] for card in cards))
            with patch.dict(os.environ, AUTOPUSH_FORMAT="full"):
                self.assertEqual(notification_body(full, "cn", DAY, "daily", "evening"), full)
            short = "# 其他市场\n## 逐项证据\n- 原始明细"
            self.assertEqual(notification_body(short, "us", DAY, "daily", "evening"), short)
        self.assertEqual(notification_body(full, "cn", DAY, "daily", "evening"), full)
