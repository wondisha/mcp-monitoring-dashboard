import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import mcp_dashboard_multi as dashboard


class ConfigValidationTests(unittest.TestCase):
    def test_validates_required_database_fields(self):
        config = {
            'environments': {
                'dev': {
                    'name': 'Development',
                    'databases': [{'type': 'sqlserver', 'name': 'SQL'}],
                }
            }
        }

        with self.assertRaisesRegex(ValueError, 'server'):
            dashboard.validate_config(config)

    def test_rejects_direct_password(self):
        os.environ['TEST_DB_PASSWORD'] = 'test-only'
        config = {
            'environments': {
                'dev': {
                    'name': 'Development',
                    'databases': [{
                        'type': 'postgresql',
                        'name': 'Local',
                        'host': 'localhost',
                        'database': 'devdb',
                        'user': 'monitor',
                        'password': 'cleartext-password',
                    }],
                }
            },
            'dashboard': {},
        }

        with self.assertRaisesRegex(ValueError, 'environment variable'):
            dashboard.validate_config(config)

    def test_accepts_environment_password_and_rejects_placeholders(self):
        os.environ['TEST_DB_PASSWORD'] = 'test-only'
        config = {
            'environments': {
                'prod': {
                    'name': 'Production',
                    'databases': [{
                        'type': 'postgresql',
                        'name': 'PROD-Postgres',
                        'host': 'prod-postgres-01.example.invalid',
                        'database': 'proddb',
                        'user': 'monitor',
                        'password': '${TEST_DB_PASSWORD}',
                    }],
                }
            },
            'dashboard': {},
        }

        # Placeholder markers protect against accidental example deployments.
        with self.assertRaisesRegex(ValueError, 'placeholder'):
            dashboard.validate_config(config)

    def test_password_resolution_requires_environment_variable(self):
        monitor = dashboard.DatabaseMonitor(
            {'name': 'Test', 'password': '${MISSING_TEST_PASSWORD}'},
            {},
        )
        os.environ.pop('MISSING_TEST_PASSWORD', None)
        with self.assertRaisesRegex(ValueError, 'MISSING_TEST_PASSWORD'):
            monitor._get_password()

    def test_only_selected_environment_requires_credentials(self):
        os.environ.pop('PROD_TEST_PASSWORD', None)
        config = {
            'environments': {
                'dev': {
                    'name': 'Development',
                    'databases': [{
                        'type': 'nslookup',
                        'name': 'Local DNS',
                        'hostname': 'localhost',
                    }],
                },
                'prod': {
                    'name': 'Production',
                    'databases': [{
                        'type': 'postgresql',
                        'name': 'Production database',
                        'host': 'prod-db.example.invalid',
                        'database': 'app',
                        'user': 'monitor',
                        'password': '${PROD_TEST_PASSWORD}',
                    }],
                },
            },
            'dashboard': {},
        }

        dashboard.validate_config(config, env_names=['dev'])

        with self.assertRaisesRegex(ValueError, 'PROD_TEST_PASSWORD'):
            dashboard.validate_config(config, env_names=['prod'])

    def test_discovery_flag_must_be_boolean(self):
        config = {'environments': {'dev': {'name': 'Dev', 'databases': [
            {'type': 'sqlserver', 'server': 'WONDI', 'database': 'AdminDB',
             'discover_databases': 'true'}
        ]}}}
        with self.assertRaisesRegex(ValueError, 'discover_databases'):
            dashboard.validate_config(config)


class SQLDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            'type': 'sqlserver', 'name': 'WONDI', 'server': 'WONDI',
            'database': 'AdminDB', 'auth': 'windows', 'discover_databases': True,
        }
        self.conn = MagicMock()
        self.cursor = self.conn.cursor.return_value
        self.cursor.fetchone.return_value = (1,)
        self.driver = SimpleNamespace(connect=MagicMock(return_value=self.conn))

    def test_discovers_databases_and_reports_offline_or_inaccessible(self):
        self.cursor.fetchall.return_value = [
            ('AdminDB', 'ONLINE', 1),
            ('app]db', 'ONLINE', 1),
            ('Offline', 'OFFLINE', 0),
            ('Private', 'ONLINE', 0),
        ]

        def collect(monitor):
            return {'name': monitor.name, 'type': 'sqlserver', 'status': 'SUCCESS',
                    'database': monitor.config['database']}

        with patch.object(dashboard, 'pyodbc', self.driver), \
             patch.object(dashboard.SQLServerMonitor, 'collect_metrics', autospec=True, side_effect=collect):
            results = dashboard.collect_environment_metrics(
                'dev', {'name': 'Development', 'databases': [self.config]}, {}
            )['databases']

        self.assertEqual([r['name'] for r in results],
                         ['WONDI / AdminDB', 'WONDI / app]db', 'WONDI / Offline', 'WONDI / Private'])
        self.assertEqual([r['status'] for r in results], ['SUCCESS', 'SUCCESS', 'ERROR', 'ERROR'])
        self.assertEqual(results[1]['database'], 'app]db')
        self.assertIn('database_id > 4', self.cursor.execute.call_args_list[1].args[0])
        self.cursor.close.assert_called_once()
        self.conn.close.assert_called_once()

    def test_discovery_failure_and_permission_failure_are_errors(self):
        with patch.object(dashboard, 'pyodbc', self.driver):
            self.cursor.fetchone.return_value = (0,)
            result = dashboard.SQLServerMonitor(self.config, {}).collect_discovered_databases()
            self.assertEqual(result[0]['status'], 'ERROR')
            self.assertIn('VIEW ANY DATABASE', result[0]['error'])
            self.conn.close.assert_called_once()
            self.driver.connect.side_effect = RuntimeError('connection failed')
            result = dashboard.SQLServerMonitor(self.config, {}).collect_discovered_databases()
            self.assertEqual(result[0]['status'], 'ERROR')
            self.assertIn('connection failed', result[0]['error'])

    def test_connection_quotes_odbc_values(self):
        self.config.update({'database': 'a};PWD=evil', 'auth': 'sql',
                            'username': 'user', 'password': '${SQL_TEST_PASSWORD}',
                            'encrypt': True})
        with patch.object(dashboard, 'pyodbc', self.driver), \
             patch.dict(os.environ, {'SQL_TEST_PASSWORD': 'a};secret'}):
            dashboard.SQLServerMonitor(self.config, {})._connect()
        connection_string = self.driver.connect.call_args.args[0]
        self.assertIn('DATABASE={a}};PWD=evil};', connection_string)
        self.assertIn('PWD={a}};secret};', connection_string)
        self.assertIn('Encrypt=yes;TrustServerCertificate=no;', connection_string)
        self.assertIn('APP={Database Monitoring Dashboard};', connection_string)

    def test_collection_uses_database_totals_and_closes_connection(self):
        self.cursor.fetchone.side_effect = [
            (4, 1, 3, 0), (200.0, 100.0, 0), ('OFF', 'OFF', None)
        ]
        self.cursor.fetchall.side_effect = [[], [], [(12, 14, 'LCK_M_S', 2000, 3000)]]
        with patch.object(dashboard, 'pyodbc', self.driver):
            result = dashboard.SQLServerMonitor(self.config, {}).collect_metrics()
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['live_validation']['connection'], 'Connected')
        self.assertEqual(result['live_validation']['core_metrics'], 'Passed')
        self.assertEqual(result['live_validation']['query_store'], 'DISABLED')
        self.assertEqual(result['storage']['used_percent'], 50.0)
        self.assertIn('SUM(size', self.cursor.execute.call_args_list[1].args[0])
        self.assertIn("('Database Monitoring Dashboard', 'MCP Monitoring Dashboard')",
                      self.cursor.execute.call_args_list[0].args[0])
        self.assertEqual(result['blocked_requests'][0]['blocking_session_id'], 14)
        self.assertIn('database_id = DB_ID()', self.cursor.execute.call_args_list[4].args[0])
        self.conn.close.assert_called_once()

    def test_missing_storage_information_is_an_error(self):
        self.cursor.fetchone.side_effect = [(4, 1, 3, 0), (200.0, 100.0, 1)]
        with patch.object(dashboard, 'pyodbc', self.driver):
            result = dashboard.SQLServerMonitor(self.config, {}).collect_metrics()
        self.assertEqual(result['status'], 'ERROR')
        self.assertIn('storage', result['error'])
        self.assertEqual(result['live_validation']['connection'], 'Connected')
        self.assertEqual(result['live_validation']['core_metrics'], 'Failed')
        self.conn.close.assert_called_once()

    def test_connection_failure_is_distinguished_from_query_failure(self):
        self.driver.connect.side_effect = RuntimeError('access denied')
        with patch.object(dashboard, 'pyodbc', self.driver):
            result = dashboard.SQLServerMonitor(self.config, {}).collect_metrics()
        self.assertEqual(result['live_validation']['connection'], 'Not connected')
        self.assertEqual(result['live_validation']['core_metrics'], 'Failed')
        self.assertIn('access denied', result['live_validation']['error'])

    def test_collection_continues_after_one_database_connection_fails(self):
        self.cursor.fetchall.return_value = [('app1', 'ONLINE', 1), ('app2', 'ONLINE', 1)]
        second_conn = MagicMock()
        second_cursor = second_conn.cursor.return_value
        second_cursor.fetchone.side_effect = [
            (4, 1, 3, 0), (200.0, 100.0, 0), ('OFF', 'OFF', None)
        ]
        second_cursor.fetchall.side_effect = [[], [], []]
        self.driver.connect.side_effect = [self.conn, RuntimeError('access denied'), second_conn]
        with patch.object(dashboard, 'pyodbc', self.driver):
            results = dashboard.SQLServerMonitor(self.config, {}).collect_discovered_databases()
        self.assertEqual([result['status'] for result in results], ['ERROR', 'SUCCESS'])
        self.assertEqual(results[1]['name'], 'WONDI / app2')
        self.assertIn('DATABASE={app2}', self.driver.connect.call_args.args[0])
        second_conn.close.assert_called_once()

    def test_discovery_errors_produce_nonzero_exit_and_report(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config = {'environments': {'dev': {'name': 'Development', 'databases': [self.config]}},
                      'dashboard': {'output_file': str(Path(temp_dir) / 'dashboard.html')}}
            self.cursor.fetchall.return_value = [('app', 'OFFLINE', 0)]
            with patch.object(dashboard, 'pyodbc', self.driver), \
                 patch.object(dashboard, 'load_config', return_value=config), \
                 patch.object(dashboard.sys, 'argv', ['monitor', '--env', 'dev', '--no-browser']), \
                 patch.object(dashboard.logging, 'FileHandler'), \
                 self.assertRaises(SystemExit) as result:
                dashboard.main()
            self.assertEqual(result.exception.code, 1)
            self.assertIn('OFFLINE', (Path(temp_dir) / 'dashboard.html').read_text(encoding='utf-8'))

    def test_database_name_is_escaped_in_dashboard(self):
        html = dashboard.generate_html_dashboard([{
            'name': 'Development',
            'databases': [{'name': 'WONDI / <script>', 'type': 'sqlserver',
                           'status': 'ERROR', 'error': '<unsafe>'}],
        }], {})
        self.assertIn('WONDI / &lt;script&gt;', html)
        self.assertIn('&lt;unsafe&gt;', html)

    def test_dashboard_contains_filter_and_separate_escaped_details(self):
        html = dashboard.generate_html_dashboard([{
            'name': 'Development',
            'databases': [
                {'name': 'WONDI / AdminDB', 'type': 'sqlserver', 'status': 'SUCCESS',
                 'sessions': {'total': 5}, 'storage': {'used_percent': 25},
                 'top_queries': [{'query': '<script>alert(1)</script>', 'cpu_ms': 7}]},
                {'name': 'Snowflake', 'type': 'snowflake', 'status': 'ERROR', 'error': 'Offline'},
            ],
        }], {})
        self.assertIn('<select id="database-type">', html)
        self.assertIn('data-db-type="sqlserver"', html)
        self.assertIn('data-db-type="snowflake"', html)
        self.assertIn('aria-controls="database-details-0-0"', html)
        self.assertIn('aria-controls="database-details-0-1"', html)
        self.assertIn('Sessions (instance-wide)', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)
        self.assertNotIn('<script>alert(1)</script>', html)


class PerformanceDiagnosticsTests(unittest.TestCase):
    def test_snowflake_database_discovery_and_monitor_count(self):
        cursor = MagicMock()
        cursor.description = [('kind',), ('name',), ('is_current',)]
        cursor.fetchall.return_value = [('STANDARD', '<SALES>', 'Y'),
                                        ('IMPORTED DATABASE', 'REPORTING', 'N')]
        metrics = {'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS'}
        monitor = dashboard.SnowflakeMonitor({'name': 'SF', 'type': 'snowflake'}, {})
        monitor._optional_show(cursor, metrics, 'snowflake_databases', 'SHOW DATABASES',
                               ('name', 'kind', 'is_current'))
        monitor._validation(metrics, True)
        cursor.execute.assert_called_once_with('SHOW DATABASES')
        self.assertEqual(metrics['live_validation']['snowflake_databases'], 'SUCCESS')
        self.assertEqual(metrics['snowflake_databases']['rows'][1]['kind'], 'IMPORTED DATABASE')
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [metrics]}], {})
        self.assertIn('Dev Environment (1 monitor)', html)
        self.assertIn('Visible Snowflake databases</span>', html)
        self.assertIn('Snowflake databases visible to this role', html)
        self.assertIn('&lt;SALES&gt;', html)
        self.assertNotIn('<SALES>', html)
        self.assertIn('REPORTING', html)

    def test_database_discovery_failure_and_empty_list_are_distinct(self):
        cursor = MagicMock()
        cursor.execute.side_effect = RuntimeError('SHOW DATABASES denied')
        metrics = {'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS'}
        monitor = dashboard.SnowflakeMonitor({'name': 'SF', 'type': 'snowflake'}, {})
        monitor._optional_show(cursor, metrics, 'snowflake_databases', 'SHOW DATABASES',
                               ('name', 'kind', 'is_current'))
        monitor._validation(metrics, True)
        self.assertEqual(metrics['live_validation']['snowflake_databases'], 'NOT_AVAILABLE')
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [metrics]}], {})
        self.assertIn('Snowflake database discovery: NOT_AVAILABLE', html)
        self.assertIn('SHOW DATABASES denied', html)
        self.assertIn('Database discovery unavailable', html)
        self.assertIn('Visible Snowflake databases</span>', html)
        self.assertIn('Not available</span>', html)
        metrics['snowflake_databases'] = {'status': 'SUCCESS', 'rows': []}
        self.assertIn('No databases were visible to the current role.',
                      dashboard.render_snowflake_databases(metrics))

    def test_daily_query_aggregation_weights_cache_and_excludes_missing_samples(self):
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        dashboard.SnowflakeMonitor({'name': 'SF', 'type': 'snowflake'}, {})._collect_warehouse_daily(cursor, {})
        sql = cursor.execute.call_args_list[0].args[0]
        sql = sql.replace('SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY', 'query_history')
        sql = sql.replace("TO_VARCHAR(DATE_TRUNC('DAY', CONVERT_TIMEZONE('UTC', START_TIME)), 'YYYY-MM-DD')",
                          'SUBSTR(START_TIME, 1, 10)')
        sql = sql.replace('DATEADD(DAY, -7, CURRENT_TIMESTAMP())', "'2025-01-01'")
        with sqlite3.connect(':memory:') as db:
            db.create_function('POWER', 2, pow)
            db.execute('''CREATE TABLE query_history (
                WAREHOUSE_NAME TEXT, START_TIME TEXT, BYTES_SCANNED INTEGER,
                PERCENTAGE_SCANNED_FROM_CACHE REAL, BYTES_SPILLED_TO_LOCAL_STORAGE INTEGER,
                BYTES_SPILLED_TO_REMOTE_STORAGE INTEGER, QUEUED_OVERLOAD_TIME INTEGER,
                QUEUED_PROVISIONING_TIME INTEGER)''')
            db.executemany('INSERT INTO query_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)', [
                ('WH', '2025-01-02', 100, .2, 1024 ** 3, 0, 1000, 2000),
                ('WH', '2025-01-02', 900, .8, 0, 2 * 1024 ** 3, 3000, 0),
                ('WH', '2025-01-02', 5000, None, 0, 0, 0, 0),
                ('WH', '2025-01-02', 0, .9, 0, 0, 0, 0),
                ('OTHER', '2025-01-02', 0, None, 0, 0, 0, 0),
            ])
            rows = {row[0]: row for row in db.execute(sql)}
        self.assertAlmostEqual(rows['WH'][5], 74.0)
        self.assertEqual(rows['WH'][4], 2)
        self.assertEqual(rows['WH'][6:], (1, 2, 4.0, 2.0))
        self.assertIsNone(rows['OTHER'][5])

    def test_daily_warehouse_checks_are_independent_and_preserve_metrics(self):
        cursor = MagicMock()
        cursor.fetchall.side_effect = [
            [('WH', '2025-01-01', 2, 1000, 2, 25.0, 1.5, 0.25, 30, 12)],
            RuntimeError('load history denied'),
            [('WH', '2025-01-01', 2, 3, 4, 1, 1, 3)],
        ]
        monitor = dashboard.SnowflakeMonitor({'name': 'SF', 'type': 'snowflake'}, {})
        metrics = {'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS'}
        monitor._collect_warehouse_daily(cursor, metrics)
        monitor._validation(metrics, True)
        query_sql, load_sql, events_sql = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertIn('BYTES_SCANNED * PERCENTAGE_SCANNED_FROM_CACHE', query_sql)
        self.assertIn('NULLIF(SUM(CASE WHEN BYTES_SCANNED > 0', query_sql)
        self.assertIn('AVG(AVG_RUNNING), MAX(AVG_RUNNING)', load_sql)
        self.assertIn("EVENT_NAME = 'SUSPEND_WAREHOUSE' AND EVENT_STATE = 'STARTED'", events_sql)
        self.assertIn("EVENT_NAME = 'SPINUP_CLUSTER' AND EVENT_STATE = 'STARTED'", events_sql)
        self.assertIn("EVENT_NAME = 'WAREHOUSE_CONSISTENT' AND EVENT_STATE = 'COMPLETED'", events_sql)
        query = metrics['warehouse_daily_queries']['rows'][0]
        self.assertEqual((query['ssd_cache_percent'], query['local_spill_gib'],
                          query['remote_spill_gib']), (25.0, 1.5, 0.25))
        events = metrics['warehouse_daily_events']['rows'][0]
        self.assertEqual((events['suspend_events'], events['resume_events'],
                          events['cluster_spinups'], events['cluster_spindowns']), (2, 3, 4, 1))
        self.assertEqual(metrics['live_validation']['warehouse_daily_load'], 'NOT_AVAILABLE')
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [metrics]}], {})
        self.assertIn('load history denied', html)
        self.assertIn('Cluster spinups started', html)
        self.assertIn('Local disk spill', html)

    def test_daily_graphs_keep_warehouses_and_missing_samples_separate(self):
        metrics = {'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS',
                   'warehouse_daily_queries': {'status': 'SUCCESS', 'rows': [
                       {'warehouse': '<WH>', 'day_utc': '2025-01-01',
                        'ssd_cache_percent': None, 'local_spill_gib': 0},
                       {'warehouse': '<WH>', 'day_utc': '2025-01-03',
                        'ssd_cache_percent': 50, 'local_spill_gib': 2},
                       {'warehouse': 'OTHER', 'day_utc': '2025-01-02',
                        'ssd_cache_percent': 80},
                   ]},
                   'warehouse_daily_load': {'status': 'SUCCESS', 'rows': [
                       {'warehouse': '<WH>', 'day_utc': '2025-01-03', 'observed_intervals': 12,
                        'avg_running': 1.5, 'max_interval_avg_running': 2.5},
                   ]}}
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [metrics]}], {})
        self.assertIn('&lt;WH&gt;', html)
        self.assertNotIn('<WH>', html)
        self.assertIn('Highest 5-minute average running load', html)
        graphs = dashboard.render_warehouse_daily_graphs(metrics)
        first = graphs.split('<summary>OTHER</summary>')[0]
        cache = first.split('<figcaption>SSD local cache scan fraction</figcaption>')[1].split('</figure>')[0]
        self.assertIn('2025-01-03', cache)
        self.assertNotIn('2025-01-01', cache)
        self.assertNotIn('2025-01-02', first)
        self.assertIn('does not establish zero activity',
                      dashboard.render_warehouse_daily_graphs({'warehouse_daily_load': {'rows': []}}))

    def test_snowflake_extended_checks_are_independent_and_show_partial_reason(self):
        cursor = MagicMock()
        cursor.fetchall.side_effect = [
            [('DB', 'PUBLIC', 'T', 'NO', False, 2, 4, 6, 8, 9.0)],
            RuntimeError('replication permission denied'),
            [('WH', 3, 1000, 40.0)],
            [('POOL', 'ACTIVE', 1, 2, 1, 0, 1, 'CPU_X64_S')],
            [('SVC', 'READY', 'DB', 'PUBLIC', 'POOL', 1, 1)],
        ]
        def execute(query):
            if query.startswith('SHOW COMPUTE'):
                cursor.description = [(x,) for x in ('name', 'state', 'min_nodes', 'max_nodes',
                    'active_nodes', 'idle_nodes', 'target_nodes', 'instance_family')]
            elif query.startswith('SHOW SERVICES'):
                cursor.description = [(x,) for x in ('name', 'status', 'database_name',
                    'schema_name', 'compute_pool', 'current_instances', 'target_instances')]
        cursor.execute.side_effect = execute
        monitor = dashboard.SnowflakeMonitor({'name': 'SF', 'type': 'snowflake'}, {})
        metrics = {'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS'}
        monitor._collect_extended_diagnostics(cursor, metrics)
        monitor._validation(metrics, True)
        self.assertEqual(metrics['table_storage']['rows'][0]['failsafe_bytes'], 6)
        self.assertEqual(metrics['cache_analysis']['rows'][0]['weighted_local_cache_percent'], 40.0)
        self.assertEqual(metrics['snowpark_services']['rows'][0]['name'], 'SVC')
        self.assertEqual(metrics['replication_history']['status'], 'NOT_AVAILABLE')
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [metrics]}], {})
        self.assertIn('Replication History: NOT_AVAILABLE', html)
        self.assertIn('replication permission denied', html)
        self.assertIn('Local cache fraction by warehouse (24h)', html)

    def test_retained_storage_finding_is_not_called_a_churn_rate(self):
        sf = {'type': 'snowflake', 'status': 'SUCCESS', 'table_storage': {
            'rows': [{'retained_to_active_ratio': 2, 'time_travel_bytes': 1024 ** 3,
                      'failsafe_bytes': 0, 'retained_for_clone_bytes': 0}]}}
        findings = dashboard.performance_findings(sf, {})
        self.assertEqual(len(findings), 1)
        self.assertIn('not a measured churn rate', findings[0]['next_steps'])

    def test_low_cache_requires_a_meaningful_scan_sample(self):
        row = {'warehouse': 'WH', 'queries_scanning_data': 5,
               'bytes_scanned': 1024 ** 3, 'weighted_local_cache_percent': 19}
        sf = {'type': 'snowflake', 'status': 'SUCCESS', 'cache_analysis': {'rows': [row]}}
        findings = dashboard.performance_findings(sf, {})
        self.assertIn('not a fault', findings[0]['next_steps'])
        row['queries_scanning_data'] = 4
        self.assertEqual(dashboard.performance_findings(sf, {}), [])

    def test_container_collectors_use_current_context_and_report_failures(self):
        docker = SimpleNamespace(stdout='{"Names":"worker","Image":"app","State":"exited","Status":"Exited (1)"}\n')
        pod = {'items': [{'metadata': {'name': 'p', 'namespace': 'ns'},
                          'status': {'phase': 'Running', 'containerStatuses': [
                              {'name': 'web', 'ready': False, 'restartCount': 3,
                               'state': {'waiting': {'reason': 'CrashLoopBackOff'}}}]}}]}
        kubernetes = SimpleNamespace(stdout=dashboard.json.dumps(pod))
        docker_usage = SimpleNamespace(stdout='{"Name":"worker","CPUPerc":"1.0%","MemUsage":"2MiB / 1GiB","MemPerc":"0.2%"}')
        kubernetes_usage = SimpleNamespace(stdout='ns p 10m 20Mi\n')
        with patch.object(dashboard.subprocess, 'run',
                          side_effect=[docker, docker_usage, kubernetes, kubernetes_usage]) as run:
            d = dashboard.ContainerMonitor({'name': 'D', 'type': 'docker'}, {}).collect_metrics()
            k = dashboard.ContainerMonitor({'name': 'K', 'type': 'kubernetes'}, {}).collect_metrics()
        self.assertEqual(d['containers'][0]['name'], 'worker')
        self.assertEqual(k['pods'][0]['containers'][0]['restart_count'], 3)
        self.assertEqual(dashboard.performance_findings(k, {})[0]['severity'], 'Warning')
        self.assertEqual(run.call_args_list[0].args[0][0:2], ['docker', 'ps'])
        self.assertIn('--all-namespaces', run.call_args_list[2].args[0])
        self.assertEqual(d['resources']['rows'][0]['cpu'], '1.0%')
        self.assertEqual(k['resources']['rows'][0]['memory'], '20Mi')
        with patch.object(dashboard.subprocess, 'run', side_effect=FileNotFoundError('missing kubectl')):
            result = dashboard.ContainerMonitor({'name': 'K', 'type': 'kubernetes'}, {}).collect_metrics()
        self.assertEqual(result['status'], 'ERROR')
        self.assertIn('missing kubectl', result['error'])

    def test_missing_resource_metrics_does_not_hide_container_state(self):
        pod = SimpleNamespace(stdout='{"items": []}')
        with patch.object(dashboard.subprocess, 'run',
                          side_effect=[pod, FileNotFoundError('metrics unavailable')]):
            result = dashboard.ContainerMonitor({'name': 'K', 'type': 'kubernetes'}, {}).collect_metrics()
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['resources']['status'], 'NOT_AVAILABLE')
        self.assertIn('metrics unavailable', result['resources']['reason'])
        self.assertIn('Metrics Server', dashboard.performance_findings(result, {})[0]['next_steps'])

    def test_failed_replication_and_service_capacity_are_not_silent(self):
        sf = {'type': 'snowflake', 'status': 'SUCCESS',
              'replication_history': {'rows': [{'group': 'G', 'phase': 'FAILED'}]},
              'snowpark_services': {'rows': [{'name': 'S', 'current_instances': 1,
                                              'target_instances': 2}]}}
        findings = dashboard.performance_findings(sf, {})
        self.assertEqual([x['severity'] for x in findings], ['Warning', 'Warning'])
        self.assertIn('replication', findings[0]['observation'])
        self.assertIn('normal scaling transition', findings[1]['next_steps'])

    def test_slow_query_findings_use_configured_thresholds_and_query_ids(self):
        sql = {'type': 'sqlserver', 'status': 'SUCCESS', 'query_store': {
            'status': 'SUCCESS', 'queries': [
                {'query_id': 9, 'plan_id': 4, 'avg_duration_ms': 1200},
                {'query_id': 10, 'plan_id': 5, 'avg_duration_ms': 499}]}}
        sf = {'type': 'snowflake', 'status': 'SUCCESS', 'credits': {'WH': 12},
              'expensive_queries': [{'query_id': '<qid>', 'warehouse': 'WH',
                                     'execution_ms': 61000, 'queue_overload_ms': 0}]}
        limits = {'sqlserver': {'query_store_avg_duration_warning_ms': 500},
                  'snowflake': {'query_execution_warning_sec': 60, 'credit_daily_max': 10}}
        sql_findings = dashboard.performance_findings(sql, limits)
        sf_findings = dashboard.performance_findings(sf, limits)
        self.assertIn('query 9, plan 4', sql_findings[0]['observation'])
        self.assertEqual(len(sf_findings), 2)
        self.assertIn('<qid>', sf_findings[0]['observation'])
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [sql, sf]}],
                                                  {'thresholds': limits})
        self.assertIn('&lt;qid&gt;', html)
        self.assertNotIn('<qid>', html)
        self.assertIn('Suggested next steps:', html)
        self.assertIn('finding finding-warning', html)
        self.assertIn('performance findings', html)

    def test_missing_data_is_not_a_slow_query_and_optional_failures_have_guidance(self):
        sql = {'type': 'sqlserver', 'status': 'SUCCESS',
               'query_store': {'status': 'DISABLED'}}
        findings = dashboard.performance_findings(sql, {})
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'Info')
        self.assertIn('before enabling', findings[0]['next_steps'])
        sf = {'type': 'snowflake', 'status': 'SUCCESS',
              'clustering': {'status': 'NOT_AVAILABLE'},
              'expensive_queries': [{'execution_ms': None}]}
        findings = dashboard.performance_findings(sf, {})
        self.assertEqual(len(findings), 1)
        self.assertIn('Table clustering diagnostics', findings[0]['observation'])
        self.assertIn('current database', findings[0]['next_steps'])

    def test_replica_timestamp_warning_explains_idle_primary(self):
        pg = {'type': 'postgresql', 'status': 'SUCCESS',
              'replication': {'lag_seconds': 301}}
        findings = dashboard.performance_findings(pg, {})
        self.assertEqual(findings[0]['severity'], 'Critical')
        self.assertIn('idle', findings[0]['next_steps'])

    def test_findings_use_thresholds_and_show_actionable_details(self):
        sql = {'type': 'sqlserver', 'status': 'SUCCESS',
               'sessions': {'blocked': 2}, 'performance': {'page_life_expectancy': 100}}
        pg = {'type': 'postgresql', 'status': 'SUCCESS',
              'connections': {'usage_pct': 92}, 'cache_hit_ratio': None,
              'long_queries': [{'duration_sec': 900, 'blocking_pids': [42]}]}
        sf = {'type': 'snowflake', 'status': 'SUCCESS',
              'spill': {'local_gb': 0, 'remote_gb': 0.2},
              'expensive_queries': [{'query_id': '<id>', 'queue_overload_ms': 70000}],
              'clustering': {'status': 'SUCCESS', 'tables': [
                  {'table': 'LARGE', 'size_gb': 15, 'clustering_key': 'None',
                   'automatic_clustering_credits_7d': 0}
              ]}}
        config = {'thresholds': {'sqlserver': {'blocked_sessions_max': 1},
                                 'postgresql': {'long_query_critical_sec': 600}}}
        self.assertEqual([x['severity'] for x in dashboard.performance_findings(sql, config['thresholds'])],
                         ['Critical', 'Warning'])
        self.assertEqual([x['severity'] for x in dashboard.performance_findings(pg, config['thresholds'])],
                         ['Warning', 'Critical'])
        self.assertEqual([x['severity'] for x in dashboard.performance_findings(sf, config['thresholds'])],
                         ['Critical', 'Warning', 'Info'])
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [sql, pg, sf]}], config)
        self.assertIn('Performance findings and next steps', html)
        self.assertIn('blocking PIDs', html)
        self.assertIn('Not available', html)
        self.assertIn('&lt;id&gt;', html)
        self.assertIn('Do not add a key based on size alone', html)

    def test_missing_data_and_failed_collection_are_not_reported_as_healthy(self):
        self.assertEqual(dashboard.performance_findings(
            {'type': 'postgresql', 'status': 'SUCCESS', 'cache_hit_ratio': None}, {}), [])
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [
            {'type': 'postgresql', 'status': 'ERROR', 'error': 'permission denied'}
        ]}], {})
        self.assertIn('Performance diagnosis unavailable because collection failed', html)

    def test_postgresql_collection_includes_blockers_and_handles_empty_cache(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.fetchone.side_effect = [
            {'max_conn': 100, 'current_conn': 5, 'active_conn': 1, 'idle_conn': 4, 'waiting_conn': 1},
            {'hit_ratio': None, 'size': '10 MB'},
        ]
        cursor.fetchall.return_value = [{
            'pid': 5, 'duration_sec': 80, 'state': 'active', 'wait_event_type': 'Lock',
            'wait_event': 'relation', 'blocking_pids': [7], 'query_preview': 'select 1',
        }]
        driver = SimpleNamespace(connect=MagicMock(return_value=conn))
        with patch.object(dashboard, 'psycopg2', driver), \
             patch.object(dashboard, 'RealDictCursor', None, create=True):
            result = dashboard.PostgreSQLMonitor(
                {'name': 'PG', 'host': 'db', 'database': 'app', 'user': 'monitor',
                 'password': 'test'}, {'long_query_warning_sec': 60}).collect_metrics()
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertIsNone(result['cache_hit_ratio'])
        self.assertEqual(result['long_queries'][0]['blocking_pids'], [7])
        self.assertEqual(cursor.execute.call_args.args[1], (60,))
        self.assertIn('datname = current_database()', cursor.execute.call_args.args[0])
        conn.close.assert_called_once()

    def test_snowflake_collects_query_ids_and_queue_details(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.description = [(name,) for name in (
            'name', 'size', 'type', 'min_cluster_count', 'max_cluster_count',
            'scaling_policy', 'auto_suspend', 'auto_resume', 'owner')]
        cursor.fetchall.side_effect = [
            [('WH', 2, 1.2, 12.0, 5.0)],
            [('WH', 'MEDIUM', 'STANDARD', 1, 3, 'STANDARD', 60, True, 'OWNER')],
            [('WH', 0.3)],
            [('2026-12-05 13:00', 0.3)],
            [('DB', 2.4)],
            [('DB', 'PUBLIC', 'LARGE', None, 100, 20 * 1024 ** 3, 0, 0)],
            [('id-1', 'WH', 'DB', 'SUCCESS', 'select 1', 120000, 100, 70000,
              1000, 1, 10, 0, 100)],
            [('2026-12-05 13:00', 2, 1.2, 0.1, 0, 0)],
        ]
        cursor.fetchone.side_effect = [('DB',), (0,), (0, None, None)]
        driver = SimpleNamespace(connector=SimpleNamespace(connect=MagicMock(return_value=conn)))
        with patch.object(dashboard, 'snowflake', driver):
            result = dashboard.SnowflakeMonitor(
                {'name': 'SF', 'user': 'monitor', 'password': 'test',
                 'account': 'account'}, {}).collect_metrics()
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['live_validation']['warehouse_metadata'], 'SUCCESS')
        self.assertEqual(result['live_validation']['clustering'], 'SUCCESS')
        self.assertTrue(any(call.args[0] == 'SHOW WAREHOUSES'
                            for call in cursor.execute.call_args_list))
        self.assertTrue(any(call.args[0] == 'SHOW DATABASES'
                            for call in cursor.execute.call_args_list))
        self.assertEqual(result['warehouses'][0]['size'], 'MEDIUM')
        self.assertEqual(result['warehouses'][0]['max_cluster_count'], 3)
        self.assertEqual(result['expensive_queries'][0]['query_id'], 'id-1')
        self.assertEqual(result['expensive_queries'][0]['queue_overload_ms'], 70000)
        self.assertEqual(result['clustering']['tables'][0]['size_gb'], 20.0)
        self.assertEqual(result['activity_trend'][0]['queries'], 2)
        self.assertEqual(result['credit_trend'][0]['credits'], 0.3)
        conn.close.assert_called_once()

    def test_snowflake_optional_metadata_failure_is_visible(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.description = [('name',)]
        cursor.fetchall.side_effect = [
            [('WH', 2, 1, 2, 0)], [('WH', 0.3)], [],
            [], [], [], [],
        ]
        cursor.fetchone.side_effect = [('DB',), (0,), (0, None, None)]
        driver = SimpleNamespace(connector=SimpleNamespace(connect=MagicMock(return_value=conn)))
        with patch.object(dashboard, 'snowflake', driver):
            result = dashboard.SnowflakeMonitor(
                {'name': 'SF', 'type': 'snowflake', 'user': 'reader', 'password': 'test',
                 'account': 'account'}, {}).collect_metrics()
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['live_validation']['warehouse_metadata'], 'NOT_AVAILABLE')
        self.assertIn('did not return columns', result['live_validation']['warehouse_metadata_detail'])
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [result]}], {})
        self.assertIn('Live validation', html)
        self.assertIn('Partial', html)
        self.assertIn('did not return columns', html)

    def test_snowflake_missing_current_database_is_partial(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.description = [(name,) for name in (
            'name', 'size', 'type', 'min_cluster_count', 'max_cluster_count',
            'scaling_policy', 'auto_suspend', 'auto_resume', 'owner')]
        cursor.fetchall.side_effect = [[], [], [], [], [], [], []]
        cursor.fetchone.side_effect = [(None,), (0,), (0, None, None)]
        driver = SimpleNamespace(connector=SimpleNamespace(connect=MagicMock(return_value=conn)))
        with patch.object(dashboard, 'snowflake', driver):
            result = dashboard.SnowflakeMonitor(
                {'name': 'SF', 'type': 'snowflake', 'user': 'reader', 'password': 'test',
                 'account': 'account'}, {}).collect_metrics()
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['live_validation']['clustering'], 'NOT_AVAILABLE')
        self.assertIn('No current database', result['live_validation']['clustering_detail'])

    def test_partial_explains_table_clustering_and_shows_warehouse_cluster_configuration(self):
        metrics = {
            'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS',
            'warehouses': [{'name': '<WH>', 'size': 'MEDIUM', 'type': 'STANDARD',
                            'min_cluster_count': 1, 'max_cluster_count': 3,
                            'scaling_policy': 'STANDARD'}],
            'warehouse_metadata_check': {'status': 'SUCCESS'},
            'clustering': {'status': 'NOT_AVAILABLE',
                           'reason': 'No current database; configure table clustering.'},
        }
        dashboard.SnowflakeMonitor({'name': 'SF', 'type': 'snowflake'}, {})._validation(metrics, True)
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [metrics]}], {})
        dialog = html.split('<dialog id="database-details-0-0"')[1].split('</dialog>')[0]
        self.assertLess(dialog.index('Live validation: Partial'), dialog.index('Graphs at a glance'))
        self.assertIn('Table clustering: NOT_AVAILABLE', dialog)
        self.assertIn('No current database; configure table clustering.', dialog)
        self.assertIn('Warehouse sizing and cluster configuration', dialog)
        self.assertIn('Min Cluster Count</dt><dd>1', dialog)
        self.assertIn('Max Cluster Count</dt><dd>3', dialog)
        self.assertIn('&lt;WH&gt;', dialog)
        self.assertNotIn('<WH>', dialog)
        self.assertIn('Warehouse sizing and cluster configuration</dt><dd>SUCCESS', dialog)
        self.assertIn('Table clustering</dt><dd>NOT_AVAILABLE', dialog)

    def test_unavailable_warehouse_configuration_is_not_assumed_from_query_history(self):
        metrics = {'warehouses': [{'name': 'WH', 'queries_24h': 5}],
                   'warehouse_metadata_check': {'status': 'NOT_AVAILABLE',
                                                'reason': '<permission denied>'}}
        html = dashboard.render_warehouse_configuration(metrics)
        self.assertIn('Warehouse configuration is unavailable: &lt;permission denied&gt;', html)
        self.assertIn('Max Cluster Count</dt><dd>Not available', html)

    def test_query_store_collects_detailed_queries_and_hourly_trend(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = ('READ_WRITE', 'READ_WRITE', None)
        cursor.fetchall.side_effect = [
            [(12, 4, 'SELECT * FROM items', 20, 25.5, 800, 4.2, 12.3)],
            [('2026-12-05 13:00', 20, 25.5, 4.2)],
        ]
        result = {'queries': [], 'trend': []}
        dashboard.SQLServerMonitor({'name': 'SQL'}, {})._collect_query_store(cursor, result)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['queries'][0]['plan_id'], 4)
        self.assertEqual(result['queries'][0]['avg_duration_ms'], 25.5)
        self.assertEqual(result['trend'][0]['executions'], 20)
        self.assertEqual(result['trend'][0]['avg_cpu_ms'], 4.2)
        self.assertIn('sys.query_store_runtime_stats', cursor.execute.call_args_list[1].args[0])

    def test_query_store_disabled_is_reported_without_failing_collection(self):
        cursor = MagicMock()
        cursor.fetchone.return_value = ('OFF', 'OFF', None)
        result = {'queries': [], 'trend': []}
        dashboard.SQLServerMonitor({'name': 'SQL'}, {})._collect_query_store(cursor, result)
        self.assertEqual(result['status'], 'DISABLED')
        self.assertIn('Enable Query Store', result['reason'])
        self.assertEqual(cursor.execute.call_count, 1)

    def test_line_charts_escape_labels_and_render_numeric_points(self):
        chart = dashboard.render_line_chart(
            '<Warehouse>', [{'hour': '<script>', 'credits': 2.5}], 'credits', 'credits')
        self.assertIn('role="img"', chart)
        self.assertIn('&lt;Warehouse&gt;', chart)
        self.assertIn('&lt;script&gt;', chart)
        self.assertNotIn('<script>', chart)

    def test_dashboard_renders_snowflake_and_query_store_graphs(self):
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [
            {'name': 'Snowflake', 'type': 'snowflake', 'status': 'SUCCESS',
             'activity_trend': [{'hour': '2026-12-05 13:00', 'queries': 4,
                                 'avg_execution_sec': 3, 'avg_queue_sec': 1,
                                 'local_spill_gb': 0.1, 'remote_spill_gb': 0.2}],
             'credit_trend': [{'hour': '2026-12-05 13:00', 'credits': 0.4}]},
            {'name': 'SQL', 'type': 'sqlserver', 'status': 'SUCCESS',
             'query_store': {'status': 'SUCCESS',
                             'trend': [{'hour': '2026-12-05 13:00:00',
                                        'executions': 8, 'avg_duration_ms': 5,
                                        'avg_cpu_ms': 2}]}}
        ]}], {})
        self.assertIn('Snowflake query volume per hour (24h)', html)
        self.assertIn('Snowflake warehouse credits per hour (24h)', html)
        self.assertIn('SQL Server Query Store executions per hour (24h)', html)
        self.assertIn('SQL Server Query Store average duration per hour (24h)', html)
        self.assertIn('SQL Server Query Store average CPU per hour (24h)', html)
        self.assertIn('Snowflake remote spill per hour (24h)', html)
        self.assertIn('13:00', html)

    def test_snapshot_graphs_show_measured_values_and_escape_names(self):
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [
            {'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS',
             'credits': {'<WH>': 2.5}, 'expensive_queries': [
                 {'query_id': '<query>', 'execution_ms': 7000}]},
            {'name': 'SQL', 'type': 'sqlserver', 'status': 'SUCCESS',
             'storage': {'used_mb': 20, 'free_mb': 80}},
            {'name': 'PG', 'type': 'postgresql', 'status': 'SUCCESS',
             'connections': {'current': 20, 'max': 100}}
        ]}], {})
        self.assertIn('Warehouse credits (24h, top 5)', html)
        self.assertIn('Longest query execution (24h, top 5)', html)
        self.assertIn('&lt;WH&gt;', html)
        self.assertIn('&lt;query&gt;', html)
        self.assertIn('Data file storage (snapshot)', html)
        self.assertIn('Connection capacity (snapshot)', html)
        self.assertIn('80.00 connections', html)
        self.assertNotIn('<query>', html)

    def test_graphs_are_first_in_details_and_empty_states_explain_missing_data(self):
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [
            {'name': 'SF', 'type': 'snowflake', 'status': 'SUCCESS',
             'credits': {'WH': 0.0005}, 'expensive_queries': []},
            {'name': 'SQL', 'type': 'sqlserver', 'status': 'SUCCESS',
             'query_store': {'status': 'DISABLED', 'reason': 'Query Store disabled'}},
        ]}], {})
        dialog = html.split('<dialog id="database-details-0-0"')[1].split('</dialog>')[0]
        self.assertLess(dialog.index('Graphs at a glance'), dialog.index('Performance findings and next steps'))
        self.assertIn('Warehouse credits (24h, top 5)', dialog)
        self.assertIn('0.0005 credits', dialog)
        self.assertIn('No query execution data collected', dialog)
        self.assertIn('No hourly history was collected', dialog)
        self.assertIn('Query Store disabled', html)

    def test_failed_collection_explains_graph_unavailability(self):
        html = dashboard.generate_html_dashboard([{'name': 'Dev', 'databases': [
            {'name': 'SF', 'type': 'snowflake', 'status': 'ERROR', 'error': 'Access denied'}
        ]}], {})
        self.assertIn('Graphs are unavailable because collection failed', html)
        self.assertIn('Access denied', html)


if __name__ == '__main__':
    unittest.main()
