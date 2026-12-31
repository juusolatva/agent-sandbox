"""Host controller: inference, policy, evidence, and isolated project execution."""
import base64
import contextlib
from dataclasses import dataclass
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
from context_budget import RESPONSE_RESERVE_TOKENS
import inference
from investigation import RepetitionGuard, Stalled
from server_context import ContextProbe
from execution import Capture, Worker, transfer, verify

MAX_RESPONSE_TOKENS = RESPONSE_RESERVE_TOKENS  # overflow recovery keeps this room for the reply
# Host code whose bytes decide how a run behaves; recorded as result.json's runtime_hash.
RUNTIME_FILES = ('controller.py', 'execution.py', 'agent.py', 'context_budget.py', 'sandbox_shell.py', 'inference.py',
                 'investigation.py', 'server_context.py', 'campaign.py', 'sandbox.py', 'docker/transfer.py')


def connect(base_url=None, model=None, timeout=120):
    if agent.OpenAI is None:
        raise ValueError('Install requirements-controller.txt in a host virtual environment first')
    if not model:
        raise ValueError('Choose a model explicitly with --model or LLM_MODEL')
    url = base_url or 'http://127.0.0.1:1234/v1'
    # Identity encoding keeps the decoded body within the transport's received-byte cap.
    client = agent.OpenAI(base_url=url, api_key=os.environ.get('OPENAI_API_KEY', 'local'),
                          timeout=timeout, max_retries=0, http_client=inference.http_client(),
                          default_headers={'Accept-Encoding': 'identity'})
    try:
        with inference.bounded(min(timeout, 5)):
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
                                env=environment, timeout=30, check=False)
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
            request_timeout = min(agent.LLM_TIMEOUT, remaining)
            request_client = self.client.with_options(timeout=request_timeout)
            # The SDK timeout bounds each socket wait; the budget bounds the whole request.
            with inference.bounded(request_timeout):
                response = request_client.chat.completions.create(max_tokens=MAX_RESPONSE_TOKENS, **kwargs)
            agent.first_message(response)
            self.last_error = None  # a fallback that succeeds supersedes the native-tool error
            return response
        except Exception as exc:
            # agent.call_llm_resilient reports failures as None; keep the cause for result.json.
            self.last_error = inference.describe(exc)[:4000]
            raise


def save_candidate(worker, before, evidence):
    """Retain the candidate snapshot, its patch, and the changed paths."""
    candidate = worker.export()
    evidence.save('candidate.json', candidate)
    (evidence.path / 'candidate.patch').write_bytes(patch_bytes(before, candidate))
    evidence.save('changes.json', {'paths': sorted(k for k in before.keys() | candidate.keys()
                  if before.get(k) != candidate.get(k))})


@dataclass(frozen=True)
class RunRequest:
    """What one controller run investigates, and the operator's limits for it (the CLI's run options)."""
    task: str
    base_url: str | None = None
    model: str | None = None
    steps: int = 20
    timeout: float = 1800
    text_actions: bool = False
    command_timeout: float | None = None


@dataclass(frozen=True)
class RunContext:
    """What every stage of one run shares: its prepared record, evidence, deadline, and result."""
    record: dict
    evidence: Evidence
    deadline: float
    result: dict
    command_timeout: float


class RunSession:
    """Agent-loop callbacks bound to one worker, evidence store, and run deadline."""

    def __init__(self, context, worker, text_actions):
        self.record = context.record
        self.command_timeout = context.command_timeout
        self.evidence = context.evidence
        self.deadline = context.deadline
        self.result = context.result
        self.worker = worker
        self.text_actions = text_actions
        self.repetition = RepetitionGuard()
        self.before = None
        self.probe = None

    def execute(self, command):
        # Compare the complete output stream, not the truncated text shown to the model.
        digest = hashlib.sha256()
        code, output = self.worker.execute(command, timeout=self.command_timeout,
                                           capture=Capture(digest=digest))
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
            reply = self.infer_text(bounded, model, messages)
        else:
            reply = agent.call_llm_resilient(bounded, model, messages, self.fall_back)
        if reply.message is not None:
            self.evidence.event({'kind': 'assistant', 'message': reply.message.model_dump(),
                                 'fallback': reply.fallback, 'prompt_tokens': reply.prompt_tokens})
        elif bounded.last_error:
            self.result['error'] = bounded.last_error
            self.evidence.event({'kind': 'inference_error', 'error': bounded.last_error})
        return reply

    def fall_back(self):
        """The server cannot parse native tools; use text actions from now on."""
        self.text_actions = self.result['text_actions_fallback'] = True

    @staticmethod
    def infer_text(bounded, model, messages):
        try:
            response = bounded.create(model=model, messages=agent.flatten_messages_for_fallback(messages))
        except Exception as exc:
            agent.raise_overflow(exc)
            raise
        return agent.Reply(agent.first_message(response), True, agent.prompt_tokens(response))

    def context(self):
        """The model's loaded context length, as the server reports it (LM Studio, Ollama)."""
        tokens = self.probe.context()
        if tokens:
            self.result.update(server=self.probe.server, server_context_tokens=tokens)
        return tokens

    def loop_event(self, event):
        """Loop events go to events.jsonl; the final history state becomes history.json."""
        if event.get('kind') == 'history':
            self.evidence.save('history.json', event)
        else:
            self.evidence.event(event)

    def snapshot_original(self):
        self.before = self.worker.export()
        self.evidence.save('original.json', self.before)

    def run_loop(self, client, model, task, steps):
        """Run the agent loop with logs captured, always retaining the candidate snapshot."""
        with (self.evidence.path / 'controller.log').open('w') as log, \
                contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            self.probe = ContextProbe(client, model, self.deadline)
            options = agent.LoopOptions(execute=self.execute, verify=self.gate, infer=self.infer, steps=steps,
                                        record=self.loop_event, text_actions=self.text_actions,
                                        context=self.context)
            try:
                outcome = agent.run_agent_loop(client, model, task, options)
            except BaseException:
                # Retain what we can without replacing the original stop reason (Stalled, Ctrl-C).
                try:
                    save_candidate(self.worker, self.before, self.evidence)
                except Exception as exc:
                    self.result['export_error'] = str(exc)[:4000]
                raise
            save_candidate(self.worker, self.before, self.evidence)
        return outcome


def is_positive_seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


def validated_command_timeout(record, command_timeout):
    """Model commands default to the manifest timeout that prepare/check/verify already use."""
    if command_timeout is None:
        command_timeout = record['config'].get('timeout', 600)
    if not is_positive_seconds(command_timeout):
        raise ValueError('Command timeout must be a positive number of seconds')
    return command_timeout


def validated_run(record, request):
    """Check run limits and protected verification; return the command timeout."""
    if request.steps <= 0 or request.timeout <= 0:
        raise ValueError('Stage 3 requires positive step and run-time limits')
    command_timeout = validated_command_timeout(record, request.command_timeout)
    if not record['config'].get('verification') or not record.get('verification_hash'):
        raise ValueError('Prepare this project with protected verification before running the controller')
    return command_timeout


def runtime_hash():
    """Hash each runtime file's name and contents with length prefixes, so no file can
    forge the boundary to the next one."""
    digest = hashlib.sha256(b'sandbox-runtime-v2\0')
    for name in RUNTIME_FILES:
        for field in (name.encode(), (Path(__file__).parent / name).read_bytes()):
            digest.update(len(field).to_bytes(8, 'big') + field)
    return digest.hexdigest()


def initial_result(record, request, command_timeout):
    """result.json as it stands before the run starts: settings that decide its behavior."""
    return {'runtime_hash': runtime_hash(), 'command_timeout': command_timeout,
            'llm_timeout': agent.LLM_TIMEOUT, 'max_response_tokens': MAX_RESPONSE_TOKENS,
            'max_response_bytes': inference.MAX_RESPONSE_BYTES,
            'max_history_messages': agent.MAX_HISTORY_MESSAGES, 'max_context_tokens': agent.MAX_CONTEXT_TOKENS,
            'max_summary_chars': agent.MAX_SUMMARY_CHARS, 'model_notes_chars': agent.MODEL_NOTES_CHARS,
            'commands': 0, 'text_actions_fallback': False, 'server': None, 'server_context_tokens': None,
            'status': 'failed', 'image': record['image'], 'source_hash': record['source_hash'],
            'verification_hash': record['verification_hash'], 'task': request.task, 'steps': request.steps,
            'timeout': request.timeout, 'text_actions': request.text_actions,
            'baseline_verified': False, 'candidate_verified': False}


def verify_baseline(context):
    code, output = verify(context.record, events=context.evidence.event, deadline=context.deadline)
    if code:
        raise ValueError(f'Protected baseline failed: {output}')
    context.result['baseline_verified'] = True


def investigate(context, request, client):
    """Verify the baseline, then run the agent loop in a fresh worker; return its outcome."""
    verify_baseline(context)
    with contextlib.ExitStack() as cleanup:
        model, base_url = request.model, request.base_url
        if client is None:
            client, model, base_url = connect(base_url, model, min(agent.LLM_TIMEOUT, request.timeout))
            cleanup.callback(client.close)  # close only a client this run opened
        context.result.update(model=model, base_url=base_url)
        with Worker(context.record, context.evidence.event, context.deadline) as worker:
            session = RunSession(context, worker, request.text_actions)
            session.snapshot_original()
            return session.run_loop(client, model, request.task, request.steps)


def record_failure(result, exc):
    result['status'] = 'failed'
    result['error'] = str(exc)[:4000]
    if isinstance(exc, Stalled):
        result['stop_reason'] = 'repeated_command'
    elif isinstance(exc, agent.ContextOverflow):
        result['stop_reason'] = 'context_overflow'


def run(record, request, artifact_root, client=None):
    """Run one verified investigation, saving evidence; return the outcome as an exit code.

    A client passed in stays open; a client the run connects itself is closed at the end.
    """
    command_timeout = validated_run(record, request)
    evidence = Evidence(artifact_root)
    result = initial_result(record, request, command_timeout)
    context = RunContext(record, evidence, time.monotonic() + request.timeout, result, command_timeout)
    evidence.save('input.json', dict(record, task=request.task))
    try:
        outcome = investigate(context, request, client)
        result['status'] = outcome.name.lower()
    except KeyboardInterrupt:
        outcome = agent.Outcome.INTERRUPTED
        result['status'] = 'interrupted'
    except Exception as exc:
        outcome = agent.Outcome.FAILED
        record_failure(result, exc)
    finally:
        evidence.save('result.json', result)
        print(f"Run {result['status']}; evidence: {evidence.path}")
    return int(outcome)
