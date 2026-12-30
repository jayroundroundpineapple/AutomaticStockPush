"""Fault injection for the production dispatcher. No external service is contacted."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.notifier import Receipt
from src.saas import dispatcher, receipts, runner
from src.saas.dispatch_journal import Journal
from src.saas.scan_coverage import windows, checkpoints, record_scan
from tests.test_saas_receipts import CST, _store, _pro_user
from tests.test_saas_pipeline import _sig


class DispatchRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store=_store(self.tmp.name)
        self.now=datetime(2026,12,3,10,tzinfo=CST)
        self.user=_pro_user(self.store,self.now,watchlists=[
            {"market":"us","symbol":"NVDA","urgent":True,"verified":True},
            {"market":"cn","symbol":"600312","urgent":True,"verified":True}])
        self.batch="us:daily:2026-12-03"

    def dispatch(self, text="digest",mode="daily",signals=None,now=None):
        return dispatcher.dispatch_to_subscribers(self.store,"us",mode,self.batch,"report",
                                    signals or [],text,now=now or self.now,max_workers=1)

    def test_hundred_concurrent_claims_preserve_first_render(self):
        with patch.object(dispatcher,"_send_with_pacing",return_value=Receipt("accepted","0")) as send:
            with ThreadPoolExecutor(max_workers=16) as pool:
                list(pool.map(lambda i:self.dispatch(str(i)),range(100)))
            self.assertEqual(send.call_count,1)

    def test_recover_only_failed_fragment_from_immutable_plan(self):
        fragments=[("t1","original-1"),("t2","original-2")]
        with patch.object(dispatcher,"build_user_messages",return_value=fragments), patch.object(
                dispatcher,"_send_with_pacing",side_effect=[Receipt("accepted","0"),Receipt("failed","400")]) as post:
            self.assertEqual(self.dispatch()["failed_parts"],1)
            self.assertEqual(post.call_count,2)
        with patch.object(dispatcher,"build_user_messages",return_value=[("changed","new")]), patch.object(
                dispatcher,"_send_with_pacing",return_value=Receipt("accepted","0")) as post:
            self.assertEqual(self.dispatch()["sent_parts"],1)
            self.assertEqual(post.call_args.args[2],"original-2")
        self.assertEqual(runner.delivery_status({"failed_parts":2}),"partial")

    def test_interrupted_send_never_replays_automatically(self):
        with patch.object(dispatcher,"_send_with_pacing",side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.dispatch()
        with patch.object(dispatcher,"_send_with_pacing") as post:
            self.assertEqual(self.dispatch(now=self.now+timedelta(minutes=11))["unknown_parts"],1)
            post.assert_not_called()
        self.assertEqual(Journal(self.store).recent(self.user.id)[0]["status"],"unknown")

    def test_overflow_survives_disappearing_source(self):
        self.batch="us:intraday:2026-12-03"
        sigs=[_sig("NVDA",sid=f"id{i}",summary=f"signal{i}") for i in range(8)]
        with patch.object(dispatcher,"_send_with_pacing",return_value=Receipt("accepted","0")) as post:
            first=self.dispatch(mode="intraday",signals=sigs)
            self.assertEqual((first["sent_parts"],first["pending_parts"]),(1,1))
            self.assertNotIn("signal7",post.call_args.args[2])
            self.assertEqual(self.dispatch(mode="intraday",signals=[])["sent_parts"],1)
            self.assertIn("signal7",post.call_args.args[2])
            self.assertEqual(self.dispatch(mode="intraday",signals=[])["sent_parts"],0)

    def test_one_intraday_key_per_local_session_and_no_phantom_close_slot(self):
        post = self.now.replace(day=4, hour=2)
        for instant in (post, post-timedelta(hours=3)):
            self.assertEqual(runner._batch_day("us", "intraday", instant), "2026-12-03")
        self.assertEqual(runner._batch_day("us", "daily", post), "2026-12-04")
        self.assertEqual(runner._batch_day("cn", "intraday", post), "2026-12-04")
        for kind, expected in (("close_cn", 16), ("close_us", 26), ("policy_day", 12), ("policy_night", 7)):
            spans = windows(kind, post.replace(hour=18))
            self.assertEqual(len(list(checkpoints(kind, spans))), expected)
        close = post.replace(hour=5)
        record_scan(self.store,"us",close,{"filings"},["NVDA"])
        self.assertEqual(receipts.read_evidence(self.store,"close_us",close)[1][-1]["hits"],["NVDA"])

    def test_ny_session_midnight_and_full_coverage(self):
        ref=self.now.replace(day=4,hour=5,minute=5)
        spans=windows("close_us",ref)
        for t in checkpoints("close_us",spans):
            record_scan(self.store,"us",t,{"filings","quote:NVDA"},[])
        with patch.object(receipts,"send_fragment",return_value=Receipt("accepted","0")) as post:
            receipts.dispatch_quiet_receipts(self.store,"close_us",now=ref)
            self.assertIn("自选无触发",post.call_args.args[1])
        second=_pro_user(self.store,self.now)
        prev=ref-timedelta(hours=6)
        self.store.claim_delivery_lock(second.id,"us:intraday:2026-12-03","us","hit",now=prev)
        self.store.update_delivery_status(second.id,"us:intraday:2026-12-03","us","hit","accepted",now=prev)
        with patch.object(receipts,"send_fragment") as post:
            receipts.dispatch_quiet_receipts(self.store,"close_us",now=ref)
            post.assert_not_called()

    def test_night_takeover_and_independent_trigger_sessions(self):
        now=self.now.replace(hour=20)
        self.store.record_heartbeat("primary","policy","last","ok",now=self.now)
        self.assertTrue(runner._in_policy_trading_window(now))
        self.assertEqual(runner.should_fallback_takeover(self.store,"policy","intraday","next",
                                                        now=now.replace(hour=18,minute=0))[0], "run")
        self.assertEqual(runner.should_fallback_takeover(self.store,"policy","intraday","next",now=now)[0],"run")
        self.store.record_heartbeat("primary","dca","old","ok",now=self.now-timedelta(days=8))
        us="dca:trigger:us:sample"
        cn="dca:trigger:cn:sample"
        self.assertEqual(runner.should_fallback_takeover(self.store,"dca","trigger",us)[0],"run")
        Journal(self.store).save_checkpoint("completed",us,0,{"status":"ok"})
        self.assertEqual(runner.should_fallback_takeover(self.store,"dca","trigger",us)[0],"skip")
        self.assertEqual(runner.should_fallback_takeover(self.store,"dca","trigger",cn)[0],"run")

    def test_cloud_short_pages_preserve_pending_and_legacy_evidence(self):
        from types import SimpleNamespace
        def request(method, table, query):
            field = query["order"].split(".")[0]
            seq = ["a", "b", "c"] if field != "id" else [1,2,3]
            return [{field: v} for v in seq if str(v) > query.get(field, "gt.")[3:]][:1]
        j = Journal(SimpleNamespace(_request=request))
        key = {"user_id": 1, "market": "us"}
        self.assertEqual(len(j.rows("dispatch_manifests", key)),3)
        self.assertEqual(len(j.legacy(dict(key, batch_id="batch"))),3)
        self.assertEqual(len(j.rows("dispatch_checkpoints", {"scope":"day"})),3)
        self.assertEqual(len(j.rows("dispatch_manifests", {"user_id":1, "unfinished":1})),9)

    def test_policy_delivery_does_not_hide_missing_equity_coverage(self):
        self.store.claim_delivery_lock(self.user.id,"policy:example","cn","actual",now=self.now)
        self.store.update_delivery_status(self.user.id,"policy:example","cn","actual","accepted",now=self.now)
        with patch.object(receipts,"send_fragment",return_value=Receipt("accepted","0")) as post:
            receipts.dispatch_quiet_receipts(self.store,"close_cn",now=self.now.replace(hour=15,minute=10))
        self.assertIn("覆盖待核验",post.call_args.args[1])

    def test_unknown_reconciled_only_after_external_verification(self):
        with patch.object(dispatcher,"_send_with_pacing",return_value=Receipt("unknown","timeout")):
            self.assertEqual(self.dispatch()["unknown_parts"],1)
        key=dict(user_id=self.user.id,market="us",batch_id=self.batch)
        Journal(self.store).resolve(key,1,1,"accepted",self.now)
        with patch.object(dispatcher,"_send_with_pacing") as post:
            self.assertEqual(self.dispatch()["unknown_parts"],0)
            post.assert_not_called()
        with self.assertRaises(ValueError):
            Journal(self.store).resolve(key,1,1,"retry",self.now)

    def test_13f_failed_wave_then_late_and_amended_filings(self):
        from src.sec13f import ThirteenFProfile,FundDiff
        from types import SimpleNamespace
        args=SimpleNamespace(role="primary",force=False,dry_run=False,no_llm=True)
        profile=ThirteenFProfile(period="2026-09-30",stats={"funds_total":20})
        def fill(n):
            profile.funds=[FundDiff(str(i),f"F{i}","elite",period=profile.period,filing_versions=[f"id{i}"])
                           for i in range(n)]
            profile.fresh_ciks=[f.cik for f in profile.funds]
        fill(17)
        with patch.object(runner,"ROOT_DIR",Path(self.tmp.name)), patch("src.sec13f.build_thirteen_f_profile",return_value=profile), patch(
                "src.sec13f.render_profile_markdown",return_value="13F summary"),patch.object(
                dispatcher,"_send_with_pacing",side_effect=[Receipt("failed","400"),*[Receipt("accepted","0")]*3]) as post:
            self.assertEqual(runner._run_thirteen_f_cycle(self.store,args,"one"),1)
            self.assertNotEqual(self.store.get_heartbeat("primary","us:13f")["status"],"ok")
            fill(20)
            self.assertEqual(runner._run_thirteen_f_cycle(self.store,args,"two"),0)
            self.assertEqual(self.store.get_heartbeat("primary","us:13f")["status"],"partial:17/20")
            self.assertEqual(runner._run_thirteen_f_cycle(self.store,args,"three"),0)
            self.assertEqual(self.store.get_heartbeat("primary","us:13f")["status"],"ok")
            profile.funds[0].filing_versions.append("id0-amend")
            self.assertEqual(runner._run_thirteen_f_cycle(self.store,args,"four"),0)
            self.assertIn("修订",post.call_args.args[1])
            self.assertEqual(runner._run_thirteen_f_cycle(self.store,args,"five"),0)
            self.assertEqual(post.call_count,4)

    def test_cloud_13f_resumes_frozen_wave_before_contacting_data_sources(self):
        from types import SimpleNamespace
        from src.sec13f import ThirteenFProfile
        period = "2026-09-30"
        journal = Journal(self.store)
        wave = {"id": "us:13f:2026-09-30:w1:rtest", "title": "frozen", "body": "original",
                "alt": "", "signals": [], "versions": {"001": ["filing"]}, "coverage": "ok"}
        self.assertTrue(journal.save_checkpoint("13f", period, 0, {"released": {}, "pending": wave}))
        args = SimpleNamespace(role="cloud", force=False, dry_run=False, no_llm=True)
        with patch.object(runner, "ROOT_DIR", Path(self.tmp.name)), patch.object(runner, "datetime") as clock, \
             patch("src.sec13f.build_thirteen_f_profile", return_value=ThirteenFProfile()) as fetch, \
             patch.object(runner, "dispatch_to_subscribers", return_value={"sent_parts": 1}) as post:
            clock.now.return_value = self.now
            self.assertEqual(runner._run_thirteen_f_cycle(self.store, args, "scheduled"), 0)
            fetch.assert_not_called()
            self.assertEqual(post.call_args.kwargs["batch_id"], wave["id"])
            self.assertEqual(post.call_args.kwargs["public_body"], "original")
            self.assertEqual(journal.previous("13f", period)[1]["released"], wave["versions"])
            self.assertEqual(runner._run_thirteen_f_cycle(self.store, args, "scheduled"), 1)
            self.assertEqual(self.store.get_heartbeat("cloud", "us:13f:scan")["status"], "coverage_gap")
            post.assert_called_once()

    def test_cloud_13f_does_not_start_an_old_quarter_on_a_late_retry(self):
        from types import SimpleNamespace
        from src.sec13f import ThirteenFProfile, FundDiff
        older = ThirteenFProfile(period="2026-06-30", stats={"funds_total": 1})
        older.funds = [FundDiff("001", "test", "elite", period=older.period, filing_versions=["filing"])]
        older.fresh_ciks = ["001"]
        args = SimpleNamespace(role="cloud", force=False, dry_run=False, no_llm=True)
        with patch.object(runner, "ROOT_DIR", Path(self.tmp.name)), patch.object(runner, "datetime") as clock, \
             patch("src.sec13f.build_thirteen_f_profile", return_value=older), \
             patch.object(runner, "dispatch_to_subscribers") as post:
            clock.now.return_value = self.now
            self.assertEqual(runner._run_thirteen_f_cycle(self.store, args, "scheduled"), 1)
            post.assert_not_called()
            self.assertEqual(self.store.get_heartbeat("cloud", "us:13f:scan")["status"], "coverage_gap")

    def test_incomplete_quotes_and_failed_real_notice_never_report_quiet(self):
        ref=self.now.replace(hour=15,minute=10)
        self.store.claim_delivery_lock(self.user.id,"cn:intraday:today","cn","actual",now=self.now)
        self.store.update_delivery_status(self.user.id,"cn:intraday:today","cn","actual","failed",now=self.now)
        with patch.object(receipts,"send_fragment",return_value=Receipt("accepted","0")) as post:
            receipts.dispatch_quiet_receipts(self.store,"close_cn",now=ref)
        self.assertIn("投递待核对",post.call_args.args[1])

    def test_postgrest_journal_contract(self):
        from copy import deepcopy
        from src.saas.dispatch_journal import CHECKPOINTS, MANIFESTS
        from threading import Lock
        class Server:
            secret_key="offline-storage-fixture"
            def __init__(self):
                self.tables={CHECKPOINTS:[],MANIFESTS:[]}
                self.lock=Lock()
            def _request(self,method,table,query,payload=None,prefer=None):
                with self.lock:
                    rows=self.tables[table]
                    if method=="POST":
                        keys=query["on_conflict"].split(",")
                        if any(all(row[k]==payload[k] for k in keys) for row in rows):
                            return []
                        rows.append(deepcopy(payload))
                        return [deepcopy(payload)]
                    matched=[r for r in rows if all(str(r[k])==v.removeprefix("eq.") for k,v in query.items())]
                    if method=="PATCH":
                        for row in matched:
                            row.update(deepcopy(payload))
                    return deepcopy(matched)
        store=Server()
        j=Journal(store)
        key={"user_id":1,"market":"cn","batch_id":"cn:daily:today"}
        candidates=[("report",None)]
        render=lambda _: [("part 1","one"),("part 2","two")]
        post=unittest.mock.Mock(side_effect=[Receipt("accepted","0"),Receipt("failed","429"),Receipt("accepted","0")])
        j.register(key,"daily",self.now,candidates,render,"target",[])
        self.assertEqual(j.send(key,"daily",self.now,"target",post)["failed_parts"],1)
        self.assertEqual(j.register(key,"daily",self.now,candidates,lambda _:[], "target",[]),1)
        self.assertEqual(j.send(key,"daily",self.now,"target",post)["sent_parts"],1)
        self.assertEqual(post.call_args_list[-1].args,("part 2","two"))
        self.assertTrue(j.save_checkpoint("s","t",0,{"ok":True}))
        self.assertFalse(j.save_checkpoint("s","t",0,{"ok":False}))
        self.assertEqual(j.previous("s","t"),(1,{"ok":True}))
