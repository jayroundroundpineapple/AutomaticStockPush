"""Exercise the production switch without connecting to a database or channel."""
from datetime import datetime, timedelta, timezone
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from src.saas import cloud
from src.saas.dispatch_journal import Journal
from src.saas.release import authorize_runner, cloud_enabled, require_cloud_job
from src.saas.store import SupabaseSaasStore
from tests.test_saas_receipts import _store

MAIN = {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": "123"}
TASK = ("--market", "cn", "--mode", "daily")


class RolloutTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = _store(tmp.name)
        self.now = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
        self.remote = Mock(spec=SupabaseSaasStore)
        self.remote._request.return_value = []
        self.remote.stats_summary.return_value = {"active_basic_9_9": 0, "active_pro_19_9": 0}

    def test_require_marker_and_main(self):
        self.assertFalse(cloud_enabled(self.store))
        with patch.dict(os.environ, MAIN, clear=True):
            with self.assertRaises(RuntimeError):
                require_cloud_job(self.store)
            Journal(self.store).save_checkpoint("deployment", "cloud-v1", 0, {"enabled": True})
            require_cloud_job(self.store)
            os.environ["GITHUB_REF"] = "refs/heads/test"
            with self.assertRaises(RuntimeError):
                require_cloud_job(self.store)
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(RuntimeError):
            require_cloud_job(self.store)

    def test_fenced_old_roles_and_no_daemon(self):
        with patch.dict(os.environ, MAIN, clear=True):
            self.remote._request.return_value = [{"version": 1, "document": '{"enabled":true}'}]
            for role in ("primary", "fallback"):
                args = SimpleNamespace(role=role, dry_run=False, daemon=False)
                with self.assertRaises(RuntimeError):
                    authorize_runner(self.remote, args)
                authorize_runner(self.store, args)
                args.dry_run = True
                authorize_runner(self.remote, args)
            args = SimpleNamespace(role="cloud", dry_run=False, daemon=False)
            authorize_runner(self.remote, args)
            with self.assertRaises(RuntimeError):
                authorize_runner(self.store, args)
            args.daemon = True
            with self.assertRaises(RuntimeError):
                authorize_runner(self.remote, args)

    @patch.object(cloud.runner, "main")
    def test_failed_job_retries_then_success_is_final_for_slot(self, send):
        send.side_effect = [1, 0, 0]
        self.assertEqual(cloud.run_task(self.store, TASK, self.now), 1)
        self.assertEqual(cloud.run_task(self.store, TASK, self.now), 0)
        self.assertEqual(cloud.run_task(self.store, TASK, self.now + timedelta(minutes=10)), 0)
        send.assert_called()
        self.assertEqual(send.call_count, 2)
        send.assert_called_with([*TASK, "--role", "cloud"])
        cloud.run_task(self.store, TASK, self.now + timedelta(days=1))
        self.assertEqual(send.call_count, 3)

    @patch.object(cloud.runner, "main", return_value=0)
    def test_claim_race_and_lease(self, send):
        with patch.object(Journal, "save_checkpoint", return_value=False):
            cloud.run_task(self.store, TASK, self.now)
        key, period = cloud.identity(TASK, self.now)
        Journal(self.store).save_checkpoint(cloud.SCOPE, key, 0, {
            "state": "running", "period": period, "until": (self.now + cloud.LEASE).isoformat()})
        cloud.run_task(self.store, TASK, self.now)
        send.assert_not_called()
        cloud.run_task(self.store, TASK, self.now + cloud.LEASE)
        send.assert_called_once()

    @patch.object(cloud, "run_task")
    def test_preview_and_idle(self, run):
        self.assertEqual(cloud.tick(self.remote, preview=True, clock=lambda: self.now), 0)
        self.remote.record_heartbeat.assert_not_called()
        with patch.dict(os.environ, MAIN), patch.object(cloud, "require_cloud_job") as gate:
            self.assertEqual(cloud.tick(self.remote, clock=lambda: self.now), 0)
            gate.assert_called_once_with(self.remote)
        self.remote.record_heartbeat.assert_called_once_with("cloud", "scheduler", "actions:123", status="idle")
        run.assert_not_called()

    @patch.object(cloud, "require_cloud_job")
    @patch.object(cloud, "run_task", side_effect=[RuntimeError("failure"), 0])
    def test_pending_even_without_active_and_one_failure_does_not_skip_next(self, run, gate):
        self.remote._request.return_value = [{"unfinished": 1}]
        with patch.object(cloud, "due_tasks", return_value=[TASK, ("--market", "policy", "--mode", "policy")]):
            self.assertEqual(cloud.tick(self.remote, clock=lambda: self.now), 1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(self.remote.record_heartbeat.call_args.kwargs["status"], "error")
    def test_cluster_cache_is_private_and_concurrent_edits_fail_closed(self):
        with patch.object(cloud.runner, "_load_json", return_value={}):
            state, commit = cloud.runner._cloud_cluster(self.store)
            _, competing = cloud.runner._cloud_cluster(self.store)
        state["private-test-symbol"] = [1, 2]
        commit()
        raw = Journal(self.store).previous("market-cache", "us-cluster")[1]
        self.assertNotIn("private-test-symbol", str(raw))
        self.assertEqual(cloud.runner._cloud_cluster(self.store)[0], state)
        with self.assertRaises(RuntimeError):
            competing()
