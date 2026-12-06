import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class LegacyDashboardTests(unittest.TestCase):
    def test_browser_opens_absolute_report_uri(self):
        script = Path(__file__).resolve().parents[1] / 'mcp_dashboard_web.py'
        runner = """
import runpy, sys, types
from pathlib import Path
module = runpy.run_path(sys.argv[1])
main = module['main']
main.__globals__.update({
    'pyodbc': True, 'snowflake': True,
    'SNOWFLAKE_ACCOUNT': 'account', 'SNOWFLAKE_USER': 'user',
    'SNOWFLAKE_PASSWORD': 'password',
    'collect_sql_server_metrics': lambda: {},
    'collect_snowflake_metrics': lambda: {},
    'generate_html_dashboard': lambda sql, snowflake: '<html>report</html>',
})
sys.modules['webbrowser'] = types.SimpleNamespace(
    open=lambda url: Path('browser-uri.txt').write_text(url, encoding='utf-8'))
main()
"""
        with tempfile.TemporaryDirectory(prefix='dashboard path ') as directory:
            subprocess.run([sys.executable, '-c', runner, str(script)], cwd=directory,
                           check=True, capture_output=True, text=True)
            report = Path(directory) / 'monitoring_dashboard.html'
            self.assertEqual(report.read_text(encoding='utf-8'), '<html>report</html>')
            self.assertEqual((Path(directory) / 'browser-uri.txt').read_text(encoding='utf-8'),
                             report.as_uri())


if __name__ == '__main__':
    unittest.main()
