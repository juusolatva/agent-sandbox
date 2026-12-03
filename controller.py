"""Host controller: inference, policy, evidence, and isolated project execution."""
import base64
import contextlib
import hashlib
import subprocess
import tempfile
import json
import math
import os
from pathlib import Path
import time
import uuid

import agent
from investigation import RepetitionGuard, Stalled
from execution import Worker, transfer, verify

MAX_RESPONSE_TOKENS = 4096
# Host code whose bytes decide how a run behaves; recorded as result.json's runtime_hash.
RUNTIME_FILES = ('controller.py', 'execution.py', 'agent.py', 'investigation.py', 'campaign.py',
                 'sandbox.py', 'docker/transfer.py')


def connect(base_url=None, model=None, timeout=120):
    if agent.OpenAI is None:
        raise ValueError('Install requirements-controller.txt in a host virtual environment first')
    if not model:
        raise ValueError('Choose a model explicitly with --model or LLM_MODEL')
    url = base_url or 'http://127.0.0.1:1234/v1'
    client = agent.OpenAI(base_url=url, api_key=os.environ.get('OPENAI_API_KEY', 'local'),
                          timeout=timeout, max_retries=0)
    try:
        client.models.list(timeout=min(timeout, 5))
        return client, model, url
    except Exception as exc:
        client.close()
        raise ValueError(f'Inference connection failed: {url}: {type(exc).__name__}') from exc


# Host Git configuration (color.diff=always, core.autocrlf, ...) must not alter patch bytes.
GIT_DIFF = ['git', '-c', 'core.autocrlf=false', '-c', 'core.fileMode=true',
            'diff', '--no-index', '--binary', '--no-color', '--no-ext-diff', '--no-textconv',
            '--src-prefix=', '--dst-prefix=', '--', 'a', 'b']


def patch_bytes(before, after):
    """Return a git-apply patch from before to after, byte-exact for non-UTF-8 text."""
    transfer.validate(before)
    transfer.validate(after)
    with tempfile.TemporaryDirectory(prefix='sandbox-patch-') as temporary:
        root = Path(temporary)
        for side, bundle in (('a', before), ('b', after)):
            (root / side).mkdir()
            for name, entry in bundle.items():
                path = root / side / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(base64.b64decode(entry['data'], validate=True))
                path.chmod(0o755 if entry['executable'] else 0o644)
        environment = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                       'GIT_CONFIG_SYSTEM': os.devnull}
        result = subprocess.run(GIT_DIFF, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=environment, timeout=30)
        if result.returncode not in (0, 1):
            detail = result.stderr.decode('utf-8', errors='replace').strip()[-1000:]
            raise RuntimeError(f'Could not generate patch: {detail}')
        return result.stdout


class Evidence:
    def __init__(self, root):
        self.path = Path(root) / uuid.uuid4().hex
        self.path.mkdir(parents=True, mode=0o700)
        self.sequence = 0

    def event(self, event):
        self.sequence += 1
        # Large exports belong in snapshots, not duplicated in transcript events.
        if event.get('command') in {'export', 'restore'}:
            event = dict(event, output=event.get('output', '')[:1000])
        with (self.path / 'events.jsonl').open('a') as stream:
            stream.write(json.dumps(dict(event, sequence=self.sequence)) + '\n')

    def save(self, name, value):
        (self.path / name).write_text(json.dumps(value, indent=2) + '\n')


class DeadlineClient:
    """Minimal chat-completions client that enforces the remaining run deadline."""

    def __init__(self, client, deadline):
        self.client = client
        self.deadline = deadline
        self.chat = self
        self.completions = self
        self.last_error = None

    def create(self, **kwargs):
        try:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Run deadline exceeded')
            request_client = self.client.with_options(timeout=min(agent.LLM_TIMEOUT, remaining))
            response = request_client.chat.completions.create(max_tokens=MAX_RESPONSE_TOKENS, **kwargs)
            agent.first_message(response)
            self.last_error = None  # a fallback that succeeds supersedes the native-tool error
            return response
        except Exception as exc:
            # agent.call_llm_resilient reports failures as None; keep the cause for result.json.
            self.last_error = f'{type(exc).__name__}: {exc}'[:4000]
            raise


def save_candidate(worker, before, evidence):
    """Retain the candidate snapshot, its patch, and the changed paths."""
    candidate = worker.export()
    evidence.save('candidate.json', candidate)
    (evidence.path / 'candidate.patch').write_bytes(patch_bytes(before, candidate))
    evidence.save('changes.json', {'paths': sorted(k for k in before.keys() | candidate.keys()
                  if before.get(k) != candidate.get(k))})


class RunSession:
    """Agent-loop callbacks bound to one worker, evidence store, and run deadline."""

    def __init__(self, record, worker, evidence, deadline, result, text_actions, command_timeout):
        self.record = record
        self.command_timeout = command_timeout
        self.worker = worker
        self.evidence = evidence
        self.deadline = deadline
        self.result = result
        self.text_actions = text_actions
        self.repetition = RepetitionGuard()

    def execute(self, command):
        # Compare the complete output stream, not the truncated text shown to the model.
        digest = hashlib.sha256()
        code, output = self.worker.execute(command, timeout=self.command_timeout, digest=digest)
        # Campaigns use this to tell an inference outage from an attempt that did work;
        # a command refused at the run deadline never started, so it does not count.
        self.result['commands'] += self.worker.launched
        self.repetition.observe(command, code, digest.hexdigest())
        return code, f"Exit code: {code}\n{output}"

    def gate(self):
        candidate = self.worker.export()
        code, output = verify(self.record, candidate, self.evidence.event, self.deadline)
        self.result['candidate_verified'] = code == 0
        return code == 0, output

    def infer(self, client, model, messages):
        bounded = DeadlineClient(client, self.deadline)
        if self.text_actions:
            response = bounded.create(model=model, messages=agent.flatten_messages_for_fallback(messages))
            msg, fallback = agent.first_message(response), True
        else:
            msg, fallback = agent.call_llm_resilient(bounded, model, messages)
            # After a fallback the server cannot parse native tools; use text actions from now on.
            self.text_actions = self.result['text_actions_fallback'] = fallback
        if msg is not None:
            self.evidence.event({'kind': 'assistant', 'message': msg.model_dump(), 'fallback': fallback})
        elif bounded.last_error:
            self.result['error'] = bounded.last_error
            self.evidence.event({'kind': 'inference_error', 'error': bounded.last_error})
        return msg, fallback


def validated_command_timeout(record, command_timeout):
    """Model commands default to the manifest timeout that prepare/check/verify already use."""
    if command_timeout is None:
        command_timeout = record['config'].get('timeout', 600)
    if isinstance(command_timeout, bool) or not isinstance(command_timeout, (int, float)) \
            or not math.isfinite(command_timeout) or command_timeout <= 0:
        raise ValueError('Command timeout must be a positive number of seconds')
    return command_timeout


def run_loop(session, client, model, task, steps, before, result):
    """Run the agent loop with logs captured, always retaining the candidate snapshot."""
    evidence, worker = session.evidence, session.worker
    with (evidence.path / 'controller.log').open('w') as log, \
            contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        try:
            outcome = agent.run_agent_loop(client, model, task, execute=session.execute,
                                           verify=session.gate, infer=session.infer, steps=steps)
        except BaseException:
            # Retain what we can without replacing the original stop reason (Stalled, Ctrl-C).
            try:
                save_candidate(worker, before, evidence)
            except Exception as exc:
                result['export_error'] = str(exc)[:4000]
            raise
        save_candidate(worker, before, evidence)
    return outcome


def runtime_hash():
    """Hash each runtime file's name and contents with length prefixes, so no file can
    forge the boundary to the next one."""
    digest = hashlib.sha256(b'sandbox-runtime-v2\0')
    for name in RUNTIME_FILES:
        for field in (name.encode(), (Path(__file__).parent / name).read_bytes()):
            digest.update(len(field).to_bytes(8, 'big') + field)
    return digest.hexdigest()


def run(record, task, artifact_root, base_url=None, model=None, steps=20, timeout=1800,
        client=None, text_actions=False, command_timeout=None):
    if steps <= 0 or timeout <= 0:
        raise ValueError('Stage 3 requires positive step and run-time limits')
    command_timeout = validated_command_timeout(record, command_timeout)
    if not record['config'].get('verification') or not record.get('verification_hash'):
        raise ValueError('Prepare this project with protected verification before running the controller')
    evidence = Evidence(artifact_root)
    deadline = time.monotonic() + timeout
    result = {'runtime_hash': runtime_hash(), 'command_timeout': command_timeout,
              'llm_timeout': agent.LLM_TIMEOUT, 'max_response_tokens': MAX_RESPONSE_TOKENS,
              'max_history_messages': agent.MAX_HISTORY_MESSAGES, 'max_context_tokens': agent.MAX_CONTEXT_TOKENS,
              'max_summary_chars': agent.MAX_SUMMARY_CHARS, 'commands': 0, 'text_actions_fallback': False, 'status': 'failed', 'image': record['image'], 'source_hash': record['source_hash'],
              'verification_hash': record['verification_hash'], 'task': task, 'steps': steps,
              'timeout': timeout, 'text_actions': text_actions, 'baseline_verified': False, 'candidate_verified': False}
    evidence.save('input.json', dict(record, task=task))
    outcome = agent.Outcome.FAILED
    worker = None
    before = None
    connected = client is None
    try:
        code, output = verify(record, events=evidence.event, deadline=deadline)
        if code:
            raise ValueError(f'Protected baseline failed: {output}')
        result['baseline_verified'] = True
        if client is None:
            client, model, base_url = connect(base_url, model, min(agent.LLM_TIMEOUT, timeout))
        result.update(model=model, base_url=base_url)
        with Worker(record, evidence.event, deadline) as worker:
            before = worker.export()
            evidence.save('original.json', before)

            session = RunSession(record, worker, evidence, deadline, result, text_actions, command_timeout)
            outcome = run_loop(session, client, model, task, steps, before, result)
        result['status'] = outcome.name.lower()
    except KeyboardInterrupt:
        outcome = agent.Outcome.INTERRUPTED
        result['status'] = 'interrupted'
    except Exception as exc:
        outcome = agent.Outcome.FAILED
        result['status'] = 'failed'
        result['error'] = str(exc)[:4000]
        if isinstance(exc, Stalled):
            result['stop_reason'] = 'repeated_command'
    finally:
        if connected and client is not None:
            client.close()
        evidence.save('result.json', result)
        print(f"Run {result['status']}; evidence: {evidence.path}")
    return int(outcome)
