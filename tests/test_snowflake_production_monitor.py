import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import snowflake_production_monitor as production


class ProductionMonitorTests(unittest.TestCase):
    def test_collection_status_and_hourly_reminders(self):
        complete = {'status': 'SUCCESS', 'live_validation': {'core_metrics': 'Passed',
                                                               'cache_analysis': 'SUCCESS'}}
        partial = {'status': 'SUCCESS', 'live_validation': {'core_metrics': 'Passed',
                                                              'cache_analysis': 'NOT_AVAILABLE'}}
        self.assertEqual(production.collection_status(complete), 'SUCCESS')
        self.assertEqual(production.collection_status(partial), 'PARTIAL')
        self.assertEqual(production.collection_status({'status': 'ERROR'}), 'ERROR')
        now = datetime(2026, 1, 1, 12)
        self.assertTrue(production.should_notify('PARTIAL', None, None, now))
        self.assertFalse(production.should_notify('PARTIAL', 'PARTIAL', now - timedelta(minutes=59), now))
        self.assertTrue(production.should_notify('PARTIAL', 'PARTIAL', now - timedelta(minutes=60), now))
        self.assertTrue(production.should_notify('ERROR', 'PARTIAL', now, now))
        self.assertTrue(production.should_notify('SUCCESS', 'ERROR', now, now))
        self.assertFalse(production.should_notify('SUCCESS', 'SUCCESS', now, now))

    def test_snapshot_omits_query_text_and_error_details(self):
        result = production.snapshot({
            'expensive_queries': [{'query': 'secret query text'}],
            'warehouse_daily_queries': {'status': 'SUCCESS',
                                         'rows': [{'warehouse': 'WH', 'queries': 4}],
                                         'reason': 'secret'},
            'live_validation': {'warehouse_daily_queries': 'SUCCESS',
                                'clustering_detail': 'secret', 'error': 'secret'},
        })
        self.assertNotIn('secret', result)
        self.assertNotIn('expensive_queries', result)
        self.assertEqual(json.loads(result)['warehouse_daily_queries']['rows'][0]['queries'], 4)

    def test_store_then_notify_and_record_successful_delivery(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        now = datetime(2026, 1, 1, 12)
        cursor.fetchone.side_effect = [(now,), None]
        result = {'status': 'SUCCESS', 'live_validation': {'core_metrics': 'Passed',
                                                            'clustering': 'NOT_AVAILABLE'}}
        with patch.object(production.SnowflakeMonitor, 'collect_metrics', return_value=result), \
             patch.object(production, 'notify') as notify:
            status = production.collect_target(connection, {'name': 'WH'}, 'https://example.invalid/hook')
        self.assertEqual(status, 'PARTIAL')
        notify.assert_called_once()
        self.assertIn('partial collection', notify.call_args.args[1])
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertTrue(any('INSERT INTO dbo.SnowflakeMonitorHistory' in sql for sql in statements))
        self.assertTrue(any('UPDATE dbo.SnowflakeMonitorAlertState' in sql for sql in statements))
        self.assertEqual(connection.commit.call_count, 2)

    def test_failed_delivery_does_not_record_notification_state(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchone.side_effect = [(datetime(2026, 1, 1),), None]
        with patch.object(production.SnowflakeMonitor, 'collect_metrics', return_value={'status': 'ERROR'}), \
             patch.object(production, 'notify', side_effect=RuntimeError('delivery failed')):
            with self.assertRaisesRegex(RuntimeError, 'delivery failed'):
                production.collect_target(connection, {'name': 'WH'}, 'https://example.invalid/hook')
        statements = [call.args[0] for call in cursor.execute.call_args_list]
        self.assertFalse(any('UPDATE dbo.SnowflakeMonitorAlertState' in sql for sql in statements))
        connection.commit.assert_called_once()

    def test_existing_failure_is_not_realerted_early_and_recovery_is_sent(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        now = datetime(2026, 1, 1, 12)
        cursor.fetchone.side_effect = [(now,), ('ERROR', now - timedelta(minutes=15)),
                                       (now,), ('ERROR', now - timedelta(minutes=15))]
        with patch.object(production.SnowflakeMonitor, 'collect_metrics', side_effect=[
                {'status': 'ERROR'},
                {'status': 'SUCCESS', 'live_validation': {'core_metrics': 'Passed',
                                                          'clustering': 'SUCCESS'}}]), \
             patch.object(production, 'notify') as notify:
            self.assertEqual(production.collect_target(connection, {'name': 'WH'}, 'https://example.invalid'), 'ERROR')
            self.assertEqual(production.collect_target(connection, {'name': 'WH'}, 'https://example.invalid'), 'SUCCESS')
        notify.assert_called_once()
        self.assertIn('recovered', notify.call_args.args[1])

    def test_running_collector_lock_is_rejected(self):
        connection = MagicMock()
        connection.cursor.return_value.fetchone.return_value = (-1,)
        with self.assertRaisesRegex(RuntimeError, 'Another Snowflake'):
            production.acquire_lock(connection)
        connection.cursor.return_value.close.assert_called_once()

    def test_target_failure_does_not_prevent_later_target(self):
        connection = MagicMock()
        settings = {'history': {}, 'targets': [{'name': 'A'}, {'name': 'B'}]}
        with patch.object(production, 'connect_history', return_value=connection), \
             patch.object(production, 'acquire_lock'), \
             patch.object(production, 'collect_target', side_effect=[RuntimeError('failed'), 'SUCCESS']) as collect, \
             patch.object(production, 'notify') as notify:
            self.assertEqual(production.run(settings, 'https://example.invalid/hook'), 1)
        self.assertEqual(collect.call_count, 2)
        notify.assert_called_once()
        connection.close.assert_called_once()

    def test_webhook_rejects_bad_urls_and_redacts_network_errors(self):
        with patch.dict('os.environ', {'SNOWFLAKE_TEAMS_WEBHOOK_URL': 'http://example.invalid/secret'}):
            with self.assertRaises(ValueError):
                production.webhook_url()
        opener = MagicMock()
        opener.open.side_effect = URLError('https://example.invalid/secret')
        with patch.object(production, 'build_opener', return_value=opener):
            with self.assertRaises(RuntimeError) as error:
                production.notify('https://example.invalid/secret', 'test')
        self.assertNotIn('secret', str(error.exception))

    def test_duplicate_target_names_rejected_without_requiring_secrets(self):
        text = '''history: {server: sql, database: monitoring}
targets:
  - {type: snowflake, name: WH, account: a, user: u, password: "${SF_PASSWORD}", warehouse: w}
  - {type: snowflake, name: wh, account: a, user: u, password: "${SF_PASSWORD}", warehouse: w}
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yaml'
            path.write_text(text, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'unique'):
                production.load_settings(path)


if __name__ == '__main__':
    unittest.main()
