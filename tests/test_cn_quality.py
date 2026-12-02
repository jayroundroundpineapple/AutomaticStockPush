"""Replay vendor-shaped evidence and the fresh-close gate with no network or recipients."""
import argparse
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from src.cn_analyzer import diff_cn_etf_snapshots, run_cn_analysis
from src.cn_client import CnMarketClient, CST, _public_time
from src.cn_summarizer import render_cn_fallback_markdown, summarize_cn_with_fallback, cn_fast_candidates
from src import dca_monitor as dca
from src.delivery import save_json, read_json
from src.market_sessions import latest_close_day


class CNQuality(unittest.TestCase):
    def test_block_unit_boundary_and_price_consistency(self):
        c = CnMarketClient()
        rows = [dict(SECURITY_CODE="300750", DEAL_PRICE=99.5, CLOSE_PRICE=100, PREMIUM_RATIO=-.005,
                     DEAL_AMT=n, DEAL_VOLUME=n/99.5) for n in (999999, 1000000)]
        rows.append(dict(rows[0], DEAL_VOLUME=1))
        rows.append(dict(rows[0], PREMIUM_RATIO=-0.5))
        with patch.object(c, "_datacenter_get", return_value=rows):
            vals = c.fetch_block_trades()
        self.assertEqual([x["amount_cny"] for x in vals[:3]], [999999, 1000000, None])
        self.assertEqual(vals[0]["premium_pct"], -.5)
        self.assertIsNone(vals[3]["premium_pct"])

    def test_announcement_and_lhb_second_page(self):
        c = CnMarketClient({"notice_api": "https://local.test/notice", "datacenter_api": "https://local.test/data"})
        def data(url):
            q = parse_qs(urlparse(url).query)
            if "page_index" in q:
                n = int(q["page_index"][0])
                return {"data": {"list": [dict(art_code=str(i), title=str(i), codes=[dict(stock_code="000001")])
                                           for i in range((n-1)*60, min(n*60,65))], "total_hits": 65}}
            n = int(q["pageNumber"][0])
            return {"result": {"data": [dict(SECURITY_CODE=f"{i:06}", NET_BUY_AMT=-10)
                                         for i in range((n-1)*80, min(n*80,81))], "pages": 2}}
        with patch.object(c, "get_json", side_effect=data):
            self.assertEqual(c.fetch_major_notices(pages=5)[-1]["id"], "64")
            self.assertEqual(c.fetch_lhb_institution_stats()[-1]["code"], "000080")
        self.assertIn("2 页", c.coverage["公告"])

    def test_capped_notice_scan_recovers_backlog_across_restarts(self):
        day = datetime.now(CST).date().isoformat()
        records = [dict(id=str(n), notice_date=day) for n in range(9)]
        def fetch(base, page, size, begin, end):
            eligible = records if begin <= day <= end else []
            return eligible[(page-1)*size:page*size], page*size >= len(eligible)
        state, found = {}, set()
        for _ in range(20):
            client = CnMarketClient({"notice_api": "https://local.test/n"})
            client.notice_state = state
            with patch.object(client, "_notice_page", side_effect=fetch):
                rows = client.fetch_major_notices(page_size=2, pages=1)
            state = client.next_notice_state
            found.update(r["id"] for r in rows)
            if not state["backlog"]:
                break
        self.assertEqual(found, {str(n) for n in range(9)})
        self.assertFalse(state["backlog"])

    def test_disclosure_clock_validation(self):
        self.assertEqual(_public_time("2026-12-02 29:00:00"), "")
        self.assertEqual(_public_time("2026-12-02 00:00:00"), "")
        self.assertEqual(_public_time("2026-12-01 18:10:26:339"), "2026-12-01 18:10:26 北京时间")

    def test_precise_times_revisions_multiday_and_unknown_handling(self):
        c = Mock(spec=CnMarketClient)
        c.coverage = {}
        c.fetch_major_notices.return_value = [
            dict(id=str(i), code="300750", name="示例", title=title, notice_date="2026-12-02",
                 published_at="2026-12-01 18:10:26 北京时间", url="https://example.org/n")
            for i,title in enumerate(["申请撤销退市风险警示", "董事会召开例会", "收到立案告知书"])]
        c.fetch_holder_changes.return_value = [dict(code="300750",name="示例",holder="甲",direction="减持",
            shares=300,change_ratio_pct=None,after_ratio_pct=None,est_value_cny=None,
            start_date="2026-11-23",event_date="2026-11-25",notice_date="2026-12-01",url="")]
        c.fetch_lhb_institution_stats.return_value = [dict(code="300750",name="示例",trade_date="2026-11-30",
            buy_seats=3, sell_seats=1, net_buy_cny=100000000, buy_amt_cny=180000000, sell_amt_cny=80000000,
            reason="连续三个交易日累计", url="")]
        c.fetch_block_trades.return_value = [dict(code="300750",name="示例",trade_date="2026-12-01",buyer="机构专用",
            seller="机构专用",deal_price=220, premium_pct=0,amount_cny=352000000,daily_rank=i,url="") for i in (1,2)]
        c.fetch_etf_snapshots.return_value = {}
        cfg = {"watchlist":{"core_stocks":[{"code":"300750", "name":"示例"}]}}
        bundle, seen, _ = run_cn_analysis(c,cfg,set(),{})
        md = render_cn_fallback_markdown(bundle)
        self.assertEqual(md.count("成交金额 3.52 亿元"),2)
        self.assertIn("买方：机构专用 ／ 卖方：机构专用",md)
        self.assertIn("买卖双方成交日 2026-12-01（北京时间），具体时刻未披露",md)
        self.assertIn("卖出区间 2026-11-23 至 2026-11-25",md)
        self.assertIn("截至 2026-11-30", md)
        self.assertLess(md.rindex("成交金额 3.52 亿元"), md.index("截至 2026-11-30"))
        self.assertIn("公告日期 2026-12-02，公开展示时间 2026-12-01 18:10:26 北京时间",md)
        self.assertEqual([s.summary for s in cn_fast_candidates(bundle) if s.source=="CN_NOTICE"],["收到立案告知书"])
        c.fetch_block_trades.return_value[0]["amount_cny"] = 350000000
        changed,_,_ = run_cn_analysis(c,cfg,seen,{})
        self.assertEqual(len(changed.watchlist_signals),1)
        self.assertEqual(changed.watchlist_signals[0].source_id,"block:300750:2026-12-01:1")
        with patch("src.cn_summarizer._call_gemini",return_value="交易时间 09:31"):
            body, engine=summarize_cn_with_fallback(bundle,gemini_key="fake",deepseek_key="")
        self.assertNotIn("09:31",body)
        self.assertEqual(engine,"template")

    def test_etf_eligibility_missing_zero_and_same_day_rerun(self):
        first=dict(shares=90,price=2,quote_date="2026-11-30")
        last=dict(shares=90,price=2,quote_date="2026-12-01")
        def flow(prev,now):
            return diff_cn_etf_snapshots({"a": prev},{"a": now},"2026-12-02")[0]
        self.assertIsNone(flow({},last).est_flow_cny)
        self.assertIsNone(flow(dict(first, quote_date=""),last).est_flow_cny)
        self.assertEqual(flow(first,last).est_flow_cny,0)
        self.assertIsNone(flow(dict(first,provider="东方财富"), dict(last,provider="腾讯")).est_flow_cny)
        old=dict(first,provider="东方财富",other_sources={"腾讯":dict(first,shares=80,provider="腾讯")})
        self.assertEqual(flow(old,dict(last,provider="腾讯")).est_flow_cny,20)
        self.assertEqual(flow(dict(last,prior=first), dict(last,shares=100)).est_flow_cny,20)


class DcaQuality(unittest.TestCase):
    def test_last_complete_close_and_early_close(self):
        self.assertEqual(latest_close_day("CN",datetime.fromisoformat("2026-10-07T18:00:00+08:00")),"2026-09-30")
        self.assertEqual(latest_close_day("US",datetime.fromisoformat("2026-11-27T12:59:00-05:00")),"2026-11-25")
        self.assertEqual(latest_close_day("US",datetime.fromisoformat("2026-11-27T13:01:00-05:00")),"2026-11-27")

    def test_cached_stale_data_cannot_consume_level_or_send(self):
        config={"etfs":[{"ticker":"cn","name":"测试","market":"CN","source":"tencent","role":"","levels":[
            {"level":1,"drawdown_pct":3,"multiplier":"1.2x","label":"测试"}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            prices=root/"prices.json"; state=root/"state.json"; cfg=root/"cfg.json"
            cache=[["2026-11-30",100],["2026-12-01",90]]
            save_json(prices,{"cn":cache}); save_json(state,{"cn":{"alerted_level":0}}); save_json(cfg,config)
            args=argparse.Namespace(force=False,mode="trigger",prepare_only=True,dry_run=False,no_save_state=False)
            with patch.multiple(dca,PRICES_CACHE_PATH=str(prices),DCA_STATE_PATH=str(state),DCA_CONFIG_PATH=str(cfg),
                               DCA_REPORT_PATH=str(root/"dca_latest.md")), patch.object(dca,"latest_close_day",return_value="2026-12-02"), patch.object(dca,"fetch_tencent_kline",return_value=[]):
                self.assertEqual(dca._run(args),0)
                self.assertEqual(read_json(state,{})["cn"],{"alerted_level":0})
                self.assertFalse((root/"outbox").exists())
                args.dry_run=True
                with redirect_stdout(StringIO()) as buf:
                    dca._run(args)
                self.assertIn("暂停触发",buf.getvalue())
