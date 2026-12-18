"""Release version updates must change every recorded version or stop the release."""
import contextlib
import io
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
import set_release_version
import verify_release

FILES = [path for path, _, _ in set_release_version.PACKAGE + set_release_version.DOCS]


class SetReleaseVersionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for path in set(FILES):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / path, self.root / path)

    def run_quietly(self, *args, **kwargs):
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            changed = set_release_version.set_version(*args, root=self.root, **kwargs)
        return changed, warnings.getvalue()

    def test_updates_the_repository_files_to_a_verifiable_release(self):
        changed, warnings = self.run_quietly('9.8.7', driver='v9.8.7')
        self.assertEqual(warnings, '')
        self.assertEqual(set(changed), set(FILES))
        verify_release.verify_source('v9.8.7', self.root / 'v1/adapter')
        lock = (self.root / 'v1/uv.lock').read_text()
        self.assertIn('name = "dbt-redis-adbc"\nversion = "9.8.7"\nsource = { editable = "adapter" }', lock)
        guide = (self.root / 'docs/INSTALLATION.md').read_text()
        self.assertIn('dbt-redis-adbc==9.8.7', guide)
        self.assertIn('`redis_adbc: 9.8.7`', guide)
        self.assertIn('\nDRIVER_VERSION=v9.8.7\n', guide)
        self.assertIn('redis-adbc-driver/releases/tag/v9.8.7', guide)
        self.assertIn('**dbt-redis-adbc 9.8.7**, **Redis ADBC driver 9.8.7**', guide)
        for path in ('README.md', 'v1/adapter/README.md'):
            self.assertIn('dbt-redis-adbc==9.8.7', (self.root / path).read_text())

    def test_only_the_adapter_lock_entry_changes(self):
        before = (self.root / 'v1/uv.lock').read_text().splitlines()
        self.run_quietly('9.8.7')
        after = (self.root / 'v1/uv.lock').read_text().splitlines()
        self.assertEqual(len(before), len(after))
        changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
        self.assertEqual(len(changed), 1)
        self.assertEqual(after[changed[0] - 1:changed[0] + 1],
                         ['name = "dbt-redis-adbc"', 'version = "9.8.7"'])

    def test_github_only_release_keeps_pypi_installation_guides(self):
        changed, warnings = self.run_quietly('9.8.7', driver='v9.8.7', skip_install_docs=True)
        self.assertEqual(warnings, '')
        self.assertEqual(set(changed), {path for path, _, _ in set_release_version.PACKAGE})
        verify_release.verify_source('v9.8.7', self.root / 'v1/adapter')
        for path, _, _ in set_release_version.DOCS:
            self.assertEqual((self.root / path).read_text(), (REPO / path).read_text())

    def test_driver_snippet_is_left_alone_without_a_driver(self):
        guide = (self.root / 'docs/INSTALLATION.md').read_text()
        driver_line = next(l for l in guide.splitlines() if l.startswith('DRIVER_VERSION='))
        tested_driver = next(m for m in guide.split(', ') if m.startswith('**Redis ADBC driver '))
        self.run_quietly('9.8.7')
        guide = (self.root / 'docs/INSTALLATION.md').read_text()
        self.assertIn(driver_line, guide)
        self.assertIn(tested_driver, guide)
        self.assertIn('**dbt-redis-adbc 9.8.7**', guide)

    def test_rerunning_changes_nothing(self):
        self.run_quietly('9.8.7', driver='v9.8.7')
        changed, _ = self.run_quietly('9.8.7', driver='v9.8.7')
        self.assertEqual(changed, [])

    def test_invalid_versions_are_rejected(self):
        for version, driver in [('v9.8.7', None), ('9.8', None), ('9.8.7rc1', None),
                                ('9.8.7', '9.8.7'), ('9.8.7', 'v9.8.7-rc1')]:
            with self.subTest(version=version, driver=driver):
                with self.assertRaisesRegex(ValueError, 'Expected a stable'):
                    self.run_quietly(version, driver=driver)

    def test_a_package_version_that_cannot_be_found_stops_the_release(self):
        pyproject = self.root / 'v1/adapter/pyproject.toml'
        pyproject.write_text(pyproject.read_text().replace('version = ', 'version= '))
        with self.assertRaisesRegex(ValueError, 'exactly one version in v1/adapter/pyproject.toml'):
            self.run_quietly('9.8.7')
        # Nothing is written when any package version is missing.
        self.assertNotIn('9.8.7', (self.root / 'v1/uv.lock').read_text())

    def test_a_missing_documentation_snippet_only_warns(self):
        (self.root / 'README.md').write_text('# No install snippet\n')
        changed, warnings = self.run_quietly('9.8.7')
        self.assertNotIn('README.md', changed)
        self.assertIn('::warning::', warnings)
        self.assertIn('README.md', warnings)
        verify_release.verify_source('v9.8.7', self.root / 'v1/adapter')


if __name__ == '__main__':
    unittest.main()
