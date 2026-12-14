"""RBAC setup follows the local management endpoint and handles missing CLI assets."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rbac_fixture as fixture


class ManagementTests(unittest.TestCase):
    def test_local_management_uses_configured_api_port(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / '.redis-enterprise'
            state.mkdir()
            (state / 'credentials.json').write_text(json.dumps(
                {'admin_user': 'test', 'admin_password': 'test'}))
            for env, expected in [({}, '19444'), ({'REDIS_DBT_FIXTURE_API_PORT': '29444'}, '29444')]:
                with self.subTest(env=env), patch.object(fixture, 'ROOT', root), \
                     patch.dict(fixture.os.environ, env, clear=True), \
                     patch.object(fixture.ssl, 'create_default_context') as context:
                    _, config = fixture.management()
                self.assertEqual(config['api_url'], 'https://localhost:' + expected)
                context.assert_called_once_with(cafile=str(state / 'ca.crt'))

    def test_explicit_management_settings_override_local_fixture(self):
        env = {'REDIS_DBT_FIXTURE_API_PORT': '29444',
               'REDIS_RBAC_API_URL': 'https://example.test:9443/',
               'REDIS_RBAC_API_USERNAME': 'test', 'REDIS_RBAC_API_PASSWORD': 'test',
               'REDIS_RBAC_API_CA_FILE': '/test/ca.crt'}
        with patch.dict(fixture.os.environ, env, clear=True), \
             patch.object(fixture.ssl, 'create_default_context') as context:
            _, config = fixture.management()
        self.assertEqual(config['api_url'], 'https://example.test:9443')
        context.assert_called_once_with(cafile='/test/ca.crt')


class DriverCLITests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        for patcher in (patch.object(fixture, 'ROOT', Path(root.name)),
                        patch.dict(fixture.os.environ, {}, clear=False),
                        patch.object(fixture.subprocess, 'check_output', return_value='v0.0.34\n'),
                        patch.object(fixture, 'build_cli', return_value='/built/redis-adbc')):
            patcher.start()
            self.addCleanup(patcher.stop)
        fixture.os.environ.pop('REDIS_ADBC_CLI', None)
        self.target = Path(root.name) / 'v1' / 'driver' / 'redis-adbc-v0.0.34'

    def download_fails(self, stderr):
        failed = subprocess.CompletedProcess(['gh', 'release', 'download'], 1, stderr=stderr)
        return patch.object(fixture.subprocess, 'run', return_value=failed)

    def test_missing_assets_build_the_cli_from_source(self):
        for stderr in ('no assets match the file pattern\n', 'release not found\n'):
            with self.subTest(stderr=stderr), self.download_fails(stderr), \
                 patch.object(fixture.sys, 'stderr'):
                fixture.build_cli.reset_mock()
                self.assertEqual(fixture.driver_cli(), '/built/redis-adbc')
                fixture.build_cli.assert_called_once_with('v0.0.34', self.target)

    def test_other_download_errors_fail_without_building(self):
        with self.download_fails('HTTP 502: Bad Gateway\n'), patch.object(fixture.sys, 'stderr'):
            with self.assertRaises(subprocess.CalledProcessError):
                fixture.driver_cli()
        fixture.build_cli.assert_not_called()

    def test_a_cached_cli_is_reused(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_text('')
        with patch.object(fixture.subprocess, 'run') as run:
            self.assertEqual(fixture.driver_cli(), str(self.target))
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
