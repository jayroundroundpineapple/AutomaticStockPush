"""13F 全量画像的单元测试：拆股、清仓措辞、阈值、共振、渲染。

全部离线：用 FakeClient 模拟 SEC 的 submissions / index.json / informationTable，
用 mapper_fn 模拟 OpenFIGI，不产生任何网络请求。
"""

from __future__ import annotations

import json
import unittest

from src.sec13f import (
    Holding,
    _pick_entries,
    _pick_figi_entry,
    build_resonance,
    build_thirteen_f_profile,
    detect_splits,
    diff_fund,
    render_profile_markdown,
    resolve_funds,
    rule_conclusion,
)

TICKERS = {
    "037833100": ("AAPL", "APPLE INC", "Common Stock"),
    "594918104": ("MSFT", "MICROSOFT CORP", "Common Stock"),
    "67066G104": ("NVDA", "NVIDIA CORP", "Common Stock"),
    "30231G102": ("XOM", "EXXON MOBIL CORP", "Common Stock"),
    "464287200": ("IVV", "ISHARES CORE S&P 500 ETF", "ETP"),
    "02079K305": ("GOOGL", "ALPHABET INC", "Common Stock"),
    "532457108": ("LLY", "ELI LILLY & CO", "Common Stock"),
}


def hold(cusip: str, shares: float, value: float, issuer: str = "") -> Holding:
    _, name, _ = TICKERS.get(cusip, ("", cusip, ""))
    return Holding(cusip=cusip, issuer=issuer or name, klass="COM", shares=shares, value=value)


def fake_mapper(cusips):
    return {
        c: {
            "ticker": TICKERS.get(c, ("", "", ""))[0],
            "name": TICKERS.get(c, ("", "", ""))[1],
            "type": TICKERS.get(c, ("", "", ""))[2],
        }
        for c in cusips
    }


def make_table(rows: list[tuple[str, float, float]]) -> str:
    """rows: [(cusip, shares, value)]"""
    items = []
    for cusip, shares, value in rows:
        _, name, klass = TICKERS.get(cusip, ("", cusip, "COM"))
        name = name.replace("&", "&amp;")
        items.append(
            "<infoTable>"
            f"<nameOfIssuer>{name}</nameOfIssuer>"
            f"<titleOfClass>{klass}</titleOfClass>"
            f"<cusip>{cusip}</cusip>"
            f"<value>{value}</value>"
            "<shrsOrPrnAmt>"
            f"<sshPrnamt>{shares}</sshPrnamt>"
            "<sshPrnamtType>SH</sshPrnamtType>"
            "</shrsOrPrnAmt>"
            "</infoTable>"
        )
    return "<informationTable>" + "".join(items) + "</informationTable>"


class FakeClient:
    """只实现 13F 用到的 4 个方法。"""

    def __init__(self, funds: dict[str, dict[str, tuple[str, str, list[tuple[str, float, float]]]]]):
        # funds: {cik: {accession: (period, filed, rows)}}；CIK 统一补零，和 store 里的口径一致
        self.funds = {str(int(k)).zfill(10): v for k, v in funds.items()}

    def get_submissions(self, cik: str):
        by_acc = self.funds[str(cik)]
        ordered = sorted(by_acc.items(), key=lambda kv: kv[1][0], reverse=True)
        return {
            "filings": {
                "recent": {
                    "form": ["13F-HR"] * len(ordered),
                    "reportDate": [v[0] for _, v in ordered],
                    "filingDate": [v[1] for _, v in ordered],
                    "accessionNumber": [k for k, _ in ordered],
                }
            }
        }

    def fetch_filing_index_json(self, cik: str, adsh: str):
        return {"directory": {"item": [{"name": f"info_{adsh}.xml"}]}}

    def build_archive_url(self, cik: str, adsh: str, filename: str):
        return f"arch://{cik}/{adsh}/{filename}"

    def get_text(self, url: str):
        cik, adsh, _filename = url.replace("arch://", "").split("/")
        rows = self.funds[cik][adsh][2]
        return make_table(rows)

    @staticmethod
    def build_human_index_url(cik: str, adsh: str):
        return f"https://sec.example/{cik}/{adsh}"


TCFG = {
    "top_n": 5,
    "min_weight_pct": 0.5,
    "min_value_usd": 1000,
    "resonance_min_funds": 3,
    "resonance_min_value_usd": 0,
    "resonance_top_n": 8,
    "max_cusips": 100,
}


class SplitTests(unittest.TestCase):
    def test_ten_for_one_split_is_detected_across_funds(self):
        cur = {"67066G104|COM": hold("67066G104", 1000, 100_000)}
        prev = {"67066G104|COM": hold("67066G104", 100, 100_000)}
        split = detect_splits([(cur, prev), (dict(cur), dict(prev))])
        self.assertEqual(split.get("67066G104"), 10.0)

    def test_split_row_is_not_reported_as_900pct_buy(self):
        cur = {
            "037833100|COM": hold("037833100", 100, 10_000),
            "67066G104|COM": hold("67066G104", 1000, 100_000),
        }
        prev = {
            "037833100|COM": hold("037833100", 100, 10_000),
            "67066G104|COM": hold("67066G104", 100, 100_000),
        }
        diff = diff_fund(
            "1", "Fund", "a", cur, 110_000, period="2026-09-30",
            prev=prev, prev_total=110_000, splits={"67066G104": 10.0},
        )
        self.assertEqual(diff.add, [])
        self.assertEqual(diff.trim, [])
        self.assertEqual(diff.new, [])  # 拆股校正后两边都是「没动」，不能冒出"新建"

    def test_single_fund_suspect_split_gets_no_percentage(self):
        # 只有一家持有，共识判不出来，但股数 ×10 且市值没动 → 不给百分比
        cur = {"67066G104|COM": hold("67066G104", 1000, 100_000)}
        prev = {"67066G104|COM": hold("67066G104", 100, 100_000)}
        diff = diff_fund("1", "Fund", "a", cur, 100_000, period="2026-09-30", prev=prev, prev_total=100_000)
        self.assertEqual(diff.add + diff.trim, [])

    def test_normal_doubling_is_still_reported(self):
        cur = {"037833100|COM": hold("037833100", 200, 40_000)}
        prev = {"037833100|COM": hold("037833100", 100, 20_000)}
        diff = diff_fund("1", "Fund", "a", cur, 40_000, period="2026-09-30", prev=prev, prev_total=20_000)
        self.assertEqual(len(diff.add), 1)
        self.assertAlmostEqual(diff.add[0].shares_pct, 100.0)
        self.assertAlmostEqual(diff.add[0].dweight, 0.0)  # 权重没变（价格也没变）


class DiffTests(unittest.TestCase):
    def test_missing_position_is_labelled_not_liquidated(self):
        cur = {"037833100|COM": hold("037833100", 100, 10_000)}
        prev = {
            "037833100|COM": hold("037833100", 100, 10_000),
            "30231G102|COM": hold("30231G102", 100, 10_000),
        }
        diff = diff_fund("1", "Fund", "a", cur, 10_000, period="2026-09-30", prev=prev, prev_total=20_000)
        self.assertEqual(len(diff.exit), 1)
        self.assertEqual(diff.exit[0].cusip, "30231G102")
        self.assertAlmostEqual(diff.exit[0].weight_prev, 50.0)

    def test_no_baseline_never_invents_new_positions(self):
        cur = {
            "037833100|COM": hold("037833100", 100, 10_000),
            "594918104|COM": hold("594918104", 100, 30_000),
        }
        diff = diff_fund("1", "Fund", "a", cur, 40_000, period="2026-09-30")
        self.assertEqual(diff.new, [])
        self.assertEqual([r.cusip for r in diff.top_now], ["594918104", "037833100"])
        self.assertIn("上期基准未取到", diff.note)

    def test_ranking_uses_net_buy_ratio_not_share_percent(self):
        # AAPL 仓位翻倍，但只买了 $1,000（期初组合 1%）；
        # MSFT 只加 10%，但买了 $5,000（期初组合 5%）→ MSFT 应排前面。
        cur = {
            "037833100|COM": hold("037833100", 200, 2_000),
            "594918104|COM": hold("594918104", 110, 50_000),
        }
        prev = {
            "037833100|COM": hold("037833100", 100, 1_000),
            "594918104|COM": hold("594918104", 100, 45_000),
        }
        diff = diff_fund("1", "Fund", "a", cur, 52_000, period="2026-09-30", prev=prev, prev_total=46_000)
        ordered = sorted(diff.add, key=lambda r: r.flow_pct, reverse=True)
        self.assertEqual(ordered[0].cusip, "594918104")
        self.assertGreater(ordered[0].flow_pct, ordered[1].flow_pct)


class IntegrationTests(unittest.TestCase):
    def _client(self):
        # 三家机构同期新建 LLY → 触发共振；一家新建 IVV（ETF，必须被过滤）
        return FakeClient(
            {
                "1": {
                    "A-2026Q3": ("2026-09-30", "2026-11-14", [
                        ("532457108", 100, 50_000), ("037833100", 100, 20_000), ("464287200", 100, 40_000),
                    ]),
                    "A-2026Q2": ("2026-06-30", "2026-08-14", [("037833100", 100, 18_000)]),
                },
                "2": {
                    "B-2026Q3": ("2026-09-30", "2026-11-14", [
                        ("532457108", 200, 90_000), ("594918104", 100, 30_000),
                    ]),
                    "B-2026Q2": ("2026-06-30", "2026-08-14", [
                        ("594918104", 100, 30_000), ("02079K305", 100, 20_000),
                    ]),
                },
                "3": {
                    "C-2026Q3": ("2026-09-30", "2026-11-15", [("532457108", 330, 132_000)]),
                    "C-2026Q2": ("2026-06-30", "2026-08-15", [("532457108", 300, 100_000)]),
                },
            }
        )

    def _profile(self):
        cfg = {
            "elite_ciks": [
                {"cik": "1", "name": "Fund A", "track_13f_holdings": True},
                {"cik": "2", "name": "Fund B", "track_13f_holdings": True},
                {"cik": "3", "name": "Fund C", "track_13f_holdings": True},
            ]
        }
        return build_thirteen_f_profile(
            cfg, TCFG, self._client(),
            table_cache={}, mapper_fn=fake_mapper, progress=False,
        )

    def test_profile_period_and_stats(self):
        profile = self._profile()
        self.assertEqual(profile.period, "2026-09-30")
        self.assertEqual(profile.stats["funds_parsed"], 3)

    def test_etf_positions_are_filtered_out(self):
        profile = self._profile()
        all_rows = [r for f in profile.funds for r in f.new + f.top_now]
        self.assertNotIn("464287200", [r.cusip for r in all_rows])

    def test_three_funds_same_direction_produce_resonance(self):
        profile = self._profile()
        self.assertTrue(profile.resonance)
        top = profile.resonance[0]
        self.assertEqual(top.ticker, "LLY")
        self.assertGreaterEqual(len(top.buyers), 3)

    def test_render_contains_key_sections_and_hedged_wording(self):
        md = render_profile_markdown(self._profile())
        self.assertIn("13F 季度画像", md)
        self.assertIn("多家同向", md)
        self.assertIn("本期未再出现", md)  # 措辞必须是"未再出现"，不能写"清仓"
        self.assertNotIn("清仓卖出", md)
        self.assertIn("不含空头、港股、A 股", md)

    def test_rule_conclusion_has_no_motive_language(self):
        profile = self._profile()
        lines = rule_conclusion(profile)
        self.assertTrue(1 <= len(lines) <= 3)
        joined = "".join(lines)
        for banned in ("看好", "因为", "预计上涨", "有望"):
            self.assertNotIn(banned, joined)

    def test_signals_only_carry_mapped_tickers(self):
        profile = self._profile()
        self.assertTrue(profile.signals)
        self.assertTrue(all(s.ticker for s in profile.signals))
        self.assertTrue(all(s.source == "FORM13F" for s in profile.signals))


class HelperTests(unittest.TestCase):
    def test_pick_entries_falls_back_when_only_amendment_exists(self):
        periods = {
            "2026-09-30": [("13F-HR/A", "2026-11-20", "acc-amend")],
            "2026-06-30": [("13F-HR", "2026-08-14", "acc-q2")],
        }
        latest, prev, note = _pick_entries(periods)
        # 只有修订件不能当完整基准 → 退回上一期，但必须写明原因
        self.assertEqual(latest, ("2026-06-30", "2026-08-14", "acc-q2"))
        self.assertIsNone(prev)
        self.assertIn("只有修订申报", note)

    def test_pick_entries_returns_two_latest_periods(self):
        periods = {
            "2026-09-30": [("13F-HR", "2026-11-14", "a3")],
            "2026-06-30": [("13F-HR", "2026-08-14", "a2")],
            "2026-03-31": [("13F-HR", "2026-05-15", "a1")],
        }
        latest, prev, _ = _pick_entries(periods)
        self.assertEqual(latest[0], "2026-09-30")
        self.assertEqual(prev[0], "2026-06-30")

    def test_openfigi_prefers_us_listing(self):
        item = {
            "data": [
                {"ticker": "0700", "exchCode": "HK", "marketSector": "Equity", "securityType2": "Common Stock", "name": "TENCENT"},
                {"ticker": "TCEHY", "exchCode": "US", "marketSector": "Equity", "securityType2": "ADR", "name": "TENCENT ADR"},
            ]
        }
        entry = _pick_figi_entry("88032Q109", item)
        self.assertEqual(entry["ticker"], "TCEHY")

    def test_openfigi_missing_returns_empty_not_crash(self):
        self.assertEqual(_pick_figi_entry("000000000", {"error": "No identifier found."})["ticker"], "")

    def test_resolve_funds_splits_layers(self):
        cfg = {"elite_ciks": [{"cik": "1", "name": "A (x)", "track_13f_holdings": True}]}
        tcfg = {"funds_b": [{"cik": "2", "name": "B"}], "max_funds": 10}
        funds = resolve_funds(cfg, tcfg)
        self.assertEqual([(f[0], f[2]) for f in funds], [("0000000001", "a"), ("0000000002", "b")])

    def test_build_resonance_requires_three_funds(self):
        from src.sec13f import FundDiff, Row

        diffs = [
            FundDiff(cik=str(i), name=f"F{i}", layer="a", period="2026-09-30",
                     new=[Row(cusip="532457108", klass="COM", issuer="ELI LILLY", kind="new",
                              ticker="LLY", display="LLY", value_now=50_000, weight_now=1.0)])
            for i in range(2)
        ]
        self.assertEqual(build_resonance(diffs, TCFG), [])
        diffs.append(
            FundDiff(cik="9", name="F9", layer="b", period="2026-09-30",
                     new=[Row(cusip="532457108", klass="COM", issuer="ELI LILLY", kind="new",
                              ticker="LLY", display="LLY", value_now=50_000, weight_now=1.0)])
        )
        res = build_resonance(diffs, TCFG)
        self.assertEqual(len(res), 1)
        self.assertEqual(len(res[0].buyers), 3)


class DispatchGatingTests(unittest.TestCase):
    """13F 画像走 SaaS 分发时的档位与置顶逻辑。"""

    BODY = "# 🏦 2026Q3 13F 季度画像\n\n## 🔥 多家同向\n- 🟢 **NVDA**｜5 家新建/加仓"

    def _user(self, plan: str, watchlists: list[dict]):
        from src.saas.store import Subscriber

        return Subscriber(
            id=1,
            sub_code="AP-TEST-0001",
            plan=plan,
            expires_at="2099-01-01T00:00:00+00:00",
            channel_type="pushplus",
            channel_target="tok",
            status="active",
            watchlists=watchlists,
        )

    def _signal(self):
        from src.analyzer import SmartSignal

        return SmartSignal(
            signal_type="OPPORTUNITY",
            source="FORM13F",
            ticker="NVDA",
            company="NVDA",
            actor="Bridgewater Associates",
            actor_tier="elite_13f",
            summary="新建 $320M，占其组合 1.20%",
            filing_date="2026-11-14",
            action_label="13F 新建仓",
            source_label="SEC 13F-HR 季报",
            score=82,
        )

    def test_basic_plan_never_receives_13f(self):
        from src.saas.dispatcher import build_user_message

        built = build_user_message(
            user=self._user("basic_9_9", []),
            market="us",
            mode="13f",
            base_title="🏦 2026Q3 13F 季度画像",
            signals=[self._signal()],
            public_body=self.BODY,
        )
        self.assertIsNone(built)

    def test_pro_without_watchlist_gets_plain_report(self):
        from src.saas.dispatcher import build_user_message

        built = build_user_message(
            user=self._user("pro_19_9", []),
            market="us",
            mode="13f",
            base_title="🏦 2026Q3 13F 季度画像",
            signals=[self._signal()],
            public_body=self.BODY,
        )
        self.assertIsNotNone(built)
        title, body = built
        self.assertIn("13F", title)
        self.assertIn("多家同向", body)
        self.assertNotIn("你的自选命中", body)
        self.assertIn("不构成任何投资建议", body)

    def test_pro_watchlist_hit_is_pinned_on_top(self):
        from src.saas.dispatcher import build_user_message

        built = build_user_message(
            user=self._user("pro_19_9", [{"market": "us", "symbol": "NVDA", "urgent": 0}]),
            market="us",
            mode="13f",
            base_title="🏦 2026Q3 13F 季度画像",
            signals=[self._signal()],
            public_body=self.BODY,
        )
        self.assertIsNotNone(built)
        _, body = built
        self.assertIn("你的自选命中（1 项", body)
        self.assertLess(body.index("你的自选命中"), body.index("多家同向"))

    def test_ai_body_only_for_paid_addon(self):
        from src.saas.dispatcher import build_user_message

        user = self._user("pro_19_9", [])
        built = build_user_message(
            user=user, market="us", mode="13f", base_title="t",
            signals=[], public_body=self.BODY, alt_body=self.BODY + "\n\n## 🧭 本期结论\n- AI 版结论",
        )
        self.assertNotIn("AI 版结论", built[1])
        user.ai_analysis_enabled = True
        built = build_user_message(
            user=user, market="us", mode="13f", base_title="t",
            signals=[], public_body=self.BODY, alt_body=self.BODY + "\n\n## 🧭 本期结论\n- AI 版结论",
        )
        self.assertIn("AI 版结论", built[1])


class UnitNormalizationTests(unittest.TestCase):
    """少数申报人把 value 按千美元填报，会让组合市值缩水 1000 倍。"""

    def test_thousands_unit_filing_is_scaled_up(self):
        from src.sec13f import _normalize_units

        holdings = {
            f"{c}|COM": Holding(cusip=c, issuer=c, klass="COM", shares=100, value=4.5)
            for c in ("037833100", "594918104", "67066G104")
        }
        _h, _o, total = _normalize_units(holdings, {"037833100": 9.0}, 13.5)
        self.assertAlmostEqual(total, 13_500)
        self.assertAlmostEqual(holdings["037833100|COM"].value, 4_500)
        self.assertAlmostEqual(_o["037833100"], 9_000)

    def test_normal_filing_is_untouched(self):
        from src.sec13f import _normalize_units

        holdings = {
            f"{c}|COM": Holding(cusip=c, issuer=c, klass="COM", shares=100, value=20_000)
            for c in ("037833100", "594918104", "67066G104")
        }
        _h, _o, total = _normalize_units(holdings, {}, 60_000)
        self.assertAlmostEqual(total, 60_000)
        self.assertAlmostEqual(holdings["037833100|COM"].value, 20_000)

    def test_penny_stock_portfolio_is_not_scaled(self):
        # 真的全是仙股（单价 0.5，×1000 后 500 也在合理区间）→ 按 3 行门槛不触发，
        # 一行都不改，避免把正常的小额组合整体放大。
        from src.sec13f import _normalize_units

        holdings = {
            "A|COM": Holding(cusip="A", issuer="A", klass="COM", shares=1000, value=500),
            "B|COM": Holding(cusip="B", issuer="B", klass="COM", shares=1000, value=600),
            "C|COM": Holding(cusip="C", issuer="C", klass="COM", shares=1000, value=700),
        }
        _h, _o, total = _normalize_units(holdings, {}, 1800)
        self.assertAlmostEqual(total, 1800)


class StalePeriodTests(unittest.TestCase):
    def test_stale_fund_is_marked_and_excluded_from_resonance(self):
        client = FakeClient(
            {
                "1": {
                    "A3": ("2026-09-30", "2026-11-14", [("532457108", 100, 50_000)]),
                    "A2": ("2026-06-30", "2026-08-14", [("037833100", 100, 10_000)]),
                },
                "2": {
                    "B3": ("2026-09-30", "2026-11-14", [("532457108", 200, 90_000)]),
                    "B2": ("2026-06-30", "2026-08-14", [("594918104", 100, 20_000)]),
                },
                # 第三家还停在上一季：不能算进本季共振
                "3": {
                    "C2": ("2026-06-30", "2026-08-15", [("532457108", 300, 120_000)]),
                    "C1": ("2026-03-31", "2026-05-15", [("532457108", 200, 80_000)]),
                },
            }
        )
        cfg = {
            "elite_ciks": [
                {"cik": "1", "name": "Fund A", "track_13f_holdings": True},
                {"cik": "2", "name": "Fund B", "track_13f_holdings": True},
                {"cik": "3", "name": "Fund C", "track_13f_holdings": True},
            ]
        }
        profile = build_thirteen_f_profile(
            cfg, TCFG, client, table_cache={}, mapper_fn=fake_mapper, progress=False
        )
        stale = [f for f in profile.funds if f.stale]
        self.assertEqual([f.name for f in stale], ["Fund C"])
        self.assertIn("尚未披露", stale[0].note)
        # 只有 A/B 两家买 LLY → 不到 3 家，不该出共振
        self.assertEqual(profile.resonance, [])


class FundLikeFilterTests(unittest.TestCase):
    def _h(self, issuer: str) -> Holding:
        return Holding(cusip="000000000", issuer=issuer, klass="COM", shares=1, value=1)

    def test_etf_brands_are_filtered(self):
        from src.sec13f import _is_fund_like

        for issuer in ("ISHARES CORE S&P 500 ETF", "SPDR S&P 500 ETF TRUST", "VANGUARD TOTAL MARKET"):
            self.assertTrue(_is_fund_like(self._h(issuer), {}), issuer)

    def test_real_companies_with_trust_or_schwab_in_name_survive(self):
        # 误杀真实持仓比漏掉 ETF 严重得多，所以这两个词不在关键词表里
        from src.sec13f import _is_fund_like

        for issuer in ("NORTHERN TRUST CORP", "SCHWAB CHARLES CORP", "DIGITAL REALTY TRUST INC"):
            self.assertFalse(_is_fund_like(self._h(issuer), {}), issuer)


class WaveFreshnessAndMapperTests(unittest.TestCase):
    def test_freshness_counts_and_incremental_wave_render(self):
        client = FakeClient(
            {
                "1": {
                    "A3": ("2026-09-30", "2026-11-11", [("532457108", 100, 50_000)]),
                    "A2": ("2026-06-30", "2026-08-14", [("037833100", 100, 10_000)]),
                },
                # 晚交表机构还停在 Q2
                "2": {
                    "B2": ("2026-06-30", "2026-08-14", [("594918104", 200, 80_000)]),
                },
            }
        )
        cfg = {
            "elite_ciks": [
                {"cik": "1", "name": "Early Fund", "track_13f_holdings": True},
                {"cik": "2", "name": "Late Fund", "track_13f_holdings": True},
            ]
        }
        profile = build_thirteen_f_profile(
            cfg, TCFG, client, table_cache={}, mapper_fn=fake_mapper, progress=False
        )
        self.assertEqual(profile.fresh_ciks, ["0000000001"])
        self.assertEqual(profile.stats["funds_fresh"], 1)
        self.assertEqual(profile.stats["funds_stale"], 1)
        self.assertAlmostEqual(profile.stats["complete_pct"], 50.0)

        inc_md = render_profile_markdown(profile, only_ciks={"0000000001"}, is_partial=True)
        self.assertIn("Early Fund", inc_md)
        self.assertNotIn("Late Fund", inc_md)
        self.assertIn("补充披露", inc_md)

    def test_cusip_mapper_adaptive_batch_size(self):
        from unittest.mock import patch
        from src.sec13f import CusipMapper

        free_mapper = CusipMapper({})
        paid_mapper = CusipMapper({}, api_key="openfigi-secret")
        self.assertEqual(free_mapper.batch_size, 10)
        self.assertEqual(paid_mapper.batch_size, 50)

        calls: list[int] = []

        def fake_post(data):
            calls.append(len(data))
            return [{"data": [{"ticker": "AAA"}]} for _ in data]

        cusips = [f"{i:09d}" for i in range(65)]
        with patch.object(paid_mapper, "_post", side_effect=fake_post), patch("src.sec13f.time.sleep"):
            paid_mapper.map_many(cusips)
        self.assertEqual(calls, [50, 15])

    def test_runner_13f_partial_waves_and_complete_lock(self):
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from src.saas.runner import _run_thirteen_f_cycle
        from src.saas.store import SqliteSaasStore

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "config").mkdir()
            (tmp_path / "state").mkdir()
            (tmp_path / "config" / "thirteen_f.json").write_text(
                json.dumps(
                    {
                        **TCFG,
                        "funds_a_mode": "explicit",
                        "funds_a": [],
                        "funds_b": [
                            {"cik": "1", "name": "Fund 1"},
                            {"cik": "2", "name": "Fund 2"},
                            {"cik": "3", "name": "Berkshire"},
                        ],
                        "min_complete_ratio": 0.85,
                        "min_initial_funds": 2,
                        "ai_conclusion": False,
                    }
                ),
                encoding="utf-8",
            )
            (tmp_path / "config" / "watchlist.json").write_text("{}", encoding="utf-8")

            store = SqliteSaasStore(tmp_path / "saas.db", secret_key="k" * 32)
            code = store.generate_codes("pro_19_9", 30, 1)[0]
            user = store.redeem_code(code)
            store.bind_channel(user.sub_code, "feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/t")

            dispatched: list[tuple[str, str, str]] = []

            def fake_dispatch(*, batch_id, base_title, public_body, **kwargs):
                dispatched.append((batch_id, base_title, public_body))
                return {"sent_parts": 1}

            def make_client(fresh_ciks):
                mapping = {}
                for cik in ("1", "2", "3"):
                    if cik in fresh_ciks:
                        mapping[cik] = {
                            f"{cik}3": ("2026-09-30", "2026-11-12", [("532457108", 100, 60_000)]),
                            f"{cik}2": ("2026-06-30", "2026-08-14", [("037833100", 100, 40_000)]),
                        }
                    else:
                        mapping[cik] = {
                            f"{cik}2": ("2026-06-30", "2026-08-14", [("594918104", 100, 30_000)]),
                        }
                return FakeClient(mapping)

            args = SimpleNamespace(role="primary", dry_run=False, force=False, no_llm=True)
            fixed_dt = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)

            class _FakeDt(datetime):
                @classmethod
                def now(cls, tz=None):
                    return fixed_dt

            with patch("src.saas.runner.ROOT_DIR", tmp_path), \
                    patch("src.saas.runner.datetime", _FakeDt), \
                    patch("src.sec13f.CusipMapper._post", return_value=[]), \
                    patch("src.saas.runner.dispatch_to_subscribers", side_effect=fake_dispatch):
                # Day 1: 只有 1/3 家交表（< min_initial_funds=2），静默等待，不锁心跳
                with patch("src.saas.runner.SecClient", return_value=make_client({"1"})):
                    _run_thirteen_f_cycle(store, args, "us:13f:2026-11-11")
                self.assertEqual(len(dispatched), 0)
                self.assertIsNone(store.get_heartbeat("primary", "us:13f"))

                # Day 2: 2/3 家交表（达到 min_initial_funds=2，未达 85% 完整度）-> 发首轮，状态 partial:2/3
                with patch("src.saas.runner.SecClient", return_value=make_client({"1", "2"})):
                    _run_thirteen_f_cycle(store, args, "us:13f:2026-11-12")
                self.assertEqual(len(dispatched), 1)
                self.assertRegex(dispatched[0][0], r"^us:13f:2026-09-30:w2:r[0-9a-f]{24}$")
                self.assertIn("2/3", dispatched[0][1])
                hb = store.get_heartbeat("primary", "us:13f")
                self.assertEqual(hb["status"], "partial:2/3")

                # Day 3: 无新增交表机构 -> 跳过不重复推送
                with patch("src.saas.runner.SecClient", return_value=make_client({"1", "2"})):
                    _run_thirteen_f_cycle(store, args, "us:13f:2026-11-13")
                self.assertEqual(len(dispatched), 1)

                # Day 4: 巴菲特（Berkshire #3）交表 -> 3/3 达标，仅增补推送 Berkshire 并写 status=ok 锁定
                with patch("src.saas.runner.SecClient", return_value=make_client({"1", "2", "3"})):
                    _run_thirteen_f_cycle(store, args, "us:13f:2026-11-14")
                self.assertEqual(len(dispatched), 2)
                self.assertRegex(dispatched[1][0], r"^us:13f:2026-09-30:w3:r[0-9a-f]{24}$")
                self.assertIn("增补", dispatched[1][1])
                self.assertIn("Berkshire", dispatched[1][2])
                self.assertNotIn("Fund 1", dispatched[1][2])
                self.assertEqual(store.get_heartbeat("primary", "us:13f")["status"], "ok")

                # Day 5: status=ok 已锁定 -> 直接跳过
                with patch("src.saas.runner.SecClient", return_value=make_client({"1", "2", "3"})):
                    _run_thirteen_f_cycle(store, args, "us:13f:2026-11-15")
                self.assertEqual(len(dispatched), 2)

    def test_ai_conclusion_rejects_hallucination_and_supports_gemini(self):
        from unittest.mock import patch
        from src.sec13f import FundDiff, ResonanceRow, ThirteenFProfile, ai_conclusion, rule_conclusion

        res = ResonanceRow(
            cusip="037833100",
            ticker="AAPL",
            display="AAPL",
            buyers=["Fund A", "Fund B", "Fund C"],
            sellers=[],
            value_buy=250_000_000.0,
            value_sell=0.0,
            weight_buy=12.3,
        )
        profile = ThirteenFProfile(
            period="2026-09-30",
            funds=[FundDiff(cik="1", name="Fund A", layer="A", period="2026-09-30")],
            resonance=[res],
        )
        expected_rule = rule_conclusion(profile)
        # Fabricated number / banned phrase falls back to rule_conclusion
        bad_json = json.dumps({"bullets": ["AAPL 目标价 999 美元建议买入"]}, ensure_ascii=False)
        with patch("src.llm_summarizer._call_gemini", return_value=bad_json):
            out = ai_conclusion(profile, gemini_key="g-key")
        self.assertEqual(out, expected_rule)
        self.assertNotIn("999", " ".join(out))

        # Valid JSON with converted units ($2.50亿) succeeds
        good_json = json.dumps({"bullets": ["Fund A等3家同向加仓AAPL合计约2.50亿美元"]}, ensure_ascii=False)
        with patch("src.llm_summarizer._call_gemini", return_value=good_json):
            out = ai_conclusion(profile, gemini_key="g-key")
        self.assertEqual(out, ["Fund A等3家同向加仓AAPL合计约2.50亿美元"])

    def test_non_us_figi_rejected_sec_title_rescued_and_clear_wording_split(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from src.saas.dispatcher import _format_13f_fragments
        from src.sec13f import CusipMapper, _display_ticker

        # 1) _pick_figi_entry never returns foreign tickers like K7X (GR) or EAGBP (ER)
        k7x_resp = {
            "data": [
                {"ticker": "K7X", "exchCode": "GR", "marketSector": "Equity", "securityType2": "Common Stock", "name": "BROOKFIELD CORP"}
            ]
        }
        picked = _pick_figi_entry("11271J107", k7x_resp)
        self.assertEqual(picked["ticker"], "")
        self.assertEqual(picked["reason"], "non_us_listing")
        self.assertIn("未映射美股代码", _display_ticker("", "BROOKFIELD CORP"))

        # Legacy poisoned cache with foreign exch re-queries & gets cleared
        poisoned_cache = {
            "11271J107": {"ticker": "K7X", "name": "BROOKFIELD CORP", "type": "Common Stock", "exch": "GR"}
        }
        mapper = CusipMapper(poisoned_cache)
        with patch.object(mapper, "_post", return_value=[k7x_resp]), patch("src.sec13f.time.sleep"):
            res_map = mapper.map_many(["11271J107"])
        self.assertEqual(res_map["11271J107"]["ticker"], "")

        # 2) SEC company_tickers rescues BROOKFIELD CORP -> BN cleanly and renders clear time/position copy
        client = FakeClient(
            {
                "1": {
                    "F1-Q3": ("2026-09-30", "2026-11-14", [
                        ("11271J107", 100, 50_000_000),
                        ("02079K305", 50, 10_000_000),
                    ]),
                    "F1-Q2": ("2026-06-30", "2026-08-14", [
                        ("02079K305", 1000, 180_000_000),
                    ]),
                }
            }
        )
        client.load_company_tickers = lambda: {  # type: ignore[attr-defined]
            "BN": {"ticker": "BN", "title": "BROOKFIELD Corp /ON/"},
            "BAMGF": {"ticker": "BAMGF", "title": "BROOKFIELD Corp /ON/"},
            "GOOGL": {"ticker": "GOOGL", "title": "Alphabet Inc."},
        }
        empty_figi = CusipMapper({})
        cfg = {"elite_ciks": [{"cik": "1", "name": "Pershing Test", "track_13f_holdings": True}]}
        fixed_now = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
        with patch.object(empty_figi, "_post", return_value=[k7x_resp, {"data": [{"ticker": "GOOGL", "exchCode": "US", "marketSector": "Equity", "securityType2": "Common Stock", "name": "ALPHABET INC"}]}]), \
                patch("src.sec13f.time.sleep"):
            prof = build_thirteen_f_profile(cfg, TCFG, client, table_cache={}, mapper=empty_figi, now=fixed_now, progress=False)

        md = render_profile_markdown(prof)
        self.assertIn("BN", md)
        self.assertNotIn("K7X", md)
        self.assertIn("2026-07-01~2026-09-30", md)
        self.assertIn("滞后 65 天", md)
        self.assertIn("不披露具体哪一天买卖", md)
        self.assertIn("相当于上季全组合", md)
        self.assertIn("100.00% →", md)
        self.assertIn("几近清仓", md)

        # 3) Multi-fragment WeCom splitting keeps period banner & adds (续) header if card splits, staying <= 4096B
        long_rows = "\n".join(f"- 🔵 **TICK{i}** 估算净买入 $50M（相当于上季全组合 1.00%）｜个股仓位 1.00% → 2.00%｜股数 +20.0%" for i in range(60))
        long_md = (
            "# 🏦 2026Q3 13F 季度画像（2 家机构：A层2+B层0）\n"
            "> 报告期末 **2026-09-30**（调仓区间 2026-07-01~2026-09-30，较报告期末滞后 65 天） ｜ 生成 2026-12-04 14:50 CST\n\n"
            "## 1. Fund One\n> 报告期末 2026-09-30（变动区间 2026-07-01~2026-09-30，不披露具体交易日）｜申报披露 2026-11-14｜组合 $1.00B\n\n"
            + long_rows
            + "\n\n## 2. Fund Two\n> 报告期末 2026-09-30｜申报披露 2026-11-14｜组合 $2.00B\n\n- 🟢 **NVDA** 新建 $50M（占本季组合 2.50%）\n"
        )
        frags = _format_13f_fragments("wecom", "🏦 2026Q3(截至09-30) 13F 季度画像", long_md)
        self.assertGreater(len(frags), 1)
        for ft, fb in frags:
            self.assertIn("2026-09-30", fb)
            self.assertLessEqual(len(f"### {ft}\n{fb}".encode("utf-8")), 4096)
        self.assertTrue(any("Fund One（续）" in fb for _, fb in frags[1:]))


if __name__ == "__main__":
    unittest.main()
