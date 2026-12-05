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
import webbrowser
from html import escape
from dotenv import load_dotenv
from datetime import datetime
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


class SQLServerMonitor(DatabaseMonitor):
    """SQL Server monitoring"""

    def _connect(self):
        def quote(value):
            return '{' + str(value).replace('}', '}}') + '}'

        conn_str = (
            'DRIVER={ODBC Driver 17 for SQL Server};'
            f"SERVER={quote(self.config['server'])};"
            f"DATABASE={quote(self.config['database'])};"
            'APP={MCP Monitoring Dashboard};'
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
            return {'name': self.name, 'type': 'sqlserver',
                    'status': 'ERROR', 'error': 'pyodbc not installed'}
            
        metrics = {
            'name': self.name,
            'type': 'sqlserver',
            'sessions': {},
            'storage': {},
            'performance': {},
            'index_health': [],
            'top_queries': [],
            'blocked_requests': []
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
                  AND (s.program_name IS NULL OR s.program_name <> 'MCP Monitoring Dashboard')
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
        
        return metrics
    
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
    
    def collect_metrics(self):
        if not snowflake:
            return {'name': self.name, 'type': 'snowflake',
                    'status': 'ERROR', 'error': 'snowflake-connector-python not installed'}
            
        metrics = {
            'name': self.name,
            'type': 'snowflake',
            'warehouses': [],
            'credits': {},
            'storage': [],
            'queries': {},
            'spill': {},
            'expensive_queries': []
        }
        
        conn = None
        cursor = None
        try:
            # Get password from environment variable
            password = self._get_password()
            
            conn = snowflake.connector.connect(
                user=self.config['user'],
                password=password,
                account=self.config['account'],
                warehouse=self.config.get('warehouse'),
                database=self.config.get('database'),
                schema=self.config.get('schema', 'PUBLIC'),
                role=self.config.get('role')
            )
            cursor = conn.cursor()
            
            # Warehouse utilization
            cursor.execute("""
                SELECT 
                    warehouse_name,
                    COUNT(*) as query_count,
                    AVG(execution_time) / 1000 as avg_execution_sec
                FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
                WHERE start_time >= DATEADD(HOUR, -1, CURRENT_TIMESTAMP())
                AND warehouse_name IS NOT NULL
                GROUP BY warehouse_name
                ORDER BY query_count DESC
                LIMIT 5
            """)
            for row in cursor.fetchall():
                metrics['warehouses'].append({
                    'name': row[0],
                    'queries': row[1],
                    'avg_exec': round(row[2], 2) if row[2] else 0
                })
            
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
                    total_elapsed_time, queued_overload_time,
                    bytes_spilled_to_local_storage, bytes_spilled_to_remote_storage
                FROM SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY
                WHERE start_time >= DATEADD(HOUR, -1, CURRENT_TIMESTAMP())
                ORDER BY total_elapsed_time DESC
                LIMIT 10
            """)
            for row in cursor.fetchall():
                metrics['expensive_queries'].append({
                    'query_id': row[0], 'warehouse': row[1], 'database': row[2],
                    'status': row[3], 'elapsed_ms': row[4], 'queue_ms': row[5],
                    'local_spill_bytes': row[6], 'remote_spill_bytes': row[7]
                })
            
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
        
        return metrics


class PostgreSQLMonitor(DatabaseMonitor):
    """PostgreSQL monitoring"""
    
    def collect_metrics(self):
        if not psycopg2:
            return {'name': self.name, 'type': 'postgresql',
                    'status': 'ERROR', 'error': 'psycopg2 not installed'}
            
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


def render_detail_value(value):
    """Render collected metrics as escaped HTML without embedding data in scripts."""
    if isinstance(value, dict):
        if not value:
            return '<p class="detail-empty">No data collected.</p>'
        rows = ''.join(
            f'<dt>{escape(str(key).replace("_", " ").title())}</dt>'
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
        queued = [q for q in queries if q.get('queue_ms') is not None
                  and q['queue_ms'] >= queue_limit * 1000]
        if queued:
            max_queue = max(q['queue_ms'] for q in queued) / 1000
            add('Critical' if max_queue >= critical else 'Warning',
                f'{len(queued)} of the 10 longest queries queued for at least {queue_limit} seconds; '
                f'maximum {max_queue:g} seconds.',
                'Inspect warehouse concurrency and query history; consider workload isolation or '
                'scaling the warehouse after reviewing cost.')
    return findings


def generate_html_dashboard(all_metrics, config, *, setup_html='', setup_script=''):
    """Generate multi-environment HTML dashboard"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    
    html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>Multi-Environment Monitoring Dashboard</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{ font-family: 'Segoe UI', sans-serif; background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); padding: 20px; }}
        .container {{ max-width: 1600px; margin: 0 auto; }}
        .header {{ background: white; padding: 20px 30px; border-radius: 10px; margin-bottom: 20px; box-shadow: 0 4px 6px rgba(0,0,0,0.1); }}
        .header h1 {{ color: #333; margin-bottom: 5px; }}
        .timestamp {{ color: #666; font-size: 14px; }}
        .env-section {{ background: white; border-radius: 10px; padding: 20px; margin-bottom: 20px; box-shadow: 0 4px 6px rgba(0,0,0,0.1); }}
        .env-title {{ font-size: 24px; color: #667eea; border-bottom: 2px solid #667eea; padding-bottom: 10px; margin-bottom: 15px; }}
        .db-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(350px, 1fr)); gap: 15px; }}
        .db-card {{ background: #f9fafb; border-radius: 8px; padding: 15px; border-left: 4px solid #667eea; }}
        .db-card {{ cursor: pointer; }}
        .db-card.error {{ border-left-color: #ef4444; }}
        .db-name {{ font-size: 18px; font-weight: bold; color: #333; margin-bottom: 10px; }}
        .db-details-trigger {{ display: block; border: 0; padding: 0; background: none; color: #3730a3; text-align: left; font: inherit; cursor: pointer; }}
        .db-details-trigger:hover {{ text-decoration: underline; }}
        .db-details-trigger:focus-visible, select:focus-visible, .close-details:focus-visible {{ outline: 3px solid #4338ca; outline-offset: 3px; }}
        .view-details {{ color: #4338ca; font-size: 13px; margin-top: 12px; }}
        .filters {{ display: flex; align-items: center; gap: 10px; margin-top: 16px; }}
        .filters select {{ padding: 8px; border: 1px solid #9ca3af; border-radius: 4px; background: white; font: inherit; }}
        .no-results {{ background: white; padding: 20px; border-radius: 8px; margin-bottom: 15px; }}
        [hidden] {{ display: none !important; }}
        dialog {{ width: min(800px, 94vw); max-height: 85vh; margin: auto; padding: 24px; border: 0; border-radius: 10px; box-shadow: 0 8px 30px #0005; overflow: auto; }}
        dialog::backdrop {{ background: #0009; }}
        .dialog-header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 16px; }}
        .close-details {{ border: 1px solid #a5b4fc; background: #eef2ff; padding: 8px 12px; border-radius: 4px; cursor: pointer; }}
        .detail-section {{ border-top: 1px solid #e5e7eb; padding: 14px 0; overflow-wrap: anywhere; }}
        .detail-section h3 {{ color: #3730a3; margin-bottom: 8px; }}
        .detail-list {{ display: grid; grid-template-columns: minmax(120px, 1fr) 2fr; gap: 8px; }}
        .detail-list dt {{ font-weight: 600; }}
        .detail-list dd {{ margin: 0; }}
        .detail-items {{ padding-left: 24px; }}
        .detail-items > li {{ margin: 8px 0; }}
        .detail-empty {{ color: #6b7280; }}
        .db-type {{ display: inline-block; padding: 3px 10px; border-radius: 12px; font-size: 11px; font-weight: bold; margin-bottom: 10px; }}
        .db-type.sqlserver {{ background: #dbeafe; color: #1e40af; }}
        .db-type.snowflake {{ background: #dbeafe; color: #0369a1; }}
        .db-type.postgresql {{ background: #dbeafe; color: #075985; }}
        .db-type.nslookup {{ background: #dcfce7; color: #166534; }}
        .metric {{ display: flex; justify-content: space-between; padding: 8px 0; border-bottom: 1px solid #e5e7eb; }}
        .metric-label {{ color: #666; font-size: 13px; }}
        .metric-value {{ font-weight: bold; color: #333; }}
        .status-success {{ color: #10b981; }}
        .status-warning {{ color: #f59e0b; }}
        .status-error {{ color: #ef4444; }}
        .badge {{ display: inline-block; padding: 3px 8px; border-radius: 4px; font-size: 11px; font-weight: bold; }}
        .badge-success {{ background: #d1fae5; color: #065f46; }}
        .badge-error {{ background: #fee2e2; color: #991b1b; }}
        .refresh-info {{ text-align: center; color: white; margin-top: 20px; font-size: 14px; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>🖥️ Multi-Environment Database Monitoring Dashboard</h1>
            <div class="timestamp">Last Updated: {timestamp}</div>
            <div class="filters">
                <label for="database-type">Category</label>
                <select id="database-type">
                    <option value="all">All categories</option>
                    <option value="sqlserver">SQL Server</option>
                    <option value="snowflake">Snowflake</option>
                    <option value="postgresql">PostgreSQL</option>
                    <option value="nslookup">DNS</option>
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
            <div class="env-title">🌍 {env_name} Environment ({len(databases)} databases)</div>
            <div class="db-grid">
"""
        
        for db_index, db in enumerate(databases):
            db_name = escape(str(db.get('name', 'Unknown')))
            db_type = str(db.get('type', 'unknown'))
            safe_db_type = escape(db_type, quote=True)
            status = escape(str(db.get('status', 'UNKNOWN')))
            dialog_id = f'database-details-{env_index}-{db_index}'
            findings = performance_findings(db, config.get('thresholds', {}))
            
            card_class = 'db-card error' if status == 'ERROR' else 'db-card'
            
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
                    html += f"""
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
                html += f"""
                    <div class="metric">
                        <span class="metric-label">Performance findings</span>
                        <span class="metric-value status-warning">{len(findings)}</span>
                    </div>
"""
            html += """
                    <div class="view-details" aria-hidden="true">View details →</div>
                </div>
"""
            detail_sections = []
            if db_type in ('sqlserver', 'snowflake', 'postgresql'):
                if status == 'SUCCESS':
                    content = (render_detail_value(findings) if findings else
                               '<p class="detail-empty">No configured performance signals triggered '
                               'in the collected metrics. This does not guarantee healthy performance.</p>')
                else:
                    content = '<p class="detail-empty">Performance diagnosis unavailable because collection failed.</p>'
                detail_sections.append(
                    '<section class="detail-section"><h3>Performance findings and next steps</h3>'
                    f'{content}</section>'
                )
            for key, value in db.items():
                if key in ('name', 'type', 'status'):
                    continue
                label = str(key).replace('_', ' ').title()
                if db_type == 'sqlserver' and key in ('sessions', 'performance'):
                    label += ' (instance-wide)'
                detail_sections.append(
                    f'<section class="detail-section"><h3>{escape(label)}</h3>'
                    f'{render_detail_value(value)}</section>'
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
