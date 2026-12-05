"""The driver CLI download must survive a release whose assets aren't uploaded yet."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rbac_fixture as fixture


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
