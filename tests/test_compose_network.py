"""Legacy Compose isolation: network probes, the gateway round trip and the prepared override.

Builds and starts the Compose services, so it runs only with SANDBOX_COMPOSE_TESTS=1 (the
CI compose job sets it). A fake inference server replaces the host's: it sits on host_bridge
only, so the sandbox can reach it through llm-gateway and no other way.
"""
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
import uuid

from tests.support import HostListener

ROOT = Path(__file__).resolve().parents[1]
MODEL = 'probe/model'
COMPOSE_FILES = ['-f', 'docker-compose.yml', '-f', 'tests/compose/fake-upstream.yml']
PREPARED_FILES = COMPOSE_FILES + ['-f', 'docker-compose.prepared.yml']
PROBE = '/opt/probe/network_probe.py'


@unittest.skipUnless(os.environ.get('SANDBOX_COMPOSE_TESTS') == '1', 'set SANDBOX_COMPOSE_TESTS=1 to run')
class ComposeNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project = 'sandbox-probe-' + uuid.uuid4().hex[:8]
        cls.environ = {**os.environ, 'LLM_HOST': 'fake-upstream', 'LLM_PORT': '1234', 'LLM_MODEL': MODEL,
                       'COMPOSE_PROJECT_NAME': cls.project}
        cls.environ.pop('LM_STUDIO_HOST', None)
        try:
            cls.compose(COMPOSE_FILES, 'build')
            cls.compose(COMPOSE_FILES, 'up', '-d', 'llm-gateway', 'fake-upstream')
            cls.wait_for_gateway()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        # --rmi local: every run builds images under a fresh project name.
        cls.compose(PREPARED_FILES, 'down', '-v', '--remove-orphans', '--rmi', 'local', check=False,
                    environ={'PREPARED_IMAGE': cls.sandbox_image()})

    @classmethod
    def compose(cls, files, *args, check=True, environ=None):
        return subprocess.run(['docker', 'compose', *files, *args], cwd=ROOT, check=check, timeout=900,
                              env={**cls.environ, **(environ or {})}, capture_output=True, text=True)

    @classmethod
    def sandbox_image(cls):
        return f'{cls.project}-sandbox'

    @classmethod
    def run_in_sandbox(cls, *args, files=COMPOSE_FILES, environ=None, entrypoint=None):
        options = ['run', '--rm', '--no-deps', '-T', '-v', f'{ROOT}/docker/network_probe.py:{PROBE}:ro']
        if entrypoint:
            options += ['--entrypoint', entrypoint]
        return cls.compose(files, *options, 'sandbox', *args, check=False, environ=environ)

    @classmethod
    def wait_for_gateway(cls):
        script = ('import http.client,sys\nc=http.client.HTTPConnection("llm-gateway",1234,timeout=2)\n'
                  'c.request("GET","/v1/models")\nsys.exit(c.getresponse().status!=200)')
        for _ in range(30):
            if cls.run_in_sandbox('-I', '-c', script, entrypoint='python3').returncode == 0:
                return
            time.sleep(1)
        logs = cls.compose(COMPOSE_FILES, 'logs', 'llm-gateway', check=False).stdout
        raise AssertionError(f'llm-gateway did not answer: {logs[-2000:]}')

    def upstream_address(self):
        container = self.compose(COMPOSE_FILES, 'ps', '-q', 'fake-upstream').stdout.strip()
        networks = json.loads(subprocess.run(['docker', 'inspect', '--format', '{{json .NetworkSettings.Networks}}',
                                              container], check=True, capture_output=True, text=True).stdout)
        return [network['IPAddress'] for network in networks.values()]

    def probe(self, options, files=COMPOSE_FILES, environ=None):
        listener = HostListener()
        self.addCleanup(listener.close)
        options = dict(options, host_ports=[listener.port])
        result = self.run_in_sandbox('-I', PROBE, json.dumps(options), files=files, environ=environ,
                                     entrypoint='python3')
        report = json.loads(result.stdout.strip().splitlines()[-1]) if result.stdout.strip() else {}
        failed = [item for item in report.get('checks', []) if not item['ok']]
        self.assertEqual((result.returncode, failed), (0, []), result.stderr[-2000:])
        self.assertEqual(listener.accepted, [])
        return report['checks']

    def compose_options(self):
        return {'mode': 'compose', 'gateway': 'llm-gateway', 'gateway_port': 1234, 'model': MODEL,
                'forbidden_names': ['fake-upstream'],
                'forbidden_targets': [[address, 1234] for address in self.upstream_address()]}

    def test_sandbox_reaches_only_the_gateway(self):
        checks = self.probe(self.compose_options())
        self.assertIn('gateway: allowlisted model allowed', [item['name'] for item in checks])

    def test_agent_completes_a_task_through_the_gateway(self):
        result = self.run_in_sandbox('Reply with a done tag.')
        self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
        self.assertIn('gateway round trip', result.stdout)

    def test_prepared_override_keeps_the_root_read_only_and_discards_edits(self):
        environ = {'PREPARED_IMAGE': self.sandbox_image()}
        script = ('touch /opt/root-write 2>/dev/null && echo ROOT-WRITABLE; '
                  'touch /home/agent/workspace/marker && echo HOME-WRITABLE; '
                  'test -e /home/agent/workspace/previous && echo PREVIOUS-KEPT; '
                  'touch /home/agent/workspace/previous')
        outputs = [self.run_in_sandbox('-c', script, files=PREPARED_FILES, environ=environ,
                                       entrypoint='bash').stdout for _ in range(2)]
        for output in outputs:
            self.assertNotIn('ROOT-WRITABLE', output)
            self.assertIn('HOME-WRITABLE', output)
            self.assertNotIn('PREVIOUS-KEPT', output)
        self.probe(self.compose_options(), files=PREPARED_FILES, environ=environ)


if __name__ == '__main__':
    unittest.main()
