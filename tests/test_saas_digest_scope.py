"""One union scan must produce a public report and private per-subscriber sections."""
from contextlib import ExitStack
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.analyzer import AnalysisBundle, SmartSignal
from src.cn_analyzer import CnAnalysisBundle
from src.saas import runner
from src.saas.digest_scope import public_bundle, subscriber_notes
from src.saas.dispatcher import build_user_message
from src.saas.store import SqliteSaasStore


def signal(ticker, source="FORM4", watched=True):
    return SmartSignal("OPPORTUNITY", source, ticker, ticker, "issuer", "disclosure",
                       f"{ticker} filing", is_watchlist=watched, source_id="id:" + ticker)


class DigestIsolation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SqliteSaasStore(self.root / "db", secret_key="fixture-only")
        def account(symbol):
            user = self.store.redeem_code(self.store.generate_codes("pro_19_9", 30)[0])
            self.store.set_watchlist(user.sub_code, [{"market":"us","symbol":symbol,"spotlight":1,"verified":1},
                                     {"market":"cn","symbol":"600101" if symbol=="ONLYA" else "600202","verified":1}])
            return self.store.set_ai_analysis_enabled(user.sub_code, True)
        self.a, self.b = account("ONLYA"), account("ONLYB")

    def test_public_and_ai_inputs_exclude_private_issuers_but_preserve_market_news(self):
        base = {"watchlist":{"core_tickers":["PUBLIC"],"spotlight_tickers":["PUBLIC"]}}
        us = AnalysisBundle(generated_at="2026-12-01")
        us.watchlist_signals = [signal(x) for x in ("PUBLIC","ONLYA","ONLYB")]
        us.opportunity_signals = us.watchlist_signals + [signal("GENERAL", watched=False)]
        us.coverage_notes = ["自选 ONLYA 的 SEC 申报数据未取到","SEC 8-K · ONLYB 缺发行人映射，定向采集不可用",
                             "公开来源读取失败，覆盖不完整"]
        reports = []
        def summary(bundle, *, enable_llm, **kwargs):
            reports.append((enable_llm,asdict(bundle)))
            return json.dumps(asdict(bundle),ensure_ascii=False), "stub"
        profiles = [{"ticker": s,"company":s,"form4_latest":["filing-"+s]} for s in ("PUBLIC","ONLYA","ONLYB")]
        evidence = {}
        with ExitStack() as ctx:
            ctx.enter_context(patch.object(runner, "ROOT_DIR", self.root))
            ctx.enter_context(patch.object(runner,"_load_json",side_effect=lambda path, default: base if path.name=="watchlist.json" else default))
            scan = ctx.enter_context(patch.object(runner,"run_sec_analysis",return_value=(us,set(),{})))
            ctx.enter_context(patch.object(runner,"collect_8k_signals",return_value=([],set())))
            ctx.enter_context(patch.object(runner,"collect_vix_signals",return_value=([],{},{})))
            upcoming = [{"kind":"MACRO","label":"Public rate date"},{"kind":"EARNINGS","symbol":"ONLYB","label":"ONLYB private date"}]
            ctx.enter_context(patch.object(runner,"collect_calendar_signals",return_value=([],upcoming)))
            ctx.enter_context(patch.object(runner,"collect_options_sentiment",return_value=([],{})))
            ctx.enter_context(patch.object(runner,"collect_spotlight_profiles",return_value=profiles))
            ctx.enter_context(patch.object(runner,"summarize_with_fallback",side_effect=summary))
            title, signals, body, _, _, alt = runner._collect_market_payload(
                "us","daily",self.store,scan_evidence=evidence,save_state=False)
        self.assertEqual(scan.call_count,1)
        self.assertEqual(set(scan.call_args.kwargs["cfg"]["watchlist"]["core_tickers"]),{"PUBLIC","ONLYA","ONLYB"})
        self.assertEqual([flag for flag,_ in reports],[False,True])
        for text in (body,alt):
            for allowed in ("PUBLIC","GENERAL","Public rate date","公开来源读取失败"):
                self.assertIn(allowed,text)
            for private in ("ONLYA","ONLYB"):
                self.assertNotIn(private,text)
        notes = subscriber_notes("us",[self.a,self.b],signals,{self.a.id:"analysis-ONLYA",self.b.id:"analysis-ONLYB"},
                                 evidence["spotlight_profiles"],True)
        for usr, mine, other in [(self.a,"ONLYA","ONLYB"),(self.b,"ONLYB","ONLYA")]:
            note = notes[usr.id].current_for(usr)
            _,personal = build_user_message(usr,"us","daily",title,signals,body,alt_body=alt,watchlist_ai_note=note)
            self.assertIn("filing-"+mine,personal)
            self.assertIn("analysis-"+mine,personal)
            self.assertNotIn(other,personal)
            changed = replace(usr,watchlists=[{**w,"spotlight":0} for w in usr.watchlists],ai_analysis_enabled=False)
            self.assertEqual(notes[usr.id].current_for(changed),"")

    def test_spotlight_without_report_hit_reaches_only_its_owner(self):
        notes = subscriber_notes("us",[self.a,self.b],[],{},[{"ticker":"ONLYA","f13_latest":["Q3 fixture"]}],False)
        self.assertNotIn(self.b.id,notes)
        personal = build_user_message(self.a,"us","daily","title",[],"Market recap",
                                      watchlist_ai_note=notes[self.a.id].current_for(self.a))[1]
        self.assertIn("Q3 fixture",personal)
        self.assertIn("Market recap",personal)

    def test_cn_core_rule_and_shared_ai_use_public_pool_only(self):
        base = {"watchlist":{"core_stocks":[{"code":"600001","name":"public issuer"}]}}
        merged = runner.merge_config_with_subscribers(base,self.store,"cn")
        raw = CnAnalysisBundle("fixture",core_stocks=merged["watchlist"]["core_stocks"])
        raw.watchlist_signals = [signal(code) for code in ("600001","600101","600202")]
        raw.risk_signals = list(raw.watchlist_signals)
        raw.market_news = [signal("600800",watched=False)]
        inputs = []
        def render(bundle,**opts):
            inputs.append((opts["enable_llm"],asdict(bundle)))
            return json.dumps(asdict(bundle)),"stub"
        with patch.object(runner,"ROOT_DIR",self.root), \
             patch.object(runner,"_load_json",side_effect=lambda path,default: base if path.name=="cn_watchlist.json" else default), \
             patch.object(runner,"run_cn_analysis",return_value=(raw,set(),{})) as scan, \
             patch.object(runner,"collect_price_anomaly_signals",return_value=[]) as quotes, \
             patch.object(runner,"summarize_cn_with_fallback",side_effect=render):
            title,signals,body,_,_,alt = runner._collect_market_payload("cn","daily",self.store,save_state=False)
        self.assertEqual(scan.call_count,1)
        self.assertEqual(set(quotes.call_args.args[1]),{"600001","600101","600202"})
        self.assertEqual([flag for flag,_ in inputs],[False,True])
        for text in (body,alt):
            self.assertIn("600001",text)
            self.assertIn("600800",text)
            self.assertNotIn("600101",text)
            self.assertNotIn("600202",text)
        for usr,mine,other in [(self.a,"600101","600202"),(self.b,"600202","600101")]:
            personal = build_user_message(usr,"cn","daily",title,signals,body,alt_body=alt)[1]
            self.assertIn(mine,personal)
            self.assertNotIn(other,personal)

    def test_full_quotes_cover_nonurgent_without_creating_an_intraday_alert(self):
        for market, pair in [("cn",("600101","600202")),("us",("ONLYA","ONLYB"))]:
            with self.subTest(market=market), ExitStack() as ctx:
                for usr, sym in zip((self.a,self.b),pair):
                    updated = [{**w,"urgent": int(w["symbol"] == pair[0])} for w in usr.watchlists]
                    self.store.set_watchlist(usr.sub_code, updated)
                ctx.enter_context(patch.object(runner,"ROOT_DIR",self.root))
                if market == "us":
                    ctx.enter_context(patch.object(runner,"run_sec_analysis",return_value=(AnalysisBundle("day"),set(),{})))
                    ctx.enter_context(patch.object(runner,"collect_8k_signals",return_value=([],set())))
                    ctx.enter_context(patch.object(runner,"collect_vix_signals",return_value=([],{},{})))
                else:
                    ctx.enter_context(patch.object(runner,"run_cn_analysis",return_value=(CnAnalysisBundle("day"),set(),{})))
                def prices(mkt, symbols, *, cfg, coverage):
                    for sym in symbols:
                        coverage[sym] = {"status":"ok"}
                    return [signal(sym,"PRICE_ANOMALY" if market=="us" else "CN_PRICE_ANOMALY") for sym in symbols]
                quotes = ctx.enter_context(patch.object(runner,"collect_price_anomaly_signals",side_effect=prices))
                full, quick = {},{}
                out = runner._collect_market_payload(market,"intraday",self.store,enable_llm=False,
                                                     scan_evidence=full,save_state=False)
                self.assertEqual(set(quotes.call_args.args[1]),set(pair))
                self.assertEqual(set(full['quotes']),set(pair))
                self.assertEqual(set(full["price_hits"]),set(pair))
                self.assertEqual({s.ticker for s in out[1]},{pair[0]})
                runner._collect_market_payload(market,"intraday",self.store,enable_llm=False,
                                               price_only=True,scan_evidence=quick,save_state=False)
                self.assertEqual(set(quotes.call_args.args[1]),{pair[0]})
                self.assertEqual(set(quick['quotes']),{pair[0]})

    def test_source_coverage_requires_each_source_but_accepts_recovered_files(self):
        from src.saas.digest_scope import filings_complete
        efts = [f"EFTS {f} · fixture 已读完返回结果" for f in ("4","SCHEDULE 13D")]
        day = "2026-12-01"
        atom = "SEC 8-K Atom · 2 条 · 最近更新日期 2026-12-01 · 本次返回记录已扫描"
        self.assertTrue(filings_complete([*efts,atom,"SEC 初次解析失败的原文已补取"],efts,day))
        for notes, searches in [([atom],efts[:1]),([atom,"自选 XYZ 的 SEC 申报数据未取到"],efts),
                                ([atom.replace("2026-12-01","2026-11-30")],efts),([atom],["EFTS 4 · 覆盖不完整",efts[1]])]:
            self.assertFalse(filings_complete(notes,searches,day))

    def test_weekly_keeps_original_market_ranking_and_separate_match_symbols(self):
        from types import SimpleNamespace
        base = {"watchlist":{"core_stocks":[{"code":"600001","name":"public issuer"}]}}
        market_text = "Public institutional market-wide ranking"
        with patch.object(runner,"_load_json",return_value=base), \
             patch('src.cn_weekly.build_cn_weekly',return_value=SimpleNamespace(title="Weekly",markdown=market_text,
                   signals=[signal("600101"),signal("600202")])) as weekly:
            title,sigs,body,*_ = runner._collect_market_payload("cn","weekly",self.store,save_state=False)
        self.assertEqual(weekly.call_args.kwargs["cfg"],base)
        self.assertEqual(set(weekly.call_args.kwargs["watch_symbols"]),{"600101","600202"})
        self.assertEqual(body,market_text)
        personal = build_user_message(self.a,"cn","weekly",title,sigs,body)[1]
        self.assertIn("600101",personal)
        self.assertNotIn("600202",personal)

    def test_market_wide_consensus_on_a_watched_stock_stays_public_without_its_private_profile(self):
        base = {"watchlist":{"core_tickers":["PUBLIC"],"spotlight_tickers":["PUBLIC"]}}
        merged = runner.merge_config_with_subscribers(base,self.store,"us")
        market_event = replace(signal("ONLYA","ETF_CONSENSUS"),summary="two public ARK funds added")
        raw = AnalysisBundle(generated_at="day",watchlist_signals=[signal("ONLYA")],
                             opportunity_signals=[market_event,signal("ONLYA")],
                             spotlight_profiles=[{"ticker":"ONLYA","summary":"private research"}])
        public = public_bundle(raw,"us",base,merged,"daily")
        self.assertEqual([s.summary for s in public.opportunity_signals],["two public ARK funds added"])
        self.assertFalse(public.non_watchlist_consensus[0].is_watchlist)
        self.assertFalse(public.spotlight_profiles)
        self.assertTrue(raw.opportunity_signals[0].is_watchlist)
