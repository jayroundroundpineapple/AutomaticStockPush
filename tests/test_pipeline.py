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
             patch("src.llm_summarizer._call_deepseek", return_value="> 摘要引擎：`DeepSeek`\n\n测试摘要"):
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

        with patch("src.llm_summarizer._call_gemini", return_value="> 摘要引擎：`Gemini`\n\nARKK 买入 SPCX"):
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
            self.assertEqual(bundle.risk_signals[0].action_label, "跌破5%撤退")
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


if __name__ == "__main__":
    unittest.main()
