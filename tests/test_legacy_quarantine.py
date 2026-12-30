"""Offline cutover tests against the original delivery_logs schema."""
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from src.notifier import Receipt
from src.saas.dispatch_journal import Journal
from tests.test_saas_receipts import _pro_user, _store


class LegacyQuarantineTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = _store(tmp.name)
        self.journal = Journal(self.store)
        self.now = datetime(2026, 12, 3, tzinfo=timezone.utc)
        self.user = _pro_user(self.store, self.now)
        self.key = dict(user_id=self.user.id, market="us", batch_id="us:daily:2026-12-03")
        self.post = Mock(return_value=Receipt("accepted", "ok"))

    def old(self, part, status, code, key=None):
        k = self.key if key is None else key
        args = (k["user_id"], k["batch_id"], k["market"], part)
        self.store.claim_delivery_lock(*args, now=self.now)
        self.store.update_delivery_status(*args, status, code, now=self.now)

    def dispatch(self, mode, keys, key=None):
        k = self.key if key is None else key
        self.journal.register(k, mode, self.now, [(s, s) for s in keys],
                              lambda items: [("title", " ".join(items))], "target", self.journal.legacy(k))
        return self.journal.send(k, mode, self.now, "target", self.post)

    def test_timeout_blocks_same_digest_on_restart_but_not_other_scopes(self):
        self.old("fragment-1", "failed", "TimeoutError")
        self.old("fragment-2", "retry", "429")
        for _ in range(2):
            self.assertTrue(self.dispatch("daily", ["report"])["unknown_parts"])
        self.post.assert_not_called()
        with self.assertRaises(ValueError):
            self.journal.resolve(self.key, 1, 1, "retry", self.now)
        self.journal.resolve(self.key, 1, 1, "accepted", self.now)
        self.assertEqual(self.dispatch("daily", ["report"])["unknown_parts"], 0)
        self.post.assert_not_called()
        second = _pro_user(self.store, self.now)
        for k in (dict(self.key, user_id=second.id), dict(self.key, market="cn"), dict(self.key, batch_id="another")):
            self.assertEqual(self.dispatch("daily", ["report"], k)["sent_parts"], 1)

    def test_digest_retries_only_with_explicit_per_fragment_rejection(self):
        for index, (status, code, unsafe) in enumerate([
            ("failed", "408", True), ("failed", "503", True), ("failed", "invalid-response", True),
            ("failed", "", True), ("retry", "-1", True), ("accepted", "ok", True),
            ("sending", "", True), ("failed", "400", False), ("retry", "429", False),
        ]):
            with self.subTest(status=status, code=code):
                k = dict(self.key, batch_id="digest-" + str(index))
                self.old("previous-fragment", status, code, k)
                r = self.dispatch("daily", ["report"], k)
                self.assertEqual(r["sent_parts"], int(not unsafe))
                self.assertEqual(r["unknown_parts"], int(unsafe))
        self.assertEqual(self.post.call_count, 2)

    def test_intraday_aggregate_rejection_cannot_replay_accepted_fragments(self):
        for sig, status, code in [("uncertain", "failed", "TimeoutError"), ("partial", "retry", "429"),
                                  ("business", "failed", "400"), ("done", "accepted", "0"),
                                  ("overflow", "retry", "overflow"), ("inflight", "sending", "")]:
            self.old(sig, status, code)
        results = self.dispatch("intraday", ["uncertain", "partial", "business", "done", "overflow", "inflight", "new"])
        self.assertEqual(results["unknown_parts"], 4)
        self.post.assert_called_once_with("title", "overflow new")
        self.journal.resolve(self.key, 1, 1, "accepted", self.now)
        self.assertEqual(self.dispatch("intraday", ["uncertain", "partial", "done", "new"])["unknown_parts"], 3)
        self.post.assert_called_once()

    def test_unmarked_pending_from_previous_release_is_reviewed_before_recovery(self):
        self.old("first", "failed", "TimeoutError")
        def old_manifest(doc):
            doc.update(seen=["report"], channel="target", groups=[[{"title": "from v2", "body": "text",
                "status": "pending", "code": ""}]])
            return True, None
        self.journal.transform(self.key, "daily", self.now, old_manifest)
        r = self.journal.send(self.key, "daily", self.now, "target", self.post)
        self.assertEqual(r["unknown_parts"], 1)
        self.post.assert_not_called()

    def test_missing_13f_marker_treats_legacy_unknown_as_possible_delivery(self):
        period = "us:13f:2026-09-30"
        self.old("frag-a", "retry", "429", dict(self.key, batch_id=period + ":w16"))
        self.assertFalse(self.journal.legacy_period_sent(period))
        self.old("frag-b", "failed", "TimeoutError", dict(self.key, batch_id=period + ":w17"))
        self.assertTrue(self.journal.legacy_period_sent(period))

    def test_cloud_period_scan_checks_all_pages_for_unknown_legacy_receipts(self):
        class Archive:
            def _request(self, method, table, query):
                key = query.get("id", "")
                return {"": [{"id": 1, "status": "retry", "code": "429"}],
                        "gt.1": [{"id": 2, "status": "unknown", "code": "unrecognized-response"}],
                        "gt.2": []}[key]
        self.assertTrue(Journal(Archive()).legacy_period_sent("us:13f:2026-09-30"))
