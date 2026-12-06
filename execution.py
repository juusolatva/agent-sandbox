"""Trusted Docker execution boundary. No model-provided Docker arguments."""
import importlib.util
from dataclasses import dataclass
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import uuid

TRANSFER = Path(__file__).resolve().parent / 'docker/transfer.py'

# Our own trusted transfer implementation, also mounted into containers; not project code.
_spec = importlib.util.spec_from_file_location('trusted_transfer', TRANSFER)
transfer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(transfer)


# Docker injects its client-configured proxies (which may embed credentials) into
# containers and builds unless each key is set explicitly; cover every key it knows.
PROXY_KEYS = tuple(key for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'FTP_PROXY', 'ALL_PROXY', 'NO_PROXY')
                   for key in (name, name.lower()))


def container_isolation_args():
    """Flags shared by every project container: no proxy settings, no daemon-side log copy.

    The controller records bounded output itself; a persistent Docker log of an
    attached container would retain the full, unbounded stream on shared disk.
    """
    args = ['--log-driver', 'none']
    for key in PROXY_KEYS:
        args += ['--env', key + '=']
    return args


class Capture:
    """How bounded_process keeps a command's output, and what it kept.

    The digest, an optional hashlib object, is updated with the complete output
    stream, so callers can compare results that differ only after the retention
    limit. With separate_errors, stderr stays out of the returned output and is
    kept (bounded) in errors, and truncated records whether stdout exceeded the
    limit, so machine-readable output stays intact.
    """

    def __init__(self, limit=8000, digest=None, separate_errors=False):
        self.limit = limit
        self.update = digest.update if digest is not None else (lambda chunk: None)
        self.separate_errors = separate_errors
        self.output = bytearray()
        self.errors = bytearray()
        self.truncated = False

    def add_output(self, chunk):
        self.update(chunk)
        available = self.limit - len(self.output)
        self.output.extend(chunk[:available])
        self.truncated |= len(chunk) > available

    def add_errors(self, chunk):
        self.errors.extend(chunk[:8000 - len(self.errors)])

    def error_text(self):
        return self.errors.decode('utf-8', errors='replace')

    def result_text(self):
        """The returned output, noting truncation unless the caller checks it separately."""
        if self.truncated and not self.separate_errors:
            self.output.extend(b'\n[output truncated]')
        return self.output.decode('utf-8', errors='replace')


def _read_ready(selector, timeout):
    """Pass each ready chunk to its stream's handler; unregister streams at EOF."""
    for key, _ in selector.select(timeout):
        chunk = os.read(key.fileobj.fileno(), 65536)
        if chunk:
            key.data(chunk)
        else:
            selector.unregister(key.fileobj)


def _drain(process, capture, argv, timeout):
    """Read every stream until EOF, raising TimeoutExpired once timeout seconds pass."""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, capture.add_output)
        if process.stderr is not None:
            selector.register(process.stderr, selectors.EVENT_READ, capture.add_errors)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            _read_ready(selector, min(remaining, .1))
        process.wait(timeout=max(.001, deadline - time.monotonic()))


def _stop(process):
    """Kill the process group, reap the process, and close its pipes."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
    process.stdout.close()
    if process.stderr is not None:
        process.stderr.close()


def bounded_process(argv, timeout, input_bytes=None, capture=None):
    """Drain arbitrary output with bounded retention and a wall-clock deadline.

    The capture (by default 8000 bytes of merged output) decides what is kept;
    see Capture.
    """
    capture = capture if capture is not None else Capture()
    with tempfile.TemporaryFile() as incoming:
        if input_bytes is not None:
            incoming.write(input_bytes)
        incoming.seek(0)
        process = subprocess.Popen(argv, stdin=incoming, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE if capture.separate_errors else subprocess.STDOUT,
                                   start_new_session=True)
        try:
            _drain(process, capture, argv, timeout)
            code = process.returncode
        except subprocess.TimeoutExpired:
            code = 124
            capture.output.extend(b'\n[execution deadline exceeded]')
        finally:
            _stop(process)
    return code, capture.result_text()


@dataclass(frozen=True)
class _Launch:
    """One container launch: its event label and the arguments after the shared flags."""
    label: str
    tail: list
    readonly: bool = False
    payload: bytes | None = None


class Worker:
    """Disposable command containers sharing only a run-specific home volume."""
    def __init__(self, record, events=None, deadline=None):
        self.record = record
        self.volume = 'sandbox-home-' + uuid.uuid4().hex
        self.events = events or (lambda event: None)
        self.deadline = deadline
        self.created = False
        self.launched = False  # whether the last execute() started a container

    def __enter__(self):
        subprocess.run(['docker', 'volume', 'create', self.volume], check=True,
                       stdout=subprocess.DEVNULL, timeout=30)
        self.created = True
        return self

    def __exit__(self, *exc):
        if self.created:
            self.remove_volume()

    def remove_volume(self):
        """Remove the run's home volume; report a leaked volume instead of hiding it."""
        try:
            result = subprocess.run(['docker', 'volume', 'rm', '-f', self.volume], check=False,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=30)
            error = result.stderr.strip() if result.returncode else ''
        except subprocess.TimeoutExpired:
            error = 'timed out after 30 seconds'
        except OSError as exc:  # raising here would hide the exception leaving the with block
            error = f'could not run docker: {exc}'
        if error:
            message = f'Could not remove Docker volume {self.volume}: {error[:500]}'
            print(f'[!] {message}', file=sys.stderr)
            self.events({'kind': 'cleanup_error', 'error': message})

    def execute(self, command, *, readonly=False, timeout=None, capture=None):
        """Run a project command in a fresh container, bounded by timeout and the run deadline."""
        timeout = self.record['config'].get('timeout', 600) if timeout is None else timeout
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
        tail = ['--user', '1000:1000', '--env', 'HOME=/tmp/home',
                '--env', 'GOCACHE=/tmp/go-cache', '--env', 'GOPATH=/home/agent/go',
                # HOME moves to /tmp, but npm's prepared offline cache stays in the volume.
                '--env', 'npm_config_cache=/home/agent/.npm',
                '--env', 'CARGO_TARGET_DIR=/tmp/cargo-target',
                '--env', 'PYTHONDONTWRITEBYTECODE=1',
                '--entrypoint', '/bin/bash', self.record['image'], '-e', '-c',
                'mkdir -p /tmp/home; ' + command]
        return self._launch(_Launch(command, tail, readonly), timeout, capture)

    def _transfer(self, mode, capture, payload=None):
        """Run the trusted transfer helper; it gets at most 30 seconds, independent of the run deadline."""
        tail = ['--user', '1000:1000', '--mount', f'type=bind,src={TRANSFER},dst=/opt/transfer.py,readonly',
                '--entrypoint', 'python3']
        if payload is not None:
            tail += ['-i']
        tail += [self.record['image'], '-I', '/opt/transfer.py', mode]
        timeout = min(self.record['config'].get('timeout', 600), 30)
        return self._launch(_Launch(mode, tail, mode == 'export', payload), timeout, capture)

    def _docker_args(self, name, launch):
        config = self.record['config']
        mount = f'type=volume,src={self.volume},dst=/home/agent'
        if launch.readonly:
            mount += ',readonly'
        return ['docker', 'run', '--name', name, '--rm', '--init', '--network', 'none',
                '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
                '--memory', str(config.get('memory', '4g')), '--cpus', str(config.get('cpus', 2)),
                '--pids-limit', str(config.get('pids', 256)),
                '--tmpfs', '/tmp:rw,exec,nosuid,nodev,size=1g', '--mount', mount,
                *container_isolation_args(), *launch.tail]

    def _launch(self, launch, timeout, capture):
        self.launched = timeout > 0
        if timeout <= 0:
            return 124, 'Run deadline exceeded'
        capture = capture if capture is not None else Capture()
        name = 'sandbox-command-' + uuid.uuid4().hex
        started = time.monotonic()
        try:
            code, output = bounded_process(self._docker_args(name, launch), timeout, launch.payload, capture)
        finally:
            # Includes timeout, Ctrl-C, and detached descendants of project commands.
            subprocess.run(['docker', 'rm', '-f', name], check=False, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        event = {'kind': 'command', 'command': launch.label, 'readonly': launch.readonly,
                 'code': code, 'output': output, 'seconds': round(time.monotonic() - started, 3)}
        if capture.separate_errors:
            event['errors'] = capture.error_text()
        self.events(event)
        return code, output

    def export(self):
        capture = Capture(transfer.MAX_SERIALIZED, separate_errors=True)
        code, output = self._transfer('export', capture)
        if code:
            raise RuntimeError(f'Source export failed: {(capture.error_text() or output)[-1000:]}')
        if capture.truncated:
            raise RuntimeError(f'Source export exceeds {transfer.MAX_SERIALIZED} serialized bytes')
        return transfer.validate(json.loads(output))

    def restore(self, bundle):
        capture = Capture(separate_errors=True)
        code, output = self._transfer('restore', capture, json.dumps(bundle).encode())
        if code:
            raise RuntimeError(f'Source restore failed: {(capture.error_text() or output)[-1000:]}')


def verify(record, bundle=None, events=None, deadline=None):
    policy = record['config'].get('verification')
    if not policy or not record.get('verification_hash'):
        raise ValueError('Prepare this project with a protected verification source and command first')
    with Worker(record, events, deadline) as worker:
        if bundle is not None:
            worker.restore(bundle)
        return worker.execute(policy['command'], readonly=True)
