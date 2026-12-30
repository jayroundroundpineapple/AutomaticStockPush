"""Exercise an isolated upgrade from the pre-verification SQLite table shape."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.saas import cli
from src.saas.crypto import encrypt_secret
from src.saas.store import SqliteSaasStore
from src.saas.web_portal import PortalApp


# The columns consumed by the 33eca36 station, before manifests and directory verification.
LEGACY_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY, sub_code TEXT UNIQUE, plan TEXT, expires_at TEXT, channel_type TEXT,
    channel_target_enc TEXT, status TEXT, note TEXT, us_dca_enabled INTEGER, vol_monitor_enabled INTEGER,
    policy_alert_enabled INTEGER, ai_analysis_enabled INTEGER, dca_targets TEXT, created_at TEXT, updated_at TEXT
);
CREATE TABLE redeem_codes (
    code TEXT PRIMARY KEY, plan TEXT, days INTEGER, note TEXT, used_by INTEGER, used_at TEXT, created_at TEXT
);
CREATE TABLE user_watchlists (
    id INTEGER PRIMARY KEY,user_id INTEGER,market TEXT,symbol TEXT,name TEXT,urgent INTEGER,
    spotlight INTEGER,created_at TEXT,UNIQUE(user_id,market,symbol)
);
CREATE TABLE delivery_logs (
    id INTEGER PRIMARY KEY,user_id INTEGER,batch_id TEXT,market TEXT,part_hash TEXT,status TEXT,code TEXT,
    created_at TEXT,updated_at TEXT,UNIQUE(user_id,batch_id,market,part_hash)
);
"""


class MigrationAcceptance(unittest.TestCase):
    def test_upgrade_reopen_old_queries_and_backup_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, backup = root / 'old.db', root / 'before.db'
            key, target = 'fixture-seed-key', 'fixture-channel'
            encrypted = encrypt_secret(target, key)
            stamp = datetime.now(timezone.utc).replace(microsecond=0)
            ends = (stamp + timedelta(days=9)).isoformat()
            with contextlib.closing(sqlite3.connect(db)) as conn:
                conn.executescript(LEGACY_SCHEMA)
                conn.execute('INSERT INTO users VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                             ('AP-SYNTH','pro_19_9',ends,'pushplus',encrypted,'active','fixture client',
                              1,1,1,1,'SPY',stamp.isoformat(),stamp.isoformat()))
                conn.execute("INSERT INTO user_watchlists VALUES (1,1,'us','XYZ','Legacy issuer',1,1,?)",(stamp.isoformat(),))
                conn.execute("INSERT INTO delivery_logs VALUES (1,1,'legacy-batch','us','p1','accepted','200',?,?)",
                             (stamp.isoformat(),stamp.isoformat()))
                conn.execute("INSERT INTO redeem_codes VALUES ('RENEW','basic_9_9',4,'',NULL,NULL,?)",(stamp.isoformat(),))
                conn.execute("INSERT INTO redeem_codes VALUES ('USED','pro_19_9',9,'',1,?,?)",(stamp.isoformat(),stamp.isoformat()))
                conn.commit()
                with contextlib.closing(sqlite3.connect(backup)) as dest:
                    conn.backup(dest)
            for _ in range(2):
                store = SqliteSaasStore(db, secret_key=key)
                subscriber = store.get_user_by_sub_code('AP-SYNTH')
                self.assertEqual((subscriber.note, subscriber.plan, subscriber.channel_target, subscriber.expires_at),
                                 ('fixture client','pro_19_9',target,ends))
                self.assertEqual((subscriber.us_dca_enabled,subscriber.vol_monitor_enabled,subscriber.policy_alert_enabled,
                                  subscriber.ai_analysis_enabled,subscriber.dca_targets),(True,True,True,True,'SPY'))
                self.assertIs(subscriber.watchlists[0]['verified'], False)
                self.assertEqual(store.list_recent_deliveries(1)[0]['part_hash'], 'p1')
                self.assertFalse(store.claim_delivery_lock(1,'legacy-batch','us','p1'))
                with self.assertRaises(ValueError):
                    store.redeem_code('USED')
            # Old URLs and payloads remain accepted without the new operation selector.
            app = PortalApp(store,admin_token='fixture')
            res = app.handle_post('/api/admin/activate-code', {'code':'RENEW','sub_code':'AP-SYNTH'},
                                  auth_header='Bearer fixture')[1]
            self.assertEqual(res['previous_expires_at'], ends)
            self.assertEqual(res['subscriber']['channel_type'], 'pushplus')
            code = store.generate_codes('basic_9_9',1)[0]
            self.assertNotEqual(app.handle_post('/api/admin/activate-code',{'code':code},
                                auth_header='Bearer fixture')[1]['subscriber']['sub_code'], 'AP-SYNTH')
            stream = io.StringIO()
            with patch('src.saas.cli.load_local_env'), patch('src.saas.cli.open_saas_store',return_value=store), contextlib.redirect_stdout(stream):
                cli_code = store.generate_codes('basic_9_9',1)[0]
                self.assertEqual(cli.main(['redeem','--code',cli_code,'--sub-code','AP-SYNTH']), 0)
            self.assertEqual(json.loads(stream.getvalue())['sub_code'], 'AP-SYNTH')
            # Rolling back the application keeps the old SELECT statements valid.
            with contextlib.closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute('SELECT note,channel_target_enc FROM users WHERE id=1').fetchone(),
                                 ('fixture client',encrypted))
                self.assertEqual(conn.execute('SELECT symbol,urgent,spotlight FROM user_watchlists').fetchone(), ('XYZ',1,1))
            # Restore the pre-upgrade SQLite backup into a separate database and verify its original rows.
            with contextlib.closing(sqlite3.connect(backup)) as src, contextlib.closing(sqlite3.connect(root/'restore.db')) as dest:
                src.backup(dest)
                self.assertEqual(dest.execute('PRAGMA integrity_check').fetchone(),('ok',))
                self.assertEqual(dest.execute('SELECT expires_at FROM users').fetchone(),(ends,))
                self.assertIsNone(dest.execute("SELECT used_by FROM redeem_codes WHERE code='RENEW'").fetchone()[0])
                self.assertNotIn('verified', {r[1] for r in dest.execute('PRAGMA table_info(user_watchlists)')})

    def test_fallback_dry_run_preserves_file_and_needs_no_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'fallback.json'
            old = {'users':{'AP-FIXTURE':'private fixture'}, 'codes':{'CARD':'private invoice'},
                   'ai_analysis':{'AP-FIXTURE':'1'}, 'us_dca':{'AP-FIXTURE':'0'}}
            path.write_text(json.dumps(old), encoding='utf8')
            original = path.read_bytes()
            stream = io.StringIO()
            with patch('src.saas.cli.load_local_env', side_effect=AssertionError('environment accessed')), \
                 patch('src.saas.cli.open_saas_store', side_effect=AssertionError('service accessed')), \
                 contextlib.redirect_stdout(stream):
                self.assertEqual(cli.main(['migrate-fallback','--file',str(path)]), 0)
            result = json.loads(stream.getvalue())
            self.assertEqual((result['mode'],result['fields'],result['applied']), ('offline-dry-run',3,0))
            self.assertEqual(path.read_bytes(),original)
            for value in ('AP-FIXTURE','private fixture','private invoice'):
                self.assertNotIn(value,stream.getvalue())

    def test_apply_uses_only_atomic_import_and_counts_results(self):
        from unittest.mock import MagicMock
        from src.saas.store import SupabaseSaasStore
        import os
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'fixture.json'
            path.write_text(json.dumps({'codes':{f'C{i}':f'private{i}' for i in range(102)}}))
            store = MagicMock(spec=SupabaseSaasStore)
            store.import_fallback.side_effect = [{'applied':90,'preserved':8,'missing':1,'already_checked':1},
                                                 {'applied':0,'preserved':1,'missing':0,'already_checked':1}]
            stream = io.StringIO()
            with patch('src.saas.cli.load_local_env'), patch('src.saas.cli.open_saas_store', return_value=store), \
                 patch.dict(os.environ,{'SUPABASE_URL':'https://example.invalid','SUPABASE_SERVICE_KEY':'fixture'}), \
                 contextlib.redirect_stdout(stream):
                cli.main(['migrate-fallback','--file',str(path),'--apply'])
            self.assertEqual([len(call.args[0]) for call in store.import_fallback.call_args_list],[100,2])
            self.assertEqual(json.loads(stream.getvalue()),{'mode':'apply','fields':102,'applied':90,
                                                          'preserved':9,'missing':1,'already_checked':2})
            self.assertNotIn('private', stream.getvalue())

    def test_explicit_local_database_wins_over_cloud_configuration(self):
        from src.saas.store import open_saas_store
        import os
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ,{'SUPABASE_URL':'https://example.invalid','SUPABASE_SERVICE_KEY':'fixture'}):
            self.assertIsInstance(open_saas_store(Path(tmp)/'local.db',secret_key='fixture-key'),SqliteSaasStore)
