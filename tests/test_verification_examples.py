"""The bundled protected checks must keep the verdict out of candidate-controlled processes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).parents[1] / 'examples/verification'


def alive(pid, wait=5.0):
    """Whether pid still runs after up to wait seconds (a killed orphan is reaped by init)."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        time.sleep(.05)
    return True


class SupervisorTests(unittest.TestCase):
    def harness(self, body):
        """Run the supervisor against a Python harness whose add() is defined by body."""
        return self.supervise(body).returncode

    def supervise(self, body, *flags):
        """Like harness(), returning the completed supervisor process; flags go to its interpreter."""
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'harness.py'
            script.write_text(body + '''
import sys
for line in sys.stdin:
    left, right = map(int, line.split())
    print(f'answer: {add(left, right)}', flush=True)
''')
            return subprocess.run([sys.executable, '-I', *flags, str(ROOT / 'check.py'),
                                   sys.executable, '-I', str(script)],
                                  capture_output=True, text=True, timeout=60, check=False)

    def test_correct_candidate_passes(self):
        self.assertEqual(self.harness('def add(a, b):\n    return a + b\n'), 0)

    def test_successful_premature_exit_fails(self):
        # Exiting 0 during import or on the first call must not skip later assertions.
        self.assertNotEqual(self.harness('import os\nos._exit(0)\ndef add(a, b): return a + b\n'), 0)
        self.assertNotEqual(self.harness('import sys\ndef add(a, b):\n    sys.exit(0)\n'), 0)
        self.assertNotEqual(self.harness(
            'import os\ncalls = []\ndef add(a, b):\n    calls.append(1)\n'
            '    if len(calls) == 2: os._exit(0)\n    return a + b\n'), 0)

    def test_wrong_or_noisy_answers_fail(self):
        self.assertNotEqual(self.harness('def add(a, b):\n    return 4\n'), 0)
        self.assertNotEqual(self.harness('def add(a, b):\n    print("answer: 0")\n    return a + b\n'), 0)
        self.assertEqual(self.harness('def add(a, b):\n    print("debug")\n    return a + b\n'), 0)

    def test_noisy_candidate_output_is_bounded_and_still_judged(self):
        # 50 MB of stdout and stderr noise must not be buffered, and answers still decide.
        noisy = ('import sys\n'
                 'def add(a, b):\n'
                 '    sys.stdout.write("x" * 5_000_000 + "\\n")\n'
                 '    sys.stderr.write("e" * 2_000_000)\n'
                 '    return a + b\n')
        self.assertEqual(self.harness(noisy), 0)
        self.assertNotEqual(self.harness(noisy.replace('return a + b', 'return 0')), 0)

    def test_leftover_child_cannot_hold_the_pipes_open(self):
        # A background process inheriting stdout used to keep the check waiting for TIMEOUT.
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / 'child.pid'
            body = ('import pathlib, subprocess, sys\n'
                    'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])\n'
                    f'pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n'
                    'def add(a, b):\n    return a + b\n')
            started = time.monotonic()
            self.assertEqual(self.harness(body), 0)
            self.assertLess(time.monotonic() - started, 30)
            self.assertFalse(alive(int(pid_file.read_text())), 'the leftover child was not killed')

    def test_pipes_are_closed(self):
        result = self.supervise('def add(a, b):\n    return a + b\n', '-W', 'error::ResourceWarning', '-X', 'dev')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('ResourceWarning', result.stderr)
        result = self.supervise('import os\nos._exit(3)\n', '-W', 'default', '-X', 'dev')
        self.assertNotIn('ResourceWarning', result.stderr)

    def test_large_case_lists_do_not_deadlock(self):
        # Operators adapt this template; >64 KiB of cases must not block on a full pipe
        # while the harness is itself blocked writing answers nobody reads yet.
        driver = (
            'import importlib.util, sys\n'
            f'spec = importlib.util.spec_from_file_location("check", {str(ROOT / "check.py")!r})\n'
            'check = importlib.util.module_from_spec(spec)\n'
            'spec.loader.exec_module(check)\n'
            'check.CASES = [(n, n) for n in range(20000)]\n'
            'check.MAX_ANSWERS = len(check.CASES) + 1\n'
            'sys.exit(check.main(sys.argv[1:]))\n')
        harness = ('import sys\n'
                   'for line in sys.stdin:\n'
                   '    left, right = map(int, line.split())\n'
                   '    print(f"answer: {left + right}", flush=True)\n')
        result = subprocess.run([sys.executable, '-I', '-c', driver, sys.executable, '-I', '-c', harness],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_extra_answers_fail(self):
        self.assertNotEqual(self.harness('def add(a, b):\n    print("answer: 1")\n    return a + b\n'), 0)

    def test_every_example_uses_the_shared_supervisor(self):
        import json
        for manifest in sorted((ROOT.parent).glob('*.json')):
            with self.subTest(manifest=manifest.name):
                verification = json.loads(manifest.read_text())['verification']
                self.assertEqual(verification['source'], 'verification')
                self.assertIn('python3 -I /opt/sandbox/verification/check.py ', verification['command'])
