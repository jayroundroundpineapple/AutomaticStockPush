"""Offline unit tests for XML parsers, ETF share diff, analyzer consensus, LLM fallback, and PushPlus."""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from src.analyzer import AnalysisBundle, SmartSignal, collect_spotlight_profiles, run_sec_analysis  # noqa: E402
from src.etf_tracker import diff_etf_snapshots  # noqa: E402
from src.llm_summarizer import summarize_with_fallback  # noqa: E402
from src.notifier import send_pushplus  # noqa: E402
from src.parsers import parse_form144_xml, parse_form4_xml, parse_schedule_13_xml  # noqa: E402


SAMPLE_FORM4_BUY = """<?xml version="1.0"?>
<ownershipDocument>
  <schemaVersion>X0609</schemaVersion>
  <documentType>4</documentType>
  <issuer>
    <issuerCik>0001045810</issuerCik>
    <issuerName>NVIDIA CORP</issuerName>
    <issuerTradingSymbol>NVDA</issuerTradingSymbol>
  </issuer>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerCik>0009990001</rptOwnerCik>
      <rptOwnerName>Doe Jane</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>true</isDirector>
      <isOfficer>false</isOfficer>
      <isTenPercentOwner>false</isTenPercentOwner>
    </reportingOwnerRelationship>
  </reportingOwner>
  <aff10b5One>false</aff10b5One>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-11-25</value></transactionDate>
      <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>5000</value></transactionShares>
        <transactionPricePerShare><value>145.00</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts>
        <sharesOwnedFollowingTransaction><value>25000</value></sharesOwnedFollowingTransaction>
      </postTransactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
"""

SAMPLE_FORM4_10B51_SELL = """<?xml version="1.0"?>
<ownershipDocument>
  <issuer>
    <issuerCik>0001045810</issuerCik>
    <issuerName>NVIDIA CORP</issuerName>
    <issuerTradingSymbol>NVDA</issuerTradingSymbol>
  </issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0009990002</rptOwnerCik><rptOwnerName>Exec Bot</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isOfficer>true</isOfficer><officerTitle>EVP</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <aff10b5One>true</aff10b5One>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-11-25</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>10000</value></transactionShares>
        <transactionPricePerShare><value>150.00</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode>
      </transactionAmounts>
      <postTransactionAmounts>
        <sharesOwnedFollowingTransaction><value>90000</value></sharesOwnedFollowingTransaction>
      </postTransactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>
"""

SAMPLE_13D = """<?xml version="1.0" encoding="UTF-8"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/schedule13D">
  <schemaVersion>X0202</schemaVersion>
  <headerData>
    <submissionType>SCHEDULE 13D</submissionType>
    <filerInfo><filer><filerCredentials><cik>0001791786</cik></filerCredentials></filer></filerInfo>
  </headerData>
  <formData>
    <coverPageHeader>
      <issuerInfo>
        <issuerCIK>0002023554</issuerCIK>
        <issuerCusips><issuerCusipNumber>800000100</issuerCusipNumber></issuerCusips>
        <issuerName>Sandisk Corp</issuerName>
      </issuerInfo>
    </coverPageHeader>
    <reportingPersons>
      <reportingPersonInfo>
        <reportingPersonCIK>0001791786</reportingPersonCIK>
        <reportingPersonName>Elliott Investment Management L.P.</reportingPersonName>
        <aggregateAmountOwned>12000000</aggregateAmountOwned>
        <percentOfClass>6.4</percentOfClass>
      </reportingPersonInfo>
    </reportingPersons>
    <items1To7>
      <item4><transactionPurpose>Urge board to accelerate share repurchases.</transactionPurpose></item4>
    </items1To7>
  </formData>
</edgarSubmission>
"""

SAMPLE_13G = """<?xml version="1.0" encoding="UTF-8"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/schedule13g">
  <schemaVersion>X0202</schemaVersion>
  <headerData>
    <submissionType>SCHEDULE 13G/A</submissionType>
    <previousAccessionNumber>0001541617-26-000001</previousAccessionNumber>
    <filerInfo><filer><filerCredentials><cik>0001541617</cik></filerCredentials></filer></filerInfo>
  </headerData>
  <formData>
    <coverPageHeader>
      <issuerInfo>
        <issuerCik>0001181412</issuerCik>
        <issuerName>SPACE EXPLORATION TECHNOLOGIES CORP</issuerName>
      </issuerInfo>
    </coverPageHeader>
    <coverPageHeaderReportingPersonDetails>
      <reportingPersonName>Altimeter Capital Management, LP</reportingPersonName>
      <reportingPersonBeneficiallyOwnedAggregateNumberOfShares>9500000</reportingPersonBeneficiallyOwnedAggregateNumberOfShares>
      <classPercent>5.8</classPercent>
    </coverPageHeaderReportingPersonDetails>
  </formData>
</edgarSubmission>
"""

SAMPLE_FORM144_DISCRETIONARY = """<?xml version="1.0" encoding="UTF-8"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/ownership">
  <headerData><submissionType>144</submissionType></headerData>
  <formData>
    <issuerInfo>
      <issuerCik>0000723125</issuerCik>
      <issuerName>MICRON TECHNOLOGY, INC.</issuerName>
      <nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>SUMIT SADANA</nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>
      <relationshipsToIssuer><relationshipToIssuer>Officer</relationshipToIssuer></relationshipsToIssuer>
    </issuerInfo>
    <securitiesInformation>
      <noOfUnitsSold>14000</noOfUnitsSold>
      <aggregateMarketValue>11407062.80</aggregateMarketValue>
      <approxSaleDate>11/11/2026</approxSaleDate>
    </securitiesInformation>
    <noticeSignature><noticeDate>11/12/2026</noticeDate><planAdoptionDates/></noticeSignature>
  </formData>
</edgarSubmission>
"""

SAMPLE_FORM144_10B51 = """<?xml version="1.0" encoding="UTF-8"?>
<edgarSubmission xmlns="http://www.sec.gov/edgar/ownership">
  <headerData><submissionType>144</submissionType></headerData>
  <formData>
    <issuerInfo>
      <issuerCik>0001045810</issuerCik>
      <issuerName>NVIDIA CORP</issuerName>
      <nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>Teter Timothy S.</nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>
      <relationshipsToIssuer><relationshipToIssuer>Officer</relationshipToIssuer></relationshipsToIssuer>
    </issuerInfo>
    <securitiesInformation>
      <noOfUnitsSold>30000</noOfUnitsSold>
      <aggregateMarketValue>4542782.00</aggregateMarketValue>
      <approxSaleDate>11/19/2026</approxSaleDate>
    </securitiesInformation>
    <noticeSignature>
      <noticeDate>11/19/2026</noticeDate>
      <planAdoptionDates><planAdoptionDate>05/22/2026</planAdoptionDate></planAdoptionDates>
    </noticeSignature>
  </formData>
</edgarSubmission>
"""


class FakeSecClient:
    def load_company_tickers(self):
        return {
            "NVDA": {"ticker": "NVDA", "cik": "0001045810", "title": "NVIDIA CORP"},
            "SNDK": {"ticker": "SNDK", "cik": "0002023554", "title": "Sandisk Corp"},
            "SPCX": {"ticker": "SPCX", "cik": "0001181412", "title": "SPACE EXPLORATION TECHNOLOGIES CORP"},
        }

    def cik_for_ticker(self, ticker: str):
        return self.load_company_tickers().get(ticker, {}).get("cik")

    def ticker_for_cik(self, cik: str):
        rev = {v["cik"]: k for k, v in self.load_company_tickers().items()}
        return rev.get(cik.zfill(10))

    def get_submissions(self, cik10: str):
        if cik10 == "0001045810":
            return {
                "tickers": ["NVDA"],
                "name": "NVIDIA CORP",
                "filings": {
                    "recent": {
                        "form": ["4", "4", "144", "144"],
                        "filingDate": ["2099-01-01", "2099-01-01", "2099-01-01", "2099-01-01"],
                        "accessionNumber": [
                            "0001045810-99-000001",
                            "0001045810-99-000002",
                            "0001045810-99-000144",
                            "0001045810-99-000145",
                        ],
                        "primaryDocument": [
                            "xslF345X06/form4a.xml",
                            "xslF345X06/form4b.xml",
                            "xsl144X01/primary_doc.xml",
                            "xsl144X01/primary_doc.xml",
                        ],
                    }
                },
            }
        if cik10 == "0001791786":
            return {
                "tickers": [],
                "name": "Elliott",
                "filings": {
                    "recent": {
                        "form": ["SCHEDULE 13D"],
                        "filingDate": ["2099-01-01"],
                        "accessionNumber": ["0001791786-99-000001"],
                        "primaryDocument": ["primary_doc.xml"],
                    }
                },
            }
        return {"filings": {"recent": {"form": [], "filingDate": [], "accessionNumber": [], "primaryDocument": []}}}

    def search_efts(self, forms, days_back=2, size=80):
        return []

    def get_text(self, url: str) -> str:
        if "000104581099000001" in url:
            return SAMPLE_FORM4_BUY
        if "000104581099000002" in url:
            return SAMPLE_FORM4_10B51_SELL
        if "000104581099000144" in url or "000104581099000145" in url:
            return SAMPLE_FORM144_DISCRETIONARY
        if "000179178699000001" in url:
            return SAMPLE_13D
        raise RuntimeError("not found")

    @staticmethod
    def build_archive_url(dir_cik: str, accession: str, filename: str) -> str:
        return f"https://www.sec.gov/Archives/edgar/data/{int(dir_cik)}/{accession.replace('-', '')}/{filename}"

    @staticmethod
    def build_human_index_url(dir_cik: str, accession: str) -> str:
        return f"https://www.sec.gov/Archives/edgar/data/{int(dir_cik)}/{accession.replace('-', '')}/{accession}-index.htm"


class PipelineTests(unittest.TestCase):
    def test_parse_form4_buy_and_10b51(self):
        txs = parse_form4_xml(SAMPLE_FORM4_BUY, "acc1", "2026-11-25")
        self.assertEqual(len(txs), 1)
        self.assertEqual(txs[0].ticker, "NVDA")
        self.assertEqual(txs[0].transaction_code, "P")
        self.assertFalse(txs[0].is_10b5_1)
        self.assertAlmostEqual(txs[0].value_usd, 725000.0)
        self.assertAlmostEqual(txs[0].pct_of_position, 25.0)  # 5000 / (25000 - 5000)

        txs_sell = parse_form4_xml(SAMPLE_FORM4_10B51_SELL, "acc2", "2026-11-25")
        self.assertTrue(txs_sell[0].is_10b5_1)
        self.assertEqual(txs_sell[0].transaction_code, "S")

    def test_parse_schedule_13d_and_13g(self):
        f13d = parse_schedule_13_xml(SAMPLE_13D, "acc13d", "2026-11-25", fallback_ticker="SNDK")
        self.assertIsNotNone(f13d)
        self.assertEqual(f13d.form_type, "SCHEDULE 13D")
        self.assertEqual(f13d.filer_cik, "0001791786")
        self.assertAlmostEqual(f13d.percent_of_class, 6.4)
        self.assertIn("share repurchases", f13d.purpose_text)

        f13g = parse_schedule_13_xml(SAMPLE_13G, "acc13g", "2026-11-25", fallback_ticker="SPCX")
        self.assertIsNotNone(f13g)
        self.assertEqual(f13g.form_type, "SCHEDULE 13G/A")
        self.assertEqual(f13g.shares_owned, 9500000.0)
        self.assertAlmostEqual(f13g.percent_of_class, 5.8)

    def test_etf_diff_by_shares(self):
        prev = {
            "ARKK": {"TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 1000, "share_price": 300.0, "weight": 10.0}},
            "ARKW": {"TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 500, "share_price": 300.0, "weight": 5.0}},
        }
        curr = {
            "ARKK": {
                "TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 1200, "share_price": 310.0, "weight": 11.0, "date": "2026-11-25"},
                "PLTR": {"ticker": "PLTR", "company": "Palantir", "shares": 2000, "share_price": 60.0, "weight": 2.0, "date": "2026-11-25"},
            },
            "ARKW": {
                "TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 600, "share_price": 310.0, "weight": 6.0, "date": "2026-11-25"},
                "PLTR": {"ticker": "PLTR", "company": "Palantir", "shares": 1000, "share_price": 60.0, "weight": 1.5, "date": "2026-11-25"},
            },
        }
        deltas = diff_etf_snapshots(prev, curr)
        actions = {(d.etf, d.ticker): d.action for d in deltas}
        self.assertEqual(actions[("ARKK", "TSLA")], "INCREASE")
        self.assertEqual(actions[("ARKK", "PLTR")], "NEW")

    def test_analyzer_and_non_watchlist_consensus(self):
        cfg = {
            "watchlist": {"core_tickers": ["NVDA", "SNDK"], "qqq_proxy_components": []},
            "elite_ciks": [{"cik": "0001791786", "name": "Elliott", "tier": "activist"}],
            "passive_giant_keywords": ["VANGUARD"],
            "thresholds": {"min_insider_buy_usd": 50000, "etf_consensus_min_funds": 2},
        }
        prev = {
            "ARKK": {"TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 100, "share_price": 300.0, "weight": 1.0}},
            "ARKW": {"TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 100, "share_price": 300.0, "weight": 1.0}},
        }
        curr = {
            "ARKK": {
                "TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 100, "share_price": 300.0, "weight": 1.0},
                "PLTR": {"ticker": "PLTR", "company": "Palantir", "shares": 2000, "share_price": 60.0, "weight": 2.0},
            },
            "ARKW": {
                "TSLA": {"ticker": "TSLA", "company": "Tesla", "shares": 100, "share_price": 300.0, "weight": 1.0},
                "PLTR": {"ticker": "PLTR", "company": "Palantir", "shares": 1000, "share_price": 60.0, "weight": 1.5},
            },
        }
        deltas = diff_etf_snapshots(prev, curr, "2026-11-25")
        bundle, seen, hist = run_sec_analysis(
            FakeSecClient(), cfg, set(), {}, deltas, [], days_back=2, mode="daily"
        )
        self.assertGreaterEqual(bundle.stats["watchlist_hits"], 3)  # NVDA buy + NVDA Form 144 + SNDK 13D
        self.assertEqual(bundle.stats["form144_parsed"], 1)  # deduplicated Form 144 pair
        self.assertTrue(any(s.source == "FORM144" and s.ticker == "NVDA" for s in bundle.watchlist_signals))
        self.assertTrue(any(s.ticker == "PLTR" for s in bundle.non_watchlist_consensus))
        self.assertIn("0001791786-99-000001", seen)
        self.assertIn("0001791786:0002023554", hist)

    def test_llm_three_tier_fallback(self):
        bundle = AnalysisBundle(
            generated_at="2026-11-27 10:30:00 CST",
            watchlist_signals=[
                SmartSignal("OPPORTUNITY", "FORM4", "NVDA", "NVIDIA", "Director", "insider", "买入 $725,000", 725000, is_watchlist=True)
            ],
        )
        with patch("src.llm_summarizer._call_gemini", side_effect=RuntimeError("quota")), \
             patch("src.llm_summarizer._call_deepseek", return_value="[1]"):
            text, engine = summarize_with_fallback(bundle, gemini_key="g", deepseek_key="d")
            self.assertEqual(engine, "deepseek")
            self.assertIn("DeepSeek", text)

        with patch("src.llm_summarizer._call_gemini", side_effect=RuntimeError("quota")), \
             patch("src.llm_summarizer._call_deepseek", side_effect=RuntimeError("down")):
            text, engine = summarize_with_fallback(bundle, gemini_key="g", deepseek_key="d")
            self.assertEqual(engine, "template")
            self.assertIn("默认模板兜底", text)
            self.assertIn("NVDA", text)
            self.assertIn("英伟达", text)
            self.assertIn("SEC Form 4 公告", text)
            self.assertNotIn("|---", text)

        # Verify ark_trades alone also triggers LLM path instead of skipping, and multi-fund ARK aggregation works cleanly
        ark_only = AnalysisBundle(
            generated_at="2026-11-27 11:30:00 CST",
            ark_trades=[
                {"etf": "ARKK", "date": "2026-11-25", "ticker": "ANT", "company": "Anthropic", "direction": "Buy", "shares": 2000, "etf_percent": 0.2},
                {"etf": "ARKW", "date": "2026-11-25", "ticker": "ANT", "company": "Anthropic", "direction": "Buy", "shares": 1000, "etf_percent": 0.1},
            ],
        )
        raw_ark_md, ark_engine = summarize_with_fallback(ark_only, enable_llm=False)
        self.assertEqual(ark_engine, "template")
        self.assertIn("2只ETF齐买", raw_ark_md)
        self.assertIn("3,000", raw_ark_md)

        with patch("src.llm_summarizer._call_gemini", return_value="[1]"):
            text, engine = summarize_with_fallback(ark_only, gemini_key="g", deepseek_key="d")
            self.assertEqual(engine, "gemini")

    def test_13d_amendment_exit_and_specialist_ranking(self):
        cfg = {
            "watchlist": {"core_tickers": [], "qqq_proxy_components": []},
            "elite_ciks": [],
            "passive_giant_keywords": ["VANGUARD"],
            "thresholds": {"min_insider_buy_usd": 50000, "etf_consensus_min_funds": 2},
        }
        client = FakeSecClient()
        exit_13da = SAMPLE_13D.replace("<issuerCIK>0002023554</issuerCIK>", "<issuerCIK>0009991111</issuerCIK>") \
            .replace("<issuerName>Sandisk Corp</issuerName>", "<issuerName>Exit Corp</issuerName>") \
            .replace("<submissionType>SCHEDULE 13D</submissionType>", "<submissionType>SCHEDULE 13D/A</submissionType>") \
            .replace("<percentOfClass>6.4</percentOfClass>", "<percentOfClass>3.82</percentOfClass>")
        spec_13g = SAMPLE_13G.replace("<issuerCik>0001181412</issuerCik>", "<issuerCik>0009992222</issuerCik>") \
            .replace("<issuerName>SPACE EXPLORATION TECHNOLOGIES CORP</issuerName>", "<issuerName>BioTech Corp</issuerName>") \
            .replace("Altimeter Capital Management, LP", "OrbiMed Advisors LLC")

        with patch.object(client, "search_efts", side_effect=[
            [
                {"_id": "0001111111-26-000001:primary_doc.xml", "_source": {"ciks": ["0001111111"], "form": "SCHEDULE 13D/A", "file_date": "2026-11-25"}},
                {"_id": "0002222222-26-000001:primary_doc.xml", "_source": {"ciks": ["0002222222"], "form": "SCHEDULE 13G/A", "file_date": "2026-11-25"}},
            ],
            [],
        ]), patch.object(client, "get_text", side_effect=[exit_13da, spec_13g]):
            bundle, _, _ = run_sec_analysis(client, cfg, set(), {}, [], [], days_back=2, mode="daily")
            self.assertEqual(len(bundle.risk_signals), 1)
            self.assertEqual(bundle.risk_signals[0].action_label, "持股披露低于5%")
            self.assertEqual(len(bundle.opportunity_signals), 1)
            self.assertGreaterEqual(bundle.opportunity_signals[0].score, 90)

    def test_merger_13d_filter(self):
        from src.analyzer import _is_merger_or_structural_13d

        self.assertTrue(_is_merger_or_structural_13d("Acquired as consideration in the Merger."))
        self.assertFalse(_is_merger_or_structural_13d("Acquired additional shares to increase voting power."))
        self.assertFalse(_is_merger_or_structural_13d("Urge board to accelerate share repurchases."))

    def test_pushplus_dry_run(self):
        self.assertTrue(send_pushplus("Test", "# Hello", token="", dry_run=True))

    def test_spotlight_profiles(self):
        etf_snap = {
            "ARKK": {"NVDA": {"shares": 953001, "market_value": 148077295, "weight": 2.56, "date": "2026-11-25"}},
            "ARKQ": {"SPCX": {"shares": 1178486, "market_value": 148265324, "weight": 10.08, "date": "2026-11-25"}},
        }
        trades = [{"etf": "ARKK", "date": "2026-11-25", "ticker": "SPCX", "direction": "Buy", "shares": 37788}]
        profs = collect_spotlight_profiles(FakeSecClient(), ["NVDA", "SPCX"], etf_snapshot=etf_snap, ark_trades=trades)
        self.assertEqual([p["ticker"] for p in profs], ["NVDA", "SPCX"])
        self.assertIn("2026-11-25", profs[0]["etf_summary"])
        self.assertIn("953,001", profs[0]["etf_summary"])
        self.assertIn("37,788", profs[1]["etf_summary"])
        self.assertIn("f13_latest", profs[0])
        self.assertEqual(len(profs[0]["form144_latest"]), 1)  # deduplicated identical Form 144 pair
        self.assertIn("SUMIT SADANA", profs[0]["form144_latest"][0])

    def test_parse_form144_xml(self):
        f1 = parse_form144_xml(SAMPLE_FORM144_DISCRETIONARY, "acc144a", "2026-11-12", fallback_ticker="MU")
        self.assertIsNotNone(f1)
        self.assertFalse(f1.is_10b5_1)
        self.assertEqual(f1.approx_sale_date, "2026-11-11")
        self.assertEqual(f1.seller_name, "SUMIT SADANA")
        self.assertEqual(f1.shares, 14000.0)

        f2 = parse_form144_xml(SAMPLE_FORM144_10B51, "acc144b", "2026-11-19", fallback_ticker="NVDA")
        self.assertIsNotNone(f2)
        self.assertTrue(f2.is_10b5_1)
        self.assertEqual(f2.plan_adoption_date, "2026-05-22")
        self.assertEqual(f2.approx_sale_date, "2026-11-19")

    def test_role_translation(self):
        from src.analyzer import _translate_role

        self.assertIn("首席会计官", _translate_role("VP, Chief Accounting Officer"))
        self.assertIn("法务长", _translate_role("EVP, General Counsel and Secretary"))
        self.assertEqual(_translate_role("Group Pres, EMEA"), "区域总裁")

    def test_phase1_watchlist_30_institutions(self):
        import json

        with open(os.path.join(ROOT_DIR, "config", "watchlist.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertGreaterEqual(len(cfg["elite_ciks"]), 30)
        for entry in cfg["elite_ciks"]:
            self.assertEqual(len(entry["cik"]), 10)
            self.assertTrue(entry["cik"].isdigit())
            self.assertIn("track_13f_holdings", entry)

    def test_phase1_8k_atom_and_vix_and_fast_channel(self):
        from src.analyzer import merge_provider_signals
        from src.llm_summarizer import render_fast_alert_markdown, render_fallback_markdown
        from src.notifier import send_bark, send_webhook
        from src.providers.sec_8k import collect_8k_signals, parse_8k_atom_feed
        from src.providers.vix import evaluate_vix_signals, parse_cboe_vix_csv, parse_fred_vix_csv

        atom_xml = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>8-K - NVIDIA CORP (0001045810) (Filer)</title>
    <link href="https://www.sec.gov/Archives/edgar/data/1045810/000104581026000088/0001045810-26-000088-index.htm"/>
    <summary>AccNo: 0001045810-26-000088 Items 5.02, 9.01</summary>
    <updated>2026-12-01T14:05:12-05:00</updated>
  </entry>
</feed>"""
        entries = parse_8k_atom_feed(atom_xml)
        self.assertEqual(len(entries), 1)
        self.assertIn("5.02", entries[0]["items"])

        client = FakeSecClient()
        cfg = {
            "watchlist": {"core_tickers": ["NVDA"], "qqq_proxy_components": [], "sector_watch": {}},
            "form8k_config": {"enabled": True, "use_atom_feed": True, "high_signal_items": ["5.02", "4.02"]},
        }
        with patch.object(client, "get_text", return_value=atom_xml):
            sigs_8k, seen_8k = collect_8k_signals(client, cfg, set(), days_back=1, mode="intraday")
        self.assertEqual(len(sigs_8k), 1)
        self.assertEqual(sigs_8k[0].source, "FORM8K")
        self.assertIn("0001045810-26-000088", seen_8k)

        rows = parse_fred_vix_csv("observation_date,VIXCLS\n2026-11-28,17.50\n2026-12-01,21.40\n")
        self.assertEqual(rows, [("2026-11-28", 17.5), ("2026-12-01", 21.4)])
        self.assertEqual(
            parse_cboe_vix_csv("DATE,OPEN,HIGH,LOW,CLOSE\n11/28/2026,17,18,16,17.5\n12/01/2026,18,22,18,21.4\n"),
            rows,
        )
        vix_cfg = {"levels": [20.0, 25.0, 30.0], "daily_spike_pct": 15.0, "reset_level": 18.0}
        sigs_vix, snap, st1 = evaluate_vix_signals(rows, vix_cfg, {}, source_name="FRED")
        self.assertEqual(len(sigs_vix), 1)
        self.assertEqual(st1["alerted_threshold"], 20.0)
        sigs_vix2, _, st2 = evaluate_vix_signals(rows + [("2026-12-02", 21.8)], vix_cfg, st1, source_name="FRED")
        self.assertEqual(len(sigs_vix2), 0)
        _, _, st3 = evaluate_vix_signals(rows + [("2026-12-02", 21.8), ("2026-12-03", 16.5)], vix_cfg, st2, source_name="FRED")
        self.assertEqual(st3["alerted_threshold"], 0.0)

        bundle = AnalysisBundle(generated_at="2026-12-01 18:30:00 CST", vix_snapshot=snap)
        merge_provider_signals(bundle, sigs_8k + sigs_vix)
        self.assertEqual(bundle.stats["form8k_signals"], 1)
        self.assertEqual(bundle.stats["vix_signals"], 1)

        fast_md = render_fast_alert_markdown(bundle, min_score=85)
        self.assertIn("美股聪明钱极速快讯", fast_md)
        self.assertIn("NVDA", fast_md)
        self.assertIn("宏观恐慌温度计 (VIX)", render_fallback_markdown(bundle))
        self.assertTrue(send_bark("Test", fast_md, "https://example.com/bark", dry_run=True))
        self.assertTrue(send_webhook("Test", fast_md, "https://example.com/hook", dry_run=True))

    def test_phase1_configurable_13f_and_cache(self):
        class Fake13FClient(FakeSecClient):
            def __init__(self):
                self.xml_calls = 0

            def get_submissions(self, cik10: str):
                if cik10 == "0001040273":
                    return {
                        "filings": {
                            "recent": {
                                "form": ["13F-HR", "13F-HR"],
                                "filingDate": ["2026-11-17", "2026-08-15"],
                                "accessionNumber": ["acc_q3", "acc_q2"],
                                "reportDate": ["2026-09-30", "2026-06-30"],
                                "primaryDocument": ["primary_doc.xml", "primary_doc.xml"],
                            }
                        }
                    }
                return {"name": "NVIDIA CORP", "filings": {"recent": {"form": [], "filingDate": [], "accessionNumber": [], "primaryDocument": []}}}

            def fetch_filing_index_json(self, dir_cik: str, accession: str):
                return {"directory": {"item": [{"name": "infotable.xml"}]}}

            def get_text(self, url: str) -> str:
                self.xml_calls += 1
                sh = "150000" if "acc_q3" in url else "100000"
                return f"<informationTable><infoTable><nameOfIssuer>NVIDIA CORP</nameOfIssuer><cusip>67066G104</cusip><titleOfClass>COM</titleOfClass><value>500000</value><shrsOrPrnAmt><sshPrnamtType>SH</sshPrnamtType><sshPrnamt>{sh}</sshPrnamt></shrsOrPrnAmt></infoTable></informationTable>"

        fc = Fake13FClient()
        cache: dict = {}
        cfg = {
            "watchlist": {"issuer_aliases": {"NVDA": ["NVIDIA"]}},
            "elite_ciks": [{"cik": "0001040273", "name": "Third Point LLC (Dan Loeb)", "tier": "activist", "track_13f_holdings": True}],
        }
        p1 = collect_spotlight_profiles(fc, ["NVDA"], cfg=cfg, cache_13f=cache)
        self.assertEqual(fc.xml_calls, 2)
        self.assertTrue(any("Third Point LLC" in line and "+50.0%" in line for line in p1[0]["f13_latest"]))
        p2 = collect_spotlight_profiles(fc, ["NVDA"], cfg=cfg, cache_13f=cache)
        self.assertEqual(fc.xml_calls, 2)
        self.assertEqual(p1[0]["f13_latest"], p2[0]["f13_latest"])

    def test_phase2_cn_smart_money_pipeline(self):
        import json
        from src.cn_analyzer import run_cn_analysis
        from src.cn_summarizer import render_cn_fast_alert_markdown, summarize_cn_with_fallback

        with open(os.path.join(ROOT_DIR, "config", "cn_watchlist.json"), encoding="utf-8") as f:
            cn_cfg = json.load(f)
        self.assertIn("endpoints", cn_cfg)
        self.assertGreaterEqual(len(cn_cfg["watchlist"]["core_stocks"]), 5)

        class FakeCnClient:
            def fetch_major_notices(self, page_size=60, pages=1):
                return [
                    {"id": "n1", "code": "688981", "name": "测试芯片", "title": "关于收到立案调查告知书的公告", "notice_date": "2026-12-01", "url": ""},
                    {"id": "n2", "code": "000001", "name": "测试银行", "title": "关于以集中竞价交易方式回购公司股份方案", "notice_date": "2026-12-01", "url": ""},
                    {"id": "n3", "code": "000002", "name": "测试地产", "title": "关于召开年度股东大会的通知", "notice_date": "2026-12-01", "url": ""},
                ]

            def fetch_holder_changes(self, page_size=60):
                return [
                    {"code": "600519", "name": "测试消费", "holder": "控股股东", "direction": "增持", "shares": 50000, "change_ratio_pct": 0.04, "after_ratio_pct": 54.04, "avg_price": 1500.0, "est_value_cny": 75000000.0, "event_date": "2026-12-01", "notice_date": "2026-12-01", "url": ""},
                ]

            def fetch_lhb_institution_stats(self, page_size=80):
                return [
                    {"code": "002230", "name": "测试AI", "trade_date": "2026-12-01", "close_price": 50.0, "change_pct": 10.0, "buy_seats": 3, "sell_seats": 1, "buy_amt_cny": 180000000.0, "sell_amt_cny": 20000000.0, "net_buy_cny": 160000000.0, "reason": "涨停", "url": ""},
                ]

            def fetch_block_trades(self, page_size=80):
                return [
                    {"code": "000999", "name": "测试医药", "trade_date": "2026-12-01", "deal_price": 40.0, "close_price": 45.0, "premium_pct": -11.11, "amount_cny": 60000000.0, "buyer": "普通营业部", "seller": "大股东席位", "url": ""},
                    {"code": "300750", "name": "测试电池", "trade_date": "2026-12-01", "deal_price": 250.0, "close_price": 250.0, "premium_pct": 0.0, "amount_cny": 90000000.0, "buyer": "机构专用", "seller": "普通营业部", "url": ""},
                ]

            def fetch_etf_snapshots(self, etf_cfgs):
                return {"510300": {"code": "510300", "name": "沪深300ETF", "role": "大盘蓝筹宽基", "price": 4.0, "change_pct": 1.2, "turnover_cny": 5e9, "shares": 1.05e10, "quote_date": "2026-12-01"}}

        prev_etf = {"510300": {"code": "510300", "shares": 1.0e10, "price": 3.95, "quote_date": "2026-11-30"}}
        bundle, seen, curr_etf = run_cn_analysis(FakeCnClient(), cn_cfg, set(), prev_etf, mode="daily")
        self.assertIn("notice:n1", seen)
        self.assertNotIn("notice:n3", seen)
        self.assertTrue(any(s.ticker == "688981" and s.signal_type == "RISK" for s in bundle.risk_signals))
        self.assertTrue(any(s.ticker == "600519" and s.source == "CN_HOLDER" for s in bundle.watchlist_signals))
        self.assertTrue(any(s.ticker == "002230" and s.source == "CN_LHB" for s in bundle.non_watchlist_consensus))
        self.assertTrue(any(s.ticker == "000999" and s.source == "CN_BLOCK" for s in bundle.risk_signals))
        self.assertTrue(any(s.ticker == "300750" and s.source == "CN_BLOCK" for s in bundle.watchlist_signals))
        self.assertFalse(any(s.ticker == "300750" and s.source == "CN_BLOCK" for s in bundle.opportunity_signals))
        self.assertAlmostEqual(bundle.etf_flows[0].est_flow_cny, 2.0e9)
        self.assertIn("510300", curr_etf)

        md_daily, eng = summarize_cn_with_fallback(bundle, mode="daily", enable_llm=False)
        self.assertEqual(eng, "template")
        self.assertIn("A股聪明钱每日汇总晚报", md_daily)
        self.assertNotIn("|---", md_daily)

        md_fast = render_cn_fast_alert_markdown(bundle, min_score=85)
        self.assertIn("A股聪明钱极速快讯", md_fast)
        self.assertIn("688981", md_fast)

    def test_phase3_calendar_and_options_sentiment(self):
        import json
        from datetime import date
        from src.analyzer import merge_provider_signals
        from src.llm_summarizer import render_fallback_markdown
        from src.providers.calendar import evaluate_earnings_entries, evaluate_macro_events
        from src.providers.options_sentiment import evaluate_pcr_sentiment, parse_cboe_pcr_csv

        with open(os.path.join(ROOT_DIR, "config", "macro_events.json"), encoding="utf-8") as f:
            macro_data = json.load(f)
        self.assertGreaterEqual(len(macro_data["events"]), 5)

        today = date(2026, 12, 9)
        e_entries = [
            {"symbol": "NVDA", "date": "2026-12-10", "hour": "amc", "epsEstimate": 1.15},
            {"symbol": "MSFT", "date": "2026-12-15", "hour": "bmo", "epsEstimate": 3.40},
            {"symbol": "UNWATCHED", "date": "2026-12-10", "hour": "bmo", "epsEstimate": 0.50},
        ]
        e_sigs, e_up = evaluate_earnings_entries(e_entries, {"NVDA", "MSFT"}, {"NVDA"}, today)
        self.assertEqual(len(e_up), 2)
        self.assertEqual(len(e_sigs), 1)  # only NVDA is <= 3 days away
        self.assertEqual(e_sigs[0].source, "EARNINGS_CAL")
        self.assertGreaterEqual(e_sigs[0].score, 80)

        m_sigs, m_up = evaluate_macro_events(macro_data["events"], today, window_days=10)
        self.assertTrue(any("CPI" in item["label"] for item in m_up))
        self.assertEqual(len(m_sigs), 1)  # 2026-12-10 CPI is T-1
        self.assertEqual(m_sigs[0].source, "MACRO_CAL")

        pcr_csv = "CBOE EQUITY PUT/CALL RATIO\nDATE,CALL,PUT,TOTAL,P/C Ratio\n12/08/2026,1000,700,1700,0.70\n12/09/2026,1000,1220,2220,1.22\n"
        rows = parse_cboe_pcr_csv(pcr_csv)
        self.assertEqual(rows, [("2026-12-08", 0.7), ("2026-12-09", 1.22)])

        opt_cfg = {"extreme_fear_pcr": 1.15, "extreme_greed_pcr": 0.55}
        p_sigs, p_snap = evaluate_pcr_sentiment(rows, opt_cfg)
        self.assertEqual(len(p_sigs), 1)
        self.assertEqual(p_sigs[0].signal_type, "OPPORTUNITY")
        self.assertAlmostEqual(p_snap["pcr"], 1.22)

        greed_sigs, _ = evaluate_pcr_sentiment([("2026-12-08", 0.60), ("2026-12-09", 0.48)], opt_cfg)
        self.assertEqual(len(greed_sigs), 1)
        self.assertEqual(greed_sigs[0].signal_type, "RISK")

        bundle = AnalysisBundle(
            generated_at="2026-12-09 09:30:00 CST",
            options_sentiment=p_snap,
            upcoming_events=m_up + e_up,
        )
        merge_provider_signals(bundle, e_sigs + m_sigs + p_sigs)
        self.assertEqual(bundle.stats["calendar_signals"], 2)
        self.assertEqual(bundle.stats["options_signals"], 1)

        md = render_fallback_markdown(bundle)
        self.assertIn("期权情绪温度计 (Put/Call)", md)
        self.assertIn("未来 7 天关键事件日历", md)
        self.assertIn("CPI", md)


if __name__ == "__main__":
    unittest.main()
