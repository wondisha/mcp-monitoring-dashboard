#!/usr/bin/env python3
"""Scheduled, read-only Snowflake collection with SQL Server history and Teams alerts."""

import argparse
import json
import logging
import os
import sys
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import yaml

from mcp_dashboard_multi import SQLServerMonitor, SnowflakeMonitor, validate_config


SNAPSHOT_FIELDS = (
    'warehouses', 'credits', 'queries', 'spill', 'activity_trend', 'credit_trend',
    'cache_analysis', 'warehouse_daily_queries', 'warehouse_daily_load',
    'warehouse_daily_events',
)


def load_settings(path):
    with open(path, encoding='utf-8') as file:
        settings = yaml.safe_load(file)
    if not isinstance(settings, dict):
        raise ValueError('Production settings must be a mapping')
    storage = settings.get('history')
    if not isinstance(storage, dict) or not storage.get('server') or not storage.get('database'):
        raise ValueError('history.server and history.database are required')
    targets = settings.get('targets')
    if not isinstance(targets, list) or not targets:
        raise ValueError('At least one Snowflake target is required')
    ids = set()
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError('Each target must be a mapping')
        target_id = target.get('name')
        if (not isinstance(target_id, str) or not target_id.strip() or len(target_id) > 128
                or any(ord(char) < 32 for char in target_id)):
            raise ValueError('Each target requires a nonempty name of at most 128 characters')
        if target_id.casefold() in ids:
            raise ValueError('Target names must be unique, ignoring case')
        ids.add(target_id.casefold())
        if target.get('type') != 'snowflake':
            raise ValueError('Only Snowflake targets are supported')
    validate_config({'environments': {'production': {'name': 'Production', 'databases': targets}}},
                    env_names=[])
    return settings


def webhook_url():
    url = os.environ.get('SNOWFLAKE_TEAMS_WEBHOOK_URL', '')
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise ValueError('SNOWFLAKE_TEAMS_WEBHOOK_URL must be an HTTPS URL without userinfo or a fragment')
    return url


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def notify(url, text):
    body = {
        'type': 'message',
        'attachments': [{
            'contentType': 'application/vnd.microsoft.card.adaptive',
            'contentUrl': None,
            'content': {'type': 'AdaptiveCard', 'version': '1.2',
                        'body': [{'type': 'TextBlock', 'text': text, 'wrap': True}]},
        }],
    }
    request = Request(url, data=json.dumps(body).encode('utf-8'),
                      headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with build_opener(NoRedirect).open(request, timeout=15) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f'Teams webhook returned HTTP {response.status}')
    except HTTPError as error:
        raise RuntimeError(f'Teams webhook returned HTTP {error.code}') from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError('Teams webhook delivery failed; check connectivity and workflow configuration') from None


def collection_status(metrics):
    if metrics.get('status') != 'SUCCESS':
        return 'ERROR'
    checks = metrics.get('live_validation', {})
    optional = [value for key, value in checks.items()
                if key not in ('checked_at_utc', 'connection', 'core_metrics', 'error')
                and not key.endswith('_detail')]
    return ('PARTIAL' if checks.get('core_metrics') != 'Passed' or not optional
            or any(value != 'SUCCESS' for value in optional) else 'SUCCESS')


def snapshot(metrics):
    """Keep operational aggregates, not credentials, query text or error messages."""
    data = {key: metrics[key] for key in SNAPSHOT_FIELDS if key in metrics}
    for key in ('cache_analysis', 'warehouse_daily_queries', 'warehouse_daily_load',
                'warehouse_daily_events'):
        if key in data:
            data[key] = {field: data[key][field] for field in ('status', 'rows') if field in data[key]}
    data['live_validation'] = {
        key: value for key, value in metrics.get('live_validation', {}).items()
        if key != 'error' and not key.endswith('_detail')
    }
    return json.dumps(data, default=lambda value: float(value) if isinstance(value, Decimal) else str(value),
                      allow_nan=False)


def should_notify(status, last_status, last_time, now):
    if status == 'SUCCESS':
        return last_status in ('ERROR', 'PARTIAL')
    if status != last_status or last_time is None:
        return True
    return (now - last_time).total_seconds() >= 3600


def connect_history(settings):
    monitor = SQLServerMonitor({
        'server': settings['server'], 'database': settings['database'],
        'auth': 'windows', 'encrypt': True, 'connection_timeout': 15,
    }, {})
    connection = monitor._connect()
    connection.timeout = 60
    return connection


def acquire_lock(connection):
    cursor = connection.cursor()
    try:
        cursor.execute("""SET NOCOUNT ON;
            DECLARE @result int;
            EXEC @result = sys.sp_getapplock @Resource = 'SnowflakeProductionMonitor',
                 @LockMode = 'Exclusive', @LockOwner = 'Session', @LockTimeout = 0;
            SELECT @result;""")
        row = cursor.fetchone()
        if not row or row[0] < 0:
            raise RuntimeError('Another Snowflake production collection is running or the SQL lock failed')
    finally:
        cursor.close()


def collect_target(connection, target, url):
    target_id = target['name']
    config = {**target, 'production_timeouts': True}
    metrics = SnowflakeMonitor(config, {}).collect_metrics()
    status = collection_status(metrics)
    cursor = connection.cursor()
    try:
        cursor.execute('SELECT SYSUTCDATETIME()')
        now = cursor.fetchone()[0]
        cursor.execute("""INSERT INTO dbo.SnowflakeMonitorHistory
            (target_id, collected_at_utc, status, metrics_json) VALUES (?, ?, ?, ?)""",
                       target_id, now, status, snapshot(metrics))
        if url is None:
            connection.commit()
            return status
        cursor.execute("""SELECT last_notified_status, last_notified_at_utc
            FROM dbo.SnowflakeMonitorAlertState WHERE target_id = ?""", target_id)
        previous = cursor.fetchone()
        last_status, last_time = previous if previous else (None, None)
        connection.commit()
        if should_notify(status, last_status, last_time, now):
            if status == 'SUCCESS':
                text = f'Snowflake monitor {target_id}: recovered; all collected checks passed.'
            elif status == 'PARTIAL':
                text = f'Snowflake monitor {target_id}: partial collection; review unavailable checks and local logs.'
            else:
                text = f'Snowflake monitor {target_id}: collection failed; check the scheduled task and local logs.'
            notify(url, text)
            cursor.execute("""UPDATE dbo.SnowflakeMonitorAlertState
                SET last_notified_status = ?, last_notified_at_utc = ? WHERE target_id = ?;
                IF @@ROWCOUNT = 0 INSERT INTO dbo.SnowflakeMonitorAlertState
                (target_id, last_notified_status, last_notified_at_utc) VALUES (?, ?, ?);""",
                           status, now, target_id, target_id, status, now)
            connection.commit()
        return status
    finally:
        cursor.close()


def run(settings, url):
    connection = connect_history(settings['history'])
    try:
        acquire_lock(connection)
        if url is not None:
            cursor = connection.cursor()
            try:
                cursor.execute("""DELETE FROM dbo.SnowflakeMonitorHistory
                    WHERE collected_at_utc < DATEADD(day, -90, SYSUTCDATETIME())""")
                connection.commit()
            finally:
                cursor.close()
        failed = False
        for target in settings['targets']:
            try:
                status = collect_target(connection, target, url)
                logging.info('Snowflake target %s: %s', target['name'], status)
                failed |= status != 'SUCCESS'
            except Exception:
                connection.rollback()
                logging.exception('Collection persistence or alert delivery failed for target %s', target['name'])
                if url is not None:
                    try:
                        notify(url, f'Snowflake monitor {target["name"]}: history persistence or alert delivery failed. '
                               'Check the scheduled task and logs.')
                    except RuntimeError as error:
                        logging.error('%s', error)
                failed = True
        return 1 if failed else 0
    finally:
        connection.close()


def test_snowflake_only(settings):
    failed = False
    for target in settings['targets']:
        monitor = SnowflakeMonitor({**target, 'production_timeouts': True}, {})
        try:
            metrics = monitor.collect_metrics()
            status = collection_status(metrics)
            logging.info('Snowflake target %s: %s', target['name'], status)
            for key, value in metrics.get('live_validation', {}).items():
                if key.endswith('_detail'):
                    logging.warning('%s: %s', key, value)
            failed |= status != 'SUCCESS'
        except Exception as error:
            logging.error('Snowflake target %s failed: %s', target['name'], monitor._error_message(error))
            failed = True
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='Path to production monitoring YAML')
    parser.add_argument('--test-without-alerts', action='store_true',
                        help='Test only: disable notifications for this run')
    parser.add_argument('--skip-history', action='store_true',
                        help='Test only: connect to Snowflake without writing SQL Server history')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    if args.skip_history and not args.test_without_alerts:
        parser.error('--skip-history requires --test-without-alerts')
    url = None
    if args.test_without_alerts:
        logging.warning('TEST ONLY: notifications are disabled; this run is not production monitoring')
    try:
        if not args.test_without_alerts:
            url = webhook_url()
    except ValueError as error:
        logging.error('%s', error)
        return 1
    try:
        settings = load_settings(args.config)
        if args.skip_history:
            logging.warning('TEST ONLY: SQL Server history is not checked or recorded')
            return test_snowflake_only(settings)
        return run(settings, url)
    except Exception:
        logging.exception('Production monitoring task failed before completing collection')
        if url is not None:
            try:
                notify(url, 'Snowflake monitoring task failed before completing collection. Check the Windows task and logs.')
            except RuntimeError as error:
                logging.error('%s', error)
        return 1


if __name__ == '__main__':
    sys.exit(main())
