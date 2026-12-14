"""Enterprise fixtures isolate configuration and recover from transient startup errors."""
import json
import os
from pathlib import Path
import runpy
import ssl
import sys
import tempfile
import urllib.error
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import redis_enterprise as fixture


class ConfigurationTests(unittest.TestCase):
    def test_defaults_and_environment_overrides(self):
        self.assertEqual(fixture.fixture_config({}), ('redis-dbt-enterprise', 16380, 19444))
        env = {'REDIS_DBT_FIXTURE_CONTAINER': 'redis-dbt-second',
               'REDIS_DBT_FIXTURE_DB_PORT': '26380',
               'REDIS_DBT_FIXTURE_API_PORT': '29444'}
        with patch.dict(os.environ, env, clear=True):
            loaded = runpy.run_path(fixture.__file__)
        self.assertEqual((loaded['CONTAINER'], loaded['DB_PORT'], loaded['API_PORT']),
                         ('redis-dbt-second', 26380, 29444))

    def test_invalid_settings_fail_before_startup(self):
        for variable, values in [
            ('REDIS_DBT_FIXTURE_CONTAINER', ['', '-invalid', 'name/child', 'name\n']),
            ('REDIS_DBT_FIXTURE_DB_PORT', ['', '0', '-1', '65536', 'text']),
            ('REDIS_DBT_FIXTURE_API_PORT', ['', '0', '-1', '65536', 'text']),
        ]:
            for value in values:
                with self.subTest(variable=variable, value=value):
                    with self.assertRaisesRegex(ValueError, variable):
                        fixture.fixture_config({variable: value})
        with self.assertRaisesRegex(ValueError, 'must differ'):
            fixture.fixture_config({'REDIS_DBT_FIXTURE_DB_PORT': '19444'})


class ConfiguredFixtureTests(unittest.TestCase):
    def setUp(self):
        self.settings = patch.multiple(fixture, CONTAINER='redis-dbt-second',
                                       DB_PORT=26380, API_PORT=29444)
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.container = {
            'Config': {'Labels': {fixture.LABEL: str(fixture.ROOT)}},
            'HostConfig': {'PortBindings': {
                '12000/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '26380'}],
                '9443/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '29444'}],
            }},
        }

    def test_create_and_restart_use_selected_name_and_loopback_ports(self):
        with patch.object(fixture.subprocess, 'run', return_value=Mock(returncode=1)) as inspect, \
             patch.object(fixture, 'command') as command:
            fixture.ensure_container()
        inspect.assert_called_once_with(['docker', 'inspect', 'redis-dbt-second'],
                                        capture_output=True, text=True)
        command.assert_called_once_with(
            'docker', 'run', '-d', '--name', 'redis-dbt-second',
            '--label', fixture.LABEL + '=' + str(fixture.ROOT), '--cap-add', 'SYS_RESOURCE',
            '-p', '127.0.0.1:26380:12000', '-p', '127.0.0.1:29444:9443', fixture.IMAGE)
        with patch.object(fixture.subprocess, 'run', return_value=Mock(
                returncode=0, stdout=json.dumps([self.container]))), \
             patch.object(fixture, 'command') as command:
            fixture.ensure_container()
        command.assert_called_once_with('docker', 'start', 'redis-dbt-second')

    def test_foreign_container_is_refused_even_with_matching_ports(self):
        for labels in ({fixture.LABEL: '/another/checkout'}, {}, None):
            self.container['Config']['Labels'] = labels
            with self.subTest(labels=labels), \
                 patch.object(fixture.subprocess, 'run', return_value=Mock(
                     returncode=0, stdout=json.dumps([self.container]))), \
                 patch.object(fixture, 'command') as command:
                with self.assertRaisesRegex(RuntimeError, 'REDIS_DBT_FIXTURE_CONTAINER'):
                    fixture.ensure_container()
                command.assert_not_called()

    def test_changed_ports_or_non_loopback_bindings_are_refused(self):
        bindings = self.container['HostConfig']['PortBindings']
        for internal in ('12000/tcp', '9443/tcp'):
            original = bindings[internal]
            for replacement in ([], [{'HostIp': '127.0.0.1', 'HostPort': '12345'}],
                                 [{'HostIp': '0.0.0.0', 'HostPort': original[0]['HostPort']}]):
                bindings[internal] = replacement
                with self.subTest(internal=internal, replacement=replacement), \
                     patch.object(fixture.subprocess, 'run', return_value=Mock(
                         returncode=0, stdout=json.dumps([self.container]))), \
                     patch.object(fixture, 'command') as command:
                    with self.assertRaisesRegex(RuntimeError, 'Owned container ports differ'):
                        fixture.ensure_container()
                    command.assert_not_called()
            bindings[internal] = original

    def test_clients_use_selected_host_ports(self):
        with patch.object(fixture.ssl, 'create_default_context'), \
             patch.object(fixture.urllib.request, 'urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b'{}'
            fixture.API({'admin_user': 'test', 'admin_password': 'test'}).call('GET', 'cluster')
        self.assertEqual(urlopen.call_args.args[0].full_url, 'https://localhost:29444/v1/cluster')
        with patch.object(fixture.socket, 'create_connection') as connect:
            client = fixture.Redis(tls=False)
            client.close()
        connect.assert_called_once_with(('127.0.0.1', 26380), timeout=5)

    def test_generated_environment_uses_selected_database_port(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(fixture, 'STATE', Path(directory)), \
             patch.object(fixture.os, 'umask'), \
             patch.object(fixture, 'certificates'), \
             patch.object(fixture, 'ensure_container'), \
             patch.object(fixture, 'API'), \
             patch.object(fixture, 'wait', return_value={'uid': 1}), \
             patch.object(fixture, 'verify'), \
             patch('builtins.print'):
            fixture.up()
            environment = (Path(directory) / 'env.sh').read_text()
        self.assertIn('export REDIS_URI=rediss://localhost:26380/0\n', environment)


class StartupTests(unittest.TestCase):
    def test_stale_verified_marker_fails_without_retry_or_tls_fallback(self):
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                failure = ssl.SSLCertVerificationError(1, 'untrusted certificate')
                failure.reason = 'CERTIFICATE_VERIFY_FAILED'
                if wrapped:
                    failure = urllib.error.URLError(failure)
                api = Mock()
                api.call.side_effect = failure
                with patch.object(fixture, 'API') as new_client, \
                     patch.object(fixture.time, 'sleep') as sleep:
                    with self.assertRaisesRegex(RuntimeError, 'Reset the dedicated fixture'):
                        fixture.wait(lambda: fixture.bootstrap_state(api, verified=True), 'bootstrap')
                api.call.assert_called_once_with('GET', 'bootstrap')
                new_client.assert_not_called()
                sleep.assert_not_called()

    def test_verified_reuse_preserves_the_verified_client(self):
        api = Mock()
        api.call.return_value = {'bootstrap_status': {'state': 'completed'}}
        self.assertEqual(fixture.bootstrap_state(api, verified=True), 'completed')
        api.call.assert_called_once_with('GET', 'bootstrap')

    def test_initial_bootstrap_does_not_hide_certificate_errors(self):
        api = Mock()
        failure = urllib.error.URLError(ssl.SSLCertVerificationError(1, 'untrusted certificate'))
        api.call.side_effect = failure
        with self.assertRaises(urllib.error.URLError) as raised:
            fixture.bootstrap_state(api, verified=False)
        self.assertIs(raised.exception, failure)

    def test_temporary_connection_failure_still_retries(self):
        api = Mock()
        api.call.side_effect = [urllib.error.URLError(ConnectionRefusedError()),
                               {'bootstrap_status': {'state': 'completed'}}]
        with patch.object(fixture.time, 'sleep') as sleep:
            result = fixture.wait(lambda: fixture.bootstrap_state(api, verified=True), 'bootstrap')
        self.assertEqual(result, 'completed')
        self.assertEqual(api.call.call_count, 2)
        sleep.assert_called_once()

    def test_permanent_api_error_is_not_reclassified_as_stale_ca(self):
        api = Mock()
        failure = fixture.APIError('GET', 'bootstrap', 401)
        api.call.side_effect = failure
        with self.assertRaises(fixture.APIError) as raised:
            fixture.bootstrap_state(api, verified=True)
        self.assertIs(raised.exception, failure)

    def test_certificate_install_retries_until_admin_credentials_propagate(self):
        check = Mock(side_effect=[
            fixture.APIError('PUT', 'cluster/certificates', 401),
            fixture.APIError('PUT', 'cluster/certificates', 403),
            fixture.APIError('PUT', 'cluster/certificates', 503),
            True,
        ])
        with patch.object(fixture.time, 'sleep') as sleep:
            self.assertTrue(fixture.wait(check, 'management certificate installation'))
        self.assertEqual(check.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

    def test_persistent_certificate_auth_failure_times_out(self):
        check = Mock(side_effect=fixture.APIError('PUT', 'cluster/certificates', 401))
        with patch.object(fixture.time, 'monotonic', side_effect=[0, 0, 2]), \
             patch.object(fixture.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'Timed out waiting for management'):
                fixture.wait(check, 'management certificate installation', seconds=1)
        check.assert_called_once()

    def test_other_auth_and_certificate_errors_fail_immediately(self):
        for method, path, code in [
            ('GET', 'cluster', 401),
            ('POST', 'users', 401),
            ('POST', 'users', 403),
            ('PUT', 'cluster/certificates', 400),
        ]:
            with self.subTest(method=method, path=path, code=code):
                error = fixture.APIError(method, path, code)
                check = Mock(side_effect=error)
                with patch.object(fixture.time, 'sleep') as sleep:
                    with self.assertRaises(fixture.APIError) as raised:
                        fixture.wait(check, 'startup')
                self.assertIs(raised.exception, error)
                check.assert_called_once()
                sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
