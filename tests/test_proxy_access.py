"""Manual proxy access: preservation, audit/rollback and real HTTP boundaries."""

import copy
import http.client
import json
import os
import socket
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from domain_manager import api, config, migrations, proxy_access, server
from tests.helpers import PASSWORD
from tests.monitor_helpers import MonitorCase
from tests.test_cli_independence import run_cli

ORIGIN = "https://monitor.example.com"


class AccessConfigTests(MonitorCase):
    with_tls = True

    def setUp(self):
        super().setUp()
        config.save(self.inst.dir, self.inst.config)

    def test_cutover_and_restore_preserve_every_database_row_and_credentials(self):
        self.add_channel()
        original = (self.inst.dir / 'config.json').read_bytes()
        secret = (self.inst.dir / 'secrets.json').read_bytes()
        before = list(self.db.read().iterdump())
        changed, backup = proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertTrue(changed)
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(list(self.db.read().iterdump()), before)
        self.assertEqual((self.inst.dir / 'secrets.json').read_bytes(), secret)
        saved = config.load(self.inst.dir)
        self.assertEqual((saved['address'], saved['origin'], saved['host']), ('127.0.0.1', ORIGIN, 'monitor.example.com'))
        self.assertEqual(saved['tls']['mode'], 'proxy_managed')
        records = [json.loads(r) for r in (self.inst.dir / 'access-audit.jsonl').read_text().splitlines()]
        self.assertEqual([r['event'] for r in records], ['prepare', 'applied'])
        self.assertEqual(records[0]['id'], records[1]['id'])
        self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)
        self.assertTrue(proxy_access.configure(self.inst.dir, restore_from=backup)[0])
        self.assertEqual(config.load(self.inst.dir), self.inst.config)
        self.assertEqual(list(self.db.read().iterdump()), before)

    def test_same_config_retry_does_not_write_config_backups_or_audit(self):
        proxy_access.configure(self.inst.dir, origin=ORIGIN)
        cfg = (self.inst.dir / 'config.json').read_bytes()
        journal = (self.inst.dir / 'access-audit.jsonl').read_bytes()
        backups = list((self.inst.dir / 'backups').iterdir())
        self.assertEqual(proxy_access.configure(self.inst.dir, origin=ORIGIN), (False, None))
        self.assertEqual((self.inst.dir / 'config.json').read_bytes(), cfg)
        self.assertEqual((self.inst.dir / 'access-audit.jsonl').read_bytes(), journal)
        self.assertEqual(list((self.inst.dir / 'backups').iterdir()), backups)

    def test_running_instance_blocks_configuration_without_write(self):
        original = (self.inst.dir / 'config.json').read_bytes()
        with migrations.instance_lock(self.inst.dir):
            with self.assertRaises(migrations.MigrationError):
                proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertEqual((self.inst.dir / 'config.json').read_bytes(), original)
        self.assertFalse((self.inst.dir / 'access-audit.jsonl').exists())

    def test_audit_failure_prevents_config_write(self):
        original = (self.inst.dir / 'config.json').read_bytes()
        with mock.patch.object(proxy_access, '_record', side_effect=OSError('injected')):
            with self.assertRaises(OSError):
                proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertEqual((self.inst.dir / 'config.json').read_bytes(), original)

    def test_interruption_after_config_publication_is_audited_and_retry_safe(self):
        original = proxy_access._record
        def interrupted(fd, raw):
            if json.loads(raw)['event'] == 'applied':
                raise OSError('injected completion failure')
            original(fd, raw)
        with mock.patch.object(proxy_access, '_record', side_effect=interrupted):
            with self.assertRaises(OSError):
                proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertEqual(config.load(self.inst.dir)['origin'], ORIGIN)
        self.assertEqual(json.loads((self.inst.dir / 'access-audit.jsonl').read_text())['event'], 'prepare')
        self.assertEqual(proxy_access.configure(self.inst.dir, origin=ORIGIN), (False, None))

    def test_corrupt_or_unsafe_private_files_are_not_overwritten(self):
        cfg = self.inst.dir / 'config.json'
        cfg.write_text('{broken')
        with self.assertRaises(ValueError):
            proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertEqual(cfg.read_text(), '{broken')
        config.save(self.inst.dir, self.inst.config)
        audit = self.inst.dir / 'access-audit.jsonl'
        audit.symlink_to(cfg)
        original = cfg.read_bytes()
        with self.assertRaises(OSError):
            proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertEqual(cfg.read_bytes(), original)
        audit.unlink()
        os.mkfifo(audit, 0o600)
        with self.assertRaises((OSError, config.ConfigError)):
            proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertEqual(cfg.read_bytes(), original)

    def test_restore_rejects_another_instance_or_external_backup(self):
        with self.assertRaises(config.ConfigError):
            proxy_access.configure(self.inst.dir, restore_from=self.inst.dir / 'config.json')
        folder = self.inst.dir / 'backups'
        folder.mkdir(mode=0o700, exist_ok=True)
        foreign = copy.deepcopy(self.inst.config)
        foreign['state_dir'] = '/another/instance'
        p = folder / 'access-foreign.json'
        p.write_text(json.dumps(foreign));p.chmod(0o600)
        with self.assertRaises(config.ConfigError):
            proxy_access.configure(self.inst.dir, restore_from=p)

    def test_partial_or_invalid_audit_never_precedes_another_config_write(self):
        original = (self.inst.dir / 'config.json').read_bytes()
        path = self.inst.dir / 'access-audit.jsonl'
        for bad in [b'{"event":"prepare"', b'invalid\n', b'[]\n']:
            path.write_bytes(bad);path.chmod(0o600)
            with self.assertRaises(config.ConfigError):
                proxy_access.configure(self.inst.dir, origin=ORIGIN)
            self.assertEqual(path.read_bytes(), bad)
            self.assertEqual((self.inst.dir / 'config.json').read_bytes(), original)

    def test_failed_atomic_replace_keeps_old_config_and_audited_retry_succeeds(self):
        original = (self.inst.dir / 'config.json').read_bytes()
        with mock.patch.object(proxy_access, '_replace', side_effect=OSError('injected')):
            with self.assertRaises(OSError):
                proxy_access.configure(self.inst.dir, origin=ORIGIN)
        self.assertEqual((self.inst.dir / 'config.json').read_bytes(), original)
        self.assertTrue(proxy_access.configure(self.inst.dir, origin=ORIGIN)[0])
        rows = [json.loads(line) for line in (self.inst.dir / 'access-audit.jsonl').read_text().splitlines()]
        self.assertEqual([r['event'] for r in rows], ['prepare','prepare','applied'])

    def test_origin_and_proxy_configuration_validation_fail_closed(self):
        for bad in ['http://monitor.example.com', 'https://localhost', 'https://127.0.0.1',
                    'https://user:private@monitor.example.com', 'https://monitor.example.com/path',
                    'https://monitor.example.com?token=private', 'https://monitor.example.com#x',
                    'https://monitor.example.com:99999', 'https://monitor.example.com\r\nHost:x']:
            with self.subTest(value=bad), self.assertRaises(config.ConfigError):
                proxy_access.canonical_origin(bad)
        self.assertEqual(proxy_access.canonical_origin('https://MONITOR.example.com:443/'), (ORIGIN, 'monitor.example.com'))
        good = proxy_access.build(self.inst.dir, ORIGIN)
        for updates in [{'address': '0.0.0.0'}, {'host': 'other.example.com'}, {'port': True},
                        {'trusted_proxies': ['0.0.0.0/0']}, {'tls': {'mode':'provided'}}]:
            with self.subTest(updates=updates), self.assertRaises(config.ConfigError):
                config.validate({**good, **updates})


class ProxyHttpTests(MonitorCase):
    def setUp(self):
        super().setUp()
        self.cfg = proxy_access.build(self.inst.dir, ORIGIN)
        self.app = api.App(self.db, self.cfg)
        self.srv = server.Server(('127.0.0.1', 0), self.app, None)
        self.addCleanup(self.srv.server_close)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.srv.shutdown)

    def request(self, method, path, payload=None, headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.srv.server_port, timeout=3)
        try:
            c.request(method, path, None if payload is None else json.dumps(payload),
                      {'Host':'monitor.example.com', 'Content-Type':'application/json', **(headers or {})})
            response = c.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:c.close()

    def test_proxy_http_preserves_secure_cookie_origin_csrf_and_truthful_tls(self):
        status, headers, body = self.request('POST','/api/v1/auth/login', {'username':'admin','password':PASSWORD}, {'Origin':ORIGIN})
        self.assertEqual(status,200)
        self.assertIn('Secure; HttpOnly; SameSite=Strict',headers['Set-Cookie'])
        cookie = headers['Set-Cookie'].split(';',1)[0]
        auth = {'Cookie':cookie}
        status, _, body = self.request('GET','/api/v1/settings/access',headers=auth)
        self.assertEqual(status,200)
        result=json.loads(body)
        self.assertIsNone(result['tls']['sha256_fingerprint'])
        self.assertIsNone(result['tls']['not_after'])
        self.assertTrue(result['capabilities']['hostname_activation'])
        self.assertEqual(result['hostname']['status'],'configured')
        self.assertEqual(self.request('GET','/api/v1/runtime',headers=auth)[0],200)
        self.assertEqual(self.request('POST','/api/v1/auth/logout',{}, {'Origin':ORIGIN,**auth})[0],403)
        token=json.loads(self.request('GET','/api/v1/auth/me',headers=auth)[2])['csrf_token']
        self.assertEqual(self.request('POST','/api/v1/auth/logout',{}, {'Origin':ORIGIN,'X-CSRF-Token':token,**auth})[0],204)

    def test_wrong_host_and_forwarded_origin_spoofing_are_rejected(self):
        self.assertEqual(self.request('GET','/',headers={'Host':'wrong.example.com','X-Forwarded-Host':'monitor.example.com'})[0],400)
        self.assertEqual(self.request('POST','/api/v1/auth/login',{}, {'Origin':'http://monitor.example.com','X-Forwarded-Proto':'https'})[0],403)
        self.assertEqual(self.request('POST','/api/v1/auth/login',{}, {'Origin':'https://evil.example.net','Forwarded':'host=monitor.example.com;proto=https'})[0],403)

    def test_unknown_users_do_not_lock_every_account_behind_proxy(self):
        for _ in range(5):
            self.assertEqual(self.request('POST', '/api/v1/auth/login',
                {'username': 'missing', 'password': 'wrong'}, {'Origin': ORIGIN})[0], 401)
        self.assertEqual(self.request('POST', '/api/v1/auth/login',
            {'username': 'admin', 'password': PASSWORD}, {'Origin': ORIGIN})[0], 200)

    def test_account_limit_ignores_spoofed_forwarded_addresses(self):
        for i in range(5):
            self.assertEqual(self.request('POST', '/api/v1/auth/login',
                {'username': 'admin', 'password': 'wrong'},
                {'Origin': ORIGIN, 'X-Forwarded-For': f'192.0.2.{i}'})[0], 401)
        self.assertEqual(self.request('POST', '/api/v1/auth/login',
            {'username': 'admin', 'password': PASSWORD},
            {'Origin': ORIGIN, 'X-Forwarded-For': '192.0.2.100'})[0], 429)

    def test_plain_http_cannot_bind_public_or_wildcard_addresses(self):
        for address in ['0.0.0.0','192.168.56.109','::','::1']:
            with self.assertRaises(ValueError):
                server.Server((address,0),self.app,None)

    def test_plain_http_keeps_request_deadline(self):
        self.srv.deadline=.2
        sock=socket.create_connection(('127.0.0.1',self.srv.server_port),timeout=2)
        self.addCleanup(sock.close)
        sock.sendall(b'POST /api/v1/auth/login HTTP/1.1\r\nHost: monitor.example.com\r\nOrigin: https://monitor.example.com\r\nContent-Length: 50\r\nContent-Type: application/json\r\n\r\n{')
        start=time.monotonic()
        self.assertEqual(sock.recv(4096),b'')
        self.assertLess(time.monotonic()-start,1.5)


class ProxyCliTests(unittest.TestCase):
    def test_fresh_proxy_init_does_not_issue_backend_cert_or_create_default_admin(self):
        with tempfile.TemporaryDirectory(prefix='dm-proxy-cli-') as folder:
            state=Path(folder)/'state'
            with mock.patch.object(config,'_openssl',side_effect=AssertionError('no backend cert')):
                code,out,err=run_cli('init','--state-dir',str(state),'--address','127.0.0.1','--proxy-origin',ORIGIN)
            self.assertEqual(code,0,err)
            self.assertFalse((state/'tls').exists())
            self.assertEqual(config.load(state)['origin'],ORIGIN)
            code,out,err=run_cli('check','--state-dir',str(state))
            self.assertEqual(code,0,err)
            self.assertIn('users 0',out)
            self.assertEqual(run_cli('monitoring','status','--state-dir',str(state))[1].strip(),'monitoring_enabled: false')
            code,out,err=run_cli('configure-access','--state-dir',str(state),'--proxy-origin',ORIGIN)
            self.assertEqual(code,0,err)
            self.assertIn('no write',out)

    def test_restore_refuses_explicit_port(self):
        code, _, err = run_cli('configure-access', '--state-dir', '/tmp/unused-state',
                              '--restore-from', '/tmp/unused-backup', '--port', '9443')
        self.assertEqual(code, 1)
        self.assertIn('--port cannot be combined', err)

    def test_proxy_cli_rejects_public_plain_http_bind_before_creating_state(self):
        with tempfile.TemporaryDirectory(prefix='dm-proxy-cli-') as folder:
            state=Path(folder)/'state'
            code,_,err=run_cli('init','--state-dir',str(state),'--address','0.0.0.0','--proxy-origin',ORIGIN)
            self.assertEqual(code,1)
            self.assertFalse(state.exists())
