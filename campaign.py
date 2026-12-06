"""Durable, bounded campaigns built from independent investigation runs."""
import contextlib
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import NamedTuple
import uuid

from investigation import REPORT_NAME, REPORT_PROMPT, import_report, is_text

CAMPAIGN_FILE = 'campaign.json'
PREPARED_FILE = 'prepared.json'
PROPOSALS_FILE = 'proposals.json'
LOCK_FILE = '.lock'
REPLAY_FILE = 'replay.json'
RUN_STATUSES = ('completed', 'failed', 'exhausted', 'interrupted')
FINDING_FIELDS = ('title', 'location', 'root_cause', 'status', 'evidence')
FINDING_STATUSES = ('confirmed', 'suspected', 'rejected', 'blocked', 'no_finding')
CAMPAIGN_VERSIONS = (1, 2)  # version 1 files predate the field and have no prepared-state digest
# Field types checked when campaign files are loaded; the tuples name the required fields.
CAMPAIGN_TYPES = {'version': int, 'prepared_sha256': str, 'tasks': list, 'stop_reason': str}, ('tasks',)
TARGET_TYPES = {'task': str, 'scope': str, 'priority': int, 'attempts': list, 'stalled': bool}, ('task', 'attempts')
ATTEMPT_TYPES = ({'status': str, 'artifacts': str, 'result': (str, type(None)), 'proposals': str,
                  'candidate_sha256': str, 'finding_ids': list, 'commands': int, 'stop_reason': str},
                 ('status',))
LEDGER_TYPES = {'id': str, 'identity': list, 'observations': list}, ('id', 'identity', 'observations')
PREPARED_TYPES = ({'image': str, 'verification_hash': str, 'config': dict},
                  ('image', 'verification_hash', 'config'))
PROPOSAL_TYPES = ({'id': str, 'title': str, 'location': str, 'root_cause': str, 'evidence': list},
                  ('id', 'title', 'location', 'root_cause', 'evidence'))


@contextlib.contextmanager
def locked(directory):
    """Hold the campaign's exclusive, non-blocking controller lock."""
    import fcntl
    path = Path(directory) / LOCK_FILE
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f'Campaign is in use by another sandbox.py process (lock held on {path})') from None
        yield


def check_entry(entry, spec, what):
    """Reject a loaded JSON value that is not an object with the expected field types."""
    types, required = spec
    if not isinstance(entry, dict):
        raise ValueError(f'Malformed {what}: expected an object')
    missing = [key for key in required if key not in entry]
    mistyped = mistyped_fields(entry, types)
    if missing or mistyped:
        raise ValueError(f'Malformed {what}: missing {missing or "nothing"}, wrong type {mistyped or "nothing"}')


def mistyped_fields(entry, types):
    present = (key for key in types if key in entry)
    return [key for key in present if not has_type(entry[key], types[key])]


def has_type(value, kind):
    """isinstance, except that a JSON boolean is not accepted where an integer belongs."""
    return isinstance(value, kind) and not (isinstance(value, bool) and kind is int)


def load_campaign(directory):
    """Load campaign.json, failing closed on unknown versions and malformed entries."""
    path = Path(directory) / CAMPAIGN_FILE
    campaign = json.loads(path.read_text())
    check_entry(campaign, CAMPAIGN_TYPES, path)
    check_version(campaign, path)
    if not campaign['tasks']:
        raise ValueError(f'{path}: campaign has no targets')
    for target in campaign['tasks']:
        check_entry(target, TARGET_TYPES, f'target in {path}')
        for attempt in target['attempts']:
            check_attempt(attempt, path)
    return campaign


def check_version(campaign, path):
    """Fail closed: an unknown version must not skip the prepared-state digest check."""
    version = campaign.get('version', 1)
    if version not in CAMPAIGN_VERSIONS:
        raise ValueError(f'{path}: unsupported campaign version {version!r}')
    if version == 2 and 'prepared_sha256' not in campaign:
        raise ValueError(f'{path}: version 2 campaign lacks its prepared_sha256')


def check_attempt(attempt, path):
    check_entry(attempt, ATTEMPT_TYPES, f'attempt in {path}')
    if attempt['status'] not in RUN_STATUSES + ('running',):
        raise ValueError(f'{path}: unknown attempt status {attempt["status"]!r}')
    if not all(isinstance(item, str) for item in attempt.get('finding_ids', [])):
        raise ValueError(f'{path}: finding_ids must be strings')


def run_file(directory, relative):
    """Resolve a run artifact path recorded in campaign.json, keeping it inside runs/.

    Resolving also follows any symlink, so a link inside runs/ cannot point outside it.
    """
    runs = (Path(directory) / 'runs').resolve()
    path = (Path(directory) / relative).resolve()
    if not path.is_relative_to(runs):
        raise ValueError(f'Recorded artifact path leaves the campaign runs directory: {relative}')
    return path


def load_entries(path, spec, key=None):
    """Load a JSON list of objects (or the list under key), checking each object."""
    data = json.loads(Path(path).read_text())
    if key and not isinstance(data, dict):
        raise ValueError(f'Malformed {path}: expected an object')
    entries = data.get(key) if key else data
    if not isinstance(entries, list):
        raise ValueError(f'Malformed {path}: expected a list')
    for entry in entries:
        check_entry(entry, spec, f'entry in {path}')
    return data


def load_prepared(directory):
    record = json.loads((Path(directory) / PREPARED_FILE).read_text())
    validate_state(record)
    return record


def save(path, value):
    path = Path(path)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.campaign-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def prepared_digest(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def check_prepared(campaign, record):
    """Reject a version 2 campaign whose prepared state no longer matches creation.

    load_campaign has already rejected unknown versions, so only version 1 skips this.
    """
    if campaign.get('version') == 2 and prepared_digest(record) != campaign['prepared_sha256']:
        raise ValueError('Campaign prepared state has changed')


def parse_target(task):
    """Normalize a task string or {task, scope, priority} object into a campaign target."""
    task = {'task': task} if isinstance(task, str) else task
    if not has_text(task, 'task'):
        raise ValueError('Every target requires a nonempty task')
    scope = task.get('scope', task['task'])
    priority = task.get('priority', 0)
    if not is_text(scope) or type(priority) is not int:
        raise ValueError('Scope must be text and priority must be an integer')
    return {'task': task['task'], 'scope': scope, 'priority': priority, 'attempts': []}


def validate_state(state):
    """Fail at creation, not mid-campaign, when prepared state lacks protected verification."""
    check_entry(state, PREPARED_TYPES, 'prepared state')
    verification = state['config'].get('verification')
    if not has_text(verification, 'source', 'command'):
        raise ValueError('Prepared state requires a nonempty verification source and command')


def has_text(mapping, *keys):
    """True when mapping is an object whose keys all hold nonblank strings."""
    return isinstance(mapping, dict) and all(is_text(mapping.get(k)) for k in keys)


def unique_targets(tasks):
    """Parse each task, keeping the first of any targets with the same task and scope."""
    if not isinstance(tasks, list) or not 0 < len(tasks) <= 1000:
        raise ValueError('Tasks must be a nonempty JSON array of at most 1000 targets')
    targets = {}
    for task in tasks:
        target = parse_target(task)
        targets.setdefault((target['task'], target['scope']), target)
    return list(targets.values())


def create(directory, state_path, tasks_path):
    directory = Path(directory)
    state = json.loads(Path(state_path).read_bytes())
    validate_state(state)
    targets = unique_targets(json.loads(Path(tasks_path).read_text()))
    directory.mkdir(parents=True, exist_ok=False)
    save(directory / PREPARED_FILE, state)
    save(directory / CAMPAIGN_FILE, {'version': 2, 'prepared_sha256': prepared_digest(state),
         'tasks': targets, 'stop_reason': 'created'})


def collect_report(directory, attempt):
    """Import a bounded proposal from a retained snapshot, never from host paths."""
    run = directory / attempt['result']
    candidate = run.parent / 'candidate.json'
    if not candidate.exists():
        return {'status': 'missing', 'findings': []}
    from execution import transfer
    bundle = None
    try:
        with candidate.open('rb') as stream:
            bundle = transfer.load(stream)
        report = import_report(bundle, str(candidate.relative_to(directory)))
    except (ValueError, TypeError, RecursionError) as exc:
        report = {'status': 'invalid', 'error': str(exc)[:1000], 'findings': []}
    save(run.parent / PROPOSALS_FILE, report)
    attempt['proposals'] = str((run.parent / PROPOSALS_FILE).relative_to(directory))
    if isinstance(bundle, dict):
        # Exclude report wording from progress detection; finding identities are compared below.
        project = {name: entry for name, entry in bundle.items() if name != REPORT_NAME}
        attempt['candidate_sha256'] = hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest()
    # A new location/root cause is progress even when no project file changed.
    attempt['finding_ids'] = sorted({finding['id'] for finding in report['findings']})
    return report


def is_completed(item):
    return bool(item['attempts']) and item['attempts'][-1]['status'] == 'completed'


def is_eligible(item, max_attempts):
    return not is_completed(item) and not item.get('stalled') and len(item['attempts']) < max_attempts


def mark_stale_attempts(campaign):
    """Record attempts left running by a stopped controller as interrupted."""
    for item in campaign['tasks']:
        for attempt in item['attempts']:
            if attempt['status'] == 'running':
                attempt['status'] = 'interrupted'
                attempt['reason'] = 'Controller stopped before recording an outcome'


def attempt_status(result, code):
    """Accept only known run statuses; completion also requires a zero exit code."""
    status = result.get('status', 'failed')
    if status == 'completed' and code != 0:
        return 'failed'
    return status if status in RUN_STATUSES else 'failed'


# Result fields copied into attempts for stall detection, with their required types.
STALL_FIELDS = {'commands': int, 'stop_reason': str}


def no_progress(attempts):
    """True when every attempt hit repeated commands, or all left identical results."""
    if all(a.get('stop_reason') == 'repeated_command' for a in attempts):
        return True
    signatures = {(a.get('candidate_sha256'), tuple(a.get('finding_ids', ()))) for a in attempts}
    return all(a.get('candidate_sha256') for a in attempts) and len(signatures) == 1


def mark_stall(item, attempt, stall_limit):
    """Stop retrying a target whose last stall_limit counted attempts made no progress.

    Attempts that ran no commands, such as inference outages, are not counted. No
    progress means every counted attempt stopped on repeated commands, or all of them
    left the same project files and proposed the same findings.
    """
    if attempt['status'] == 'completed':
        return
    # Attempts recorded before commands were counted are treated as having run some.
    counted = [a for a in item['attempts'] if a.get('commands', 1) > 0][-stall_limit:]
    if len(counted) == stall_limit and no_progress(counted):
        item['stalled'] = True
        attempt['reason'] = 'No progress across attempts: repeated commands or unchanged candidates'


def final_stop_reason(campaign, max_attempts):
    tasks = campaign['tasks']
    if all(is_completed(t) for t in tasks):
        return 'all_completed'
    if not any(is_eligible(t, max_attempts) for t in tasks):
        return 'no_eligible_targets'
    return campaign['stop_reason']


def next_target(campaign, max_attempts):
    """Least-attempted eligible target first, then operator priority and stable input order."""
    eligible = [(index, item) for index, item in enumerate(campaign['tasks']) if is_eligible(item, max_attempts)]
    if not eligible:
        return None
    return min(eligible, key=lambda pair: (len(pair[1]['attempts']), -pair[1].get('priority', 0), pair[0]))[0]


def is_positive_number(value):
    """True for a finite number above zero; a JSON boolean is not a number here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


@dataclass(frozen=True)
class CampaignLimits:
    """Operator limits for one resume, checked when they are created.

    budget is the overall time in seconds and defaults to max_runs * run_timeout;
    run_timeout and steps bound each attempt's controller run.
    """
    max_runs: int
    run_timeout: float
    steps: int
    max_attempts: int = 3
    budget: float | None = None
    stall_limit: int = 2
    continue_on_failure: bool = False

    def __post_init__(self):
        self.check_counts()
        self.check_positive()

    def check_counts(self):
        if any(type(v) is not int for v in (self.max_runs, self.steps, self.max_attempts, self.stall_limit)):
            raise ValueError('Run, step, attempt, and stall limits must be integers')
        if self.stall_limit < 2:
            raise ValueError('Stall limit must be at least 2: it compares candidates across attempts')

    def check_positive(self):
        base = (self.max_runs, self.run_timeout, self.steps, self.max_attempts)
        # seconds is checked last: its default multiplies by run_timeout.
        if not all(map(is_positive_number, base)) or not is_positive_number(self.seconds):
            raise ValueError('Campaign limits must be finite and positive')

    @property
    def seconds(self):
        return self.max_runs * self.run_timeout if self.budget is None else self.budget

    def record(self):
        """The limits as saved in campaign.json's last_budget."""
        return {'runs': self.max_runs, 'seconds': self.seconds, 'steps_per_run': self.steps,
                'max_attempts': self.max_attempts, 'stall_limit': self.stall_limit}


@dataclass(frozen=True)
class RunSettings:
    """Inference choices passed unchanged to every attempt's controller run."""
    base_url: str | None = None
    model: str | None = None
    text_actions: bool = False
    command_timeout: float | None = None


class CampaignRun:
    """One locked resume: the campaign state, its limits, and how attempts are launched.

    launch(target, attempt_dir, remaining_seconds) runs one attempt and returns its exit code.
    """

    def __init__(self, directory, campaign, limits, launch):
        self.directory = directory
        self.path = directory / CAMPAIGN_FILE
        self.campaign = campaign
        self.limits = limits
        self.launch = launch

    def save(self):
        save(self.path, self.campaign)

    def stop(self, reason):
        self.campaign['stop_reason'] = reason

    def run(self):
        """Run attempts within the limits, then record and return the final stop reason."""
        mark_stale_attempts(self.campaign)
        self.stop('running')
        self.campaign['last_budget'] = self.limits.record()
        self.save()
        self.run_targets(time.monotonic() + self.limits.seconds)
        self.stop(final_stop_reason(self.campaign, self.limits.max_attempts))
        self.save()
        return self.campaign['stop_reason']

    def run_targets(self, deadline):
        """Run attempts until a limit stops the campaign, setting its stop_reason."""
        count = 0
        # Re-select after every attempt so retries use the remaining run budget.
        while (index := next_target(self.campaign, self.limits.max_attempts)) is not None:
            if count >= self.limits.max_runs:
                return self.stop('run_limit')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.stop('time_budget')
            attempt = self.run_attempt(index, remaining)
            count += 1
            if attempt['status'] == 'interrupted':
                # The controller converts Ctrl-C/SIGTERM into an interrupted run; stop everything.
                self.stop('interrupted')
                self.save()
                raise KeyboardInterrupt
            if attempt['status'] != 'completed' and not self.limits.continue_on_failure:
                return self.stop('attempt_' + attempt['status'])

    def run_attempt(self, index, remaining):
        """Run one durable attempt for target index, saving state before and after."""
        item = self.campaign['tasks'][index]
        attempt_dir = self.directory / 'runs' / str(index) / uuid.uuid4().hex
        attempt_dir.mkdir(parents=True)
        attempt = {'status': 'running', 'artifacts': str(attempt_dir.relative_to(self.directory)),
                   'started': time.time()}
        item['attempts'].append(attempt)
        self.save()
        try:
            code = self.launch(item, attempt_dir, remaining)
            self.record_outcome(attempt, attempt_dir, code)
            item['attempted_at'] = time.time()
            mark_stall(item, attempt, self.limits.stall_limit)
        except BaseException:
            attempt.update(status='interrupted', reason='Controller interrupted during attempt')
            self.stop('interrupted')
            self.save()
            raise
        attempt['finished'] = time.time()
        self.save()
        return attempt

    def record_outcome(self, attempt, attempt_dir, code):
        """Copy the run's status and stall fields into the attempt and import its report."""
        results = list(attempt_dir.glob('*/result.json'))
        result = json.loads(results[0].read_text()) if len(results) == 1 else {}
        result = result if isinstance(result, dict) else {}
        attempt.update(status=attempt_status(result, code), exit_code=code,
                       result=str(results[0].relative_to(self.directory)) if len(results) == 1 else None)
        attempt.update({key: result[key] for key, kind in STALL_FIELDS.items() if type(result.get(key)) is kind})
        if attempt['result']:
            attempt['report_status'] = collect_report(self.directory, attempt)['status']


def target_prompt(item):
    return item['task'] + '\nAssigned scope: ' + item.get('scope', item['task']) + REPORT_PROMPT


def resume(directory, limits, settings=None, runner=None):
    """Run attempts until limits or completion stop the campaign; return the stop reason.

    runner(record, request, artifacts) runs one attempt and defaults to controller.run.
    """
    from controller import RunRequest
    if runner is None:
        from controller import run as runner
    settings = settings or RunSettings()
    directory = Path(directory)
    # Exclusive lock prevents concurrent controllers from claiming the same task.
    with locked(directory):
        campaign = load_campaign(directory)
        record = load_prepared(directory)
        check_prepared(campaign, record)

        def launch(item, attempt_dir, remaining):
            request = RunRequest(target_prompt(item), base_url=settings.base_url, model=settings.model,
                                 steps=limits.steps, timeout=min(limits.run_timeout, remaining),
                                 text_actions=settings.text_actions, command_timeout=settings.command_timeout)
            return runner(record, request, str(attempt_dir))

        return CampaignRun(directory, campaign, limits, launch).run()


def validate_finding(root, finding):
    """Validate an operator finding and its links to existing run artifacts under root."""
    check_finding_fields(finding)
    evidence = finding['evidence']
    if not isinstance(evidence, list) or not evidence:
        raise ValueError('Evidence must be a nonempty list of campaign artifact paths')
    for name in evidence:
        check_evidence_path(root, name)


def has_fields(mapping, keys):
    return isinstance(mapping, dict) and all(k in mapping for k in keys)


def check_finding_fields(finding):
    if not has_fields(finding, FINDING_FIELDS):
        raise ValueError('Finding requires title, location, root_cause, status, and evidence')
    if not has_text(finding, *FINDING_FIELDS[:-1]):
        raise ValueError('Finding fields must be nonempty strings')
    if finding['status'] not in FINDING_STATUSES:
        raise ValueError('Invalid finding status')


def check_evidence_path(root, name):
    """Accept only a relative path to an existing file under root/runs, after resolving links."""
    if not isinstance(name, str) or Path(name).is_absolute():
        raise ValueError('Evidence paths must be relative to the campaign')
    target = (root / name).resolve()
    if not target.is_relative_to(root / 'runs') or not target.is_file():
        raise ValueError('Evidence must refer to an existing run artifact')


def record_finding(directory, finding):
    """Record an operator-reviewed observation, retaining duplicate reports."""
    directory = Path(directory)
    with locked(directory):
        return append_finding(directory, finding)


def is_identity(value):
    return len(value) == 2 and all(isinstance(part, str) for part in value)


def append_finding(directory, finding):
    """Validate and add one observation to findings.json; the caller holds the lock."""
    validate_finding(directory.resolve(), finding)
    path = directory / 'findings.json'
    findings = load_entries(path, LEDGER_TYPES) if path.exists() else []
    if not all(is_identity(f['identity']) for f in findings):
        raise ValueError(f'Malformed {path}: each identity must be [location, root_cause]')
    identity = [finding['location'].strip(), finding['root_cause'].strip()]
    existing = next((f for f in findings if f['identity'] == identity), None)
    observation = {k: finding[k] for k in FINDING_FIELDS}
    observation['recorded'] = time.time()
    if existing:
        existing['observations'].append(observation)
    else:
        existing = {'id': hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
                    'identity': identity, 'observations': [observation]}
        findings.append(existing)
    save(path, findings)
    return existing['id']


@dataclass(frozen=True)
class Reproducer:
    """An operator-selected command and its per-snapshot timeout in seconds."""
    command: str
    timeout: float = 600

    def __post_init__(self):
        if not is_text(self.command) or not is_positive_number(self.timeout):
            raise ValueError('Replay requires a command and a positive timeout')


def load_replay_bundles(directory, campaign, attempt):
    """Load the original and candidate snapshots of a run recorded in the campaign."""
    known = [directory / a['result'] for t in campaign['tasks'] for a in t['attempts'] if a.get('result')]
    if attempt / 'result.json' not in known:
        raise ValueError('Replay must select a recorded run artifact directory')
    from execution import transfer
    bundles = {}
    for side in ('original', 'candidate'):
        with (attempt / (side + '.json')).open('rb') as stream:
            bundles[side] = transfer.load(stream)
    return bundles


def replay_snapshot(worker_class, record, reproducer, bundle):
    """Run the reproducer on one snapshot in a fresh worker; return its result entry."""
    with worker_class(record, deadline=time.monotonic() + reproducer.timeout) as worker:
        worker.restore(bundle)
        code, output = worker.execute(reproducer.command, timeout=reproducer.timeout)
    return {'code': code, 'output': output,
            'snapshot_sha256': hashlib.sha256(json.dumps(bundle, sort_keys=True).encode()).hexdigest()}


def replay_status(results):
    """failure_then_pass only when the original fails (without timing out) and the candidate passes."""
    before, after = results['original']['code'], results['candidate']['code']
    original_failed = before > 0 and before != 124
    return 'failure_then_pass' if original_failed and after == 0 else 'no_failure_then_pass'


def replay(directory, attempt_path, reproducer, worker_class=None):
    """Replay an operator-selected reproducer on original and candidate snapshots."""
    directory = Path(directory).resolve()
    attempt = (directory / attempt_path).resolve()
    with locked(directory):
        campaign = load_campaign(directory)
        bundles = load_replay_bundles(directory, campaign, attempt)
        record = load_prepared(directory)
        check_prepared(campaign, record)
        if worker_class is None:
            from execution import Worker as worker_class
        report = {'command': reproducer.command, 'timeout': reproducer.timeout, 'run': attempt_path,
                  'results': {}, 'status': 'running', 'image': record.get('image'),
                  'verification_hash': record.get('verification_hash'), 'started': time.time()}
        replay_dir = directory / 'runs' / 'replays' / uuid.uuid4().hex
        replay_dir.mkdir(parents=True)
        save(replay_dir / REPLAY_FILE, report)
        try:
            for side, bundle in bundles.items():
                report['results'][side] = replay_snapshot(worker_class, record, reproducer, bundle)
                save(replay_dir / REPLAY_FILE, report)
            report['status'] = replay_status(report['results'])
        except BaseException:
            report['status'] = 'interrupted_or_failed'
            raise
        finally:
            report['finished'] = time.time()
            save(replay_dir / REPLAY_FILE, report)
        return str(replay_dir.relative_to(directory))


def status(directory):
    """Return recorded progress and grouped proposals without treating claims as verdicts."""
    directory = Path(directory)
    data = load_campaign(directory)
    groups = {}
    for index, target in enumerate(data['tasks']):
        for number, attempt in enumerate(target['attempts']):
            if not attempt.get('proposals'):
                continue
            report = load_entries(run_file(directory, attempt['proposals']), PROPOSAL_TYPES, 'findings')
            # target/attempt/finding are exactly the indices review() expects.
            for position, finding in enumerate(report['findings']):
                group = groups.setdefault(finding['id'], {'title': finding['title'], 'observations': []})
                group['observations'].append({'target': index, 'attempt': number, 'finding': position,
                                              'evidence': finding['evidence']})
    return {'campaign': data, 'proposed_findings': groups}


class ProposalRef(NamedTuple):
    """Indices of one proposed finding, as listed by status()."""
    target: int
    attempt: int
    finding: int


def review(directory, ref, decision):
    """Record an operator decision on a proposal; one lock covers the read and the write."""
    directory = Path(directory)
    with locked(directory):
        data = load_campaign(directory)
        try:
            if min(ref) < 0:
                raise IndexError
            entry = data['tasks'][ref.target]['attempts'][ref.attempt]
            report = load_entries(run_file(directory, entry['proposals']), PROPOSAL_TYPES, 'findings')
            proposal = report['findings'][ref.finding]
        except (IndexError, KeyError) as exc:
            raise ValueError('Select an existing target, attempt, and proposed finding') from exc
        return append_finding(directory, dict(proposal, status=decision))
