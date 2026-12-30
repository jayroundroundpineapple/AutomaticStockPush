"""Offline unit tests for SaaS crypto, redeem codes, 10+3 quotas, idempotent locks, SQLite & Supabase."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.saas.crypto import decrypt_secret, encrypt_secret, mask_secret
from src.saas.store import SqliteSaasStore, SupabaseSaasStore


TEST_KEY = "test-saas-secret-key-2026"


class _FakeHttpResponse:
    def __init__(self, body: str) -> None:
        self._buf = BytesIO(body.encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class SaasStoreTests(unittest.TestCase):
    def test_crypto_roundtrip_and_tamper_detection(self):
        secret = "https://open.feishu.cn/open-apis/bot/v2/hook/abc123"
        enc1 = encrypt_secret(secret, TEST_KEY)
        enc2 = encrypt_secret(secret, TEST_KEY)
        self.assertTrue(enc1.startswith("enc:v1:"))
        self.assertNotEqual(enc1, enc2)  # random nonce each time
        self.assertEqual(decrypt_secret(enc1, TEST_KEY), secret)

        with self.assertRaises(ValueError):
            decrypt_secret(enc1, "wrong-secret-key")
        with self.assertRaises(ValueError):
            tampered = enc1[:-2] + ("AA" if not enc1.endswith("AA") else "BB")
            decrypt_secret(tampered, TEST_KEY)

    def test_redeem_codes_activation_renewal_and_double_redeem_rejection(self):
        t0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)
            c_basic = store.generate_codes("basic_9_9", days=30, count=1, now=t0)[0]
            c_pro = store.generate_codes("pro_19_9", days=90, count=1, now=t0)[0]

            user = store.redeem_code(c_basic, now=t0)
            self.assertEqual(user.plan, "basic_9_9")
            self.assertTrue(user.sub_code.startswith("AP-"))
            self.assertEqual(user.days_remaining(now=t0), 30)

            # Cannot redeem same code twice
            with self.assertRaises(ValueError):
                store.redeem_code(c_basic, now=t0)

            # Renew & upgrade existing subscriber with pro_19_9 90-day code -> 30 + 90 = 120 days
            upgraded = store.redeem_code(c_pro, sub_code=user.sub_code, now=t0)
            self.assertEqual(upgraded.id, user.id)
            self.assertEqual(upgraded.plan, "pro_19_9")
            self.assertEqual(upgraded.days_remaining(now=t0), 120)

    def test_watchlist_10_collection_and_3_urgent_quotas(self):
        t0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteSaasStore(Path(tmp) / "saas.db", secret_key=TEST_KEY)
            c_basic = store.generate_codes("basic_9_9", 30, 1, now=t0)[0]
            c_pro = store.generate_codes("pro_19_9", 30, 1, now=t0)[0]
            u_basic = store.redeem_code(c_basic, now=t0)
            u_pro = store.redeem_code(c_pro, now=t0)

            # 9.9 basic cannot add custom watchlist
            with self.assertRaises(ValueError):
                store.set_watchlist(u_basic.sub_code, [{"market": "us", "symbol": "NVDA"}], now=t0)

            # 19.9 pro: 10 combined stocks (6 US + 4 CN) with 3 urgent succeeds
            valid_10 = [
                {"market": "us", "symbol": f"US{i}", "urgent": i < 2, "spotlight": i == 0}
                for i in range(6)
            ] + [
                {"market": "cn", "symbol": f"60000{i}", "urgent": i == 0}
                for i in range(4)
            ]
            saved = store.set_watchlist(u_pro.sub_code, valid_10, now=t0)
            self.assertEqual(len(saved.watchlists), 10)
            self.assertEqual(sum(w["urgent"] for w in saved.watchlists), 3)

            # 11th stock rejected
            with self.assertRaises(ValueError):
                store.set_watchlist(u_pro.sub_code, valid_10 + [{"market": "us", "symbol": "EXTRA"}], now=t0)

            # 4th urgent rejected even when total <= 10
            too_many_urgent = [
                {"market": "us", "symbol": f"TK{i}", "urgent": True}
                for i in range(4)
            ]
            with self.assertRaises(ValueError):
                store.set_watchlist(u_pro.sub_code, too_many_urgent, now=t0)

            # Free switch: replace old list with 3 new stocks
            switched = store.set_watchlist(
                u_pro.sub_code,
                [
                    {"market": "us", "symbol": "brk.b", "urgent": True},
                    {"market": "cn", "symbol": "300750", "name": "宁德时代", "urgent": True},
                ],
                now=t0,
            )
            self.assertEqual([(w["market"], w["symbol"]) for w in switched.watchlists], [("cn", "300750"), ("us", "BRK-B")])

    def test_encrypted_channel_atomic_lock_expiry_and_union(self):
        t0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "saas.db"
            store = SqliteSaasStore(db_file, secret_key=TEST_KEY)
            c1, c2 = store.generate_codes("pro_19_9", 30, 2, now=t0)
            u1 = store.redeem_code(c1, now=t0)
            u2 = store.redeem_code(c2, now=t0 - timedelta(days=31))  # already expired at t0

            # Bind encrypted PushPlus token & verify raw DB never stores plaintext
            u1 = store.bind_channel(u1.sub_code, "pushplus", "pp-token-secret-999", now=t0)
            self.assertEqual(u1.channel_type, "pushplus")
            self.assertEqual(u1.channel_target, "pp-token-secret-999")
            raw_bytes = db_file.read_bytes()
            self.assertNotIn(b"pp-token-secret-999", raw_bytes)

            store.set_watchlist(u1.sub_code, [{"market": "us", "symbol": "NVDA", "urgent": True}], now=t0)
            store.set_watchlist(u2.sub_code, [{"market": "us", "symbol": "TSLA", "urgent": True}], now=t0)

            # Only active user u1 is returned & merged
            active = store.list_active_users(now=t0)
            self.assertEqual([u.id for u in active], [u1.id])
            self.assertEqual(store.merged_watchlist_symbols("us", now=t0), {"NVDA"})

            # Atomic delivery lock prevents duplicate sends across primary & fallback
            self.assertTrue(store.claim_delivery_lock(u1.id, "us:daily:2026-12-02", "us", "hash1", now=t0))
            self.assertFalse(store.claim_delivery_lock(u1.id, "us:daily:2026-12-02", "us", "hash1", now=t0))
            # Failed / retry fragments can be reclaimed cleanly, while accepted never resends
            store.update_delivery_status(u1.id, "us:daily:2026-12-02", "us", "hash1", "failed", "502", now=t0)
            self.assertTrue(store.claim_delivery_lock(u1.id, "us:daily:2026-12-02", "us", "hash1", now=t0))
            store.update_delivery_status(u1.id, "us:daily:2026-12-02", "us", "hash1", "accepted", "200", now=t0)
            self.assertFalse(store.claim_delivery_lock(u1.id, "us:daily:2026-12-02", "us", "hash1", now=t0))

            # Pause / resume & spotlight union
            store.set_watchlist(u1.sub_code, [{"market": "us", "symbol": "NVDA", "urgent": True, "spotlight": True}], now=t0)
            self.assertEqual(store.merged_spotlight_symbols(now=t0), {"NVDA"})
            paused = store.set_user_status(u1.sub_code, "paused", now=t0)
            self.assertFalse(paused.is_active(now=t0))
            self.assertEqual(store.list_active_users(now=t0), [])
            resumed = store.set_user_status(u1.sub_code, "active", now=t0)
            self.assertTrue(resumed.is_active(now=t0))

            # Heartbeat & stats
            store.record_heartbeat("primary", "us", "us:daily:2026-12-02", "ok", now=t0)
            hb = store.get_heartbeat("primary", "us")
            self.assertIsNotNone(hb)
            self.assertEqual(hb["batch_id"], "us:daily:2026-12-02")
            stats = store.stats_summary(now=t0)
            self.assertEqual(stats["active_pro_19_9"], 1)
            self.assertEqual(stats["est_mrr_cny"], 19.9)
            self.assertEqual(stats["top_watched"][0]["symbol"], "NVDA")
            self.assertEqual(len(store.list_recent_deliveries(user_id=u1.id)), 1)
            self.assertEqual(mask_secret("https://open.feishu.cn/open-apis/bot/v2/hook/abc12345"), "https://open.feishu.cn/.../****2345")
            self.assertEqual(mask_secret("pp-token-secret-999"), "pp****-999")

    def test_supabase_store_atomic_lock_and_encryption_offline(self):
        supa = SupabaseSaasStore("https://demo.supabase.co", "service-role-key", secret_key=TEST_KEY)
        captured: list[tuple[str, str, dict[str, str]]] = []

        def fake_urlopen(req, timeout=15, context=None):
            captured.append((req.get_method(), req.full_url, dict(req.header_items())))
            if len(captured) == 1:
                return _FakeHttpResponse(json.dumps([{"id": 1, "status": "sending"}]))
            return _FakeHttpResponse("[]")  # duplicate ignored by PostgREST

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertTrue(supa.claim_delivery_lock(1, "us:daily:2026-12-02", "us", "p1"))
            self.assertFalse(supa.claim_delivery_lock(1, "us:daily:2026-12-02", "us", "p1"))

        self.assertEqual(captured[0][0], "POST")
        self.assertIn("on_conflict=user_id%2Cbatch_id%2Cmarket%2Cpart_hash", captured[0][1])
        self.assertIn("resolution=ignore-duplicates", captured[0][2].get("Prefer", ""))

        # New sb_secret_... format must send apikey without Authorization: Bearer
        supa_new = SupabaseSaasStore("https://demo.supabase.co", "sb_secret_abc123", secret_key=TEST_KEY)
        new_headers: list[dict[str, str]] = []

        def fake_new(req, timeout=15, context=None):
            new_headers.append({k.lower(): v for k, v in req.header_items()})
            return _FakeHttpResponse("[]")

        with patch("urllib.request.urlopen", side_effect=fake_new):
            supa_new.get_all_heartbeats()
        self.assertEqual(new_headers[0].get("apikey"), "sb_secret_abc123")
        self.assertNotIn("authorization", new_headers[0])

    def test_supabase_retries_only_transient_reads_once(self):
        import ssl
        from urllib.error import HTTPError, URLError

        cloud = SupabaseSaasStore("https://example.invalid", "fixture", secret_key=TEST_KEY)
        with patch("src.saas.store.time.sleep") as delay:
            for method, resource in (("GET", "users"), ("POST", "rpc/autopush_stats"), ("POST", "rpc/autopush_page")):
                failures = [URLError(ConnectionResetError()), _FakeHttpResponse('{"ok":true}')]
                with patch("urllib.request.urlopen", side_effect=failures) as call:
                    self.assertTrue(cloud._request(method, resource)["ok"])
                    self.assertEqual(call.call_count, 2)
            self.assertEqual(delay.call_count, 3)
            for method, resource, error, expected in (
                ("GET", "users", URLError(TimeoutError()), 2),
                ("GET", "users", URLError(ssl.SSLCertVerificationError()), 1),
                ("GET", "users", HTTPError("https://example.invalid", 401, "", {}, BytesIO(b"{}")), 1),
                ("POST", "rpc/autopush_redeem", URLError(TimeoutError()), 1),
                ("POST", "dispatch_manifests", ConnectionResetError(), 1),
                ("PATCH", "users", TimeoutError(), 1),
                ("DELETE", "users", TimeoutError(), 1),
            ):
                with patch("urllib.request.urlopen", side_effect=error) as call:
                    with self.assertRaises(RuntimeError):
                        cloud._request(method, resource)
                    self.assertEqual(call.call_count, expected, (method, resource))

    def test_supabase_redeem_is_one_transaction_and_fails_closed(self):
        supa = SupabaseSaasStore("https://example.invalid", "fixture", secret_key=TEST_KEY)
        with patch.object(supa, "_request", side_effect=RuntimeError("offline failure")) as request:
            with self.assertRaisesRegex(RuntimeError, "offline failure"):
                supa.redeem_code("fixture")
            self.assertEqual(request.call_count, 1)
            self.assertEqual(request.call_args.args[:2], ("POST", "rpc/autopush_redeem"))
        with patch.object(supa, "_request", return_value={"error":"该卡密已被兑换使用"}):
            with self.assertRaisesRegex(ValueError, "已被兑换"):
                supa.redeem_code("fixture")
        with patch.object(supa, "_request", side_effect=RuntimeError("PGRST202")) as request:
            with self.assertRaisesRegex(RuntimeError, "请先执行"):
                supa.redeem_code("fixture")
            self.assertEqual(request.call_count, 1)
        stats = {"active_pro_19_9": 1, "est_mrr_cny": 19.9, "top_watched": [{"symbol": "NVDA"}]}
        with patch.object(supa, "_request", return_value=stats) as request:
            self.assertEqual(supa.stats_summary(), stats)
            self.assertEqual(request.call_args.args[:2], ("POST", "rpc/autopush_stats"))


if __name__ == "__main__":
    unittest.main()
