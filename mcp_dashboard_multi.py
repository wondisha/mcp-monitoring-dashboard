#!/usr/bin/env python3
"""
Multi-Environment Database Monitoring Dashboard
Supports: SQL Server, Snowflake, PostgreSQL
Environments: DEV, QA, PROD (configurable)
"""

import os
import sys
import yaml
import json
import argparse
import logging
import math
import subprocess
import webbrowser
from html import escape
from dotenv import load_dotenv
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

load_dotenv()

# Database connectors
try:
    import pyodbc
except ImportError:
    pyodbc = None
    
try:
    import snowflake.connector
except ImportError:
    snowflake = None
    
try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None


class DatabaseMonitor:
    """Base class for database monitoring"""
    
    def __init__(self, config, thresholds):
        self.config = config
        self.thresholds = thresholds
        self.name = config.get('name', 'Unknown')
        self.type = config.get('type', 'unknown')
        
    def collect_metrics(self):
        """Override in subclass"""
        raise NotImplementedError

    def _get_password(self):
        """Resolve a password or a required ${ENV_VAR} reference."""
        password = self.config.get('password', '')
        if not self.config.get('password_is_literal') and password.startswith('${') and password.endswith('}'):
            env_var = password[2:-1]
            value = os.environ.get(env_var)
            if not value:
                raise ValueError(f"Required environment variable {env_var} is not set")
            return value
        return password

    def _error_message(self, error):
        password = self.config.get('password', '')
        if (isinstance(password, str) and not self.config.get('password_is_literal') and
                password.startswith('${') and password.endswith('}')):
            password = os.environ.get(password[2:-1], '')
        message = str(error)
        return message.replace(password, '[REDACTED]') if password else message

    def _validation(self, metrics, connected):
        checks = {
            'checked_at_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'connection': 'Connected' if connected else 'Not connected',
            'core_metrics': 'Passed' if metrics.get('status') == 'SUCCESS' else 'Failed',
        }
        if metrics.get('status') != 'SUCCESS':
            checks['error'] = metrics.get('error', 'Collection did not complete')
        if metrics.get('type') == 'sqlserver' and connected:
            store = metrics.get('query_store', {})
            checks['query_store'] = store.get('status', 'NOT_CHECKED')
            if store.get('reason'):
                checks['query_store_detail'] = store['reason']
        if metrics.get('type') == 'snowflake' and connected:
            for key, label in (('warehouse_metadata_check', 'warehouse_metadata'),
                               ('credit_trend_check', 'credit_trend'),
                               ('clustering', 'clustering'),
                               ('table_storage', 'table_storage'),
                               ('replication_history', 'replication_history'),
                               ('cache_analysis', 'cache_analysis'),
                               ('snowflake_databases', 'snowflake_databases'),
                               ('compute_pools', 'compute_pools'),
                               ('snowpark_services', 'snowpark_services'),
                               ('warehouse_daily_queries', 'warehouse_daily_queries'),
                               ('warehouse_daily_load', 'warehouse_daily_load'),
                               ('warehouse_daily_events', 'warehouse_daily_events')):
                result = metrics.get(key, {})
                checks[label] = result.get('status', 'NOT_CHECKED')
                if result.get('reason'):
                    checks[label + '_detail'] = result['reason']
        metrics['live_validation'] = checks
        return metrics


class SQLServerMonitor(DatabaseMonitor):
    """SQL Server monitoring"""

    def _connect(self):
        def quote(value):
            return '{' + str(value).replace('}', '}}') + '}'

        conn_str = (
            'DRIVER={ODBC Driver 17 for SQL Server};'
            f"SERVER={quote(self.config['server'])};"
            f"DATABASE={quote(self.config['database'])};"
            'APP={Database Monitoring Dashboard};'
        )
        if self.config.get('auth', 'windows') == 'windows':
            conn_str += 'Trusted_Connection=yes;'
        else:
            conn_str += (
                f"UID={quote(self.config['username'])};"
                f"PWD={quote(self._get_password())};"
            )
        if self.config.get('application_intent'):
            conn_str += f"ApplicationIntent={quote(self.config['application_intent'])};"
        if self.config.get('encrypt', False):
            conn_str += 'Encrypt=yes;TrustServerCertificate=no;'
        return pyodbc.connect(conn_str, timeout=self.config.get('connection_timeout', 10))
    
    def collect_metrics(self):
        if not pyodbc:
            return self._validation({'name': self.name, 'type': 'sqlserver',
                    'status': 'ERROR', 'error': 'pyodbc not installed'}, False)
            
        metrics = {
            'name': self.name,
            'type': 'sqlserver',
            'sessions': {},
            'storage': {},
            'performance': {},
            'index_health': [],
            'top_queries': [],
            'blocked_requests': [],
            'query_store': {
                'status': 'NOT_AVAILABLE', 'state': 'UNKNOWN',
                'queries': [], 'trend': []
            }
        }
        
        conn = None
        cursor = None
        try:
            conn = self._connect()
            cursor = conn.cursor()
            
            # Sessions
            cursor.execute("""
                SELECT 
                    COUNT(DISTINCT s.session_id) as total,
                    SUM(CASE WHEN s.status = 'running' THEN 1 ELSE 0 END) as running,
                    SUM(CASE WHEN s.status = 'sleeping' THEN 1 ELSE 0 END) as sleeping,
                    SUM(CASE WHEN r.blocking_session_id > 0 THEN 1 ELSE 0 END) as blocked
                FROM sys.dm_exec_sessions s
                LEFT JOIN sys.dm_exec_requests r ON s.session_id = r.session_id
                WHERE s.is_user_process = 1
                  AND (s.program_name IS NULL OR s.program_name NOT IN
                       ('Database Monitoring Dashboard', 'MCP Monitoring Dashboard'))
            """)
            row = cursor.fetchone()
            metrics['sessions'] = {
                'total': row[0] or 0,
                'running': row[1] or 0,
                'sleeping': row[2] or 0,
                'blocked': row[3] or 0
            }
            
            # Storage
            cursor.execute("""
                SELECT 
                    SUM(size * 8.0 / 1024) as size_mb,
                    SUM(FILEPROPERTY(name, 'SpaceUsed') * 8.0 / 1024) as used_mb,
                    SUM(CASE WHEN FILEPROPERTY(name, 'SpaceUsed') IS NULL THEN 1 ELSE 0 END) as unknown_files
                FROM sys.database_files
                WHERE type_desc = 'ROWS'
            """)
            row = cursor.fetchone()
            if row and row[0] is not None and row[1] is not None and row[2] == 0:
                metrics['storage'] = {
                    'total_mb': round(row[0], 2),
                    'used_mb': round(row[1], 2),
                    'free_mb': round(row[0] - row[1], 2),
                    'used_percent': round((row[1] / row[0]) * 100, 1) if row[0] > 0 else 0
                }
            else:
                raise ValueError("Could not retrieve data file storage usage")
            
            # Performance counters
            cursor.execute("""
                SELECT counter_name, cntr_value
                FROM sys.dm_os_performance_counters
                WHERE (object_name LIKE '%SQL Statistics%' 
                   AND counter_name IN ('Batch Requests/sec', 'SQL Compilations/sec'))
                   OR (object_name LIKE '%Buffer Manager%' 
                   AND counter_name IN ('Page life expectancy', 'Buffer cache hit ratio'))
            """)
            for row in cursor.fetchall():
                key = row[0].replace(' ', '_').replace('/', '_').lower()
                metrics['performance'][key] = row[1]
            
            # Top 10 queries by CPU
            cursor.execute("""
                SELECT TOP 10
                    SUBSTRING(qt.text, (qs.statement_start_offset/2)+1,
                        ((CASE qs.statement_end_offset
                            WHEN -1 THEN DATALENGTH(qt.text)
                            ELSE qs.statement_end_offset
                        END - qs.statement_start_offset)/2) + 1) AS query_text,
                    qs.execution_count,
                    qs.total_worker_time / 1000 AS total_cpu_ms,
                    qs.total_elapsed_time / 1000 AS total_elapsed_ms,
                    qs.total_logical_reads
                FROM sys.dm_exec_query_stats qs
                CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) qt
                WHERE qt.dbid = DB_ID()
                ORDER BY qs.total_worker_time DESC
            """)
            for row in cursor.fetchall():
                if row[0]:
                    query_text = row[0].strip()[:100]
                    metrics['top_queries'].append({
                        'query': query_text + '...' if len(row[0]) > 100 else query_text,
                        'executions': row[1],
                        'cpu_ms': row[2],
                        'elapsed_ms': row[3],
                        'logical_reads': row[4]
                    })

            cursor.execute("""
                SELECT TOP 10 session_id, blocking_session_id, wait_type,
                    wait_time, total_elapsed_time
                FROM sys.dm_exec_requests
                WHERE database_id = DB_ID() AND blocking_session_id > 0
                ORDER BY wait_time DESC
            """)
            for row in cursor.fetchall():
                metrics['blocked_requests'].append({
                    'session_id': row[0], 'blocking_session_id': row[1],
                    'wait_type': row[2], 'wait_ms': row[3], 'elapsed_ms': row[4]
                })

            self._collect_query_store(cursor, metrics['query_store'])
            
            metrics['status'] = 'SUCCESS'
            
        except Exception as e:
            metrics['status'] = 'ERROR'
            metrics['error'] = self._error_message(e)
            logging.error("SQL Server %s: %s", self.name, metrics['error'])
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                conn.close()
        
        return self._validation(metrics, conn is not None)

    def _collect_query_store(self, cursor, result):
        try:
            cursor.execute("""
                SELECT desired_state_desc, actual_state_desc, readonly_reason
                FROM sys.database_query_store_options
            """)
            state = cursor.fetchone()
            if not state:
                result.update(status='NOT_AVAILABLE',
                              reason='Query Store state could not be read.')
                return
            result['state'] = state[1] or state[0] or 'UNKNOWN'
            if result['state'] == 'OFF':
                result.update(status='DISABLED',
                              reason='Enable Query Store in this database to collect query history.')
                return
            if result['state'] not in ('READ_WRITE', 'READ_ONLY'):
                result.update(status='NOT_AVAILABLE',
                              reason=f"Query Store is in {result['state']} state.")
                return
            if state[2]:
                result['readonly_reason'] = state[2]

            cursor.execute("""
                SELECT TOP 10 q.query_id, p.plan_id, LEFT(qt.query_sql_text, 300),
                    SUM(rs.count_executions),
                    SUM(rs.avg_duration * rs.count_executions) /
                        NULLIF(SUM(rs.count_executions), 0) / 1000.0,
                    MAX(rs.max_duration) / 1000.0,
                    SUM(rs.avg_cpu_time * rs.count_executions) /
                        NULLIF(SUM(rs.count_executions), 0) / 1000.0,
                    SUM(rs.avg_logical_io_reads * rs.count_executions) /
                        NULLIF(SUM(rs.count_executions), 0)
                FROM sys.query_store_runtime_stats rs
                JOIN sys.query_store_plan p ON p.plan_id = rs.plan_id
                JOIN sys.query_store_query q ON q.query_id = p.query_id
                JOIN sys.query_store_query_text qt ON qt.query_text_id = q.query_text_id
                JOIN sys.query_store_runtime_stats_interval i
                    ON i.runtime_stats_interval_id = rs.runtime_stats_interval_id
                WHERE i.start_time >= DATEADD(HOUR, -24, SYSUTCDATETIME())
                GROUP BY q.query_id, p.plan_id, qt.query_sql_text
                ORDER BY SUM(rs.avg_duration * rs.count_executions) DESC
            """)
            result['queries'] = [{
                'query_id': row[0], 'plan_id': row[1], 'query': row[2],
                'executions_24h': row[3], 'avg_duration_ms': round(row[4], 2) if row[4] is not None else None,
                'max_duration_ms': round(row[5], 2) if row[5] is not None else None,
                'avg_cpu_ms': round(row[6], 2) if row[6] is not None else None,
                'avg_logical_reads': round(row[7], 2) if row[7] is not None else None
            } for row in cursor.fetchall()]

            cursor.execute("""
                SELECT DATEADD(HOUR, DATEDIFF(HOUR, 0, CONVERT(datetime2, i.start_time)), 0),
                    SUM(rs.count_executions),
                    SUM(rs.avg_duration * rs.count_executions) /
                        NULLIF(SUM(rs.count_executions), 0) / 1000.0,
                    SUM(rs.avg_cpu_time * rs.count_executions) /
                        NULLIF(SUM(rs.count_executions), 0) / 1000.0
                FROM sys.query_store_runtime_stats rs
                JOIN sys.query_store_runtime_stats_interval i
                    ON i.runtime_stats_interval_id = rs.runtime_stats_interval_id
                WHERE i.start_time >= DATEADD(HOUR, -24, SYSUTCDATETIME())
                GROUP BY DATEADD(HOUR, DATEDIFF(HOUR, 0, CONVERT(datetime2, i.start_time)), 0)
                ORDER BY 1
            """)
            result['trend'] = [{
                'hour': str(row[0]), 'executions': row[1],
                'avg_duration_ms': round(row[2], 2) if row[2] is not None else None,
                'avg_cpu_ms': round(row[3], 2) if row[3] is not None else None
            } for row in cursor.fetchall()]
            result['status'] = 'SUCCESS'
        except Exception as error:
            result.update(status='NOT_AVAILABLE', reason=self._error_message(error))
            logging.warning("SQL Server Query Store %s: %s", self.name, result['reason'])
    
    def collect_discovered_databases(self):
        """Discover user databases and collect each one independently."""
        error = {'name': self.name, 'type': 'sqlserver', 'status': 'ERROR'}
        if not pyodbc:
            logging.error("SQL Server discovery %s: pyodbc not installed or ODBC runtime unavailable", self.name)
            return [{**error, 'error': 'pyodbc not installed'}]
        conn = None
        cursor = None
        try:
            conn = self._connect()
            cursor = conn.cursor()
            cursor.execute("SELECT HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW ANY DATABASE')")
            if cursor.fetchone()[0] != 1:
                raise ValueError("VIEW ANY DATABASE permission is required for complete discovery")
            cursor.execute("""
                SELECT name, state_desc, HAS_DBACCESS(name)
                FROM sys.databases
                WHERE database_id > 4
                ORDER BY name
            """)
            databases = cursor.fetchall()
            if not databases:
                raise ValueError("No user databases found")
        except Exception as e:
            message = self._error_message(e)
            logging.error("SQL Server discovery %s: %s", self.name, message)
            return [{**error, 'error': message}]
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                conn.close()

        results = []
        for name, state, accessible in databases:
            db_name = f'{self.name} / {name}'
            if state != 'ONLINE' or accessible != 1:
                message = f"Database {name} is {state}" if state != 'ONLINE' else f"No access to database {name}"
                logging.error("SQL Server %s: %s", self.name, message)
                results.append({**error, 'name': db_name, 'error': message})
                continue
            db_config = {**self.config, 'name': db_name, 'database': name}
            results.append(SQLServerMonitor(db_config, self.thresholds).collect_metrics())
        return results


class SnowflakeMonitor(DatabaseMonitor):
    """Snowflake monitoring"""

    def _optional_rows(self, cursor, metrics, key, query, fields):
        try:
            cursor.execute(query)
            metrics[key] = {'status': 'SUCCESS', 'rows': [
                {field: str(value) if isinstance(value, datetime) else value
                 for field, value in zip(fields, row)}
                for row in cursor.fetchall()
            ]}
        except Exception as error:
            message = self._error_message(error)
            metrics[key] = {'status': 'NOT_AVAILABLE', 'reason': message}
            logging.warning("Snowflake %s %s: %s", key, self.name, message)

    def _optional_show(self, cursor, metrics, key, query, fields):
        try:
            cursor.execute(query)
            columns = {column[0].lower(): index for index, column in enumerate(cursor.description)}
            missing = [field for field in fields if field not in columns]
            if missing:
                raise ValueError(f"{query} did not return columns: {', '.join(missing)}")
            metrics[key] = {'status': 'SUCCESS', 'scope': 'Objects visible to the current role',
                            'rows': [{field: row[columns[field]] for field in fields}
                                     for row in cursor.fetchall()]}
        except Exception as error:
            message = self._error_message(error)
            metrics[key] = {'status': 'NOT_AVAILABLE', 'reason': message}
            logging.warning("Snowflake %s %s: %s", key, self.name, message)

    def _collect_extended_diagnostics(self, cursor, metrics):
        self._optional_rows(cursor, metrics, 'table_storage', """
            SELECT TABLE_CATALOG, TABLE_SCHEMA, TABLE_NAME, IS_TRANSIENT, DELETED,
                ACTIVE_BYTES, TIME_TRAVEL_BYTES, FAILSAFE_BYTES, RETAINED_FOR_CLONE_BYTES,
                (TIME_TRAVEL_BYTES + FAILSAFE_BYTES + RETAINED_FOR_CLONE_BYTES) /
                    NULLIF(ACTIVE_BYTES, 0)
            FROM SNOWFLAKE.ACCOUNT_USAGE.TABLE_STORAGE_METRICS
            ORDER BY ACTIVE_BYTES + TIME_TRAVEL_BYTES + FAILSAFE_BYTES + RETAINED_FOR_CLONE_BYTES DESC
            LIMIT 30
        """, ('database', 'schema', 'table', 'transient', 'deleted', 'active_bytes',
              'time_travel_bytes', 'failsafe_bytes', 'retained_for_clone_bytes',
              'retained_to_active_ratio'))
        self._optional_rows(cursor, metrics, 'replication_history', """
            SELECT REPLICATION_GROUP_NAME, PHASE_NAME, START_TIME, END_TIME,
                JOB_UUID, PRIMARY_SNAPSHOT_TIMESTAMP, TO_JSON(ERROR)
            FROM SNOWFLAKE.ACCOUNT_USAGE.REPLICATION_GROUP_REFRESH_HISTORY
            WHERE START_TIME >= DATEADD(DAY, -7, CURRENT_TIMESTAMP())
            ORDER BY START_TIME DESC LIMIT 50
        """, ('group', 'phase', 'start_time', 'end_time', 'job_id', 'snapshot_time', 'error'))
        self._optional_rows(cursor, metrics, 'cache_analysis', """
            SELECT WAREHOUSE_NAME, COUNT(*), SUM(BYTES_SCANNED),
                SUM(BYTES_SCANNED * PERCENTAGE_SCANNED_FROM_CACHE) /
                    NULLIF(SUM(BYTES_SCANNED), 0) * 100
            FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
            WHERE START_TIME >= DATEADD(HOUR, -24, CURRENT_TIMESTAMP())
                AND WAREHOUSE_NAME IS NOT NULL AND BYTES_SCANNED > 0
                AND PERCENTAGE_SCANNED_FROM_CACHE IS NOT NULL
            GROUP BY WAREHOUSE_NAME ORDER BY SUM(BYTES_SCANNED) DESC LIMIT 20
        """, ('warehouse', 'queries_scanning_data', 'bytes_scanned', 'weighted_local_cache_percent'))
        self._optional_show(cursor, metrics, 'compute_pools', 'SHOW COMPUTE POOLS LIMIT 100',
                            ('name', 'state', 'min_nodes', 'max_nodes', 'active_nodes',
                             'idle_nodes', 'target_nodes', 'instance_family'))
        self._optional_show(cursor, metrics, 'snowpark_services', 'SHOW SERVICES IN ACCOUNT LIMIT 100',
                            ('name', 'status', 'database_name', 'schema_name', 'compute_pool',
                             'current_instances', 'target_instances'))

    def _collect_warehouse_daily(self, cursor, metrics):
        self._optional_rows(cursor, metrics, 'warehouse_daily_queries', """
            SELECT WAREHOUSE_NAME,
                TO_VARCHAR(DATE_TRUNC('DAY', CONVERT_TIMEZONE('UTC', START_TIME)), 'YYYY-MM-DD'),
                COUNT(*), SUM(BYTES_SCANNED),
                COUNT(CASE WHEN BYTES_SCANNED > 0 AND PERCENTAGE_SCANNED_FROM_CACHE IS NOT NULL THEN 1 END),
                SUM(CASE WHEN BYTES_SCANNED > 0 AND PERCENTAGE_SCANNED_FROM_CACHE IS NOT NULL
                    THEN BYTES_SCANNED * PERCENTAGE_SCANNED_FROM_CACHE END) /
                NULLIF(SUM(CASE WHEN BYTES_SCANNED > 0 AND PERCENTAGE_SCANNED_FROM_CACHE IS NOT NULL
                    THEN BYTES_SCANNED END), 0) * 100,
                SUM(BYTES_SPILLED_TO_LOCAL_STORAGE) / POWER(1024, 3),
                SUM(BYTES_SPILLED_TO_REMOTE_STORAGE) / POWER(1024, 3),
                SUM(QUEUED_OVERLOAD_TIME) / 1000.0,
                SUM(QUEUED_PROVISIONING_TIME) / 1000.0
            FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
            WHERE START_TIME >= DATEADD(DAY, -7, CURRENT_TIMESTAMP())
              AND WAREHOUSE_NAME IS NOT NULL
            GROUP BY 1, 2 ORDER BY 1, 2
        """, ('warehouse', 'day_utc', 'queries', 'bytes_scanned', 'cache_sample_queries',
              'ssd_cache_percent', 'local_spill_gib', 'remote_spill_gib',
              'overload_queue_seconds', 'provisioning_queue_seconds'))
        self._optional_rows(cursor, metrics, 'warehouse_daily_load', """
            SELECT WAREHOUSE_NAME,
                TO_VARCHAR(DATE_TRUNC('DAY', CONVERT_TIMEZONE('UTC', START_TIME)), 'YYYY-MM-DD'),
                COUNT(*), AVG(AVG_RUNNING), MAX(AVG_RUNNING), AVG(AVG_QUEUED_LOAD),
                MAX(AVG_QUEUED_LOAD), AVG(AVG_QUEUED_PROVISIONING), AVG(AVG_BLOCKED)
            FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_LOAD_HISTORY
            WHERE START_TIME >= DATEADD(DAY, -7, CURRENT_TIMESTAMP())
              AND WAREHOUSE_NAME IS NOT NULL
            GROUP BY 1, 2 ORDER BY 1, 2
        """, ('warehouse', 'day_utc', 'observed_intervals', 'avg_running',
              'max_interval_avg_running', 'avg_overload_queue', 'max_interval_avg_overload_queue',
              'avg_provisioning_queue', 'avg_blocked'))
        self._optional_rows(cursor, metrics, 'warehouse_daily_events', """
            SELECT WAREHOUSE_NAME,
                TO_VARCHAR(DATE_TRUNC('DAY', CONVERT_TIMEZONE('UTC', TIMESTAMP)), 'YYYY-MM-DD'),
                COUNT(CASE WHEN EVENT_NAME = 'SUSPEND_WAREHOUSE' AND EVENT_STATE = 'STARTED' THEN 1 END),
                COUNT(CASE WHEN EVENT_NAME = 'RESUME_WAREHOUSE' AND EVENT_STATE = 'STARTED' THEN 1 END),
                COUNT(CASE WHEN EVENT_NAME = 'SPINUP_CLUSTER' AND EVENT_STATE = 'STARTED' THEN 1 END),
                COUNT(CASE WHEN EVENT_NAME = 'SPINDOWN_CLUSTER' AND EVENT_STATE = 'STARTED' THEN 1 END),
                MIN(CASE WHEN EVENT_NAME = 'WAREHOUSE_CONSISTENT' AND EVENT_STATE = 'COMPLETED'
                         THEN TRY_TO_NUMBER(CLUSTER_COUNT) END),
                MAX(CASE WHEN EVENT_NAME = 'WAREHOUSE_CONSISTENT' AND EVENT_STATE = 'COMPLETED'
                         THEN TRY_TO_NUMBER(CLUSTER_COUNT) END)
            FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_EVENTS_HISTORY
            WHERE TIMESTAMP >= DATEADD(DAY, -7, CURRENT_TIMESTAMP())
              AND WAREHOUSE_NAME IS NOT NULL
            GROUP BY 1, 2 ORDER BY 1, 2
        """, ('warehouse', 'day_utc', 'suspend_events', 'resume_events',
              'cluster_spinups', 'cluster_spindowns', 'min_observed_clusters',
              'max_observed_clusters'))
    
    def collect_metrics(self):
        if not snowflake:
            return self._validation({'name': self.name, 'type': 'snowflake',
                    'status': 'ERROR', 'error': 'snowflake-connector-python not installed'}, False)
            
        metrics = {
            'name': self.name,
            'type': 'snowflake',
            'warehouses': [],
            'credits': {},
            'storage': [],
            'queries': {},
            'spill': {},
            'expensive_queries': [],
            'activity_trend': [],
            'credit_trend': [],
            'clustering': {'status': 'NOT_AVAILABLE', 'tables': []}
        }
        
        conn = None
        cursor = None
        try:
            # Get password from environment variable
            password = self._get_password()
            
            connection_options = {}
            if self.config.get('production_timeouts'):
                connection_options = {'login_timeout': 30, 'network_timeout': 60,
                                      'socket_timeout': 30,
                                      'session_parameters': {'STATEMENT_TIMEOUT_IN_SECONDS': 120}}
            conn = snowflake.connector.connect(
                user=self.config['user'],
                password=password,
                account=self.config['account'],
                warehouse=self.config.get('warehouse'),
                database=self.config.get('database'),
                schema=self.config.get('schema', 'PUBLIC'),
                role=self.config.get('role'),
                **connection_options
            )
            cursor = conn.cursor()
            
            warehouse_stats = {}
            cursor.execute("""
                SELECT warehouse_name, COUNT(*) as query_count,
                    AVG(execution_time) / 1000 as avg_execution_sec,
                    MAX(execution_time) / 1000 as max_execution_sec,
                    SUM(queued_overload_time) / 1000 as queued_overload_sec
                FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
                WHERE start_time >= DATEADD(HOUR, -24, CURRENT_TIMESTAMP())
                AND warehouse_name IS NOT NULL
                GROUP BY warehouse_name
                ORDER BY query_count DESC
                LIMIT 20
            """)
            for row in cursor.fetchall():
                warehouse_stats[row[0]] = {
                    'queries_24h': row[1],
                    'avg_execution_sec_24h': round(row[2], 2) if row[2] else 0,
                    'max_execution_sec_24h': round(row[3], 2) if row[3] else 0,
                    'queued_overload_sec_24h': round(row[4], 2) if row[4] else 0
                }

            try:
                cursor.execute("SHOW WAREHOUSES")
                columns = {column[0].lower(): index for index, column in enumerate(cursor.description)}
                fields = ('name', 'size', 'type', 'min_cluster_count', 'max_cluster_count',
                          'scaling_policy', 'auto_suspend', 'auto_resume', 'owner')
                missing = [field for field in fields if field not in columns]
                if missing:
                    raise ValueError('SHOW WAREHOUSES did not return columns: ' + ', '.join(missing))
                for values in cursor.fetchall():
                    row = {field: values[columns[field]] for field in fields}
                    metrics['warehouses'].append({
                        'name': row['name'], 'size': row['size'], 'type': row['type'],
                        'min_cluster_count': row['min_cluster_count'],
                        'max_cluster_count': row['max_cluster_count'],
                        'scaling_policy': row['scaling_policy'],
                        'auto_suspend_seconds': row['auto_suspend'],
                        'auto_resume': row['auto_resume'], 'owner': row['owner'],
                        **warehouse_stats.pop(row['name'], {})
                    })
                metrics['warehouse_metadata_check'] = {'status': 'SUCCESS',
                    'scope': 'Warehouses visible to the current role'}
            except Exception as error:
                metrics['warehouse_metadata_check'] = {
                    'status': 'NOT_AVAILABLE', 'reason': self._error_message(error)}
                logging.warning("Snowflake warehouse details %s: %s",
                                self.name, self._error_message(error))

            for name, details in warehouse_stats.items():
                metrics['warehouses'].append({'name': name, **details})
            
            # Credit consumption
            cursor.execute("""
                SELECT 
                    warehouse_name,
                    SUM(credits_used) as total_credits
                FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY
                WHERE start_time >= DATEADD(DAY, -1, CURRENT_TIMESTAMP())
                GROUP BY warehouse_name
                ORDER BY total_credits DESC
            """)
            for row in cursor.fetchall():
                metrics['credits'][row[0]] = float(round(row[1], 4))
            for warehouse in metrics['warehouses']:
                warehouse['credits_24h'] = metrics['credits'].get(warehouse['name'], 0)

            try:
                cursor.execute("""
                    SELECT TO_VARCHAR(DATE_TRUNC('HOUR', start_time), 'YYYY-MM-DD HH24:MI'),
                        SUM(credits_used)
                    FROM SNOWFLAKE.ACCOUNT_USAGE.WAREHOUSE_METERING_HISTORY
                    WHERE start_time >= DATEADD(HOUR, -24, CURRENT_TIMESTAMP())
                    GROUP BY 1
                    ORDER BY 1
                """)
                metrics['credit_trend'] = [
                    {'hour': row[0], 'credits': float(row[1] or 0)}
                    for row in cursor.fetchall()
                ]
                metrics['credit_trend_check'] = {'status': 'SUCCESS'}
            except Exception as error:
                metrics['credit_trend_check'] = {
                    'status': 'NOT_AVAILABLE', 'reason': self._error_message(error)}
                logging.warning("Snowflake credit trend %s: %s",
                                self.name, self._error_message(error))
            
            # Storage usage
            cursor.execute("""
                SELECT 
                    database_name,
                    AVG(average_database_bytes) / (1024*1024*1024) as db_gb
                FROM SNOWFLAKE.ACCOUNT_USAGE.DATABASE_STORAGE_USAGE_HISTORY
                WHERE usage_date >= DATEADD(DAY, -1, CURRENT_DATE())
                GROUP BY database_name
                HAVING db_gb > 0
                ORDER BY db_gb DESC
                LIMIT 5
            """)
            for row in cursor.fetchall():
                metrics['storage'].append({
                    'database': row[0],
                    'size_gb': round(row[1], 2)
                })

            try:
                cursor.execute("SELECT CURRENT_DATABASE()")
                current_database = cursor.fetchone()
                if not current_database or not current_database[0]:
                    raise ValueError('No current database; configure a Snowflake database to inspect table clustering. '
                                     'Warehouse sizing and cluster configuration do not require a current database.')
                cursor.execute("""
                    SELECT t.table_catalog, t.table_schema, t.table_name,
                        t.clustering_key, t.row_count, t.bytes,
                        COALESCE(c.credits_7d, 0), COALESCE(c.bytes_reclustered_7d, 0)
                    FROM SNOWFLAKE.ACCOUNT_USAGE.TABLES t
                    LEFT JOIN (
                        SELECT database_name, schema_name, table_name,
                            SUM(credits_used) AS credits_7d,
                            SUM(num_bytes_reclustered) AS bytes_reclustered_7d
                        FROM SNOWFLAKE.ACCOUNT_USAGE.AUTOMATIC_CLUSTERING_HISTORY
                        WHERE start_time >= DATEADD(DAY, -7, CURRENT_TIMESTAMP())
                        GROUP BY database_name, schema_name, table_name
                    ) c ON c.database_name = t.table_catalog
                       AND c.schema_name = t.table_schema AND c.table_name = t.table_name
                    WHERE t.deleted IS NULL AND t.table_catalog = CURRENT_DATABASE()
                    ORDER BY t.bytes DESC
                    LIMIT 20
                """)
                metrics['clustering'] = {
                    'status': 'SUCCESS',
                    'lookback_days': 7,
                    'tables': [{
                        'database': row[0], 'schema': row[1], 'table': row[2],
                        'clustering_key': row[3] or 'None',
                        'rows': row[4], 'size_gb': round(row[5] / (1024 ** 3), 2) if row[5] else 0,
                        'automatic_clustering_credits_7d': round(float(row[6] or 0), 4),
                        'bytes_reclustered_7d': row[7] or 0
                    } for row in cursor.fetchall()]
                }
            except Exception as error:
                metrics['clustering'] = {
                    'status': 'NOT_AVAILABLE', 'tables': [],
                    'reason': self._error_message(error)
                }
                logging.warning("Snowflake clustering metrics %s: %s",
                                self.name, metrics['clustering']['reason'])
            
            # Active queries
            cursor.execute("""
                SELECT COUNT(*) 
                FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
                WHERE start_time >= DATEADD(MINUTE, -5, CURRENT_TIMESTAMP())
                AND execution_status = 'RUNNING'
            """)
            metrics['queries']['active'] = cursor.fetchone()[0]
            
            # Query spill
            cursor.execute("""
                SELECT 
                    COUNT(*) as queries_with_spill,
                    SUM(BYTES_SPILLED_TO_LOCAL_STORAGE) / (1024*1024*1024) as local_gb,
                    SUM(BYTES_SPILLED_TO_REMOTE_STORAGE) / (1024*1024*1024) as remote_gb
                FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
                WHERE start_time >= DATEADD(HOUR, -1, CURRENT_TIMESTAMP())
                AND (BYTES_SPILLED_TO_LOCAL_STORAGE > 0 OR BYTES_SPILLED_TO_REMOTE_STORAGE > 0)
            """)
            row = cursor.fetchone()
            if row and row[0]:
                metrics['spill'] = {
                    'queries_with_spill': row[0],
                    'local_gb': round(row[1] or 0, 3),
                    'remote_gb': round(row[2] or 0, 3)
                }
            else:
                metrics['spill'] = {'queries_with_spill': 0, 'local_gb': 0, 'remote_gb': 0}

            cursor.execute("""
                SELECT query_id, warehouse_name, database_name, execution_status,
                    LEFT(query_text, 300), execution_time, compilation_time,
                    queued_overload_time, bytes_scanned, partitions_scanned, partitions_total,
                    bytes_spilled_to_local_storage, bytes_spilled_to_remote_storage
                FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
                WHERE start_time >= DATEADD(HOUR, -24, CURRENT_TIMESTAMP())
                AND execution_status <> 'RUNNING'
                ORDER BY execution_time DESC
                LIMIT 10
            """)
            for row in cursor.fetchall():
                metrics['expensive_queries'].append({
                    'query_id': row[0], 'warehouse': row[1], 'database': row[2],
                    'status': row[3], 'query': row[4],
                    'execution_ms': row[5], 'compilation_ms': row[6],
                    'queue_overload_ms': row[7], 'bytes_scanned': row[8],
                    'partitions_scanned': row[9], 'partitions_total': row[10],
                    'local_spill_bytes': row[11], 'remote_spill_bytes': row[12]
                })

            cursor.execute("""
                SELECT TO_VARCHAR(DATE_TRUNC('HOUR', start_time), 'YYYY-MM-DD HH24:MI'),
                    COUNT(*), AVG(execution_time) / 1000,
                    AVG(queued_overload_time) / 1000,
                    SUM(bytes_spilled_to_local_storage) / (1024 * 1024 * 1024),
                    SUM(bytes_spilled_to_remote_storage) / (1024 * 1024 * 1024)
                FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
                WHERE start_time >= DATEADD(HOUR, -24, CURRENT_TIMESTAMP())
                AND warehouse_name IS NOT NULL AND execution_status <> 'RUNNING'
                GROUP BY 1
                ORDER BY 1
            """)
            metrics['activity_trend'] = [{
                'hour': row[0], 'queries': row[1],
                'avg_execution_sec': round(row[2], 2) if row[2] else 0,
                'avg_queue_sec': round(row[3] or 0, 2),
                'local_spill_gb': round(row[4] or 0, 3),
                'remote_spill_gb': round(row[5] or 0, 3)
            } for row in cursor.fetchall()]

            self._collect_extended_diagnostics(cursor, metrics)
            self._collect_warehouse_daily(cursor, metrics)
            self._optional_show(cursor, metrics, 'snowflake_databases', 'SHOW DATABASES',
                                ('name', 'kind', 'is_current'))
            
            metrics['status'] = 'SUCCESS'
            
        except Exception as e:
            metrics['status'] = 'ERROR'
            metrics['error'] = self._error_message(e)
            logging.error("Snowflake %s: %s", self.name, metrics['error'])
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                conn.close()
        
        return self._validation(metrics, conn is not None)


class PostgreSQLMonitor(DatabaseMonitor):
    """PostgreSQL monitoring"""
    
    def collect_metrics(self):
        if not psycopg2:
            return self._validation({'name': self.name, 'type': 'postgresql',
                    'status': 'ERROR', 'error': 'psycopg2 not installed'}, False)
            
        metrics = {
            'name': self.name,
            'type': 'postgresql',
            'connections': {},
            'databases': [],
            'cache_hit_ratio': None,
            'long_queries': [],
            'replication': {}
        }
        
        conn = None
        cursor = None
        try:
            password = self._get_password()
            
            conn = psycopg2.connect(
                host=self.config['host'],
                port=self.config.get('port', 5432),
                database=self.config['database'],
                user=self.config['user'],
                password=password,
                sslmode=self.config.get('sslmode', 'prefer'),
                connect_timeout=10
            )
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            
            # Connections
            cursor.execute("""
                SELECT 
                    (SELECT setting::int FROM pg_settings WHERE name = 'max_connections') as max_conn,
                    COUNT(*) as current_conn,
                    COUNT(*) FILTER (WHERE state = 'active') as active_conn,
                    COUNT(*) FILTER (WHERE state = 'idle') as idle_conn,
                    COUNT(*) FILTER (WHERE wait_event_type IS NOT NULL) as waiting_conn
                FROM pg_stat_activity
                WHERE pid != pg_backend_pid()
            """)
            row = cursor.fetchone()
            metrics['connections'] = {
                'max': row['max_conn'],
                'current': row['current_conn'],
                'active': row['active_conn'],
                'idle': row['idle_conn'],
                'waiting': row['waiting_conn'],
                'usage_pct': round((row['current_conn'] / row['max_conn']) * 100, 1)
            }
            
            # Cache hit ratio
            cursor.execute("""
                SELECT 
                    datname,
                    ROUND((blks_hit::numeric / NULLIF(blks_hit + blks_read, 0)) * 100, 2) as hit_ratio,
                    pg_size_pretty(pg_database_size(datname)) as size
                FROM pg_stat_database
                WHERE datname = current_database()
            """)
            row = cursor.fetchone()
            if row:
                metrics['cache_hit_ratio'] = (float(row['hit_ratio'])
                                              if row['hit_ratio'] is not None else None)
                metrics['database_size'] = row['size']
            
            # Long running queries
            cursor.execute("""
                SELECT 
                    pid,
                    EXTRACT(EPOCH FROM (now() - query_start))::int as duration_sec,
                    state,
                    wait_event_type, wait_event, pg_blocking_pids(pid) as blocking_pids,
                    LEFT(query, 100) as query_preview
                FROM pg_stat_activity
                WHERE state != 'idle'
                  AND datname = current_database()
                  AND query_start < now() - (%s * interval '1 second')
                  AND pid != pg_backend_pid()
                ORDER BY duration_sec DESC
                LIMIT 10
            """, (self.thresholds.get('long_query_warning_sec', 300),))
            for row in cursor.fetchall():
                metrics['long_queries'].append({
                    'pid': row['pid'],
                    'duration_sec': row['duration_sec'],
                    'state': row['state'],
                    'wait_event_type': row['wait_event_type'],
                    'wait_event': row['wait_event'],
                    'blocking_pids': row['blocking_pids'],
                    'query': row['query_preview']
                })
            
            # Replication lag (if replica)
            if self.config.get('read_only', False):
                cursor.execute("""
                    SELECT EXTRACT(EPOCH FROM (now() - pg_last_xact_replay_timestamp()))::int as lag_sec
                """)
                row = cursor.fetchone()
                if row and row['lag_sec'] is not None:
                    metrics['replication']['lag_seconds'] = row['lag_sec']
            
            metrics['status'] = 'SUCCESS'
            
        except Exception as e:
            metrics['status'] = 'ERROR'
            metrics['error'] = self._error_message(e)
            logging.error("PostgreSQL %s: %s", self.name, metrics['error'])
        finally:
            if cursor is not None:
                cursor.close()
            if conn is not None:
                conn.close()
        
        return self._validation(metrics, conn is not None)


class ContainerMonitor(DatabaseMonitor):
    """Read container status using the local Docker or Kubernetes context."""

    def collect_metrics(self):
        kind = self.config['type']
        metrics = {'name': self.name, 'type': kind, 'status': 'ERROR'}
        try:
            if kind == 'docker':
                command = ['docker', 'ps', '-a', '--format', '{{json .}}']
            else:
                command = ['kubectl', 'get', 'pods', '--all-namespaces', '-o', 'json',
                           '--request-timeout=15s']
            result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=True)
            if kind == 'docker':
                rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
                metrics['containers'] = [{
                    'name': row.get('Names'), 'image': row.get('Image'),
                    'state': row.get('State'), 'status': row.get('Status')
                } for row in rows]
            else:
                data = json.loads(result.stdout)
                metrics['pods'] = [{
                    'namespace': pod.get('metadata', {}).get('namespace'),
                    'name': pod.get('metadata', {}).get('name'),
                    'phase': pod.get('status', {}).get('phase'),
                    'containers': [{
                        'name': item.get('name'), 'ready': item.get('ready'),
                        'restart_count': item.get('restartCount'),
                        'waiting_reason': item.get('state', {}).get('waiting', {}).get('reason')
                    } for item in pod.get('status', {}).get('containerStatuses', [])]
                } for pod in data['items']]
            metrics['status'] = 'SUCCESS'
            try:
                if kind == 'docker':
                    resource_command = ['docker', 'stats', '--all', '--no-stream', '--format', '{{json .}}']
                else:
                    resource_command = ['kubectl', 'top', 'pods', '--all-namespaces', '--no-headers',
                                        '--request-timeout=15s']
                usage = subprocess.run(resource_command, capture_output=True, text=True, timeout=30, check=True)
                if kind == 'docker':
                    metrics['resources'] = {'status': 'SUCCESS', 'rows': [{
                        'name': row.get('Name'), 'cpu': row.get('CPUPerc'),
                        'memory': row.get('MemUsage'), 'memory_percent': row.get('MemPerc')
                    } for row in (json.loads(line) for line in usage.stdout.splitlines() if line.strip())]}
                else:
                    rows = [line.split() for line in usage.stdout.splitlines() if line.strip()]
                    if any(len(row) < 4 for row in rows):
                        raise ValueError('Unexpected kubectl top output')
                    metrics['resources'] = {'status': 'SUCCESS', 'rows': [
                        {'namespace': row[0], 'pod': row[1], 'cpu': row[2], 'memory': row[3]}
                        for row in rows]}
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
                metrics['resources'] = {'status': 'NOT_AVAILABLE',
                                        'reason': detail.strip() if detail else str(error)}
                logging.warning("%s resource usage %s: %s", kind, self.name, metrics['resources']['reason'])
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
            metrics['error'] = self._error_message(detail.strip() if detail else str(error))
            logging.error("%s %s: %s", kind, self.name, metrics['error'])
        return metrics


class NSLookupMonitor(DatabaseMonitor):
    """DNS lookup monitoring for Always On Availability Groups and other endpoints"""
    
    def collect_metrics(self):
        import socket
        import subprocess
        import platform
        from datetime import datetime
        
        metrics = {
            'name': self.name,
            'type': 'nslookup',
            'hostname': self.config.get('hostname', ''),
            'ip_addresses': [],
            'dns_status': 'UNKNOWN',
            'resolution_time_ms': 0,
            'last_check': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'previous_ip': self.config.get('expected_ip', None),
            'ip_changed': False
        }
        
        try:
            hostname = self.config['hostname']
            start_time = datetime.now()
            
            # Method 1: Python socket resolution (fast)
            try:
                ip_addresses = socket.getaddrinfo(hostname, None)
                unique_ips = list(set([addr[4][0] for addr in ip_addresses]))
                metrics['ip_addresses'] = sorted(unique_ips)
                metrics['dns_status'] = 'SUCCESS'
                metrics['status'] = 'SUCCESS'  # Set status early for clarity
            except socket.gaierror as e:
                metrics['status'] = 'ERROR'
                metrics['dns_status'] = 'ERROR'
                metrics['error'] = f"DNS resolution failed: {str(e)}"
                logging.error(f"NSLookup {self.name}: {e}")
                return metrics
            
            # Calculate resolution time
            end_time = datetime.now()
            metrics['resolution_time_ms'] = int((end_time - start_time).total_seconds() * 1000)
            
            # Method 2: Use nslookup for detailed info (optional, more detailed)
            if self.config.get('use_nslookup_command', False):
                try:
                    is_windows = platform.system() == 'Windows'
                    cmd = ['nslookup', hostname]
                    result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                    metrics['nslookup_output'] = result.stdout
                    
                    # Parse nslookup output for additional details
                    # Filter out loopback addresses (::1, 127.0.0.1) and comment lines (starting with #)
                    # as they are not useful for monitoring external services
                    if result.returncode == 0:
                        lines = result.stdout.split('\n')
                        for line in lines:
                            if 'Address' in line and ':' in line:
                                # Extract IP after colon
                                parts = line.split(':')
                                if len(parts) > 1:
                                    ip = parts[1].strip()
                                    # Filter out IPv6 loopback, IPv4 loopback, and comment lines
                                    if ip and ip not in ['::1', '127.0.0.1'] and not ip.startswith('#'):
                                        if ip not in metrics['ip_addresses']:
                                            metrics['ip_addresses'].append(ip)
                except subprocess.TimeoutExpired:
                    logging.warning(f"NSLookup {self.name}: nslookup command timed out")
                except Exception as e:
                    logging.warning(f"NSLookup {self.name}: nslookup command failed: {e}")
            
            # Check if IP has changed from expected/previous
            expected_ip = self.config.get('expected_ip')
            if expected_ip:
                if expected_ip not in metrics['ip_addresses']:
                    metrics['ip_changed'] = True
                    metrics['ip_change_details'] = {
                        'expected': expected_ip,
                        'current': metrics['ip_addresses'],
                        'status': 'IP_MISMATCH'
                    }
                    logging.warning(f"NSLookup {self.name}: IP changed from {expected_ip} to {metrics['ip_addresses']}")
            
            # Additional checks
            metrics['ip_count'] = len(metrics['ip_addresses'])
            
            # Check for multiple IPs (common in load balanced scenarios)
            if metrics['ip_count'] > 1:
                metrics['multiple_ips'] = True
                metrics['notes'] = 'Multiple IP addresses detected - may indicate load balancing or DNS round-robin'
            
            # Validate resolution time against threshold
            threshold_ms = self.thresholds.get('resolution_time_warning_ms', 1000)
            if metrics['resolution_time_ms'] > threshold_ms:
                metrics['slow_resolution'] = True
                logging.warning(f"NSLookup {self.name}: Slow DNS resolution ({metrics['resolution_time_ms']}ms)")
            
        except Exception as e:
            metrics['status'] = 'ERROR'
            metrics['error'] = str(e)
            logging.error(f"NSLookup {self.name}: {e}")
        
        return metrics


def load_config(config_file):
    """Load YAML configuration"""
    with open(config_file, 'r', encoding='utf-8') as f:
        config = yaml.safe_load(f)
    validate_config(config, env_names=[])
    return config


def validate_config(config, env_names=None):
    """Validate configuration shape and reject unsafe placeholder credentials."""
    if not isinstance(config, dict) or not isinstance(config.get('environments'), dict):
        raise ValueError("Configuration must contain an 'environments' mapping")

    environments = config['environments']
    selected_envs = set(environments) if env_names is None else set(env_names)
    unknown_envs = selected_envs - set(environments)
    if unknown_envs:
        raise ValueError(
            f"Unknown environment(s): {', '.join(sorted(unknown_envs))}"
        )

    required = {
        'sqlserver': ('server', 'database'),
        'snowflake': ('account', 'user', 'password', 'warehouse'),
        'postgresql': ('host', 'database', 'user', 'password'),
        'nslookup': ('hostname',),
        'docker': (),
        'kubernetes': (),
    }
    placeholder_markers = (
        'YOUR_',
        'PROD-SQL',
        'QA-SQL',
        'company.local',
        'prod-postgres',
        'qa-postgres',
        'DR-SQL',
    )

    for env_name, env_config in config['environments'].items():
        if not isinstance(env_config, dict):
            raise ValueError(f"Environment '{env_name}' must be a mapping")
        databases = env_config.get('databases')
        if not isinstance(databases, list):
            raise ValueError(f"Environment '{env_name}' must contain a databases list")

        for db_config in databases:
            db_type = db_config.get('type')
            if db_type not in required:
                raise ValueError(f"Unsupported database type '{db_type}'")
            if db_type == 'sqlserver' and not isinstance(db_config.get('discover_databases', False), bool):
                raise ValueError("SQL Server discover_databases must be true or false")
            if db_type == 'sqlserver' and not isinstance(db_config.get('encrypt', False), bool):
                raise ValueError("SQL Server encrypt must be true or false")
            missing = [key for key in required[db_type] if not db_config.get(key)]
            if missing:
                raise ValueError(
                    f"{db_config.get('name', db_type)} is missing: {', '.join(missing)}"
                )

            if db_type in ('sqlserver', 'snowflake', 'postgresql'):
                password = db_config.get('password')
                if password and not (
                    password.startswith('${') and password.endswith('}')
                ):
                    raise ValueError(
                        f"{db_config.get('name', db_type)} must reference an environment variable"
                    )
                if password and env_name in selected_envs:
                    env_var = password[2:-1]
                    if not os.environ.get(env_var):
                        raise ValueError(
                            f"Required environment variable {env_var} is not set"
                        )

            serialized = str(db_config)
            if env_name in selected_envs and any(
                marker in serialized for marker in placeholder_markers
            ):
                raise ValueError(
                    f"{db_config.get('name', db_type)} contains a placeholder "
                    "host, account, or credential; configure it before running"
                )

    dashboard = config.get('dashboard', {})
    if not isinstance(dashboard, dict):
        raise ValueError("Configuration 'dashboard' must be a mapping")


def collect_environment_metrics(env_name, env_config, thresholds):
    """Collect metrics for all databases in an environment"""
    logging.info(f"Collecting metrics for {env_name} environment...")
    
    results = {
        'name': env_config['name'],
        'databases': []
    }
    
    # Use ThreadPoolExecutor for parallel collection
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {}
        
        for db_config in env_config.get('databases', []):
            db_type = db_config['type']
            
            if db_type == 'sqlserver':
                monitor = SQLServerMonitor(db_config, thresholds.get('sqlserver', {}))
                collect = (monitor.collect_discovered_databases
                           if db_config.get('discover_databases', False)
                           else monitor.collect_metrics)
            elif db_type == 'snowflake':
                monitor = SnowflakeMonitor(db_config, thresholds.get('snowflake', {}))
                collect = monitor.collect_metrics
            elif db_type == 'postgresql':
                monitor = PostgreSQLMonitor(db_config, thresholds.get('postgresql', {}))
                collect = monitor.collect_metrics
            elif db_type == 'nslookup':
                monitor = NSLookupMonitor(db_config, thresholds.get('nslookup', {}))
                collect = monitor.collect_metrics
            elif db_type in ('docker', 'kubernetes'):
                monitor = ContainerMonitor(db_config, {})
                collect = monitor.collect_metrics
            else:
                logging.warning(f"Unknown database type: {db_type}")
                continue
            
            futures[executor.submit(collect)] = db_config
        
        # Collect results
        for future in as_completed(futures):
            try:
                metrics = future.result()
                if isinstance(metrics, list):
                    results['databases'].extend(metrics)
                else:
                    results['databases'].append(metrics)
            except Exception as e:
                db_config = futures[future]
                message = DatabaseMonitor(db_config, {})._error_message(e)
                logging.error("Error collecting metrics: %s", message)
                results['databases'].append({
                    'name': db_config.get('name', 'Unknown'),
                    'type': db_config['type'],
                    'status': 'ERROR',
                    'error': message,
                })
    
    return results


def render_detail_value(value, key_labels=None):
    """Render collected metrics as escaped HTML without embedding data in scripts."""
    if isinstance(value, dict):
        if not value:
            return '<p class="detail-empty">No data collected.</p>'
        rows = ''.join(
            f'<dt>{escape((key_labels or {}).get(key, str(key).replace("_", " ").title()))}</dt>'
            f'<dd>{render_detail_value(item)}</dd>'
            for key, item in value.items()
        )
        return f'<dl class="detail-list">{rows}</dl>'
    if isinstance(value, (list, tuple)):
        if not value:
            return '<p class="detail-empty">No data collected.</p>'
        return '<ol class="detail-items">' + ''.join(
            f'<li>{render_detail_value(item)}</li>' for item in value
        ) + '</ol>'
    if value is None:
        return 'Not available'
    return escape(str(value))


def performance_findings(db, thresholds):
    """Derive troubleshooting leads from collected snapshots, not root causes."""
    if db.get('status') != 'SUCCESS':
        return []
    kind = db.get('type')
    limits = thresholds.get(kind, {})
    findings = []

    def add(severity, observation, guidance):
        findings.append({'severity': severity, 'observation': observation, 'next_steps': guidance})

    if kind == 'sqlserver':
        blocked = db.get('sessions', {}).get('blocked')
        if blocked is not None and blocked > 0:
            add('Critical' if blocked > limits.get('blocked_sessions_max', 5) else 'Warning',
                f'{blocked} blocked sessions across the instance.',
                'Inspect blocked request session IDs and wait types; identify the blocking transaction '
                'and its owner before deciding whether to end it. Database-specific details may be empty '
                'when blocking occurs in another database.')
        ple = db.get('performance', {}).get('page_life_expectancy')
        minimum = limits.get('page_life_expectancy_min', 300)
        if ple is not None and ple < minimum:
            add('Warning', f'Page life expectancy is {ple} seconds (threshold: {minimum}).',
                'Compare memory pressure and read workload over time; inspect high-read queries and '
                'execution plans before changing memory or indexes.')
        store = db.get('query_store', {})
        if store.get('status') == 'SUCCESS':
            warning = limits.get('query_store_avg_duration_warning_ms', 1000)
            slow = [q for q in store.get('queries', [])
                    if q.get('avg_duration_ms') is not None and q['avg_duration_ms'] >= warning]
            if slow:
                longest = max(slow, key=lambda q: q['avg_duration_ms'])
                add('Warning',
                    f"Query Store shows {len(slow)} query plan(s) averaging at least {warning} ms; "
                    f"query {longest.get('query_id', 'unknown')}, plan {longest.get('plan_id', 'unknown')} "
                    f"averaged {longest['avg_duration_ms']} ms in the last 24 hours.",
                    'Inspect that query and plan in Query Store; compare duration, CPU and logical reads '
                    'with earlier intervals and other plans. Review indexes, statistics and parameter '
                    'sensitivity before testing a change; do not force a plan without validation.')
        elif store.get('status') in ('DISABLED', 'NOT_AVAILABLE'):
            add('Info', f"Query Store diagnostics are {store['status'].replace('_', ' ').lower()}.",
                'Check the Query Store status and its reported reason in the details. Verify SQL Server '
                'version and monitoring permissions; if disabled, review the impact and approval '
                'requirements before enabling it.')
    elif kind == 'postgresql':
        usage = db.get('connections', {}).get('usage_pct')
        warning = limits.get('connections_warning_pct', 80)
        critical = limits.get('connections_critical_pct', 95)
        if usage is not None and usage >= warning:
            add('Critical' if usage >= critical else 'Warning',
                f'Connection usage is {usage}% (warning: {warning}%, critical: {critical}%).',
                'Check active and idle sessions, connection pool limits and leaks; '
                'review server capacity before raising max_connections.')
        ratio = db.get('cache_hit_ratio')
        minimum = limits.get('cache_hit_ratio_min', 90)
        if ratio is not None and ratio < minimum:
            add('Warning', f'Database cache hit ratio is {ratio}% (threshold: {minimum}%).',
                'Compare disk reads and workload over time; inspect high-read queries and plans '
                'before adjusting indexes or memory.')
        queries = db.get('long_queries', [])
        if queries:
            critical = limits.get('long_query_critical_sec', 1800)
            add('Critical' if any(q['duration_sec'] >= critical for q in queries) else 'Warning',
                f'{len(queries)} long-running queries shown for the current database (maximum 10).',
                'Inspect duration, wait event and blocking PIDs; review the query plan and transaction '
                'owner before cancelling a query or terminating a session.')
        lag = db.get('replication', {}).get('lag_seconds')
        warning = limits.get('replication_lag_warning_sec', 60)
        critical = limits.get('replication_lag_critical_sec', 300)
        if lag is not None and lag >= warning:
            add('Critical' if lag >= critical else 'Warning',
                f'Replica time since last replayed transaction is {lag} seconds '
                f'(warning: {warning}, critical: {critical}).',
                'Check write activity on the primary first: this timestamp can age when the primary '
                'is idle. If writes are active, inspect replication transport, replay and long-running '
                'queries on the replica before taking corrective action.')
    elif kind == 'snowflake':
        spill = db.get('spill', {})
        local = spill.get('local_gb')
        remote = spill.get('remote_gb')
        local_limit = limits.get('local_spill_gb_warning', 1.0)
        remote_limit = limits.get('remote_spill_gb_critical', 0.1)
        if ((local is not None and local >= local_limit) or
                (remote is not None and remote >= remote_limit)):
            add('Critical' if remote is not None and remote >= remote_limit else 'Warning',
                f'Last-hour spill: {local} GB local, {remote} GB remote '
                f'(thresholds: {local_limit} GB local, {remote_limit} GB remote).',
                'Use query IDs in Snowflake Query History to inspect profiles, joins and data volume; '
                'consider query tuning or a larger warehouse after checking cost.')
        queries = db.get('expensive_queries', [])
        queue_limit = limits.get('queue_time_warning_sec', 60)
        critical = limits.get('queue_time_critical_sec', 300)
        queued = [q for q in queries if q.get('queue_overload_ms') is not None
                  and q['queue_overload_ms'] >= queue_limit * 1000]
        if queued:
            max_queue = max(q['queue_overload_ms'] for q in queued) / 1000
            add('Critical' if max_queue >= critical else 'Warning',
                f'{len(queued)} of the 10 longest queries queued for at least {queue_limit} seconds; '
                f'maximum {max_queue:g} seconds.',
                'Inspect warehouse concurrency and query history; consider workload isolation or '
                'scaling the warehouse after reviewing cost.')
        slow_limit = limits.get('query_execution_warning_sec', 60)
        slow = [q for q in queries if q.get('execution_ms') is not None
                and q['execution_ms'] >= slow_limit * 1000]
        if slow:
            longest = max(slow, key=lambda q: q['execution_ms'])
            add('Warning',
                f"{len(slow)} of the 10 longest sampled queries ran for at least {slow_limit} seconds; "
                f"query {longest.get('query_id', 'unknown')} on warehouse "
                f"{longest.get('warehouse') or 'unknown'} took {longest['execution_ms'] / 1000:g} seconds.",
                'Open the query ID in Snowflake Query History and review the Query Profile for expensive '
                'joins, partition pruning and spill. Tune the query first; compare a larger warehouse '
                'against its additional credit cost before changing size.')
        credits = db.get('credits')
        credit_limit = limits.get('credit_daily_max', 100)
        if credits and sum(credits.values()) >= credit_limit:
            add('Warning', f"Warehouse credits in the last 24 hours total {sum(credits.values()):.2f} "
                f"(threshold: {credit_limit}).",
                'Review the highest-consuming warehouses, idle time, auto-suspend and workload '
                'schedule; compare changes with performance requirements before resizing.')
        candidates = [table for table in db.get('clustering', {}).get('tables', [])
                      if table.get('size_gb', 0) >= 10 and table.get('clustering_key') == 'None']
        if candidates:
            add('Info', f'{len(candidates)} large table(s) have no clustering key.',
                'Do not add a key based on size alone. Review slow-query profiles for selective '
                'filter or join columns, inspect SYSTEM$CLUSTERING_INFORMATION, and compare '
                'query improvement against automatic-clustering credits and maintenance cost.')
        costly_tables = [table for table in db.get('clustering', {}).get('tables', [])
                         if table.get('automatic_clustering_credits_7d', 0) > 0]
        if costly_tables:
            add('Info', f'{len(costly_tables)} table(s) used automatic-clustering credits in the last 7 days.',
                'Review clustering history and query profiles to confirm the pruning benefit justifies '
                'reclustering cost; adjust the clustering key only after measuring representative queries.')
        for key, name, guidance in (
                ('warehouse_metadata_check', 'Warehouse metadata',
                 'Check the SHOW WAREHOUSES error and the monitoring role’s warehouse visibility.'),
                ('clustering', 'Table clustering diagnostics',
                 'Check the reported reason, current database and access to the relevant ACCOUNT_USAGE views.'),
                ('credit_trend_check', 'Credit trend',
                 'Check the reported error and access to warehouse metering history.'),
                ('table_storage', 'Table storage',
                 'Check access to TABLE_STORAGE_METRICS and the reported error.'),
                ('replication_history', 'Replication history',
                 'Check access to REPLICATION_GROUP_REFRESH_HISTORY in the secondary account.'),
                ('cache_analysis', 'Cache analysis',
                 'Check access to QUERY_HISTORY and the reported error.'),
                ('snowflake_databases', 'Snowflake database discovery',
                 'Check the SHOW DATABASES error and the current role’s database visibility.'),
                ('warehouse_daily_queries', 'Daily warehouse query history',
                 'Check access to QUERY_HISTORY and the reported error.'),
                ('warehouse_daily_load', 'Daily warehouse load history',
                 'Check access to WAREHOUSE_LOAD_HISTORY and the reported error.'),
                ('warehouse_daily_events', 'Daily warehouse event history',
                 'Check access to WAREHOUSE_EVENTS_HISTORY and the reported error.'),
                ('compute_pools', 'Compute pools',
                 'Check access to SHOW COMPUTE POOLS and the reported error.'),
                ('snowpark_services', 'Snowpark services',
                 'Check access to SHOW SERVICES and the reported error.')):
            result = db.get(key, {})
            if result.get('status') == 'NOT_AVAILABLE':
                add('Info', f'{name} is unavailable.', guidance + ' Refresh after resolving the issue.')
        failed_refreshes = [row for row in db.get('replication_history', {}).get('rows', [])
                            if row.get('phase') in ('FAILED', 'CANCELED')]
        if failed_refreshes:
            add('Warning', f'{len(failed_refreshes)} failed or canceled replication phases shown in the last 7 days.',
                'Inspect the replication group, job ID and error in replication history; verify the '
                'source and target account, privileges and schedule before retrying. ACCOUNT_USAGE can be delayed.')
        waiting = [row for row in db.get('snowpark_services', {}).get('rows', [])
                   if row.get('current_instances') is not None and row.get('target_instances') is not None
                   and row['current_instances'] < row['target_instances']]
        if waiting:
            add('Warning', f'{len(waiting)} Snowpark service(s) have fewer current than target instances.',
                'Check service instance status and compute pool capacity. This may be a normal scaling transition; '
                'verify resource limits and costs before changing capacity.')
        retained = [row for row in db.get('table_storage', {}).get('rows', [])
                    if row.get('retained_to_active_ratio') is not None
                    and row['retained_to_active_ratio'] >= 1
                    and sum(row.get(key) or 0 for key in
                            ('time_travel_bytes', 'failsafe_bytes', 'retained_for_clone_bytes')) >= 1024 ** 3]
        if retained:
            add('Info', f'{len(retained)} sampled table storage record(s) have at least 1 GiB retained '
                'and retained bytes at least as large as active bytes.',
                'Review the affected table versions, retention settings, update/delete patterns and clones. '
                'The ratio is a snapshot, not a measured churn rate. Assess recovery requirements before '
                'changing retention or dropping clones.')
        low_cache = [row for row in db.get('cache_analysis', {}).get('rows', [])
                     if row.get('weighted_local_cache_percent') is not None
                     and row['weighted_local_cache_percent'] < 20
                     and (row.get('bytes_scanned') or 0) >= 1024 ** 3
                     and (row.get('queries_scanning_data') or 0) >= 5]
        if low_cache:
            add('Info', f'{len(low_cache)} warehouse(s) have under 20% weighted local cache '
                'usage among sampled 24-hour scans of at least 1 GiB and 5 queries.',
                'A low cache fraction alone is not a fault: compare repeated-query profiles, '
                'partition pruning and warehouse suspend/resume patterns. Consider workload and cost '
                'before changing auto-suspend; this metric is not a result-cache hit rate.')
    elif kind == 'docker':
        stopped = [item for item in db.get('containers', []) if item.get('state') != 'running']
        if stopped:
            add('Info', f'{len(stopped)} Docker container(s) are not running.',
                'Determine whether each container should be running; inspect its status and logs before restarting it.')
    elif kind == 'kubernetes':
        problematic = [pod for pod in db.get('pods', []) if pod.get('phase') in ('Failed', 'Unknown')
                       or any(c.get('waiting_reason') in ('CrashLoopBackOff', 'ImagePullBackOff', 'ErrImagePull')
                              for c in pod.get('containers', []))]
        if problematic:
            add('Warning', f'{len(problematic)} pod(s) have a failed or waiting state.',
                'Inspect pod events, container restart counts and logs; check image access and resource '
                'limits before changing workloads. Completed jobs may be expected.')
    if kind in ('docker', 'kubernetes') and db.get('resources', {}).get('status') == 'NOT_AVAILABLE':
        add('Info', 'Container CPU and memory measurements are unavailable.',
            'Check the resource collection error; for Kubernetes verify Metrics Server and authorization. '
            'For Docker verify daemon access, then refresh.')
    return findings


def render_findings(findings):
    """Render evidence and advisory next steps without treating them as confirmed causes."""
    items = []
    for finding in findings:
        severity = finding['severity']
        style = severity.lower() if severity in ('Critical', 'Warning', 'Info') else 'info'
        items.append(
            f'<li class="finding finding-{style}">'
            f'<span class="finding-level">{escape(severity)}</span>'
            f'<p class="finding-observation">{escape(str(finding["observation"]))}</p>'
            f'<p class="finding-action"><strong>Suggested next steps:</strong> '
            f'{escape(str(finding["next_steps"]))}</p></li>'
        )
    return '<ul class="finding-list">' + ''.join(items) + '</ul>'


def render_line_chart(title, points, value_key, unit):
    """Render a small accessible SVG trend chart from collector-owned numeric data."""
    valid = []
    for point in points:
        try:
            value = float(point[value_key])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(value) and value >= 0:
            valid.append((str(point.get('hour', '')), value))
    if not valid:
        return ''
    width, height = 640, 210
    left, right, top, bottom = 52, 16, 22, 38
    plot_width, plot_height = width - left - right, height - top - bottom
    maximum = max(value for _, value in valid) or 1
    coords = [
        (left + index * plot_width / max(len(valid) - 1, 1),
         top + plot_height * (1 - value / maximum), label, value)
        for index, (label, value) in enumerate(valid)
    ]
    polyline = ' '.join(f'{x:.1f},{y:.1f}' for x, y, _, _ in coords)
    labels = [coords[index] for index in sorted({0, len(coords) // 2, len(coords) - 1})]
    labels_html = ''
    for x, _, label, _ in labels:
        compact_label = label[11:16] if len(label) > 15 and label[10] in (' ', 'T') else label[-5:]
        labels_html += (
            f'<text x="{x:.1f}" y="{height - 10}" text-anchor="middle">'
            f'{escape(compact_label)}</text>'
        )
    circles = ''.join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3"><title>{escape(label)}: '
        f'{value:g} {escape(unit)}</title></circle>'
        for x, y, label, value in coords
    )
    return (
        f'<figure class="trend-chart"><figcaption>{escape(title)}</figcaption>'
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}">'
        f'<line x1="{left}" y1="{top + plot_height}" x2="{width - right}" '
        f'y2="{top + plot_height}" /><polyline points="{polyline}" />{circles}'
        f'<text x="4" y="{top + 4}">{maximum:g}</text>'
        f'<text x="4" y="{top + plot_height}">0</text>{labels_html}</svg>'
        f'<p class="chart-summary">Peak: {max(value for _, value in valid):g} {escape(unit)}</p>'
        f'</figure>'
    )


def render_bar_chart(title, values, unit, limit=5):
    """Render a bounded, labelled comparison of measured values."""
    data = []
    for label, value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number >= 0:
            data.append((str(label), number))
    data = data[:limit]
    if not data:
        return ''
    maximum = max(value for _, value in data) or 1
    def format_value(value):
        return f'{value:,.4g}' if 0 < value < 0.01 else f'{value:,.2f}'

    bars = ''.join(
        f'<div class="bar-row"><span class="bar-label">{escape(label)}</span>'
        f'<span class="bar-track"><span class="bar-fill" style="width:{value / maximum * 100:.2f}%"></span></span>'
        f'<span>{format_value(value)} {escape(unit)}</span></div>'
        for label, value in data
    )
    return f'<figure class="bar-chart"><figcaption>{escape(title)}</figcaption>{bars}</figure>'


def render_warehouse_daily_graphs(db):
    """Show observed UTC dates separately for each warehouse and history source."""
    specs = (
        ('warehouse_daily_queries', (
            ('SSD local cache scan fraction', 'ssd_cache_percent', '%'),
            ('Local disk spill', 'local_spill_gib', 'GiB'),
            ('Remote disk spill', 'remote_spill_gib', 'GiB'),
            ('Overload queue time', 'overload_queue_seconds', 'seconds'),
            ('Provisioning queue time', 'provisioning_queue_seconds', 'seconds'),
        )),
        ('warehouse_daily_load', (
            ('Average running query load', 'avg_running', 'queries'),
            ('Highest 5-minute average running load', 'max_interval_avg_running', 'queries'),
            ('Average overload queued load', 'avg_overload_queue', 'queries'),
            ('Average provisioning queued load', 'avg_provisioning_queue', 'queries'),
            ('Average blocked query load', 'avg_blocked', 'queries'),
        )),
        ('warehouse_daily_events', (
            ('Warehouse suspends started', 'suspend_events', 'events'),
            ('Warehouse resumes started', 'resume_events', 'events'),
            ('Cluster spinups started', 'cluster_spinups', 'events'),
            ('Cluster spindowns started', 'cluster_spindowns', 'events'),
        )),
    )
    warehouses = {}
    for source, charts in specs:
        for row in db.get(source, {}).get('rows', []):
            warehouse = row.get('warehouse')
            day = row.get('day_utc')
            if warehouse is not None and day is not None:
                warehouses.setdefault(str(warehouse), {}).setdefault(source, []).append(row)
    if not warehouses:
        return ('<p class="detail-empty">No daily warehouse history was collected. '
                'Empty history does not establish zero activity; check validation and source delays.</p>')
    result = []
    for index, (warehouse, sources) in enumerate(sorted(warehouses.items())):
        charts_html = []
        for source, charts in specs:
            rows = sorted(sources.get(source, []), key=lambda row: str(row['day_utc']))
            for title, key, unit in charts:
                chart = render_bar_chart(title, [(row['day_utc'], row.get(key)) for row in rows],
                                         unit, limit=8)
                if chart:
                    charts_html.append(chart)
        result.append(
            f'<details{" open" if index == 0 else ""}><summary>{escape(warehouse)}</summary>'
            f'<div class="graph-grid">{"".join(charts_html)}</div></details>'
        )
    return ''.join(result)


def render_snapshot_graphs(db):
    if db.get('status') != 'SUCCESS':
        return ''
    if db.get('type') == 'snowflake':
        credits = sorted(db.get('credits', {}).items(), key=lambda item: item[1], reverse=True)
        queries = [(q.get('query_id', 'Unknown'), q.get('execution_ms') / 1000)
                   for q in db.get('expensive_queries', []) if q.get('execution_ms') is not None]
        cache = db.get('cache_analysis', {}).get('rows', [])
        cache_graph = render_bar_chart('Local cache fraction by warehouse (24h)',
                                       [(r.get('warehouse'), r.get('weighted_local_cache_percent'))
                                        for r in cache], '%')
        storage_rows = db.get('table_storage', {}).get('rows', [])
        retained_graph = render_bar_chart('Retained storage for 5 largest total-storage records', [
            ('.'.join(str(row.get(key) or '?') for key in ('database', 'schema', 'table')),
             sum(float(row.get(key) or 0) for key in
                 ('time_travel_bytes', 'failsafe_bytes', 'retained_for_clone_bytes')) / (1024 ** 3))
            for row in storage_rows[:5]
        ], 'GiB')
        return (
            (render_bar_chart('Warehouse credits (24h, top 5)', credits, 'credits') or
             '<div class="chart-empty"><strong>Warehouse credits</strong><p>No credit data collected for the last 24 hours.</p></div>') +
            (render_bar_chart('Longest query execution (24h, top 5)', queries, 'sec') or
             '<div class="chart-empty"><strong>Longest queries</strong><p>No query execution data collected for the last 24 hours.</p></div>') +
            cache_graph + retained_graph
        )
    if db.get('type') == 'sqlserver':
        storage = db.get('storage', {})
        return (render_bar_chart('Data file storage (snapshot)',
                                 [('Used', storage.get('used_mb')), ('Free', storage.get('free_mb'))], 'MB') or
                '<div class="chart-empty"><strong>Data file storage</strong><p>No storage measurements collected.</p></div>')
    if db.get('type') == 'postgresql':
        connections = db.get('connections', {})
        current, maximum = connections.get('current'), connections.get('max')
        if current is None or maximum is None:
            return '<div class="chart-empty"><strong>Connection capacity</strong><p>No connection measurements collected.</p></div>'
        return render_bar_chart('Connection capacity (snapshot)',
                                [('Current', current), ('Remaining', max(maximum - current, 0))], 'connections')
    return ''


def validation_check_labels(db_type):
    if db_type == 'snowflake':
        return {
            'warehouse_metadata': 'Warehouse sizing and cluster configuration',
            'warehouse_metadata_detail': 'Warehouse sizing and cluster configuration detail',
            'clustering': 'Table clustering',
            'clustering_detail': 'Table clustering detail',
            'snowflake_databases': 'Snowflake database discovery',
            'snowflake_databases_detail': 'Snowflake database discovery detail',
        }
    return {}


def render_warehouse_configuration(db):
    metadata = db.get('warehouse_metadata_check', {})
    fields = ('name', 'size', 'type', 'min_cluster_count', 'max_cluster_count',
              'scaling_policy', 'auto_suspend_seconds', 'auto_resume')
    warehouses = [{field: warehouse.get(field) for field in fields}
                  for warehouse in db.get('warehouses', [])]
    note = ('Warehouse size and minimum/maximum cluster counts are configuration, '
            'not table clustering keys or current active cluster counts. '
            'SHOW WAREHOUSES is limited to the current role’s visibility.')
    content = render_detail_value(warehouses) if warehouses else (
        '<p class="detail-empty">No warehouse configuration was collected.</p>')
    reason = metadata.get('reason')
    if metadata.get('status') != 'SUCCESS':
        content = ('<p class="detail-empty">Warehouse configuration is unavailable'
                   + (': ' + escape(str(reason)) if reason else '.')
                   + '</p>' + content)
    return ('<section class="detail-section"><h3>Warehouse sizing and cluster configuration</h3>'
            f'<p class="section-note">{escape(note)}</p>{content}</section>')


def render_snowflake_databases(db):
    result = db.get('snowflake_databases', {})
    if result.get('status') == 'SUCCESS':
        rows = result.get('rows', [])
        if rows:
            content = render_detail_value(rows)
        else:
            content = '<p class="detail-empty">No databases were visible to the current role.</p>'
    else:
        reason = result.get('reason') or 'The database discovery check was not completed.'
        content = f'<p class="detail-empty">Database discovery unavailable: {escape(str(reason))}</p>'
    return ('<section class="detail-section"><h3>Snowflake databases visible to this role</h3>'
            '<p class="section-note">Discovered with SHOW DATABASES. Visibility depends on the active role; '
            'this list does not imply access to all data or include all account databases. '
            'Warehouse metrics remain account-wide, and table clustering uses the current database.</p>'
            f'{content}</section>')


def generate_html_dashboard(all_metrics, config, *, setup_html='', setup_script=''):
    """Generate multi-environment HTML dashboard"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    
    html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Database Monitoring Dashboard</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{ font-family: 'Segoe UI', system-ui, sans-serif; color: #17243b; background: #edf4ff; background-image: radial-gradient(circle at 90% 0%, #d7efff 0, transparent 35%), radial-gradient(circle at 0% 40%, #ece3ff 0, transparent 34%); padding: 28px 20px; }}
        .container {{ max-width: 1480px; margin: 0 auto; }}
        .header {{ background: linear-gradient(115deg, #17336a, #463787 55%, #12647c); color: #fff; padding: 30px 32px; border-radius: 18px; margin-bottom: 20px; box-shadow: 0 12px 30px #283a802e; }}
        .eyebrow {{ color: #a9c5fc; font-size: 11px; font-weight: 700; letter-spacing: .13em; text-transform: uppercase; }}
        .header h1 {{ color: white; font-size: clamp(24px, 3vw, 32px); line-height: 1.2; margin: 9px 0; }}
        .timestamp {{ color: #c4d2ec; font-size: 13px; }}
        .env-section {{ margin: 26px 0; }}
        .env-title {{ font-size: 20px; color: #1c2b43; margin: 0 0 14px; font-weight: 700; }}
        .db-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 470px), 1fr)); gap: 18px; align-items: start; }}
        .db-card {{ background: #fff; border: 1px solid #d6e0f2; border-top: 4px solid #526ee7; border-radius: 14px; padding: 22px; box-shadow: 0 8px 24px #4e5e9d14; cursor: pointer; min-width: 0; }}
        .db-card:hover {{ box-shadow: 0 12px 28px #1d32551a; }}
        .db-card.error {{ border-top-color: #dc5364; }}
        .db-card.attention-critical {{ border-top-color: #c62943; }}
        .db-card.attention-warning {{ border-top-color: #b65b00; }}
        .db-name {{ font-size: 20px; font-weight: 700; color: #17243b; margin-bottom: 10px; }}
        .db-details-trigger {{ display: block; border: 0; padding: 0; background: none; color: #17243b; text-align: left; font: inherit; cursor: pointer; }}
        .db-details-trigger:hover {{ color: #3156bb; text-decoration: underline; }}
        .db-details-trigger:focus-visible, select:focus-visible, .close-details:focus-visible {{ outline: 3px solid #406be0; outline-offset: 3px; }}
        .view-details {{ color: #3156bb; font-size: 13px; font-weight: 700; margin-top: 16px; }}
        .filters {{ display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin-top: 20px; color: #dce8ff; font-size: 13px; }}
        .filters select {{ padding: 9px 35px 9px 12px; border: 1px solid #9db1d6; border-radius: 8px; background: white; color: #17243b; font: inherit; }}
        .no-results {{ background: white; padding: 20px; border-radius: 12px; margin-bottom: 15px; border: 1px solid #dde5f1; }}
        [hidden] {{ display: none !important; }}
        dialog {{ width: min(1080px, 94vw); max-height: 90vh; margin: auto; padding: 28px; border: 0; border-radius: 16px; color: #17243b; box-shadow: 0 20px 60px #101c3680; overflow: auto; }}
        dialog::backdrop {{ background: #0c1932b3; }}
        .dialog-header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 22px; }}
        .dialog-header h2 {{ font-size: 24px; margin: 5px 0; }}
        .dialog-header p {{ color: #64748b; font-size: 13px; }}
        .close-details {{ border: 1px solid #cbd6e7; color: #253b67; background: #f7f9fd; padding: 9px 16px; border-radius: 8px; cursor: pointer; font: inherit; }}
        .detail-section {{ border-top: 1px solid #e6ecf4; padding: 20px 0; overflow-wrap: anywhere; }}
        .detail-section h3 {{ color: #1c2b43; font-size: 17px; margin-bottom: 10px; }}
        .section-note {{ color: #64748b; font-size: 13px; line-height: 1.5; margin: 0 0 10px; }}
        .detail-list {{ display: grid; grid-template-columns: minmax(120px, 1fr) 2fr; gap: 8px; }}
        .detail-list dt {{ font-weight: 600; color: #4a5b74; font-size: 13px; }}
        .detail-list dd {{ margin: 0; font-size: 13px; }}
        .detail-items {{ padding-left: 24px; }}
        .detail-items > li {{ margin: 12px 0; }}
        .detail-empty {{ color: #64748b; line-height: 1.5; }}
        .graph-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 430px), 1fr)); gap: 12px; }}
        .trend-chart {{ margin: 0; padding: 16px; border: 1px solid #e1e9f4; border-radius: 12px; background: #f9fbff; min-width: 0; }}
        .trend-chart figcaption {{ color: #203450; font-size: 13px; font-weight: 700; margin-bottom: 8px; }}
        .trend-chart svg {{ width: 100%; height: auto; overflow: visible; }}
        .trend-chart line {{ stroke: #9ca3af; stroke-width: 1; }}
        .trend-chart polyline {{ fill: none; stroke: #5272d9; stroke-width: 3; }}
        .trend-chart circle {{ fill: #5272d9; }}
        .trend-chart text {{ fill: #4b5563; font: 17px sans-serif; }}
        .chart-summary {{ color: #64748b; font-size: 12px; }}
        .bar-chart, .chart-empty {{ margin: 8px 0; padding: 16px; border: 1px solid #e1e9f4; border-radius: 12px; background: #f9fbff; min-width: 0; }}
        .bar-chart figcaption, .chart-empty strong {{ color: #203450; font-weight: 700; font-size: 13px; }}
        .bar-chart figcaption {{ margin-bottom: 12px; }}
        .chart-empty p {{ color: #64748b; font-size: 13px; margin-top: 7px; line-height: 1.45; }}
        .bar-row {{ display: grid; grid-template-columns: minmax(70px, 1fr) 2fr auto; align-items: center; gap: 8px; font-size: 12px; margin: 9px 0; }}
        .bar-label {{ overflow-wrap: anywhere; }}
        .bar-track {{ height: 10px; background: #e3eaf5; border-radius: 5px; }}
        .bar-fill {{ display: block; height: 100%; background: linear-gradient(90deg, #6263db, #16849d); border-radius: 5px; }}
        .db-type {{ display: inline-block; padding: 3px 10px; border-radius: 12px; font-size: 11px; font-weight: bold; margin-bottom: 10px; }}
        .db-type.sqlserver {{ background: #dbeafe; color: #1e40af; }}
        .db-type.snowflake {{ background: #dbeafe; color: #0369a1; }}
        .db-type.postgresql {{ background: #dbeafe; color: #075985; }}
        .db-type.nslookup {{ background: #dcfce7; color: #166534; }}
        .db-type.docker, .db-type.kubernetes {{ background: #dbeafe; color: #1e40af; }}
        .metric {{ display: flex; justify-content: space-between; gap: 12px; padding: 10px 0; border-bottom: 1px solid #edf1f7; }}
        .metric-label {{ color: #607087; font-size: 13px; }}
        .metric-value {{ font-weight: 700; color: #203450; text-align: right; overflow-wrap: anywhere; }}
        .status-success {{ color: #087d5d; }}
        .status-warning {{ color: #a15a06; }}
        .status-error {{ color: #bb3045; }}
        .badge {{ display: inline-block; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; }}
        .badge-success {{ background: #d1fae5; color: #065f46; }}
        .badge-error {{ background: #fee2e2; color: #991b1b; }}
        .finding-list {{ list-style: none; display: grid; gap: 12px; }}
        .finding {{ border: 1px solid #d5e0f2; border-left: 4px solid #3c65bb; background: #f3f7ff; border-radius: 10px; padding: 14px 16px; }}
        .finding-critical {{ border-color: #ecc4cd; border-left-color: #b42340; background: #fff2f4; }}
        .finding-warning {{ border-color: #efd6ab; border-left-color: #a95300; background: #fff8eb; }}
        .finding-info {{ border-color: #c5d9ef; border-left-color: #2862a2; background: #f0f7ff; }}
        .finding-level {{ display: inline-block; font-size: 11px; font-weight: 800; text-transform: uppercase; letter-spacing: .04em; color: #24599b; }}
        .finding-critical .finding-level {{ color: #a21d38; }}
        .finding-warning .finding-level {{ color: #884300; }}
        .finding-observation {{ margin: 6px 0; font-size: 14px; font-weight: 700; line-height: 1.5; }}
        .finding-action {{ font-size: 13px; line-height: 1.55; color: #33465f; }}
        .finding-preview {{ margin-top: 14px; padding: 12px 14px; background: #fff8eb; border-left: 4px solid #a95300; border-radius: 8px; font-size: 13px; line-height: 1.45; color: #603305; }}
        .finding-preview.critical {{ background: #fff2f4; border-left-color: #b42340; color: #8c2036; }}
        .finding-preview.info {{ background: #f0f7ff; border-left-color: #2862a2; color: #204f82; }}
        .refresh-info {{ text-align: center; color: #64748b; margin: 24px 0; font-size: 13px; }}
        @media (max-width: 600px) {{ body {{ padding: 12px; }} .header {{ padding: 22px; }} dialog {{ padding: 18px; }} .bar-row {{ grid-template-columns: 1fr; gap: 4px; }} }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <div class="eyebrow">Operations / Overview</div>
            <h1>Database Monitoring Dashboard</h1>
            <div class="timestamp">Last updated: {timestamp} · Open a monitor for graphs and diagnostics</div>
            <div class="filters">
                <label for="database-type">Category</label>
                <select id="database-type">
                    <option value="all">All categories</option>
                    <option value="sqlserver">SQL Server</option>
                    <option value="snowflake">Snowflake</option>
                    <option value="postgresql">PostgreSQL</option>
                    <option value="nslookup">DNS</option>
                    <option value="docker">Docker</option>
                    <option value="kubernetes">Kubernetes</option>
                </select>
            </div>
        </div>
        <p class="no-results" id="no-results" role="status" hidden>No monitors found for this category. Configure and run a monitor to see results.</p>
        {setup_html}
"""
    
    # Add each environment
    dialogs = []
    for env_index, env_metrics in enumerate(all_metrics):
        env_name = escape(str(env_metrics['name']))
        databases = env_metrics['databases']
        
        html += f"""
        <div class="env-section">
            <div class="env-title">🌍 {env_name} Environment ({len(databases)} monitor{'s' if len(databases) != 1 else ''})</div>
            <div class="db-grid">
"""
        
        for db_index, db in enumerate(databases):
            db_name = escape(str(db.get('name', 'Unknown')))
            db_type = str(db.get('type', 'unknown'))
            safe_db_type = escape(db_type, quote=True)
            status = escape(str(db.get('status', 'UNKNOWN')))
            dialog_id = f'database-details-{env_index}-{db_index}'
            findings = performance_findings(db, config.get('thresholds', {}))
            
            severity_order = {'Critical': 0, 'Warning': 1, 'Info': 2}
            ordered_findings = sorted(findings, key=lambda item: severity_order.get(item['severity'], 3))
            card_class = 'db-card error' if status == 'ERROR' else 'db-card'
            if status != 'ERROR' and ordered_findings and ordered_findings[0]['severity'] in ('Critical', 'Warning'):
                card_class += ' attention-' + ordered_findings[0]['severity'].lower()
            
            html += f"""
                <div class="{card_class}" data-db-type="{safe_db_type}" data-dialog="{dialog_id}">
                    <div class="db-name"><button type="button" class="db-details-trigger" aria-haspopup="dialog" aria-controls="{dialog_id}">{db_name}</button></div>
                    <span class="db-type {safe_db_type}">{escape(db_type.upper())}</span>
                    <span class="badge badge-{'success' if status == 'SUCCESS' else 'error'}">{status}</span>
"""
            
            if status == 'ERROR':
                html += f"""
                    <div class="metric">
                        <span class="metric-label">Error</span>
                        <span class="metric-value status-error">{escape(str(db.get('error', 'Unknown error')))}</span>
                    </div>
"""
            else:
                # SQL Server metrics
                if db_type == 'sqlserver' and 'sessions' in db:
                    html += f"""
                    <div class="metric">
                        <span class="metric-label">Sessions (instance)</span>
                        <span class="metric-value">{db['sessions'].get('total', 0)}</span>
                    </div>
                    <div class="metric">
                        <span class="metric-label">Blocked (instance)</span>
                        <span class="metric-value {'status-error' if db['sessions'].get('blocked', 0) > 0 else 'status-success'}">{db['sessions'].get('blocked', 0)}</span>
                    </div>
"""
                    if 'storage' in db and db['storage']:
                        html += f"""
                    <div class="metric">
                        <span class="metric-label">Storage Used</span>
                        <span class="metric-value">{db['storage'].get('used_percent', 0)}%</span>
                    </div>
"""
                
                # Snowflake metrics
                elif db_type == 'snowflake':
                    discovery = db.get('snowflake_databases', {})
                    database_count = (str(len(discovery.get('rows', [])))
                                      if discovery.get('status') == 'SUCCESS' else 'Not available')
                    html += f"""
                    <div class="metric">
                        <span class="metric-label">Visible Snowflake databases</span>
                        <span class="metric-value">{database_count}</span>
                    </div>
                    <div class="metric">
                        <span class="metric-label">Active Queries</span>
                        <span class="metric-value">{db.get('queries', {}).get('active', 0)}</span>
                    </div>
                    <div class="metric">
                        <span class="metric-label">Credits (24h)</span>
                        <span class="metric-value">{sum(db.get('credits', {}).values()):.2f}</span>
                    </div>
"""
                    spill = db.get('spill', {})
                    if spill.get('queries_with_spill', 0) > 0:
                        html += f"""
                    <div class="metric">
                        <span class="metric-label">Query Spill</span>
                        <span class="metric-value status-warning">{spill['queries_with_spill']} queries, {spill.get('local_gb', 0)} GB</span>
                    </div>
"""
                
                # PostgreSQL metrics
                elif db_type == 'postgresql' and 'connections' in db:
                    conn = db['connections']
                    ratio = db.get('cache_hit_ratio')
                    ratio_text = f'{ratio}%' if ratio is not None else 'Not available'
                    html += f"""
                    <div class="metric">
                        <span class="metric-label">Connections</span>
                        <span class="metric-value">{conn.get('current', 0)}/{conn.get('max', 0)} ({conn.get('usage_pct', 0)}%)</span>
                    </div>
                    <div class="metric">
                        <span class="metric-label">Cache Hit Ratio</span>
                        <span class="metric-value">{escape(ratio_text)}</span>
                    </div>
"""
                    if 'replication' in db and 'lag_seconds' in db['replication']:
                        lag = db['replication']['lag_seconds']
                        html += f"""
                    <div class="metric">
                        <span class="metric-label">Replication Lag</span>
                        <span class="metric-value {'status-success' if lag < 60 else 'status-warning'}">{lag} sec</span>
                    </div>
"""
                elif db_type == 'docker':
                    containers = db.get('containers', [])
                    running = sum(item.get('state') == 'running' for item in containers)
                    html += f"""
                    <div class="metric"><span class="metric-label">Running containers</span>
                        <span class="metric-value">{running} / {len(containers)}</span></div>
"""
                elif db_type == 'kubernetes':
                    pods = db.get('pods', [])
                    running = sum(item.get('phase') == 'Running' for item in pods)
                    html += f"""
                    <div class="metric"><span class="metric-label">Running pods</span>
                        <span class="metric-value">{running} / {len(pods)}</span></div>
"""
                
                # NSLookup metrics
                elif db_type == 'nslookup':
                    html += f"""
                    <div class="metric">
                        <span class="metric-label">Hostname</span>
                        <span class="metric-value">{escape(str(db.get('hostname', 'N/A')))}</span>
                    </div>
                    <div class="metric">
                        <span class="metric-label">DNS Status</span>
                        <span class="metric-value {'status-success' if db.get('dns_status') == 'SUCCESS' else 'status-error'}">{escape(str(db.get('dns_status', 'UNKNOWN')))}</span>
                    </div>
"""
                    if db.get('ip_addresses'):
                        ip_list = escape(', '.join(db['ip_addresses']))
                        html += f"""
                    <div class="metric">
                        <span class="metric-label">IP Address(es)</span>
                        <span class="metric-value">{ip_list}</span>
                    </div>
"""
                    html += f"""
                    <div class="metric">
                        <span class="metric-label">Resolution Time</span>
                        <span class="metric-value {'status-warning' if db.get('slow_resolution') else ''}">{db.get('resolution_time_ms', 0)} ms</span>
                    </div>
"""
                    if db.get('ip_changed'):
                        change_details = db.get('ip_change_details', {})
                        html += f"""
                    <div class="metric">
                        <span class="metric-label">IP Status</span>
                        <span class="metric-value status-error">⚠️ IP Changed!</span>
                    </div>
                    <div class="metric">
                        <span class="metric-label">Expected IP</span>
                        <span class="metric-value">{escape(str(change_details.get('expected', 'N/A')))}</span>
                    </div>
"""
                    if db.get('multiple_ips'):
                        html += f"""
                    <div class="metric">
                        <span class="metric-label">Multiple IPs</span>
                        <span class="metric-value status-warning">{db.get('ip_count', 0)} addresses detected</span>
                    </div>
"""
                    html += f"""
                    <div class="metric">
                        <span class="metric-label">Last Check</span>
                        <span class="metric-value">{escape(str(db.get('last_check', 'N/A')))}</span>
                    </div>
"""
            
            if findings:
                first = ordered_findings[0]
                finding_style = first['severity'].lower() if first['severity'] in ('Critical', 'Warning', 'Info') else 'info'
                html += f"""
                    <div class="finding-preview {finding_style}">
                        <strong>{escape(first['severity'])} · {len(findings)} performance finding{'s' if len(findings) != 1 else ''}</strong>
                        <div>{escape(str(first['observation']))}</div>
                        <div>Open details for suggested next steps.</div>
                    </div>
"""
            validation = db.get('live_validation')
            validation_summary = ''
            if validation:
                optional = [value for key, value in validation.items()
                            if key not in ('checked_at_utc', 'connection', 'core_metrics', 'error')
                            and not key.endswith('_detail')]
                label = ('Failed' if validation['core_metrics'] == 'Failed' else
                         'Partial' if any(value != 'SUCCESS' for value in optional) else 'Passed')
                issues = [(key, value) for key, value in validation.items()
                          if key not in ('checked_at_utc', 'connection', 'core_metrics', 'error')
                          and not key.endswith('_detail') and value != 'SUCCESS']
                check_labels = validation_check_labels(db_type)
                issues_html = ''.join(
                    f'<p>{escape(check_labels.get(key, key.replace("_", " ").title()))}: '
                    f'{escape(str(value))} — '
                    f'{escape(str(validation.get(key + "_detail", "See monitor details.")))}</p>'
                    for key, value in issues
                )
                if label == 'Failed' and validation.get('error'):
                    issues_html += f'<p>{escape(str(validation["error"]))}</p>'
                validation_summary = (
                    '<section class="detail-section"><h3>Live validation: '
                    f'{escape(label)}</h3>'
                    + ('<p class="section-note">Core collection succeeded, but the following optional '
                       'checks are incomplete:</p>' if label == 'Partial' else '')
                    + issues_html + '</section>'
                )
                html += f"""
                    <div class="metric">
                        <span class="metric-label">Live validation</span>
                        <span class="metric-value {'status-success' if label == 'Passed' else 'status-warning'}">{label}</span>
                    </div>
"""
                if issues:
                    html += '<div class="chart-empty"><strong>Unavailable checks</strong>' + issues_html + '</div>'
            snapshot_graphs = render_snapshot_graphs(db)
            html += snapshot_graphs
            html += """
                    <div class="view-details" aria-hidden="true">View details →</div>
                </div>
"""
            detail_sections = []
            if validation_summary:
                detail_sections.append(validation_summary)
            if db_type in ('sqlserver', 'snowflake', 'postgresql', 'docker', 'kubernetes'):
                if db_type in ('docker', 'kubernetes'):
                    container_content = (render_findings(ordered_findings) if findings else
                        '<p class="detail-empty">No flagged container states were observed; this is not a full health check.</p>')
                    if status == 'ERROR':
                        container_content = '<p class="detail-empty">Container diagnostics unavailable because collection failed.</p>'
                    detail_sections.append(
                        '<section class="detail-section"><h3>Performance findings and next steps</h3>' +
                        container_content +
                        '</section>'
                    )
            if db_type in ('sqlserver', 'snowflake', 'postgresql'):
                graph_content = (f'<div class="graph-grid">{snapshot_graphs}</div>' if status == 'SUCCESS' else
                                 '<p class="detail-empty">Graphs are unavailable because collection failed. '
                                 'Check the error below and refresh the monitor.</p>')
                detail_sections.append(
                    '<section class="detail-section"><h3>Graphs at a glance</h3>'
                    '<p class="section-note">Based on the latest collected data. '
                    'Snowflake account history can be delayed.</p>'
                    f'{graph_content}</section>'
                )
                if db_type == 'snowflake' and status == 'SUCCESS':
                    detail_sections.append(render_snowflake_databases(db))
                    detail_sections.append(render_warehouse_configuration(db))
                if status == 'SUCCESS':
                    content = (render_findings(ordered_findings) if findings else
                               '<p class="detail-empty">No configured performance signals triggered '
                               'in the collected metrics. This does not guarantee healthy performance.</p>')
                else:
                    content = ('<p class="detail-empty">Performance diagnosis unavailable because collection failed. '
                               'Check the error, connection settings, network access and monitoring permissions, '
                               'then refresh. Do not change database settings without confirming the cause.</p>')
                detail_sections.append(
                    '<section class="detail-section"><h3>Performance findings and next steps</h3>'
                    '<p class="section-note">Investigation leads, not confirmed root causes. '
                    'Review the evidence before making changes.</p>'
                    f'{content}</section>'
                )
            if db_type == 'snowflake' and status == 'SUCCESS':
                detail_sections.append(
                    '<section class="detail-section"><h3>Daily warehouse workload (UTC)</h3>'
                    '<p class="section-note">Rolling last 7 days; the first and current UTC dates may be partial. '
                    'Query history can lag 45 minutes; load and event history can lag 3 hours. '
                    'Missing dates and unavailable values are not zero. SSD cache is the fraction of scanned '
                    'bytes served from local disk cache, not result cache. Running and queued load are '
                    'averages of observed 5-minute intervals, not peak concurrent query counts. '
                    'Suspend/resume and cluster events are starts, not active cluster counts; '
                    'cluster events can also occur during warehouse suspend or resume. '
                    'See the daily history details below for sample counts and observed cluster counts.</p>'
                    '<p class="section-note">Investigate remote spill with query profiles and compare '
                    'warehouse sizing costs; compare queueing with workload concurrency and scaling policy. '
                    'Review suspend/resume frequency alongside cache behavior before adjusting auto-suspend.</p>'
                    f'{render_warehouse_daily_graphs(db)}</section>'
                )
                charts = ''.join((
                    render_line_chart('Snowflake query volume per hour (24h)',
                                      db.get('activity_trend', []), 'queries', 'queries'),
                    render_line_chart('Snowflake average query duration per hour (24h)',
                                      db.get('activity_trend', []), 'avg_execution_sec', 'seconds'),
                    render_line_chart('Snowflake average overload queue per hour (24h)',
                                      db.get('activity_trend', []), 'avg_queue_sec', 'seconds'),
                    render_line_chart('Snowflake local spill per hour (24h)',
                                      db.get('activity_trend', []), 'local_spill_gb', 'GB'),
                    render_line_chart('Snowflake remote spill per hour (24h)',
                                      db.get('activity_trend', []), 'remote_spill_gb', 'GB'),
                    render_line_chart('Snowflake warehouse credits per hour (24h)',
                                      db.get('credit_trend', []), 'credits', 'credits')
                ))
                if charts:
                    content = f'<div class="graph-grid">{charts}</div>'
                else:
                    content = ('<p class="detail-empty">No hourly history was collected. '
                               'Snowflake ACCOUNT_USAGE data may be delayed; check live validation and refresh later.</p>')
                detail_sections.append(
                    '<section class="detail-section"><h3>24-hour performance graphs</h3>'
                    f'{content}</section>'
                )
            elif db_type == 'sqlserver' and status == 'SUCCESS':
                query_store = db.get('query_store', {})
                charts = ''
                if query_store.get('status') == 'SUCCESS':
                    charts = ''.join((
                        render_line_chart('SQL Server Query Store executions per hour (24h)',
                                          query_store.get('trend', []), 'executions', 'executions'),
                        render_line_chart('SQL Server Query Store average duration per hour (24h)',
                                          query_store.get('trend', []), 'avg_duration_ms', 'milliseconds'),
                        render_line_chart('SQL Server Query Store average CPU per hour (24h)',
                                          query_store.get('trend', []), 'avg_cpu_ms', 'milliseconds')
                    ))
                reason = query_store.get('reason') or 'No Query Store history was collected for the last 24 hours.'
                content = (f'<div class="graph-grid">{charts}</div>' if charts else
                           f'<p class="detail-empty">{escape(str(reason))}</p>')
                detail_sections.append(
                    '<section class="detail-section"><h3>24-hour performance graphs</h3>'
                    f'{content}</section>'
                )
            for key, value in db.items():
                if key in ('name', 'type', 'status'):
                    continue
                if db_type == 'snowflake' and key == 'snowflake_databases' and status == 'SUCCESS':
                    continue
                label = str(key).replace('_', ' ').title()
                if db_type == 'snowflake' and key == 'clustering':
                    label = 'Table clustering (current database)'
                if db_type == 'sqlserver' and key in ('sessions', 'performance'):
                    label += ' (instance-wide)'
                key_labels = validation_check_labels(db_type) if key == 'live_validation' else None
                detail_sections.append(
                    f'<section class="detail-section"><h3>{escape(label)}</h3>'
                    f'{render_detail_value(value, key_labels)}</section>'
                )
            if not detail_sections:
                detail_sections.append('<p class="detail-empty">No metrics collected.</p>')
            dialogs.append(f"""
        <dialog id="{dialog_id}" aria-labelledby="{dialog_id}-title">
            <div class="dialog-header">
                <div><h2 id="{dialog_id}-title">{db_name}</h2><p>{escape(db_type.upper())} · {status}</p></div>
                <form method="dialog"><button class="close-details" type="submit">Close</button></form>
            </div>
            {''.join(detail_sections)}
        </dialog>
""")
        
        html += """
            </div>
        </div>
"""
    
    html += ''.join(dialogs)
    refresh_text = ('Refresh metrics to collect new data.' if setup_script else
                    f"Report reloads every {config.get('dashboard', {}).get('refresh_interval', 300) // 60} minutes. Run the monitor again to collect new data.")
    refresh_script = ('' if setup_script else
                      f"setTimeout(() => location.reload(), {config.get('dashboard', {}).get('refresh_interval', 300)} * 1000);")
    html += f"""
        <div class="refresh-info">
            {refresh_text}
        </div>
    </div>
    
    <script>
        const category = document.getElementById('database-type');
        const cards = document.querySelectorAll('.db-card');
        const sections = document.querySelectorAll('.env-section');
        function filterCards() {{
            let visible = 0;
            cards.forEach(card => {{
                card.hidden = category.value !== 'all' && card.dataset.dbType !== category.value;
                if (!card.hidden) visible++;
            }});
            sections.forEach(section => {{
                section.hidden = !section.querySelector('.db-card:not([hidden])');
            }});
            document.getElementById('no-results').hidden = visible !== 0;
            if (typeof updateSetup === 'function') updateSetup(category.value, visible);
        }}
        {setup_script}
        category.addEventListener('change', filterCards);
        filterCards();
        cards.forEach(card => card.addEventListener('click', () => {{
            document.getElementById(card.dataset.dialog).showModal();
        }}));
        {refresh_script}
    </script>
</body>
</html>
"""
    
    return html


def main():
    parser = argparse.ArgumentParser(description='Multi-Environment Database Monitoring Dashboard')
    parser.add_argument('--config', default='monitoring_environments.yaml', help='Config file path')
    parser.add_argument('--env', required=True, help='Environment(s) to monitor (dev,qa,prod or all)')
    parser.add_argument('--no-browser', action='store_true', help='Do not open browser')
    parser.add_argument('--debug', action='store_true', help='Enable debug logging')
    args = parser.parse_args()
    
    # Setup logging
    log_level = logging.DEBUG if args.debug else logging.INFO
    logging.basicConfig(
        level=log_level,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(f'monitoring_{datetime.now().strftime("%Y%m%d")}.log'),
            logging.StreamHandler()
        ]
    )
    
    # Load configuration
    try:
        config = load_config(args.config)
    except FileNotFoundError:
        logging.error(f"Config file not found: {args.config}")
        sys.exit(1)
    except (yaml.YAMLError, ValueError) as e:
        logging.error(f"Invalid configuration: {e}")
        sys.exit(1)
    
    # Determine which environments to monitor
    if args.env.lower() == 'all':
        envs_to_monitor = [e for e, c in config['environments'].items() if c.get('enabled', True)]
    else:
        envs_to_monitor = [e.strip() for e in args.env.split(',')]

    try:
        validate_config(config, env_names=envs_to_monitor)
    except ValueError as e:
        logging.error(f"Invalid configuration: {e}")
        sys.exit(1)
    
    # Collect metrics
    all_metrics = []
    has_collection_errors = False
    for env_name in envs_to_monitor:
        env_config = config['environments'][env_name]
        if not env_config.get('enabled', True):
            logging.info(f"Environment '{env_name}' is disabled, skipping")
            continue
        
        metrics = collect_environment_metrics(env_name, env_config, config.get('thresholds', {}))
        all_metrics.append(metrics)
        has_collection_errors = has_collection_errors or any(
            database.get('status') == 'ERROR'
            for database in metrics.get('databases', [])
        )
    
    # Generate dashboard
    logging.info("Generating HTML dashboard...")
    html = generate_html_dashboard(all_metrics, config)
    
    output_file = config.get('dashboard', {}).get('output_file', 'monitoring_dashboard.html')
    output_path = Path(output_file).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(html)
    
    print(f"\nDashboard report generated.")
    print(f"📊 File: {output_path}")
    
    if not args.no_browser and config.get('dashboard', {}).get('open_browser', True):
        print("🌐 Opening in browser...")
        webbrowser.open(f'file://{output_path}')
    
    logging.info("Dashboard generation complete")

    if has_collection_errors:
        logging.error("Monitoring completed with collection errors; see the dashboard")
        sys.exit(1)


if __name__ == '__main__':
    main()
