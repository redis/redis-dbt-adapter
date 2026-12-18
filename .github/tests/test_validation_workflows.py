"""Regression checks for release gates and scheduled failure reporting."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]


def workflow(name):
    return yaml.load((ROOT / '.github/workflows' / f'{name}.yml').read_text(), Loader=yaml.BaseLoader)


class ValidationWorkflows(unittest.TestCase):
    def test_native_parity_blocks_release_and_feeds_failure_report(self):
        jobs = workflow('driver-release')['jobs']
        gate = jobs['native-parity']
        self.assertEqual(gate['uses'], './.github/workflows/v2-native.yml')
        self.assertEqual(gate['with'], {
            'source_ref': '${{ needs.check.outputs.source_sha }}',
            'driver_version': '${{ needs.check.outputs.driver_version }}',
            'taxi': 'true',
        })
        self.assertEqual(gate['if'], "needs.check.outputs.unreleased == 'true'")
        self.assertIn('native-parity', jobs['release']['needs'])
        self.assertIn('native-parity', jobs['report']['needs'])
        self.assertNotIn('always()', jobs['release']['if'])
        self.assertNotIn('continue-on-error', gate)

    def test_native_scheduled_lanes_and_full_taxi_suite(self):
        native = workflow('v2-native')
        self.assertIn('schedule', native['on'])
        inputs = native['on']['workflow_call']['inputs']
        self.assertEqual(inputs['source_ref']['required'], 'true')
        self.assertEqual(inputs['driver_version']['required'], 'true')
        self.assertEqual(inputs['taxi']['default'], 'true')
        job = native['jobs']['redis-native']
        self.assertEqual(job['strategy']['fail-fast'], 'false')
        lanes = job['strategy']['matrix']['driver']
        self.assertIn('["configured", "latest"]', lanes)
        # A nightly release caller inherits event_name=schedule; it must still
        # test its exact driver only, rather than using the scheduled matrix.
        self.assertIn("inputs.source_ref == ''", lanes)
        self.assertEqual(job['steps'][0]['with']['ref'], '${{ inputs.source_ref || github.sha }}')
        taxi = [step for step in job['steps'] if 'taxi' in step.get('name', '').lower()]
        self.assertEqual(len(taxi), 2)
        for step in taxi:
            self.assertIn("github.event_name == 'schedule'", step['if'])
            self.assertIn('inputs.taxi', step['if'])

    def test_publication_gate_requires_validation_and_preserves_pypi_opt_out(self):
        publication = workflow('publish')
        self.assertEqual(publication['on']['workflow_dispatch']['inputs']['github_only']['default'], 'false')
        self.assertEqual(publication['on']['push']['tags'], ['v*', '!v0.0.38'])
        jobs = publication['jobs']
        self.assertEqual(jobs['publish']['if'], "needs.build.outputs.tag != 'v0.0.38' "
                         "&& (github.event_name == 'push' || (inputs.publish && !inputs.github_only))")
        finalize = jobs['finalize']
        self.assertEqual(finalize['needs'], ['build', 'validate', 'publish'])
        condition = ' '.join(finalize['if'].split())
        self.assertIn("!cancelled() && needs.build.result == 'success' && needs.validate.result == 'success'", condition)
        self.assertIn("needs.publish.result == 'success' || (github.event_name == 'workflow_dispatch' "
                      "&& inputs.publish && inputs.github_only && needs.publish.result == 'skipped')", condition)
        verification = next(step for step in finalize['steps'] if '--pypi' in step.get('run', ''))
        self.assertEqual(verification['if'], "needs.publish.result == 'success'")

    def test_driver_release_passes_the_publication_destination(self):
        release = workflow('driver-release')
        self.assertEqual(release['on']['workflow_dispatch']['inputs']['github_only']['default'], 'false')
        job = release['jobs']['release']
        self.assertEqual(job['env']['GITHUB_ONLY'], '${{ inputs.github_only || false }}')
        dispatch = next(step for step in job['steps'] if step.get('id') == 'publish')
        self.assertIn('-f github_only="$GITHUB_ONLY"', dispatch['run'])

    def test_explicit_driver_wins_over_configured_policy_and_latest_lane(self):
        steps = workflow('v2-native')['jobs']['redis-native']['steps']
        script = next(step['run'] for step in steps if step.get('id') == 'sources')
        # Execute the actual embedded Python while replacing only the network
        # resolver. Use an explicit configured pin even though policy is latest.
        code = script.split("python3 - <<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'v2').mkdir()
            (root / 'v2/upstream.json').write_text(json.dumps({
                'implementation_commit': 'a' * 40, 'driver_version': 'v1.2.3',
            }))
            for channel, requested, expected in [
                ('configured', '', 'v1.2.3'), ('latest', '', 'latest'),
                ('requested', 'v9.8.7', 'v9.8.7'), ('latest', 'v9.8.7', 'v9.8.7'),
            ]:
                with self.subTest(channel=channel, requested=requested):
                    output = root / 'outputs'
                    output.write_text('')
                    stub = 'import subprocess\nsubprocess.check_output = lambda *args, **kw: kw["env"]["DRIVER_VERSION"]\n'
                    subprocess.run(['python3', '-c', stub + code], cwd=root, check=True,
                                   env={**os.environ, 'REQUESTED_DRIVER': requested,
                                        'DRIVER_CHANNEL': channel, 'GITHUB_OUTPUT': str(output)})
                    self.assertIn(f'driver_version={expected}\n', output.read_text())

    def test_flight_schedules_stable_and_main_with_independent_failures(self):
        flight = workflow('v2-flight')
        self.assertIn('schedule', flight['on'])
        matrix = flight['jobs']['qualify']['strategy']
        self.assertEqual(matrix['fail-fast'], 'false')
        self.assertIn("github.event_name == 'schedule'", matrix['matrix']['driver'])
        self.assertIn('["stable", "main"]', matrix['matrix']['driver'])

    def test_reporter_only_handles_failed_scheduled_validations(self):
        reporter = workflow('report-scheduled-failure')
        names = reporter['on']['workflow_run']['workflows']
        for name in ('ci', 'v2-native', 'v2-flight'):
            self.assertIn(workflow(name)['name'], names)
        job = reporter['jobs']['report']
        self.assertEqual(job['if'], "github.event.workflow_run.event == 'schedule' && github.event.workflow_run.conclusion == 'failure'")
        self.assertEqual(job['permissions'], {'issues': 'write'})
        self.assertEqual(len(job['steps']), 1)
        self.assertNotIn('uses', job['steps'][0])  # No checkout of triggering code.

    def test_failure_issue_creation_and_existing_issue_update(self):
        script = workflow('report-scheduled-failure')['jobs']['report']['steps'][0]['run']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / 'gh'
            gh.write_text('''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['CALL_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
if args[:2] == ['issue', 'list']:
    print(os.environ['EXISTING_ISSUE'])
if args[:2] == ['label', 'list'] and os.environ['LABEL_EXISTS'] == 'true':
    print(os.environ['ISSUE_LABEL'])
if '--body-file' in args:
    Path(os.environ['BODY_COPY']).write_text(Path(args[args.index('--body-file') + 1]).read_text())
''')
            gh.chmod(0o755)
            for issue, label in [('', 'false'), ('', 'true'), ('42', 'true')]:
                with self.subTest(issue=issue, label=label):
                    log = root / 'calls'
                    log.write_text('')
                    subprocess.run(['bash', '-c', script], check=True, env={
                        **os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'],
                        'RUNNER_TEMP': directory, 'CALL_LOG': str(log),
                        'EXISTING_ISSUE': issue, 'LABEL_EXISTS': label,
                        'BODY_COPY': str(root / 'body'), 'TITLE': 'Native parity scheduled validation fails',
                        'ISSUE_LABEL': 'scheduled-validation', 'SOURCE_SHA': 'a' * 40,
                        'RUN_URL': 'https://github.com/redis/redis-dbt-adapter/actions/runs/123',
                    })
                    calls = [json.loads(line) for line in log.read_text().splitlines()]
                    self.assertEqual(calls[-1][:2], ['issue', 'comment' if issue else 'create'])
                    self.assertEqual(any(c[:2] == ['label', 'create'] for c in calls), not issue and label == 'false')
                    body = (root / 'body').read_text()
                    self.assertIn('actions/runs/123', body)
                    self.assertIn('a' * 40, body)


if __name__ == '__main__':
    unittest.main()
