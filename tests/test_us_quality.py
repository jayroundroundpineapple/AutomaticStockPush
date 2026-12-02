"""Offline regressions for time precision, filing coverage and comparable snapshots."""

import io
import json
from contextlib import redirect_stderr
import unittest
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from src.analyzer import (AnalysisBundle, SmartSignal, _collect_spotlight_13f, run_sec_analysis)
from src.etf_tracker import fetch_ark_holdings_snapshot, reconcile_ark_snapshots
from src.event_time import describe_time
from src.llm_summarizer import render_fallback_markdown, render_fast_alert_markdown, summarize_with_fallback
from src.parsers import parse_form4_xml, parse_form144_xml
from src.providers.sec_8k import collect_8k_signals
from src.providers.calendar import collect_calendar_signals
from src.providers.vix import collect_vix_signals
from src.providers.options_sentiment import collect_options_sentiment
from src.sec_client import SecClient
from tests.test_pipeline import FakeSecClient, SAMPLE_FORM4_BUY, SAMPLE_FORM144_DISCRETIONARY


class UsQualityTests(unittest.TestCase):
    def test_transaction_dates_never_borrow_filing_date(self):
        xml = SAMPLE_FORM4_BUY.replace("<transactionDate><value>2026-11-25</value></transactionDate>", "")
        self.assertEqual(parse_form4_xml(xml, "acc", "2026-11-26")[0].transaction_date, "")
        xml = SAMPLE_FORM144_DISCRETIONARY.replace("<approxSaleDate>11/11/2026</approxSaleDate>", "")
        self.assertEqual(parse_form144_xml(xml, "acc", "2026-11-26").approx_sale_date, "")
        sig = SmartSignal("RISK", "FORM4", "A", "", "A", "", "卖出", action_label="卖出",
                          event_date="2026-11-23", filing_date="2026-11-24", filing_at="2026-11-24T20:01:48Z")
        self.assertIn("卖出日 2026-11-23（具体时刻未披露）", describe_time(sig))
        self.assertIn("15:01:48 EST", describe_time(sig))

    def test_two_rows_in_one_filing_and_cross_day_cluster(self):
        client = FakeSecClient()
        cfg = {"watchlist": {"core_tickers": ["NVDA"]}}
        today = datetime.now(timezone.utc).date()
        state, seen = {}, set()

        def collect(owner, days_ago, accession, two_rows=False):
            day = (today - timedelta(days=days_ago)).isoformat()
            xml = SAMPLE_FORM4_BUY.replace("0009990001", str(owner)).replace("2026-11-25", day)
            if two_rows:
                start = xml.index("<nonDerivativeTransaction>")
                end = xml.index("</nonDerivativeTransaction>") + len("</nonDerivativeTransaction>")
                xml = xml[:end] + xml[start:end] + xml[end:]
            filing = {"form": "4", "file_date": today.isoformat(), "adsh": accession, "accepted": "",
                      "filename": "form.xml", "period": ""}
            with patch("src.analyzer._collect_from_submissions", return_value=[filing]), patch.object(client, "get_text", return_value=xml):
                bundle, scanned, _ = run_sec_analysis(client, cfg, seen, {}, [], [], cluster_state=state)
            seen.update(scanned)
            return bundle

        first = collect(1, 3, "one", True)
        self.assertEqual([first.stats[k] for k in ("form4_filings", "form4_parsed", "form4_selected")], [1, 2, 2])
        self.assertEqual(len({s.source_id for s in first.watchlist_signals}), 2)
        fast = render_fast_alert_markdown(first)
        self.assertEqual(fast.count("买入日 " + (today - timedelta(days=3)).isoformat()), 2)
        self.assertFalse(any(s.source == "CLUSTER_BUY" for s in collect(2, 2, "two").watchlist_signals))
        third = collect(3, 1, "three")
        cluster, = [s for s in third.watchlist_signals if s.source == "CLUSTER_BUY"]
        self.assertEqual(cluster.value_usd, 4 * 725000)
        self.assertEqual(cluster.period_start, (today - timedelta(days=3)).isoformat())
        self.assertEqual(cluster.event_date, (today - timedelta(days=1)).isoformat())
        self.assertFalse(any(s.source == "CLUSTER_BUY" for s in collect(3, 1, "three").watchlist_signals))
        json.dumps(state)

    def test_quarter_without_baseline(self):
        client = FakeSecClient()
        data = {"filings": {"recent": {"form": ["13F-HR"], "filingDate": ["2026-11-14"],
                "reportDate": ["2026-09-30"], "accessionNumber": ["quarter"]}}}
        cfg = {"elite_ciks": [{"cik": "123", "name": "Test", "track_13f_holdings": True}]}
        with patch.object(client, "get_submissions", return_value=data), patch("src.analyzer._parse_13f_full_table",
                  return_value=({"NVIDIA CORP|67066G104|COM": [10, 1000]}, 1000)):
            report = _collect_spotlight_13f(client, ["NVDA"], cfg)["NVDA"][0]
        self.assertIn("上期未知", report)
        self.assertNotIn("建仓", report)
        self.assertIn("2026-09-30", report)
        self.assertIn("2026-11-14", report)

    def test_fund_dates_and_missing_holdings(self):
        def row(day, shares):
            return {"shares": shares, "date": day, "share_price": 10}
        prev = {"ARKK": {"A": row("2026-11-25", 100)}, "ARKW": {"W": row("2026-10-06", 10)},
                "ARKX": {"X": row("2026-11-25", 15)}}
        new = {"ARKK": {"B": row("2026-11-27", 50)}, "ARKW": prev["ARKW"]}
        merged, delta, coverage = reconcile_ark_snapshots(prev, new, list(prev))
        self.assertEqual(merged["ARKX"], prev["ARKX"])
        exit_row, = [d for d in delta if d.action == "EXIT"]
        self.assertEqual((exit_row.previous_date, exit_row.date), ("2026-11-25", "2026-11-27"))
        self.assertIn("2026-10-06", " ".join(coverage))
        self.assertEqual(reconcile_ark_snapshots(merged, new, list(prev))[1], [])

    def test_mixed_date_snapshot(self):
        rows = [{"ticker": "ABC", "date": "2026-11-26", "shares": 10},
                {"ticker": "XYZ", "date": "2026-11-25", "shares": 10}]
        with patch("src.etf_tracker._http_get_json", return_value={"holdings": rows}), patch("src.etf_tracker.time.sleep"):
            _, snapshots = fetch_ark_holdings_snapshot(["ARKK"])
        self.assertFalse(snapshots)

    def test_efts_page_budget_and_coverage(self):
        client = SecClient("test test@example.com")
        offsets = []
        def page(url):
            params = parse_qs(urlsplit(url).query)
            offset, count = int(params["from"][0]), int(params["size"][0])
            offsets.append(offset)
            return {"hits": {"total": {"value": 125, "relation": "eq"},
                             "hits": [{"_id": str(i)} for i in range(offset, min(125, offset + count))]}}
        with patch.object(client, "get_json", side_effect=page):
            self.assertEqual(len(client.search_efts(["4"], size=120)), 120)
        self.assertEqual(offsets, [0, 100])
        self.assertIn("覆盖不完整", client.efts_coverage[0])

    def test_issuer_filing_shared_by_two_classes(self):
        client = FakeSecClient()
        cfg = {"watchlist": {"core_tickers": ["GOOG", "GOOGL"]}, "form8k_config": {"use_atom_feed": False}}
        now = datetime.now(timezone.utc)
        recent = {"filings": {"recent": {"form": ["8-K"], "filingDate": [now.date().isoformat()],
                  "accessionNumber": ["company-filing"], "items": ["1.03,9.01"],
                  "acceptanceDateTime": [now.isoformat()]}}}
        with patch.object(client, "cik_for_ticker", return_value="0001652044"), patch.object(client, "get_submissions", return_value=recent) as fetch:
            signals, seen = collect_8k_signals(client, cfg, set())
        fetch.assert_called_once()
        sig, = signals
        self.assertEqual(seen, {"company-filing"})
        self.assertIn("GOOG / GOOGL", sig.summary)
        self.assertIn("EDGAR 受理", describe_time(sig))

    def test_actual_ark_trades_on_different_days_are_not_aggregated(self):
        trades = [{"ticker": "NVDA", "etf": fund, "date": day, "direction": direction, "shares": 2}
                  for fund, day, direction in [("ARKW", "2026-11-23", "Buy"), ("ARKK", "2026-11-25", "Buy"),
                                              ("ARKK", "2026-11-24", "Sell")]]
        bundle = AnalysisBundle("demo", lookback_window="2026-11-24 ~ 2026-11-25", ark_trades=trades)
        text = render_fallback_markdown(bundle)
        self.assertIn("2026-11-23 · 往期记录", text)
        self.assertIn("2026-11-24", text)
        self.assertIn("卖出", text)
        self.assertNotIn("齐买", text)

    def test_unavailable_calendar_redacts_exception_urls(self):
        notes, stderr = [], io.StringIO()
        with patch("src.providers.calendar._resolve_finnhub_key", return_value="fixture"), \
             patch("src.providers.calendar._http_get_json", side_effect=RuntimeError("provider?token=secret")), \
             redirect_stderr(stderr):
            collect_calendar_signals({}, "", today=date(2026, 12, 2), coverage_notes=notes)
        self.assertTrue(any("财报日历请求或解析失败" in note for note in notes))
        self.assertNotIn("secret", stderr.getvalue() + str(notes))
        with patch("src.providers.calendar._resolve_finnhub_key", return_value=""):
            collect_calendar_signals({}, "", today=date(2026, 12, 2), coverage_notes=notes)
        self.assertTrue(any("日历未配置" in note for note in notes))

    def test_atom_limit_and_failure_visible(self):
        client = FakeSecClient()
        cfg = {"form8k_config": {"atom_count": 1}}
        feed = {"adsh": "reported", "updated": "2026-12-01T14:05:00-05:00",
                "filing_date": "2026-12-01", "cik": "0001045810", "items": []}
        notes = []
        with patch.object(client, "get_text", return_value="sample"), patch("src.providers.sec_8k.parse_8k_atom_feed", return_value=[feed]):
            collect_8k_signals(client, cfg, {"reported"}, mode="intraday", coverage_notes=notes)
        self.assertIn("达到单页上限", str(notes))
        self.assertIn("2026-12-01", str(notes))
        stderr = io.StringIO()
        with patch.object(client, "get_text", side_effect=RuntimeError("private-token")), redirect_stderr(stderr):
            collect_8k_signals(client, cfg, set(), mode="intraday", coverage_notes=notes)
        self.assertIn("Atom 请求或解析失败", str(notes))
        self.assertNotIn("private-token", str(notes) + stderr.getvalue())

    def test_stale_vix_and_pcr_do_not_consume_alerts(self):
        now = datetime(2026, 12, 2, 2, tzinfo=timezone.utc)
        prior_state = {"last_date": "2026-11-25", "alerted_threshold": 20.0}
        rows = [("2026-11-24", 15.0), ("2026-11-25", 37.0)]
        with patch("src.providers.vix.fetch_vix_series", return_value=(rows, "FRED")):
            signals, vix, state = collect_vix_signals({}, prior_state, now=now)
        self.assertEqual((signals, state), ([], prior_state))
        self.assertEqual(vix["date"], "2026-11-25")
        self.assertIn("2026-12-01", vix["coverage"])
        with patch("src.providers.options_sentiment.fetch_cboe_pcr_series", return_value=(rows, "Cboe")):
            signals, pcr = collect_options_sentiment({}, now=now)
        self.assertFalse(signals)
        self.assertIn("暂停新提醒", pcr["coverage"])

    def test_fabricated_model_time_cannot_reach_report(self):
        sig = SmartSignal("RISK", "FORM144", "A", "A", "报告人", "", "拟售十股", event_date="2026-11-24",
                          filing_date="2026-11-22", action_label="拟售")
        bundle = AnalysisBundle("demo", watchlist_signals=[sig])
        with patch("src.llm_summarizer._call_gemini", return_value="今天 09:58 卖出"), patch("src.llm_summarizer._call_deepseek", return_value="[1]"):
            report, engine = summarize_with_fallback(bundle, gemini_key="demo", deepseek_key="demo")
        self.assertEqual(engine, "deepseek")
        self.assertIn("拟售日 2026-11-24", report)
        self.assertIn("实际成交待确认", report)
        self.assertNotIn("09:58", report)
        self.assertIn("逐笔买卖时间未知", describe_time(SmartSignal("RISK", "FORM13F", "", "", "", "", "")))
