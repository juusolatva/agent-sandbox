"""Command-line wiring for sandbox.py: each subcommand reaches the right function."""
import base64
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import advisories
import campaign
import controller
import execution

spec = importlib.util.spec_from_file_location('sandbox_cli', Path(__file__).parents[1] / 'sandbox.py')
sandbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sandbox)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix='sandbox-cli-'))
        self.addCleanup(lambda: __import__('shutil').rmtree(self.directory, ignore_errors=True))
        self.state = self.directory / 'state.json'
        self.record = {'image': 'sha256:fixture', 'base': 'sha256:base', 'source_hash': 's',
                       'verification_hash': None,
                       'config': {'name': 'fixture', 'source': '.', 'profile': 'python313', 'check': 'true'}}
        self.state.write_text(json.dumps(self.record))
        self.camp = self.directory / 'camp'  # a campaign directory with its prepared.json
        self.camp.mkdir()
        (self.camp / 'prepared.json').write_text(json.dumps(self.record))

    def invoke(self, *argv):
        """Run main() with argv; return (exit code, stdout, stderr). Exit code is None without SystemExit."""
        stdout, stderr = io.StringIO(), io.StringIO()
        environment = {k: v for k, v in os.environ.items() if k not in ('OPENAI_BASE_URL', 'LLM_MODEL')}
        code = None
        with patch.object(sandbox.sys, 'argv', ['sandbox.py', *argv]), patch('signal.signal'), \
             patch.dict(os.environ, environment, clear=True), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                sandbox.main()
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_build_prepare_and_check(self):
        with patch.object(sandbox, 'build') as build:
            self.assertIsNone(self.invoke('build', 'python313', '--ca', 'ca.pem')[0])
        build.assert_called_once_with('python313', 'ca.pem', None)
        with patch.object(sandbox, 'prepare') as prepare:
            self.invoke('prepare', 'examples/go.json', '--state', 'artifacts/go.json',
                        '--proxy', 'http://proxy.internal:3128')
        prepare.assert_called_once_with('examples/go.json', 'artifacts/go.json', None,
                                        'http://proxy.internal:3128')
        with patch.object(sandbox, 'check_image') as check:
            self.invoke('check', str(self.state))
        check.assert_called_once_with(self.record)

    def test_unknown_profile_is_rejected_by_parser(self):
        with patch.object(sandbox, 'build') as build:
            code, _, stderr = self.invoke('build', 'cobol')
        self.assertEqual(code, 2)
        self.assertIn('invalid choice', stderr)
        build.assert_not_called()

    def test_errors_become_exit_codes(self):
        failure = subprocess.CalledProcessError(3, ['docker', 'build'])
        with patch.object(sandbox, 'build', side_effect=failure):
            code, _, stderr = self.invoke('build', 'go')
        self.assertEqual(code, 3)
        self.assertIn('docker', stderr)
        with patch.object(sandbox, 'check_image', side_effect=ValueError('baseline failed')):
            code, _, stderr = self.invoke('check', str(self.state))
        self.assertEqual((code, stderr), (1, 'baseline failed\n'))

    def test_verify_passes_validated_candidate_and_exit_code(self):
        candidate = self.directory / 'candidate.json'
        bundle = {'source.txt': {'data': base64.b64encode(b'hello\n').decode(), 'executable': False}}
        candidate.write_text(json.dumps(bundle))
        with patch.object(execution, 'verify', return_value=(4, 'checks failed')) as verify:
            code, stdout, _ = self.invoke('verify', str(self.state), '--candidate', str(candidate))
        self.assertEqual((code, stdout), (4, 'checks failed\n'))
        verify.assert_called_once_with(self.record, bundle)
        with patch.object(execution, 'verify', return_value=(0, 'ok')) as verify:
            self.assertEqual(self.invoke('verify', str(self.state))[0], 0)
        verify.assert_called_once_with(self.record, None)

    def test_verify_rejects_invalid_candidate_before_verification(self):
        candidate = self.directory / 'candidate.json'
        candidate.write_text(json.dumps({'../escape': {'data': '', 'executable': False}}))
        with patch.object(execution, 'verify') as verify:
            code, _, _ = self.invoke('verify', str(self.state), '--candidate', str(candidate))
        self.assertEqual(code, 1)
        verify.assert_not_called()

    def test_run_passes_options_and_outcome(self):
        with patch.object(controller, 'run', return_value=2) as run:
            code, _, _ = self.invoke('run', str(self.state), 'Find bugs', '--artifacts', 'out', '--model', 'm',
                                     '--base-url', 'http://127.0.0.1:1234/v1', '--steps', '5',
                                     '--timeout', '60', '--text-actions', '--command-timeout', '45')
        self.assertEqual(code, 2)
        request = controller.RunRequest('Find bugs', base_url='http://127.0.0.1:1234/v1', model='m', steps=5,
                                        timeout=60.0, text_actions=True, command_timeout=45.0)
        run.assert_called_once_with(self.record, request, 'out')

    def test_run_defaults(self):
        with patch.object(controller, 'run', return_value=0) as run:
            self.invoke('run', str(self.state), 'task')
        run.assert_called_once_with(self.record, controller.RunRequest('task', timeout=1800.0), 'artifacts/runs')

    def test_campaign_resume_passes_every_limit(self):
        with patch.object(campaign, 'resume', return_value='time_budget') as resume:
            code, stdout, _ = self.invoke('campaign', 'resume', str(self.camp), '--max-runs', '4', '--max-attempts', '2',
                                          '--budget', '90', '--continue-on-failure', '--stall-limit', '3',
                                          '--timeout', '30', '--steps', '7', '--model', 'm', '--text-actions',
                                          '--command-timeout', '20')
        self.assertEqual(code, 1)
        self.assertIn('Campaign stopped: time_budget', stdout)
        limits = campaign.CampaignLimits(4, 30.0, 7, max_attempts=2, budget=90.0, stall_limit=3,
                                         continue_on_failure=True)
        settings = campaign.RunSettings(model='m', text_actions=True, command_timeout=20.0)
        resume.assert_called_once_with(str(self.camp), limits, settings)

    def test_campaign_resume_succeeds_only_when_all_completed(self):
        with patch.object(campaign, 'resume', return_value='all_completed') as resume:
            self.assertEqual(self.invoke('campaign', 'resume', str(self.camp), '--max-runs', '1')[0], 0)
        resume.assert_called_once_with(str(self.camp), campaign.CampaignLimits(1, 1800.0, 20), campaign.RunSettings())

    def test_interrupts_and_malformed_state_exit_cleanly(self):
        with patch.object(controller, 'run', side_effect=KeyboardInterrupt):
            code, _, stderr = self.invoke('run', str(self.state), 'task')
        self.assertEqual(code, 130)
        for content in ('{"image": "sha256:x"}', '[]', '{', json.dumps(dict(self.record, config={}))):
            self.state.write_text(content)
            with self.subTest(state=content), patch.object(controller, 'run') as run:
                code, _, stderr = self.invoke('run', str(self.state), 'task')
            self.assertEqual(code, 1)
            self.assertTrue(stderr.strip())
            run.assert_not_called()

    def test_blank_verification_fields_are_rejected(self):
        # Blank fields would let protected verification pass without running anything.
        for verification in ({'source': 'checks', 'command': ' '}, {'source': '', 'command': 'true'}):
            config = dict(self.record['config'], verification=verification)
            self.state.write_text(json.dumps(dict(self.record, config=config, verification_hash='v')))
            with self.subTest(verification=verification), patch.object(execution, 'verify') as verify:
                code, _, stderr = self.invoke('verify', str(self.state))
            self.assertEqual(code, 1)
            self.assertIn('nonempty', stderr)
            verify.assert_not_called()

    def test_campaign_commands_check_the_campaign_state(self):
        (self.camp / 'prepared.json').write_text('{"image": "sha256:x"}')
        with patch.object(campaign, 'resume') as resume:
            code, _, _ = self.invoke('campaign', 'resume', str(self.camp), '--max-runs', '1')
        self.assertEqual(code, 1)
        resume.assert_not_called()

    def test_internal_errors_keep_their_traceback(self):
        # Programming errors must not be reported as a bad input file.
        with patch.object(controller, 'run', side_effect=KeyError('config')), self.assertRaises(KeyError):
            self.invoke('run', str(self.state), 'task')

    def test_bad_agent_environment_does_not_break_unrelated_commands(self):
        import sys
        with patch.object(sandbox, 'build') as build, patch.dict(os.environ, {'COMMAND_TIMEOUT': 'abc'}), \
             patch.dict(sys.modules):
            sys.modules.pop('agent', None)
            code, _, _ = self.invoke('build', 'python313')
            self.assertNotIn('agent', sys.modules)
        self.assertIsNone(code)
        build.assert_called_once()

    def test_campaign_create_status_review(self):
        with patch.object(campaign, 'create') as create:
            self.invoke('campaign', 'create', 'camp', str(self.state), 'tasks.json')
        create.assert_called_once_with('camp', str(self.state), 'tasks.json')
        with patch.object(campaign, 'status', return_value={'proposed_findings': {}}):
            _, stdout, _ = self.invoke('campaign', 'status', 'camp')
        self.assertEqual(json.loads(stdout), {'proposed_findings': {}})
        with patch.object(campaign, 'review', return_value='finding-id') as review:
            _, stdout, _ = self.invoke('campaign', 'review', 'camp', '0', '1', '2', '--status', 'rejected')
        self.assertEqual(stdout, 'finding-id\n')
        review.assert_called_once_with('camp', campaign.ProposalRef(0, 1, 2), 'rejected')

    def test_campaign_review_requires_known_status(self):
        with patch.object(campaign, 'review') as review:
            code, _, _ = self.invoke('campaign', 'review', 'camp', '0', '0', '0', '--status', 'approved')
        self.assertEqual(code, 2)
        review.assert_not_called()

    def test_campaign_finding_and_replay_read_operator_files(self):
        finding = self.directory / 'finding.json'
        finding.write_text('{"title": "Overflow"}')
        reproducer = self.directory / 'reproduce.sh'
        reproducer.write_text('python3 -m pytest -x\n')
        with patch.object(campaign, 'record_finding', return_value='id') as record:
            self.invoke('campaign', 'finding', 'camp', str(finding))
        record.assert_called_once_with('camp', {'title': 'Overflow'})
        with patch.object(campaign, 'replay', return_value='runs/replays/x') as replay:
            _, stdout, _ = self.invoke('campaign', 'replay', str(self.camp), 'runs/0/a', str(reproducer), '--timeout', '15')
        self.assertEqual(stdout, 'runs/replays/x\n')
        replay.assert_called_once_with(str(self.camp), 'runs/0/a', campaign.Reproducer('python3 -m pytest -x\n', 15.0))

    def test_advisories_fetch_forwards_ecosystems(self):
        metadata = {'fetched_at': 'now', 'databases': {'Go': {}}}
        with patch.object(advisories, 'fetch', return_value=metadata) as fetch:
            self.invoke('advisories', 'fetch', 'snap', '--ecosystem', 'Go', '--ecosystem', 'npm')
            fetch.assert_called_once_with('snap', ('Go', 'npm'))
            fetch.reset_mock()
            self.invoke('advisories', 'fetch', 'snap')
            fetch.assert_called_once_with('snap', advisories.ECOSYSTEMS)
        code, _, stderr = self.invoke('advisories', 'fetch', 'snap', '--ecosystem', 'Hackage')
        self.assertEqual(code, 2)
        self.assertIn('invalid choice', stderr)

    def test_advisories_scan_writes_report_and_maps_status(self):
        report = {'snapshot': {'fetched_at': 'x', 'age_days': 1, 'stale': False}, 'checks': [
            {'lockfile': 'go.mod', 'status': 'scanned', 'vulnerabilities': [
                {'id': 'GO-1', 'package': 'p', 'version': '1'}]}]}
        output = self.directory / 'out' / 'report.json'
        with patch.object(advisories, 'scan_image', return_value=report) as scan:
            code, stdout, _ = self.invoke('advisories', 'scan', str(self.state), 'snap',
                                          '--output', str(output), '--max-age-days', '3')
        scan.assert_called_once_with('sha256:fixture', 'snap', 3.0)
        self.assertEqual(code, 1)
        self.assertIn('GO-1', stdout)
        self.assertEqual(json.loads(output.read_text()), report)
        with patch.object(advisories, 'scan_image', return_value={**report, 'checks': []}):
            self.assertEqual(self.invoke('advisories', 'scan', str(self.state), 'snap')[0], 2)
        report['checks'][0]['vulnerabilities'] = []
        with patch.object(advisories, 'scan_image', return_value=report):
            self.assertEqual(self.invoke('advisories', 'scan', str(self.state), 'snap')[0], 0)


if __name__ == '__main__':
    unittest.main()
