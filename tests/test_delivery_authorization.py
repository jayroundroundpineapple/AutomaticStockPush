"""Frozen-clock cases for recipient changes, terminal dispositions and incremental releases."""
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock
import tempfile

from src.notifier import Receipt
from src.saas import dispatcher, runner
from src.saas.dispatch_journal import Journal, MAX_CLAIMS
from src.sec13f import FundDiff, ThirteenFProfile
from tests.test_dca_targets import _metric
from tests.test_saas_pipeline import _sig
from tests.test_saas_receipts import _store, _pro_user, CST


class AuthorizationTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = _store(temp.name)
        self.now = datetime(2026,12,3,10,tzinfo=CST)
        self.user = _pro_user(self.store,self.now)
        self.signal = _sig("NVDA",sid="one")

    def dispatch(self, mode="daily", **kwargs):
        return dispatcher.dispatch_to_subscribers(
            self.store, "cn" if mode=="policy" else "us", mode, "batch-"+mode, "Title", [self.signal],
            "Public", now=self.now, **kwargs)

    def assert_cancelled(self, reason):
        row = Journal(self.store).recent(self.user.id)[0]
        self.assertEqual((row["status"],row["code"]),("cancelled",reason))

    def stage_failure(self, mode, **kwargs):
        with mock.patch.object(dispatcher,"send_fragment",return_value=Receipt("failed","400")):
            self.assertEqual(self.dispatch(mode,**kwargs)["failed_parts"],1)

    def check_recovery(self,mode,reason,**kwargs):
        with mock.patch.object(dispatcher,"send_fragment") as post:
            stats = self.dispatch(mode, **kwargs)
            self.assertEqual(stats["sent_parts"], 0)
            self.assertEqual(stats["unknown_parts"], 0)
            post.assert_not_called()
        self.assert_cancelled(reason)

    def test_policy_opt_out_after_known_rejection(self):
        self.stage_failure("policy")
        self.store.set_policy_alert_enabled(self.user.sub_code,False,now=self.now)
        self.now+=timedelta(days=3)
        self.check_recovery("policy","policy-disabled")

    def test_off_and_on_before_next_poll_does_not_revive_old_body(self):
        self.stage_failure("policy")
        self.store.set_policy_alert_enabled(self.user.sub_code, False, now=self.now)
        self.assert_cancelled("policy-disabled")
        self.store.set_policy_alert_enabled(self.user.sub_code, True, now=self.now)
        self.check_recovery("policy","policy-disabled")

    def test_paid_ai_opt_out(self):
        self.store.set_ai_analysis_enabled(self.user.sub_code,True,now=self.now)
        self.stage_failure("daily",alt_body="private addon")
        self.store.set_ai_analysis_enabled(self.user.sub_code,False,now=self.now)
        self.check_recovery("daily","ai-disabled")

    def test_downgrade_and_watch_removed(self):
        self.stage_failure("intraday")
        self.store.set_watchlist(self.user.sub_code,[],now=self.now)
        self.check_recovery("intraday","watch-removed")
        self.stage_failure("13f")
        with self.store._session(immediate=True) as conn:
            conn.execute("UPDATE users SET plan='basic_9_9' WHERE id=?",(self.user.id,))
        self.check_recovery("13f","plan-downgraded")

    def test_rebinding_same_channel_never_redirects(self):
        self.stage_failure("daily")
        self.store.bind_channel(self.user.sub_code,"wecom","https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=new",now=self.now)
        self.check_recovery("daily","destination-changed")

    def test_expired_then_renewed_does_not_resurrect_original_claim(self):
        original_end=self.now+timedelta(minutes=1)
        with self.store._session(immediate=True) as conn:
            conn.execute("UPDATE users SET expires_at=? WHERE id=?",(original_end.isoformat(),self.user.id))
        self.stage_failure("intraday")
        self.now+=timedelta(minutes=2)
        with self.store._session(immediate=True) as conn:
            conn.execute("UPDATE users SET expires_at=? WHERE id=?",((self.now+timedelta(days=30)).isoformat(),self.user.id))
        self.check_recovery("intraday","original-entitlement-expired")

    def test_old_price_and_explicit_attempt_budget(self):
        self.stage_failure("intraday")
        self.now+=timedelta(minutes=15)
        self.check_recovery("intraday","message-expired")
        with mock.patch.object(dispatcher,"send_fragment",return_value=Receipt("failed","400")) as post:
            for _ in range(MAX_CLAIMS+2):
                last=self.dispatch("daily")
            self.assertEqual(post.call_count,MAX_CLAIMS)
            self.assertEqual(last["exhausted_parts"],1)
            self.assertEqual(runner.delivery_status(last),"failed")
        self.assert_cancelled("attempts-exhausted")

    def test_revoked_while_rate_limited_never_posts(self):
        self.store.set_policy_alert_enabled(self.user.sub_code,True,now=self.now)
        def limited(target):
            self.store.set_policy_alert_enabled(self.user.sub_code,False,now=self.now)
            self.store.set_policy_alert_enabled(self.user.sub_code,True,now=self.now)
        with mock.patch.object(dispatcher,"_pace",side_effect=limited), mock.patch.object(dispatcher,"send_fragment") as post:
            self.assertEqual(self.dispatch("policy")["cancelled_parts"],1)
            post.assert_not_called()

    def test_ambiguous_sends_survive_revocation_and_remain_quarantined(self):
        with mock.patch.object(dispatcher,"send_fragment",return_value=Receipt("unknown","timeout")):
            self.assertEqual(self.dispatch("policy")["unknown_parts"],1)
        self.store.set_policy_alert_enabled(self.user.sub_code,False,now=self.now)
        with mock.patch.object(dispatcher,"send_fragment") as post:
            self.assertEqual(self.dispatch("policy")["unknown_parts"],1)
            post.assert_not_called()
        self.assertEqual(Journal(self.store).recent(self.user.id)[0]["status"],"unknown")

    def test_pause_is_cancelled_while_absent_from_active_cohort(self):
        self.stage_failure("daily")
        self.store.set_user_status(self.user.sub_code,"paused",now=self.now)
        self.check_recovery("daily","subscriber-inactive")

    def test_equal_sized_13f_waves_and_missing_legacy_marker(self):
        period="2026-09-30"
        profile=ThirteenFProfile(period=period,stats={"funds_total":4})
        args=SimpleNamespace(role="primary",force=False,dry_run=False,no_llm=True)
        def scan(ciks):
            profile.funds=[FundDiff(cik, cik,"elite",period=period,filing_versions=[cik+"-v1"]) for cik in ciks]
            profile.fresh_ciks=list(ciks)
            return runner._run_thirteen_f_cycle(self.store,args,"tick")
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(runner,"ROOT_DIR",self.root))
            stack.enter_context(mock.patch("src.sec13f.build_thirteen_f_profile",return_value=profile))
            stack.enter_context(mock.patch("src.sec13f.render_profile_markdown",return_value="summary"))
            post=stack.enter_context(mock.patch.object(runner,"dispatch_to_subscribers",return_value={"sent_parts":1}))
            self.store.record_heartbeat("primary","us:13f","us:13f:"+period,"partial:3/4",now=self.now)
            self.store.claim_delivery_lock(self.user.id,"us:13f:"+period+":w3","us","p",now=self.now)
            self.store.update_delivery_status(self.user.id,"us:13f:"+period+":w3","us","p","accepted",now=self.now)
            self.assertEqual(scan("ABC"),1)
            post.assert_not_called()
            with self.store._session(immediate=True) as conn:
                conn.execute("DELETE FROM heartbeats")
                conn.execute("DELETE FROM delivery_logs")
            for ciks in ("ABC","ABD","ABC","ABCD"):
                self.assertEqual(scan(ciks),0)
            ids=[c.kwargs["batch_id"] for c in post.call_args_list]
            self.assertEqual(len(ids),2)
            self.assertNotEqual(ids[0],ids[1])
            args.force=True
            self.assertEqual(scan("ABCD"),0)
            first = post.call_args.kwargs["batch_id"]
            self.assertEqual(scan("ABCD"),0)
            self.assertNotEqual(first,post.call_args.kwargs["batch_id"])
            self.assertEqual(set(Journal(self.store).previous("13f",period)[1]["released"]),set("ABCD"))

    def test_dca_gap_then_only_newly_available_symbol_is_sent(self):
        a,b="sh000300","sh000510"
        metrics=[_metric(a,"CN",True),_metric(b,"CN",True)]
        metrics[1].freshness="stale"
        evaluated={"metrics_list":metrics,"expected_tickers":[a,b],"updated_state":{a:{"level":3}},
                   "should_push":True,"title":"指数","markdown":"指数"}
        args=SimpleNamespace(market="dca",mode="trigger",session="cn",role="primary",no_llm=True,lookback_days=1,dry_run=False)
        key="dca:trigger:cn:2026-12-03"
        class Frozen(datetime):
            @classmethod
            def now(cls,tz=None):
                return self.now.astimezone(tz) if tz else self.now
        with mock.patch.object(runner,"datetime",Frozen),mock.patch.object(dispatcher,"_utc_now",lambda value=None:value or self.now), mock.patch.object(
                runner,"evaluate_dca_report",return_value=evaluated),mock.patch.object(dispatcher,"send_fragment",return_value=Receipt("accepted","0")) as post:
            self.assertEqual(runner._run_market_cycle(self.store,args,key),1)
            self.assertFalse(Journal(self.store).previous("completed",key)[1])
            self.assertEqual(self.store.get_heartbeat("primary","dca")["status"],"coverage_gap")
            self.assertIn(a,post.call_args.args[2])
            self.assertNotIn(b,post.call_args.args[2])
            # A previously triggered membership may be replayed alongside B.
            metrics[1].freshness=""
            evaluated["updated_state"][b]={"level":3}
            self.assertEqual(runner._run_market_cycle(self.store,args,key),0)
            self.assertTrue(Journal(self.store).previous("completed",key)[1])
            self.assertIn(b,post.call_args.args[2])
            self.assertNotIn(a,post.call_args.args[2])
            self.assertEqual(post.call_count,2)
