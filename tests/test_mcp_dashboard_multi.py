import os
import unittest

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


if __name__ == '__main__':
    unittest.main()
