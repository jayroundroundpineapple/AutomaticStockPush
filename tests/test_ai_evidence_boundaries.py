"""Offline fault replays for model output and evidence isolation."""
import json
import unittest

from src.ai_brief import build_brief_prompt, validate_brief_sections


class EvidenceBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.pack = {"market": "US", "window": "2026-12-03", "tickers": [
            {"ticker": "AAA", "company": "Alpha", "total_value_usd": 2_000_000,
             "events": [{"source": "FORM4", "date": "2026-11-04", "value_usd": 2_000_000}]},
            {"ticker": "BBB", "company": "Beta", "total_value_usd": 9_000_000,
             "events": [{"source": "FORM4", "date": "2026-12-03", "value_usd": 9_000_000}]}]}
        for row in self.pack["tickers"]:
            row.update(event_count=1, sources=["FORM4"], buy_count=0)
        self.rules = {"market_theme": "规则", "cross_signals": [], "watchlist_briefs": []}

    def test_validate_local_amount_unit_date_link_and_private_data(self):
        def ai_valid(s):
            _, used = validate_brief_sections(json.dumps({"watchlist_briefs": [{"ticker": "AAA", "summary": s}]}),
                                              self.pack, self.rules)
            return used["watchlist_briefs"]
        self.assertTrue(ai_valid("2026-11-04，涉及约200万美元。"))
        for s in ["涉及900万美元", "涉及200亿元", "2026-11-03披露", "见 https://unverified.example",
                  "发送到 reader@example.org", "账号 token=samplePrivateCredential", "涉及九亿美元"]:
            with self.subTest(s=s):
                self.assertFalse(ai_valid(s))
        self.assertFalse(ai_valid("BBB 披露900万美元。"))

    def test_private_strings_never_enter_ai_prompt(self):
        self.pack["tickers"][0]["events"][0]["summary"] = "contact: reader@example.org token=samplePrivateCredential"
        prompt = build_brief_prompt(self.pack)
        self.assertNotIn("reader@example.org", prompt)
        self.assertNotIn("samplePrivateCredential", prompt)

    def test_single_event_does_not_pair_amount_and_date_from_separate_filings(self):
        self.pack["tickers"][0]["events"].append({"date": "2026-12-02", "value_usd": 5_000_000})
        raw = json.dumps({"watchlist_briefs": [{"ticker": "AAA", "summary": "2026-12-02披露200万美元。"}]})
        sections, used = validate_brief_sections(raw, self.pack, self.rules)
        self.assertIsNone(sections)
        self.assertFalse(any(used.values()))

    def test_secret_echo_from_primary_falls_back_or_yields_only_rules(self):
        from src.ai_brief import generate_structured_brief_sections
        secret = "offline credential fixture"
        def first(prompt, key):
            return json.dumps({"market_theme": "本轮数据 " + key})
        def invalid(prompt, key):
            return json.dumps({"market_theme": "线索详见 https://evil.example"})
        def second(prompt, key):
            return json.dumps({"market_theme": "AAA 涉及200万美元。"})
        for fallback, want in ((invalid, "规则"), (second, "DeepSeek")):
            sections, engine = generate_structured_brief_sections(
                self.pack, gemini_key=secret, deepseek_key="local fixture", call_gemini=first, call_deepseek=fallback)
            self.assertEqual(engine, want)
            self.assertNotIn(secret, json.dumps(sections))
            if engine == "DeepSeek":
                self.assertIn("规则", sections["_fallback_note"])

    def test_cn_case_rejects_private_contacts_and_spelled_out_amounts(self):
        from types import SimpleNamespace
        from src.cn_commentary import parse_analysis
        case = SimpleNamespace(allowed=["中性"], action="机构席位登记了交易", when="成交时刻未披露", source="CN_BLOCK")
        for reason in ("可联系 hello@example.org 获取资料", "该交易涉及九亿元", "详见 unverified.example"):
            raw = json.dumps([dict(id=1, impact="中性", reason=reason, watch="留意后续交易披露")])
            with self.assertRaises(ValueError):
                parse_analysis(raw, [case])
