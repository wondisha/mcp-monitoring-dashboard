#!/usr/bin/env python3
"""Local interactive setup and monitoring dashboard."""

import argparse
import hmac
import json
import logging
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

import yaml

from mcp_dashboard_multi import (
    DatabaseMonitor,
    collect_environment_metrics,
    generate_html_dashboard,
    load_config,
    validate_config,
)


SETUP_HTML = """
<style>
    .setup-panel { background: white; padding: 18px 22px; border: 1px solid #dde5f1; border-radius: 14px; margin-bottom: 20px; box-shadow: 0 6px 20px #1d32550b; }
    .setup-actions { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
    .setup-panel button, #setup-toggle, #refresh-metrics { padding: 10px 16px; border: 1px solid #3156bb; border-radius: 8px; background: #3156bb; color: white; cursor: pointer; font: inherit; font-size: 13px; font-weight: 600; }
    .setup-panel button:hover { background: #25459d; }
    .setup-panel button:disabled { opacity: .6; cursor: wait; }
    .setup-panel button:focus-visible, .setup-panel input:focus-visible, .setup-panel select:focus-visible { outline: 3px solid #6d8bea; outline-offset: 2px; }
    .setup-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; margin-top: 15px; }
    .setup-form label { display: block; font-weight: 600; margin-bottom: 4px; }
    .setup-form input:not([type=checkbox]), .setup-form select { width: 100%; padding: 9px; border: 1px solid #bcc9da; border-radius: 7px; font: inherit; }
    .setup-form .checkbox { display: flex; align-items: center; gap: 8px; }
    .setup-form .checkbox label { margin: 0; }
    .setup-help { margin-top: 10px; color: #4b5563; }
    .setup-error { color: #b91c1c; margin-top: 10px; overflow-wrap: anywhere; }
    .setup-submit { grid-column: 1 / -1; }
</style>
<div class="setup-panel">
    <div class="setup-actions">
        <button id="setup-toggle" type="button" hidden>Add monitor</button>
        <button id="refresh-metrics" type="button">Refresh metrics &amp; validate</button>
    </div>
    <div id="setup-pane" hidden>
        <h2 id="setup-title">Add monitor</h2>
        <p class="setup-help">Credentials and added monitors are kept in memory only until this app stops.</p>
        <form id="setup-form" class="setup-form" autocomplete="off">
            <div data-types="sqlserver snowflake postgresql nslookup docker kubernetes">
                <label for="monitor-name">Monitor name</label>
                <input id="monitor-name" name="name" required maxlength="200">
            </div>
            <div data-types="sqlserver">
                <label for="sql-server">SQL Server name</label>
                <input id="sql-server" name="server" required maxlength="512">
            </div>
            <div data-types="sqlserver postgresql">
                <label for="database">Database (initial connection)</label>
                <input id="database" name="database" required maxlength="512">
            </div>
            <div data-types="sqlserver">
                <label for="sql-auth">Authentication</label>
                <select id="sql-auth" name="auth"><option value="windows">Windows Authentication</option><option value="sql">SQL Authentication</option></select>
            </div>
            <div data-types="snowflake">
                <label for="sf-account">Snowflake account identifier</label>
                <input id="sf-account" name="account" required maxlength="512">
            </div>
            <div data-types="snowflake">
                <label for="sf-warehouse">Snowflake warehouse</label>
                <input id="sf-warehouse" name="warehouse" required maxlength="512">
            </div>
            <div data-types="snowflake">
                <label for="sf-database">Snowflake database (optional)</label>
                <input id="sf-database" name="sf_database" maxlength="512">
            </div>
            <div data-types="snowflake">
                <label for="sf-role">Snowflake role (optional)</label>
                <input id="sf-role" name="role" maxlength="512">
            </div>
            <div data-types="postgresql">
                <label for="pg-host">PostgreSQL host</label>
                <input id="pg-host" name="host" required maxlength="512">
            </div>
            <div data-types="postgresql">
                <label for="pg-port">PostgreSQL port</label>
                <input id="pg-port" name="port" type="number" min="1" max="65535" value="5432" required>
            </div>
            <div data-types="postgresql">
                <label for="pg-ssl">PostgreSQL TLS mode</label>
                <select id="pg-ssl" name="sslmode"><option value="verify-full">Verify certificate and host</option><option value="verify-ca">Verify certificate</option><option value="require">Require TLS</option><option value="prefer">Prefer TLS</option></select>
            </div>
            <div data-types="nslookup">
                <label for="dns-hostname">Hostname</label>
                <input id="dns-hostname" name="hostname" required maxlength="512">
            </div>
            <p class="setup-help" data-types="docker kubernetes">Uses the current local CLI context and its credentials. Kubernetes requires permission to list pods in all namespaces.</p>
            <div data-types="sqlserver snowflake postgresql" data-sql-password="true">
                <label for="db-user">Username</label>
                <input id="db-user" name="user" required maxlength="512" autocomplete="off">
            </div>
            <div data-types="sqlserver snowflake postgresql" data-sql-password="true">
                <label for="db-password">Password</label>
                <input id="db-password" name="password" type="password" required maxlength="512" autocomplete="new-password">
            </div>
            <div class="checkbox" data-types="sqlserver">
                <input id="sql-discover" name="discover_databases" type="checkbox" checked>
                <label for="sql-discover">Discover user databases</label>
            </div>
            <div class="checkbox" data-types="sqlserver">
                <input id="sql-encrypt" name="encrypt" type="checkbox" checked>
                <label for="sql-encrypt">Encrypt and verify SQL Server certificate (recommended for remote servers)</label>
            </div>
            <div class="setup-submit"><button type="submit">Connect and collect metrics</button></div>
        </form>
    </div>
    <p id="setup-message" class="setup-error" role="status" aria-live="polite"></p>
</div>
"""


SETUP_SCRIPT = """
const setupToken = TOKEN_PLACEHOLDER;
const setupPane = document.getElementById('setup-pane');
const setupToggle = document.getElementById('setup-toggle');
const setupForm = document.getElementById('setup-form');
const setupMessage = document.getElementById('setup-message');
const refreshButton = document.getElementById('refresh-metrics');
const initialCategory = new URLSearchParams(location.search).get('category');
if ([...category.options].some(option => option.value === initialCategory)) category.value = initialCategory;
let paneCategory = '';
function updateFields() {
    const type = category.value;
    const sqlPassword = document.getElementById('sql-auth').value === 'sql';
    setupForm.querySelectorAll('[data-types]').forEach(group => {
        const enabled = group.dataset.types.split(' ').includes(type) &&
            !(type === 'sqlserver' && group.dataset.sqlPassword && !sqlPassword);
        group.hidden = !enabled;
        group.querySelectorAll('input, select').forEach(input => { input.disabled = !enabled; });
    });
}
function updateSetup(type, visible) {
    setupToggle.hidden = type === 'all';
    if (paneCategory !== type) {
        setupForm.reset();
        setupPane.hidden = type === 'all' || visible !== 0;
        paneCategory = type;
        setupMessage.textContent = '';
    }
    document.getElementById('setup-title').textContent =
        type === 'all' ? 'Add monitor' : 'Add ' + category.selectedOptions[0].textContent + ' monitor';
    updateFields();
}
document.getElementById('sql-auth').addEventListener('change', updateFields);
setupToggle.addEventListener('click', () => { setupPane.hidden = !setupPane.hidden; });
async function submitRequest(path, body) {
    const response = await fetch(path, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Dashboard-Token': setupToken},
        body: JSON.stringify(body)
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Request failed');
    return result;
}
setupForm.addEventListener('submit', async event => {
    event.preventDefault();
    setupMessage.textContent = 'Connecting and collecting metrics…';
    const button = setupForm.querySelector('button[type=submit]');
    button.disabled = true;
    const body = Object.fromEntries(new FormData(setupForm).entries());
    body.type = category.value;
    body.discover_databases = document.getElementById('sql-discover').checked;
    body.encrypt = document.getElementById('sql-encrypt').checked;
    try {
        await submitRequest('/api/monitors', body);
        document.getElementById('db-password').value = '';
        location.search = '?category=' + encodeURIComponent(category.value);
    } catch (error) {
        setupMessage.textContent = error.message;
        button.disabled = false;
    }
});
refreshButton.addEventListener('click', async () => {
    setupMessage.textContent = 'Connecting, validating and refreshing metrics…';
    refreshButton.disabled = true;
    try {
        await submitRequest('/api/refresh', {});
        location.search = '?category=' + encodeURIComponent(category.value);
    } catch (error) {
        setupMessage.textContent = error.message;
        refreshButton.disabled = false;
    }
});
"""


def build_target(data):
    """Validate form input and build a transient monitor configuration."""
    if not isinstance(data, dict):
        raise ValueError('Expected a JSON object')

    def field(name, required=True):
        value = data.get(name, '')
        if not isinstance(value, str) or len(value) > 512 or '\x00' in value:
            raise ValueError(f'Invalid {name}')
        value = value if name == 'password' else value.strip()
        if required and not value:
            raise ValueError(f'{name} is required')
        return value

    db_type = field('type')
    name = field('name')
    target = {'type': db_type, 'name': name}
    if db_type == 'sqlserver':
        auth = field('auth')
        if auth not in ('windows', 'sql'):
            raise ValueError('Invalid SQL Server authentication')
        target.update(server=field('server'), database=field('database'), auth=auth)
        for key in ('discover_databases', 'encrypt'):
            value = data.get(key, False)
            if not isinstance(value, bool):
                raise ValueError(f'Invalid {key}')
            target[key] = value
        if auth == 'sql':
            target.update(username=field('user'), password=field('password'), password_is_literal=True)
    elif db_type == 'snowflake':
        target.update(account=field('account'), warehouse=field('warehouse'),
                      user=field('user'), password=field('password'), password_is_literal=True)
        for source, key in (('sf_database', 'database'), ('role', 'role')):
            value = field(source, required=False)
            if value:
                target[key] = value
    elif db_type == 'postgresql':
        port = field('port')
        if not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise ValueError('Invalid PostgreSQL port')
        sslmode = field('sslmode')
        if sslmode not in ('verify-full', 'verify-ca', 'require', 'prefer'):
            raise ValueError('Invalid PostgreSQL TLS mode')
        target.update(host=field('host'), port=int(port), database=field('database'),
                      user=field('user'), password=field('password'), sslmode=sslmode,
                      password_is_literal=True)
    elif db_type == 'nslookup':
        target['hostname'] = field('hostname')
    elif db_type in ('docker', 'kubernetes'):
        pass
    else:
        raise ValueError('Unsupported monitor type')
    return target


def redact(value, password):
    if not password:
        return value
    if isinstance(value, str):
        return value.replace(password, '[REDACTED]')
    if isinstance(value, dict):
        return {key: redact(item, password) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, password) for item in value]
    return value


class DashboardServer(HTTPServer):
    def __init__(self, address, config, env_name):
        super().__init__(address, DashboardHandler)
        self.config = config
        self.env_name = env_name
        self.env_config = config['environments'][env_name]
        self.targets = []
        self.token = secrets.token_urlsafe(32)
        self.metrics = {'name': self.env_config['name'], 'databases': []}

    def collect(self, targets):
        env = {'name': self.env_config['name'], 'databases': targets}
        return collect_environment_metrics(self.env_name, env, self.config.get('thresholds', {}))

    def refresh(self):
        results = self.collect(self.env_config.get('databases', []))
        for target in self.targets:
            new_results = self.collect([target])
            results['databases'].extend(redact(new_results['databases'], target.get('password', '')))
        self.metrics = results


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def _respond(self, status, content, content_type):
        body = content.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, value):
        self._respond(status, json.dumps(value), 'application/json; charset=utf-8')

    def _valid_host(self):
        host = f'127.0.0.1:{self.server.server_port}'
        return (self.client_address[0] == '127.0.0.1' and
                self.headers.get('Host') in (host, '127.0.0.1' if self.server.server_port == 80 else host))

    def _redact_error(self, error, target):
        message = str(error)
        for existing in self.server.env_config.get('databases', []) + self.server.targets + ([target] if target else []):
            message = DatabaseMonitor(existing, {})._error_message(message)
        return message

    def do_GET(self):
        if not self._valid_host():
            return self._json(403, {'error': 'Invalid host'})
        if urlsplit(self.path).path != '/':
            return self._json(404, {'error': 'Not found'})
        script = SETUP_SCRIPT.replace('TOKEN_PLACEHOLDER', json.dumps(self.server.token))
        html = generate_html_dashboard([self.server.metrics], self.server.config,
                                       setup_html=SETUP_HTML, setup_script=script)
        self._respond(200, html, 'text/html; charset=utf-8')

    def do_POST(self):
        expected_origin = ('http://127.0.0.1' if self.server.server_port == 80
                           else f'http://127.0.0.1:{self.server.server_port}')
        token = self.headers.get('X-Dashboard-Token', '')
        if (not self._valid_host() or self.headers.get('Origin') != expected_origin or
                not hmac.compare_digest(token.encode('utf-8'), self.server.token.encode('ascii'))):
            return self._json(403, {'error': 'Unauthorized request'})
        if self.headers.get_content_type() != 'application/json':
            return self._json(415, {'error': 'JSON is required'})
        target = None
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 16384:
                raise ValueError('Invalid request size')
            data = json.loads(self.rfile.read(length))
            if urlsplit(self.path).path == '/api/refresh':
                self.server.refresh()
                return self._json(200, {'ok': True})
            if urlsplit(self.path).path != '/api/monitors':
                return self._json(404, {'error': 'Not found'})
            target = build_target(data)
            results = self.server.collect([target])
            databases = redact(results['databases'], target.get('password', ''))
            if not databases:
                raise ValueError('No monitor results returned')
            if all(item.get('status') != 'SUCCESS' for item in databases):
                raise ValueError('; '.join(str(item.get('error', 'Collection failed')) for item in databases))
            self.server.targets.append(target)
            self.server.metrics['databases'].extend(databases)
            self._json(200, {'ok': True})
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
            self._json(400, {'error': self._redact_error(error, target)})
        except Exception as error:
            message = self._redact_error(error, target)
            logging.error("Dashboard request failed: %s", message)
            self._json(500, {'error': 'Monitoring failed: ' + message})


def main():
    parser = argparse.ArgumentParser(description='Local interactive database monitoring dashboard')
    parser.add_argument('--config', default='monitoring_wondi.yaml', help='Initial configuration file')
    parser.add_argument('--env', default='dev', help='Environment to monitor')
    parser.add_argument('--port', type=int, default=0, help='Local port (default: automatic)')
    parser.add_argument('--no-browser', action='store_true', help='Print URL without opening browser')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
    try:
        config = load_config(args.config)
        validate_config(config, [args.env])
        if not config['environments'][args.env].get('enabled', True):
            raise ValueError(f"Environment '{args.env}' is disabled")
        if not 0 <= args.port <= 65535:
            raise ValueError('Port must be between 0 and 65535')
        server = DashboardServer(('127.0.0.1', args.port), config, args.env)
    except (OSError, ValueError, yaml.YAMLError) as error:
        parser.exit(1, f'Unable to start dashboard: {error}\n')
    with server:
        server.refresh()
        url = f'http://127.0.0.1:{server.server_port}/'
        print(f'Dashboard: {url}\nPress Ctrl+C to stop.', flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print('\nDashboard stopped.')


if __name__ == '__main__':
    main()
