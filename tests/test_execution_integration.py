"""Opt-in Docker tests against a Stage 3 prepared Python fixture."""
import base64
import json
import os
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import controller
import campaign
import shlex
from execution import Worker, verify
from tests.support import HostListener

PROBE = Path(__file__).resolve().parents[1] / 'docker' / 'network_probe.py'


class Message(types.SimpleNamespace):
    def model_dump(self):
        return {'content': self.content}


class FakeClient:
    def __init__(self):
        self.responses = iter([
            Message(content='<bash>printf evidence > evidence.txt</bash>', tool_calls=None),
            Message(content='<done>Protected checks and evidence</done>', tool_calls=None)])
        self.chat = self
        self.completions = self

    def with_options(self, **kwargs):
        return self

    def create(self, **kwargs):
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=next(self.responses))])


@unittest.skipUnless(os.environ.get('SANDBOX_DOCKER_TESTS') == '1', 'Set SANDBOX_DOCKER_TESTS=1')
@unittest.skipIf(os.environ.get('SANDBOX_TEST_PROFILE') not in (None, 'python313'),
                 'Isolation boundary tests use the python313 fixture; they are the same for every profile')
class DockerBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.record = json.loads(Path('artifacts/python313.json').read_text())

    def test_protected_verification_rejects_broken_source(self):
        self.assertEqual(verify(self.record)[0], 0)
        with Worker(self.record) as worker:
            code, _ = worker.execute("printf 'def add(a,b): return 0\\n' > calculator.py; printf 'pass\\n' > test_smoke.py")
            self.assertEqual(code, 0)
            candidate = worker.export()
            self.assertNotEqual(worker.execute('touch /opt/sandbox/verification/check.py')[0], 0)
            self.assertNotEqual(verify(self.record, candidate)[0], 0)
        self.assertEqual(verify(self.record)[0], 0)

    def test_worker_network_is_loopback_only(self):
        listener = HostListener()
        self.addCleanup(listener.close)
        source = base64.b64encode(PROBE.read_bytes()).decode()
        options = shlex.quote(json.dumps({'mode': 'none', 'host_ports': [listener.port]}))
        with Worker(self.record) as worker:
            code, output = worker.execute(
                f"python3 -I -c \"import base64; exec(base64.b64decode('{source}'))\" {options}")
        report = json.loads(output.strip().splitlines()[-1])
        self.assertEqual((code, [item for item in report['checks'] if not item['ok']]), (0, []), output[-2000:])
        self.assertEqual(listener.accepted, [])

    def test_detached_process_cannot_survive_command(self):
        with Worker(self.record) as worker:
            command = "python3 -c 'import os,time; os.setsid(); time.sleep(.8); open(\"survivor\",\"w\").close()' >/dev/null 2>&1 &"
            self.assertEqual(worker.execute(command)[0], 0)
            self.assertEqual(worker.execute('sleep 1; test ! -e survivor')[0], 0)

    def test_client_configured_proxies_never_reach_workers(self):
        import subprocess
        host = subprocess.run(['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'],
                              capture_output=True, text=True, check=True).stdout.strip()
        # Built at runtime: a fake credential, but literal userinfo URLs trip secret scanners.
        userinfo = 'marker-user' + ':' + 'marker-secret'
        markers = {key: f'http://{userinfo}@proxy.invalid:{port}' for port, key in
                   enumerate(('httpProxy', 'httpsProxy', 'ftpProxy', 'allProxy'), 1)}
        markers['noProxy'] = 'marker-secret'
        with tempfile.TemporaryDirectory() as config:
            Path(config, 'config.json').write_text(json.dumps({'proxies': {'default': markers}}))
            with patch.dict(os.environ, {'DOCKER_CONFIG': config, 'DOCKER_HOST': host}), \
                 Worker(self.record) as worker:
                code, output = worker.execute('env')
        self.assertEqual(code, 0, output)
        self.assertNotIn('marker-secret', output)
        self.assertIn('PATH=', output)  # Attached output still arrives with --log-driver none.

    def test_legacy_loop_kills_detached_children_after_normal_exit_and_timeout(self):
        import subprocess
        script = (
            "import os, sys, time\n"
            "sys.path.insert(0, '/opt/sandbox')\n"
            "import agent\n"
            "agent.execute_bash(\"setsid sh -c 'sleep 1; touch /tmp/normal' >/dev/null 2>&1 & sleep 0.5\")\n"
            "agent.COMMAND_TIMEOUT = 1\n"
            "agent.execute_bash(\"setsid sh -c 'sleep 2; touch /tmp/timeout' >/dev/null 2>&1 & sleep 5\")\n"
            "time.sleep(3)\n"
            "print('MARKERS', os.path.exists('/tmp/normal'), os.path.exists('/tmp/timeout'))\n")
        root = Path(__file__).resolve().parents[1]
        # Compose mounts the loop's modules the same way (docker-compose.prepared.yml).
        mounts = [arg for name in ('agent.py', 'context_budget.py', 'sandbox_shell.py')
                  for arg in ('--mount', f'type=bind,src={root / name},dst=/opt/sandbox/{name},readonly')]
        results = {}
        for reap in ('0', '1'):  # '0' proves the markers would appear without the sweep.
            result = subprocess.run(
                ['docker', 'run', '--rm', '--init', '--network', 'none', '--read-only',
                 '--tmpfs', '/tmp:rw,exec', '--log-driver', 'none',
                 *mounts,
                 '--env', f'SANDBOX_REAP_STRAYS={reap}', '--env', 'WORKSPACE=/tmp',
                 '--entrypoint', 'python3', self.record['image'], '-c', script],
                capture_output=True, text=True, timeout=60, check=False)
            results[reap] = next((line for line in result.stdout.splitlines() if line.startswith('MARKERS')),
                                 result.stdout + result.stderr)
        self.assertEqual(results['0'], 'MARKERS True True')
        self.assertEqual(results['1'], 'MARKERS False False')

    def test_preparation_deadline_cancels_the_build(self):
        import datetime
        import subprocess
        import sandbox
        started = datetime.datetime.now(datetime.timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source').mkdir()
            (root / 'source' / 'a.txt').write_text('x')
            # A unique command avoids any cached layer for the slow step.
            manifest = dict(name='slow', source='source', profile='python313', check='true',
                            prepare=[f'echo {os.urandom(8).hex()} >/dev/null; sleep 120'], prepare_timeout=5)
            (root / 'manifest.json').write_text(json.dumps(manifest))
            with self.assertRaises(subprocess.TimeoutExpired):
                sandbox.prepare(root / 'manifest.json', root / 'state.json')
            self.assertFalse((root / 'state.json').exists())
        # BuildKit must cancel the step when the client goes away, not let it run on.
        for _ in range(20):
            records = [json.loads(line) for line in subprocess.run(
                ['docker', 'buildx', 'history', 'ls', '--format', '{{json .}}'],
                capture_output=True, text=True, check=True).stdout.splitlines()]
            mine = [r for r in records if r['name'].startswith('sandbox-prepare-')
                    and datetime.datetime.fromisoformat(r['created_at']) >= started]
            if mine and mine[0]['status'] != 'Running':
                break
            time.sleep(1)
        self.assertTrue(mine, records[:3])
        self.assertNotIn(mine[0]['status'], ('Running', 'Completed'))
        finished = datetime.datetime.fromisoformat(mine[0]['completed_at'])
        self.assertLess((finished - datetime.datetime.fromisoformat(mine[0]['created_at'])).total_seconds(), 60)

    def test_symlink_export_fails_closed(self):
        with Worker(self.record) as worker:
            self.assertEqual(worker.execute('ln -s /etc/passwd escape')[0], 0)
            with self.assertRaises(RuntimeError):
                worker.export()

    def test_controller_retains_evidence_after_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            request = controller.RunRequest('Create evidence and finish', model='fake', steps=2, timeout=90)
            code = controller.run(self.record, request, directory, client=FakeClient())
            self.assertEqual(code, 0)
            run = next(Path(directory).iterdir())
            result = json.loads((run / 'result.json').read_text())
            self.assertTrue(result['baseline_verified'])
            self.assertTrue(result['candidate_verified'])
            self.assertIn('evidence.txt', (run / 'candidate.patch').read_text())
            self.assertTrue((run / 'events.jsonl').exists())

    def test_campaign_import_review_and_fresh_worker_replay(self):
        from test_investigation import finding_report
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'state.json').write_text(json.dumps(self.record))
            (root / 'tasks.json').write_text('["Investigate the evidence fixture"]')
            directory = root / 'campaign'
            campaign.create(directory, root / 'state.json', root / 'tasks.json')
            client = FakeClient()
            command = 'printf evidence > evidence.txt; printf %s ' + shlex.quote(json.dumps(finding_report())) + ' > investigation-findings.json'
            client.responses = iter([
                Message(content='<bash>' + command + '</bash>', tool_calls=None),
                Message(content='<done>Evidence retained</done>', tool_calls=None)])
            def runner(record, request, artifacts):
                request = controller.RunRequest(request.task, model='fake', steps=request.steps,
                                                timeout=request.timeout, text_actions=True)
                return controller.run(record, request, artifacts, client=client)
            self.assertEqual(campaign.resume(directory, campaign.CampaignLimits(1, 90, 3), runner=runner), 'all_completed')
            state = campaign.status(directory)
            attempt = state['campaign']['tasks'][0]['attempts'][0]
            self.assertEqual(attempt['report_status'], 'imported')
            self.assertEqual(len(state['proposed_findings']), 1)
            self.assertFalse((directory / 'findings.json').exists())
            run = str(Path(attempt['result']).parent)
            command = 'python3 -c "from pathlib import Path; assert Path(\'evidence.txt\').read_text() == \'evidence\'"'
            replay_path = campaign.replay(directory, run, campaign.Reproducer(command, 60))
            report = json.loads((directory / replay_path / 'replay.json').read_text())
            self.assertEqual(report['status'], 'failure_then_pass')
            self.assertIn('FileNotFoundError', report['results']['original']['output'])
            self.assertEqual(report['results']['candidate']['code'], 0)
            timeout_path = campaign.replay(directory, run, campaign.Reproducer('sleep 5', .5))
            timed = json.loads((directory / timeout_path / 'replay.json').read_text())
            self.assertEqual(timed['status'], 'no_failure_then_pass')
            self.assertEqual([r['code'] for r in timed['results'].values()], [124, 124])
            campaign.review(directory, campaign.ProposalRef(0, 0, 0), 'rejected')
            self.assertTrue((directory / 'findings.json').exists())

    def test_controller_stops_repeated_commands_with_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            client = FakeClient()
            client.responses = iter([Message(content='<bash>printf repeat</bash>', tool_calls=None)] * 4)
            request = controller.RunRequest('Repeated command fixture', model='fake', steps=5, timeout=90,
                                            text_actions=True)
            code = controller.run(self.record, request, directory, client=client)
            self.assertNotEqual(code, 0)
            run = next(Path(directory).iterdir())
            result = json.loads((run / 'result.json').read_text())
            self.assertEqual(result['stop_reason'], 'repeated_command')
            self.assertTrue((run / 'candidate.json').exists())
            events = [json.loads(line) for line in (run / 'events.jsonl').read_text().splitlines()]
            self.assertEqual(len([e for e in events if e.get('command') == 'printf repeat']), 3)

    def test_all_language_protected_baselines(self):
        profiles = (os.environ['SANDBOX_TEST_PROFILE'],) if os.environ.get('SANDBOX_TEST_PROFILE') else ('cpp', 'go', 'rust', 'node', 'python314')
        for profile in profiles:
            with self.subTest(profile=profile):
                record = json.loads(Path(f'artifacts/{profile}.json').read_text())
                code, output = verify(record)
                self.assertEqual(code, 0, output)


@unittest.skipUnless(os.environ.get('SANDBOX_DOCKER_TESTS') == '1', 'Set SANDBOX_DOCKER_TESTS=1')
class CppSanitizerRegression(unittest.TestCase):
    @unittest.skipIf(os.environ.get('SANDBOX_TEST_PROFILE') not in (None, 'cpp'), 'C++ profile only')
    def test_repeated_sanitizer_startup(self):
        record = json.loads(Path('artifacts/cpp.json').read_text())
        command = record['config']['verification']['command'] + '; for i in $(seq 1 100); do /tmp/harness-clang </dev/null || exit $?; done'
        with Worker(record) as worker:
            code, output = worker.execute(command, readonly=True)
        self.assertEqual(code, 0, output)
