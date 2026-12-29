"""Guards that analysis tools stay pinned in the Dockerfile and probed after each build."""
import json
from pathlib import Path
import re
import unittest

from execution import PROXY_KEYS

ROOT = Path(__file__).parents[1]
DOCKERFILE = (ROOT / 'Dockerfile').read_text()
PROFILES = json.loads((ROOT / 'docker/images.json').read_text())


class ImageToolTests(unittest.TestCase):
    def found(self, pattern, text):
        """The first match of a multiline pattern, failing clearly when there is none."""
        match = re.search(pattern, text, re.MULTILINE)
        if match is None:
            self.fail(f'{pattern!r} not found')
        return match.group(0)

    def test_tools_are_pinned_to_exact_versions(self):
        for pattern in (r'staticcheck@v\d+\.\d+\.\d+\b', r'eslint@\d+\.\d+\.\d+\b',
                        r'ruff==\d+\.\d+\.\d+\b', r'hypothesis==\d+\.\d+\.\d+\b'):
            self.assertRegex(DOCKERFILE, pattern)
        self.assertNotRegex(DOCKERFILE, r'@latest|(ruff|hypothesis|eslint)\s*$')

    def test_each_build_probes_its_tools_offline(self):
        expected = {'go': ['staticcheck'], 'node': ['eslint'],
                    'python313': ['ruff', 'hypothesis'], 'python314': ['ruff', 'hypothesis']}
        for profile, tools in expected.items():
            for tool in tools:
                self.assertIn(tool, PROFILES[profile]['probe'], (profile, tool))

    def test_python_tools_install_from_wheels(self):
        self.assertRegex(DOCKERFILE, r'--only-binary :all: hypothesis==')


    def test_toolchains_use_the_base_debian_release(self):
        # Go, Rust, and Node binaries are copied into the Python base; mixing Debian
        # releases risks missing or mismatched shared libraries.
        images = re.findall(r'^ARG \w+_IMAGE=(\S+)', DOCKERFILE, re.MULTILINE)
        images += [spec['args']['PYTHON_IMAGE'] for spec in PROFILES.values() if 'args' in spec]
        self.assertGreaterEqual(len(images), 4)
        for image in images:
            self.assertIn('trixie', image)

    def test_sdk_installs_only_from_the_hashed_lock(self):
        # The SDK's own pip command (joined across line continuations) must require hashes.
        commands = DOCKERFILE.replace('\\\n', ' ')
        install = self.found(r'venv/bin/pip install[^&\n]*-r /tmp/requirements-controller\.txt', commands)
        self.assertIn('--require-hashes', install)
        self.assertNotRegex(DOCKERFILE, r'openai==')  # one pin, in requirements-controller.in
        pin = self.found(r'^openai==\S+', (ROOT / 'requirements-controller.in').read_text())
        entry = self.found(rf'^{re.escape(pin)} \\\n(?:\s+--hash=sha256:[0-9a-f]{{64}}.*\n)+',
                           (ROOT / 'requirements-controller.txt').read_text())
        self.assertIn('--hash=sha256:', entry)

    def test_ci_installs_only_hashed_requirements(self):
        installs = re.findall(r'pip install[^\n]*', (ROOT / '.github/workflows/ci.yml').read_text())
        self.assertGreaterEqual(len(installs), 3)
        for install in installs:
            self.assertRegex(install, r'--require-hashes -r requirements-\w+\.txt')

    def test_compose_sandbox_clears_every_proxy_variable(self):
        # Docker would otherwise inject its client-configured proxies, credentials included.
        sandbox = (ROOT / 'docker-compose.yml').read_text().split('\n  sandbox:\n')[1]
        for key in PROXY_KEYS:
            self.assertIn(f'\n      - {key}=\n', sandbox)

    def test_agent_is_copied_only_into_the_compose_target(self):
        # Copying it into base would rebuild every language image whenever it changes.
        stages = re.split(r'^(?=FROM )', DOCKERFILE, flags=re.MULTILINE)
        for name in ('agent.py', 'context_budget.py', 'sandbox_shell.py'):
            copy = re.compile(rf'^COPY [^\n]*\b{re.escape(name)} [^\n]*/opt/sandbox/', re.MULTILINE)
            with_file = [(re.match(r'FROM \S+(?: AS (\S+))?', stage).group(1) or 'unnamed')
                         for stage in stages if stage.startswith('FROM ') and copy.search(stage)]
            self.assertEqual(with_file, ['sandbox'], name)

    def test_readme_toolchain_table_matches_the_pins(self):
        readme = (ROOT / 'README.md').read_text()
        def pinned(pattern, text=DOCKERFILE):
            return re.search(pattern, self.found(pattern, text)).group(1)
        rows = {
            'go': ['Go ' + pinned(r'golang:([\d.]+)'), 'Staticcheck v' + pinned(r'staticcheck@v([\d.]+)')],
            'rust': ['Rust ' + pinned(r'rust:([\d.]+)')],
            'node': ['Node.js ' + pinned(r'node:([\d.]+)'), 'ESLint ' + pinned(r'eslint@([\d.]+)')],
        }
        for profile in ('python313', 'python314'):
            rows[profile] = ['Python ' + pinned(r'python:([\d.]+)', PROFILES[profile]['args']['PYTHON_IMAGE']),
                             'Ruff ' + pinned(r'ruff==([\d.]+)'), 'Hypothesis ' + pinned(r'hypothesis==([\d.]+)')]
        for profile, expected in rows.items():
            row = self.found(rf'^\| `{profile}` \|.*$', readme)
            for text in expected:
                self.assertIn(text, row, profile)


if __name__ == '__main__':
    unittest.main()
