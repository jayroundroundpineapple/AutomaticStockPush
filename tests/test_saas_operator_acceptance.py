"""Offline operator acceptance checks. All subscriber data and directories are synthetic."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.saas.store import SqliteSaasStore
from src.saas.web_portal import PortalApp, PortalError


class OperatorAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = SqliteSaasStore(root / 'test.db', secret_key='x' * 64)
        self.sent = []
        def sender(target, title, body, batch):
            self.sent.append((title, body))
            return SimpleNamespace(status='accepted', code='ok')
        self.app = PortalApp(self.store, admin_token='admin', reports_dir=root, sender_fn=sender)
        self.user = self.store.redeem_code(self.store.generate_codes('pro_19_9', 30)[0], note='private note')

    def post(self, action, **body):
        return self.app.handle_post('/api/admin/' + action, body, auth_header='Bearer admin')[1]

    def test_entitlement_form_rejects_partial_update(self):
        code = self.user.sub_code
        old = self.user.ai_analysis_enabled
        with self.assertRaises(ValueError):
            self.store.set_entitlements(code, {"ai_analysis_enabled": not old, "dca_targets": ["not-configured"]})
        self.assertEqual(self.store.get_user_by_sub_code(code).ai_analysis_enabled, old)

    def test_directory_rejects_unknown_and_records_verification(self):
        rows = [{'symbol':'XYZ', 'name':'Example', 'exchange':'NYSE', 'kind':'Equity'}]
        with patch('src.saas.web_portal.directory', return_value={'rows':rows,'updated':'fixture'}):
            with self.assertRaises(PortalError):
                self.post('user-watchlist', sub_code=self.user.sub_code, items=[{'market':'us','symbol':'madeup'}])
            saved = self.post('user-watchlist', sub_code=self.user.sub_code,
                              items=[{'market':'us','symbol':'XYZ','name':'untrusted','urgent':True}])
            self.assertEqual(saved['subscriber']['watchlists'][0]['name'], 'Example')
            self.assertTrue(saved['subscriber']['watchlists'][0]['verified'])

    def test_renewal_preview_and_neutral_welcome(self):
        code = self.store.generate_codes('pro_19_9', 10)[0]
        self.store.bind_channel(self.user.sub_code, 'pushplus', 'dummy')
        self.store.set_watchlist(self.user.sub_code, [{'market':'us','symbol':'XYZ','urgent':True,'verified':True}])
        res = self.post('activate-code', code=code, sub_code=self.user.sub_code)
        self.assertEqual(res['previous_expires_at'], self.user.expires_at)
        self.assertEqual(res['subscriber']['sub_code'], self.user.sub_code)
        with self.assertRaises(PortalError):
            self.post('activate-code', code=code, sub_code=self.user.sub_code)
        self.assertTrue(self.post('user-route-preview', sub_code=self.user.sub_code, market='us', ticker='XYZ')['eligible'])
        self.assertFalse(self.post('user-route-preview', sub_code=self.user.sub_code, market='us', ticker='QQQ')['eligible'])
        self.assertFalse(self.sent)
        self.post('user-test-push', sub_code=self.user.sub_code)
        (self.app.reports_dir / 'latest.md').write_text('archive fixture',encoding='utf8')
        self.app._send_welcome_digest(self.store.get_user_by_sub_code(self.user.sub_code))
        content = str(self.sent)
        for private in [self.user.sub_code, 'private note', '今日无异动']:
            self.assertNotIn(private, content)
        self.assertIn('公共归档', content)

    def test_full_paging_and_search(self):
        codes = self.store.generate_codes('basic_9_9', 7, count=200)
        for code in codes[:121]:
            self.store.redeem_code(code, note='early' if code == codes[0] else '')
        for kind, total, key in [('codes',201,'code'),('users',122,'sub_code')]:
            seen = set()
            for page in range(1, (total + 49)//50+1):
                res = self.post('list', kind=kind, page=page, page_size=50)
                self.assertEqual(res['total'], total)
                seen.update(r[key] for r in res['rows'])
            self.assertEqual(len(seen), total)
        self.assertEqual(self.post('list',kind='users',search='early')['total'], 1)

    def test_legacy_names_remain_pending_while_mismatched_new_rows_fail(self):
        self.store.set_watchlist(self.user.sub_code, [{'market':'cn','symbol':'000000','name':'遗留名称'}])
        options = [{'symbol':'000001','name':'同名公司','exchange':'A'},
                   {'symbol':'000002','name':'同名公司','exchange':'B'}]
        with patch('src.saas.web_portal.directory', return_value={'rows':options,'updated':'fixture'}):
            self.assertEqual(len(self.post('directory', market='cn', query='同名公司')['rows']), 2)
            got = self.post('user-watchlist', sub_code=self.user.sub_code,
                            items=[{'market':'cn','symbol':'000000','verified':1}])['subscriber']['watchlists']
            self.assertEqual((got[0]['name'], got[0]['verified']), ('遗留名称', 0))
            with self.assertRaises(PortalError):
                self.post('user-watchlist', sub_code=self.user.sub_code, items=[{'market':'cn','symbol':'同名公司'}])

    def test_competing_redemptions_consume_each_card_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime, timedelta
        code = self.store.generate_codes('pro_19_9', 5)[0]
        def redeem(_):
            try:
                return self.store.redeem_details(code, self.user.sub_code)[1]
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(list(pool.map(redeem, range(5))).count(self.user.expires_at), 1)
        got = self.store.get_user_by_sub_code(self.user.sub_code)
        self.assertEqual(datetime.fromisoformat(got.expires_at)-datetime.fromisoformat(self.user.expires_at), timedelta(days=5))

    def test_cloud_keyset_pages_bound_users_and_short_child_pages(self):
        import re
        from src.saas.store import SupabaseSaasStore
        cloud = SupabaseSaasStore('https://example.invalid', 'fixture', secret_key='x'*64)
        users = [dict(id=i,sub_code=f'fixture{i}',plan='pro_19_9',expires_at='2099-01-01T00:00:00+00:00',
                      status='active',note='',us_dca_enabled=0,vol_monitor_enabled=0,policy_alert_enabled=0,
                      ai_analysis_enabled=0,dca_targets='') for i in range(1,124)]
        watches = [dict(id=i,user_id=i,market='us',symbol=f'X{i}',name='',verified=1,urgent=1,spotlight=0)
                   for i in range(1,125)]
        user_pages = []
        def backend(method, table, query):
            self.assertEqual(method, 'GET')
            if table == 'users':
                self.assertEqual(query['status'], 'eq.active')
                rows = users
            else:
                ids = set(map(int, query['user_id'][4:-1].split(',')))
                rows = [w for w in watches if w['user_id'] in ids]
            if query['order'] == 'id.desc':
                return [{'id': max(r['id'] for r in rows)}] if rows else []
            lower, upper = map(int, re.fullmatch(r'\(id.gt.(\d+),id.lte.(\d+)\)', query['and']).groups())
            if table == 'users' and not user_pages:
                users.append({**users[-1], 'id':124, 'sub_code':'new'})
            limit = min(int(query['limit']), 50 if table == 'users' else 7)
            page = [r for r in rows if lower < r['id'] <= upper][:limit]
            if table == 'users':
                user_pages.append(len(page))
            return page
        with patch.object(cloud, '_request', side_effect=backend):
            result = cloud.list_active_users()
        self.assertEqual(user_pages, [50,50,23])
        self.assertEqual([u.id for u in result], list(range(1,124)))
        self.assertTrue(all([w['symbol'] for w in u.watchlists] == [f'X{u.id}'] for u in result))

    def test_cloud_errors_drop_payloads_and_user_identifiers(self):
        import io
        import json
        from urllib.error import HTTPError
        from src.saas.store import SupabaseSaasStore
        cloud = SupabaseSaasStore('https://example.invalid','dummy-service',secret_key='fixture-only')
        err = HTTPError('https://example.invalid/query?sub_code=AP-PRIVATE',400,'bad',{},
                        io.BytesIO(json.dumps({'code':'PGRST204','message':'note',
                                               'details':'AP-PRIVATE invoice private-channel'}).encode()))
        with patch('urllib.request.urlopen',side_effect=err):
            with self.assertRaises(RuntimeError) as cm:
                cloud._request('POST','users',payload={'note':'invoice'})
        self.assertTrue(cloud._is_missing_note_col(cm.exception))
        for secret in ['AP-PRIVATE','invoice','private-channel','dummy-service']:
            self.assertNotIn(secret,str(cm.exception))
