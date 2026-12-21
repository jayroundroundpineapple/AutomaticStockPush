"""A-share delisting risk notices stay in the ledger but are never pushed again."""
import contextlib
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from src.analyzer import SmartSignal
from src.cn_analyzer import CnAnalysisBundle
from src.cn_summarizer import summarize_cn_with_fallback
from src.cn_weekly import pick_risky_notices
from src.report_pipeline import is_cn_delisting_notice, process_bundle

DAY = "2026-12-01"
WATCH = {"watchlist": {"core_stocks": [{"code": "300750", "name": "宁德时代"}]}}


def delisting(key="dl", label="风险公告（终止上市）", score=88):
    return SmartSignal("RISK", "CN_NOTICE", "000656", "金科股份", "金科股份", "cn_notice",
                       "金科股份:关于公司股票存在可能因股价低于面值被终止上市的第十次风险提示公告",
                       source_id=key, filing_date=DAY, action_label=label,
                       sec_url=f"https://example.org/{key}", score=score, source_label="上市公司公告")


def other_risk(key="investigation", label="风险公告（立案告知书）", score=96):
    return SmartSignal("RISK", "CN_NOTICE", "000001", "示例公司", "示例公司", "cn_notice",
                       "示例公司:收到立案告知书", source_id=key, filing_date=DAY,
                       action_label=label, sec_url=f"https://example.org/{key}", score=score,
                       source_label="上市公司公告")


class CnDelistingFilterTests(unittest.TestCase):
    def test_classifier_matches_delisting_only(self):
        self.assertTrue(is_cn_delisting_notice({"source": "CN_NOTICE", "action_label": "风险公告（终止上市）"}))
        self.assertTrue(is_cn_delisting_notice({"source": "CN_NOTICE", "action_label": "风险公告（退市风险）"}))
        self.assertFalse(is_cn_delisting_notice({"source": "CN_NOTICE", "action_label": "风险公告（立案调查）"}))
        self.assertFalse(is_cn_delisting_notice({"source": "CN_NOTICE", "action_label": "事项进展（申请撤销）"}))
        self.assertFalse(is_cn_delisting_notice({"source": "CN_LHB", "action_label": "风险公告（终止上市）"}))

    def test_delisting_notice_not_pushed_as_fast_or_daily(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state, reports = root / "state", root / "reports"
        clear = patch.dict(os.environ, {}, clear=True)
        clear.start()
        self.addCleanup(clear.stop)
        with patch("src.delivery.configured_targets", return_value={}):
            bundle = CnAnalysisBundle(generated_at=DAY, risk_signals=[delisting(), other_risk()])
            with contextlib.redirect_stdout(io.StringIO()):
                q = process_bundle("cn", "intraday", WATCH, bundle, state, reports, None,
                                   summarize_cn_with_fallback, preview=False, enable_llm=False, day=DAY)
                q = process_bundle("cn", "daily", WATCH, bundle, state, reports, None,
                                   summarize_cn_with_fallback, preview=False, enable_llm=False, day=DAY)
            batches = [p.read_text(encoding="utf-8") for p in q.dir.glob("*.json")]
            joined = "\n".join(batches)
            self.assertIn("立案告知书", joined)
            self.assertNotIn("终止上市", joined)
            self.assertNotIn("金科股份", joined)
            # The event is still recorded in the ledger for auditability.
            ledger = (state / "cn_events.json").read_text(encoding="utf-8")
            self.assertIn("终止上市", ledger)

    def test_weekly_risky_notices_skip_delisting(self):
        notices = [
            {"code": "000656", "name": "金科股份", "notice_date": "2026-12-01",
             "title": "关于公司股票存在可能因股价低于面值被终止上市的第十次风险提示公告"},
            {"code": "000001", "name": "示例公司", "notice_date": "2026-12-01", "title": "关于收到立案告知书的公告"},
        ]
        picked = pick_risky_notices(notices, date(2026, 11, 30), date(2026, 12, 6))
        self.assertEqual([r["code"] for r in picked], ["000001"])


if __name__ == "__main__":
    unittest.main()
