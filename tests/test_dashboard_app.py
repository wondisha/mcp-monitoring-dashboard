import http.client
import json
import threading
import unittest
from unittest.mock import patch

import mcp_dashboard_app as app
from mcp_dashboard_multi import DatabaseMonitor


class DashboardAppTests(unittest.TestCase):
    def setUp(self):
        config = {'environments': {'dev': {'name': 'Development', 'databases': []}}}
        self.server = app.DashboardServer(('127.0.0.1', 0), config, 'dev')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f'http://127.0.0.1:{self.server.server_port}'

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        result = response.status, response.read().decode('utf-8')
        conn.close()
        return result

    def post(self, path, payload, **overrides):
        headers = {
            'Content-Type': 'application/json',
            'Origin': self.origin,
            'X-Dashboard-Token': self.server.token,
        }
        headers.update(overrides)
        return self.request('POST', path, json.dumps(payload), headers)

    def test_blocks_cross_origin_and_wrong_token(self):
        payload = {'type': 'nslookup', 'name': 'DNS', 'hostname': 'localhost'}
        status, _ = self.post('/api/monitors', payload, Origin='https://attacker.example')
        self.assertEqual(status, 403)
        status, _ = self.post('/api/monitors', payload, **{'X-Dashboard-Token': 'invalid'})
        self.assertEqual(status, 403)
        status, _ = self.request('GET', '/', headers={'Host': 'attacker.example'})
        self.assertEqual(status, 403)
        self.assertEqual(self.server.targets, [])

    def test_add_and_refresh_use_memory_only_and_redact_password(self):
        payload = {
            'type': 'postgresql', 'name': 'Example', 'host': 'localhost', 'port': '5432',
            'database': 'db', 'user': 'reader', 'password': '${literal-secret}', 'sslmode': 'verify-full',
        }

        def collect(targets):
            return {'name': 'Development', 'databases': [
                {'name': target['name'], 'type': target['type'], 'status': 'SUCCESS',
                 'detail': 'value ${literal-secret}'} for target in targets
            ]}

        with patch.object(self.server, 'collect', side_effect=collect):
            status, _ = self.post('/api/monitors', payload)
            self.assertEqual(status, 200)
            self.assertEqual(DatabaseMonitor(self.server.targets[0], {})._get_password(), '${literal-secret}')
            status, page = self.request('GET', '/?category=postgresql')
            self.assertEqual(status, 200)
            self.assertNotIn('${literal-secret}', page)
            self.assertIn('[REDACTED]', page)
            status, _ = self.post('/api/refresh', {})
            self.assertEqual(status, 200)
            self.assertEqual(len(self.server.metrics['databases']), 1)

    def test_invalid_input_and_failed_connections_are_not_retained(self):
        status, body = self.post('/api/monitors', {
            'type': 'postgresql', 'name': 'DB', 'host': 'localhost', 'port': '70000',
            'database': 'db', 'user': 'reader', 'password': 'secret', 'sslmode': 'verify-full',
        })
        self.assertEqual(status, 400)
        self.assertIn('Invalid PostgreSQL port', body)
        payload = {'type': 'snowflake', 'name': 'SF', 'account': 'account',
                   'warehouse': 'WH', 'user': 'reader', 'password': 'secret'}
        with patch.object(self.server, 'collect', side_effect=ValueError('bad secret')):
            status, body = self.post('/api/monitors', payload)
        self.assertEqual(status, 400)
        self.assertNotIn('secret', body)
        self.assertIn('[REDACTED]', body)
        self.assertEqual(self.server.targets, [])

    def test_connector_failure_is_redacted_before_logging_and_display(self):
        target = app.build_target({
            'type': 'sqlserver', 'name': 'SQL', 'server': 'localhost',
            'database': 'db', 'auth': 'sql', 'user': 'reader', 'password': '${secret}',
        })
        monitor = DatabaseMonitor(target, {})
        self.assertEqual(monitor._get_password(), '${secret}')
        self.assertEqual(monitor._error_message('failed: ${secret}'), 'failed: [REDACTED]')

    def test_empty_category_setup_and_csp_are_served_without_passwords(self):
        status, page = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn('Add monitor', page)
        self.assertIn('Refresh metrics &amp; validate', page)
        self.assertIn('Snowflake account identifier', page)
        self.assertIn('PostgreSQL host', page)
        self.assertIn('Credentials and added monitors are kept in memory only', page)

    def test_refresh_recollects_and_shows_validation_and_graphs(self):
        self.server.env_config['databases'] = [{'name': 'SQL', 'type': 'sqlserver'}]
        result = {'name': 'Development', 'databases': [{
            'name': 'SQL', 'type': 'sqlserver', 'status': 'SUCCESS',
            'storage': {'used_mb': 30, 'free_mb': 70},
            'live_validation': {'checked_at_utc': '2026-12-05T20:00:00+00:00',
                                'connection': 'Connected', 'core_metrics': 'Passed',
                                'query_store': 'DISABLED',
                                'query_store_detail': 'Enable Query Store'}
        }]}
        with patch.object(self.server, 'collect', return_value=result) as collect:
            status, _ = self.post('/api/refresh', {})
            self.assertEqual(status, 200)
            collect.assert_called_once_with(self.server.env_config['databases'])
            status, page = self.request('GET', '/?category=sqlserver')
        self.assertEqual(status, 200)
        self.assertIn('Live validation', page)
        self.assertIn('Partial', page)
        self.assertIn('Enable Query Store', page)
        self.assertIn('Data file storage (snapshot)', page)

    def test_build_container_targets_use_local_context(self):
        for kind in ('docker', 'kubernetes'):
            self.assertEqual(app.build_target({'type': kind, 'name': 'Containers'}),
                             {'type': kind, 'name': 'Containers'})
        status, page = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn('<option value="docker">Docker</option>', page)
        self.assertIn('<option value="kubernetes">Kubernetes</option>', page)


if __name__ == '__main__':
    unittest.main()
