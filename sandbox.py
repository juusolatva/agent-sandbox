#!/usr/bin/env python3
"""Operator CLI for language images and prepared, offline project environments."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

import advisories
import campaign
from sandbox_shell import printable

MIN_PYTHON = (3, 13)
ROOT = Path(__file__).resolve().parent
PROFILES = json.loads((ROOT / 'docker/images.json').read_text())
BASH = '/bin/bash'
TREE_HASH_VERSION = b'sandbox-tree-v2\0'
DEFAULT_PREPARE_TIMEOUT = 1800


def docker(*args, capture=False, timeout=None):
    result = subprocess.run(['docker', *args], check=True, text=True,
                            stdout=subprocess.PIPE if capture else None, timeout=timeout)
    return result.stdout.strip() if capture else None


def image_id(tag):
    return docker('image', 'inspect', tag, '--format', '{{.Id}}', capture=True)


MANIFEST_FIELDS = {'name', 'source', 'profile', 'prepare', 'check', 'memory', 'cpus', 'pids', 'timeout',
                   'prepare_timeout', 'verification'}
# Numeric limits and their defaults; each must lie strictly between 0 and 100000.
RESOURCE_DEFAULTS = (('cpus', 2), ('pids', 256), ('timeout', 600), ('prepare_timeout', DEFAULT_PREPARE_TIMEOUT))


def validate_fields(config):
    """Validate a manifest's scalar fields, preparation commands, and resource limits."""
    if not isinstance(config, dict) or set(config) - MANIFEST_FIELDS:
        raise ValueError('Project manifest must be an object with documented fields')
    check_text_fields(config, ('name', 'source', 'profile', 'check'))
    if config['profile'] not in PROFILES:
        raise ValueError('Unknown language profile')
    if not is_command_list(config.get('prepare', [])):
        raise ValueError('prepare must be a list of nonempty shell commands')
    validate_resources(config)


def check_text_fields(config, fields):
    for field in fields:
        if not campaign.is_text(config.get(field)):
            raise ValueError(f'{field} must be a nonempty string')


def is_command_list(value):
    return isinstance(value, list) and all(map(campaign.is_text, value))


def is_bounded_number(value):
    """A number (not a boolean) strictly between 0 and 100000."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return 0 < value < 100000


def is_memory_size(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9]\d{0,5}[bkmg]?', value.lower()) is not None


def validate_resources(config):
    """Validate numeric limits and the Docker memory size."""
    for field, default in RESOURCE_DEFAULTS:
        if not is_bounded_number(config.get(field, default)):
            raise ValueError(f'{field} must be a positive bounded number')
    if not isinstance(config.get('pids', 256), int):
        raise ValueError('pids must be an integer')
    if not is_memory_size(config.get('memory', '4g')):
        raise ValueError('memory must be a Docker memory size such as "4g" or "512m"')


def has_verification_fields(verification):
    return isinstance(verification, dict) and set(verification) == {'source', 'command'}


def validate_verification(base, verification, source):
    """Validate an optional protected-verification section relative to the manifest."""
    if verification is None:
        return
    if not has_verification_fields(verification):
        raise ValueError('verification requires source and command')
    if not campaign.has_text(verification, 'source', 'command'):
        raise ValueError('verification fields must be nonempty strings')
    check_verification_source(base / verification['source'], source)


def check_verification_source(checks, source):
    """Project files are untrusted, so neither the checks nor a link to them may be there."""
    if not checks.is_dir():
        raise ValueError('Verification source directory does not exist')
    if checks.resolve().is_relative_to(source) or follows_link_inside(checks, source):
        raise ValueError('Verification source must be outside the project source, which is untrusted')


def follows_link_inside(path, directory):
    """Whether resolving path follows a link inside directory (a resolved path).

    path must exist, so its links cannot form a loop.
    """
    current, parts = Path(), list(reversed(path.parts))
    while parts:
        part = parts.pop()
        step = current.parent if part == '..' else current / part
        if not step.is_symlink():
            current = step
            continue
        if step.is_relative_to(directory):
            return True
        parts.extend(reversed(step.readlink().parts))  # an absolute target starts again from the root
    return False


def load_project(path):
    path = Path(path).resolve()
    config = json.loads(path.read_text())
    validate_fields(config)
    source = (path.parent / config['source']).resolve()
    if not source.is_dir():
        raise ValueError(f'Source directory does not exist: {source}')
    validate_verification(path.parent, config.get('verification'), source)
    return config, source


def load_state(path):
    """Load a prepared-state file, rejecting content that prepare could not have written."""
    record = json.loads(Path(path).read_text())
    if not isinstance(record, dict):
        raise ValueError(f'{path}: prepared state must be a JSON object')
    if any(not isinstance(record.get(key), str) for key in ('image', 'source_hash')):
        raise ValueError(f'{path}: prepared state requires image and source_hash strings')
    try:
        validate_fields(record.get('config'))
        check_recorded_verification(record)
    except ValueError as exc:
        raise ValueError(f'{path}: invalid prepared state: {exc}') from None
    return record


def check_recorded_verification(record):
    """A recorded verification section needs its fields and the hash prepare computed."""
    verification = record['config'].get('verification')
    if verification is None:
        return
    # Blank fields would make protected verification "pass" without running a check.
    if not campaign.has_text(verification, 'source', 'command'):
        raise ValueError('verification requires a nonempty source and command')
    if set(verification) != {'source', 'command'}:
        raise ValueError('verification has fields other than source and command')
    if not isinstance(record.get('verification_hash'), str):
        raise ValueError('verification_hash is missing')


def _record(digest, *fields):
    """Hash one length-prefixed record so file contents can never forge later records."""
    for field in fields:
        digest.update(len(field).to_bytes(8, 'big') + field)


def snapshot(source, destination):
    """Copy source into a new destination directory and return its tree fingerprint.

    Traversal never follows links (see transfer.walk), so a concurrent writer
    cannot redirect reads outside the source tree. Symlinks and special files
    are rejected because Stage 3 snapshots cannot represent them. Credential,
    dependency and build directories in transfer.SKIP are excluded, exactly as
    they are from run snapshots.
    """
    from execution import transfer
    destination = Path(destination)
    destination.mkdir(mode=0o755)
    digest = hashlib.sha256(TREE_HASH_VERSION)
    for relative, opened in transfer.walk(source):
        target = destination / relative
        name = relative.as_posix().encode()
        if opened is None:
            target.mkdir(mode=0o755)
            _record(digest, b'd', name)
            continue
        fd, info = opened
        content, size = hashlib.sha256(), 0
        with target.open('xb') as out:
            while chunk := os.read(fd, 1 << 20):
                size += len(chunk)
                content.update(chunk)
                out.write(chunk)
            os.fchmod(out.fileno(), info.st_mode & 0o777)
        if size != info.st_size:
            raise ValueError(f'Source changed during preparation: {relative}')
        _record(digest, b'f', name, str(info.st_mode & 0o777).encode(), content.digest())
    return digest.hexdigest()


def proxy_build_args(proxy=None):
    """Build arguments that replace Docker's client-configured proxies.

    Without explicit values Docker passes its configured proxy URLs, including
    any embedded credentials, to every RUN step, where project build scripts can
    read them. An operator proxy must therefore be credential-free.
    """
    if proxy is not None:
        check_proxy(proxy)
    from execution import PROXY_KEYS
    args = []
    for key in PROXY_KEYS:
        args.extend(['--build-arg', f'{key}={proxy_value(key, proxy)}'])
    return args


def check_proxy(proxy):
    """Accept only a credential-free http(s) proxy URL."""
    from urllib.parse import urlsplit
    parts = urlsplit(proxy)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('--proxy must be an http(s) URL')
    if parts.username is not None or parts.password is not None:
        raise ValueError('--proxy must not contain credentials; project build steps can read it')


def proxy_value(key, proxy):
    """The operator proxy for the HTTP(S) proxy keys; every other key is cleared."""
    return proxy if proxy and key.lower() in ('http_proxy', 'https_proxy') else ''


def build_options(ca=None, proxy=None):
    """docker build arguments for the operator's proxy and optional CA bundle."""
    args = proxy_build_args(proxy)
    if ca:
        args.extend(['--secret', f'id=proxy_ca,src={Path(ca).resolve()}'])
    return args


def build(profile, ca=None, proxy=None):
    from execution import container_isolation_args
    spec = PROFILES[profile]
    args = ['build', '--target', spec['target'], '-t', f'agent-sandbox/{profile}:stage2',
            *build_options(ca, proxy)]
    for key, value in spec.get('args', {}).items():
        args.extend(['--build-arg', f'{key}={value}'])
    docker(*args, str(ROOT))
    image = image_id(f'agent-sandbox/{profile}:stage2')
    docker('run', '--rm', '--network', 'none', '--cap-drop', 'ALL',
           '--security-opt', 'no-new-privileges:true', *container_isolation_args(),
           '--entrypoint', BASH, image, '-e', '-c', spec['probe'])


def prepare(manifest, state, ca=None, proxy=None):
    project = load_project(manifest)
    base_tag = f"agent-sandbox/{project[0]['profile']}:stage2"
    base = image_id(base_tag)
    record, tag, build_tag = build_prepared(manifest, project, base, build_options(ca, proxy))
    try:
        if image_id(base_tag) != base:
            raise ValueError('Base image changed during preparation; retry')
        # Store state only after a genuinely offline baseline succeeds.
        check_image(record)
        if record['verification_hash']:
            from execution import verify
            code, output = verify(record)
            if code:
                raise ValueError(f'Protected preparation baseline failed: {output}')
    except BaseException:
        # Only this run's own tag: the shared tag, and any state file using it, stay intact.
        remove_image(build_tag)
        raise
    docker('tag', build_tag, tag)
    remove_image(build_tag)  # only untags: the image keeps the shared tag
    Path(state).parent.mkdir(parents=True, exist_ok=True)
    Path(state).write_text(json.dumps(record, indent=2) + '\n')
    print(f'Prepared and checked {record["image"]}; state saved to {state}')


def build_prepared(manifest, project, base, options):
    """Build the prepared image; return its record, its shared tag, and this run's own tag.

    project is load_project's (config, source); options are build_options' arguments.
    The image is built under a tag unique to this run. prepare moves the shared tag to it
    only after its checks pass, so a failed or concurrent preparation never removes an
    image that another state file uses.
    """
    config, source = project
    with tempfile.TemporaryDirectory(prefix='sandbox-prepare-') as temporary:
        context = Path(temporary)
        source_hash = snapshot(source, context / 'source')
        verification_hash = None
        if config.get('verification'):
            verification_source = (Path(manifest).resolve().parent / config['verification']['source']).resolve()
            verification_hash = snapshot(verification_source, context / 'verification')
        key = hashlib.sha256(json.dumps(["stage3-v1", config, source_hash, verification_hash, base], sort_keys=True).encode()).hexdigest()
        lines = [f"FROM agent-sandbox/{config['profile']}:stage2", 'USER root', 'RUN chmod 0755 /opt/sandbox',
                 'COPY --chown=agent:agent source/ /home/agent/workspace/']
        if config.get('verification'):
            lines.append('COPY --chown=root:root verification/ /opt/sandbox/verification/')
        lines.append('USER agent')
        for command in config.get('prepare', []):
            # A secret mount exists only during preparation and is never copied.
            trust = ('if [ -f /run/secrets/proxy_ca ]; then '
                     'export PIP_CERT=/run/secrets/proxy_ca SSL_CERT_FILE=/run/secrets/proxy_ca '
                     'GIT_SSL_CAINFO=/run/secrets/proxy_ca CARGO_HTTP_CAINFO=/run/secrets/proxy_ca '
                     'NODE_EXTRA_CA_CERTS=/run/secrets/proxy_ca; fi; ')
            lines.append('RUN --mount=type=secret,id=proxy_ca ' + json.dumps(
                [BASH, '-e', '-c', trust + command]))
        (context / 'Dockerfile').write_text('\n'.join(lines) + '\n')
        tag = f'agent-sandbox/prepared:{key}'
        build_tag = f'{tag}-{uuid.uuid4().hex[:12]}'
        args = ['build', '-t', build_tag, *options]
        # Project build steps are untrusted: bound them. Ending the client cancels the BuildKit job.
        docker(*args, str(context), timeout=config.get('prepare_timeout', DEFAULT_PREPARE_TIMEOUT))
        record = {'image': image_id(build_tag), 'base': base, 'source_hash': source_hash,
                  'verification_hash': verification_hash, 'config': config}
    return record, tag, build_tag


def remove_image(tag):
    """Remove a tag (and its image if nothing else uses it), warning instead of failing.

    Called while another exception may be propagating, so it must not raise.
    """
    try:
        result = subprocess.run(['docker', 'image', 'rm', tag], stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, check=False, timeout=60)
        error = result.stderr.strip() if result.returncode else ''
    except (OSError, subprocess.TimeoutExpired) as exc:
        error = str(exc)
    if error:
        print(f'[!] Could not remove image tag {tag}: {error[:500]}', file=sys.stderr)


def check_image(record):
    from execution import container_isolation_args
    config = record['config']
    name = f'sandbox-check-{uuid.uuid4().hex}'
    try:
        docker('run', '--name', name, '--rm', '--init', '--network', 'none', '--cap-drop', 'ALL',
               '--security-opt', 'no-new-privileges:true', *container_isolation_args(),
               '--memory', str(config.get('memory', '4g')),
               '--cpus', str(config.get('cpus', 2)), '--pids-limit', str(config.get('pids', 256)),
               '--entrypoint', BASH, record['image'], '-e', '-c', config['check'],
               timeout=config.get('timeout', 600))
    finally:
        # A host-side timeout must not leave a build/test running in Docker.
        subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False)



def interrupt(signum, frame):
    """Unwind cleanup (containers, volumes, campaign state) on SIGTERM as on Ctrl-C."""
    raise KeyboardInterrupt


def inference_options():
    """Options shared by `run` and `campaign resume`."""
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument('--base-url', default=os.environ.get('OPENAI_BASE_URL'))
    options.add_argument('--model', default=os.environ.get('LLM_MODEL'))
    options.add_argument('--text-actions', action='store_true', help='Use explicit XML actions without native tools')
    options.add_argument('--steps', type=int, default=20)
    options.add_argument('--timeout', type=float, default=1800, help='Seconds per run')
    options.add_argument('--command-timeout', type=float,
                         help='Seconds per model command (default: the manifest timeout)')
    return options


def add_campaign_parser(commands, inference):
    campaign_parser = commands.add_parser('campaign')
    campaign_commands = campaign_parser.add_subparsers(dest='campaign_command', required=True)
    campaign_create = campaign_commands.add_parser('create')
    campaign_create.add_argument('directory')
    campaign_create.add_argument('state')
    campaign_create.add_argument('tasks', help='JSON array of task strings or {task, scope, priority} objects')
    campaign_finding = campaign_commands.add_parser('finding')
    campaign_finding.add_argument('directory')
    campaign_finding.add_argument('finding', help='Operator-reviewed finding JSON')
    campaign_run = campaign_commands.add_parser('resume', parents=[inference])
    campaign_run.add_argument('directory')
    campaign_run.add_argument('--max-runs', type=int, required=True)
    campaign_run.add_argument('--max-attempts', type=int, default=3)
    campaign_run.add_argument('--budget', type=float, help='Overall invocation deadline in seconds')
    campaign_run.add_argument('--continue-on-failure', action='store_true')
    campaign_run.add_argument('--stall-limit', type=int, default=2)
    campaign_status = campaign_commands.add_parser('status')
    campaign_status.add_argument('directory')
    campaign_review = campaign_commands.add_parser('review')
    campaign_review.add_argument('directory')
    campaign_review.add_argument('target', type=int)
    campaign_review.add_argument('attempt', type=int)
    campaign_review.add_argument('finding', type=int)
    campaign_review.add_argument('--status', required=True, choices=campaign.FINDING_STATUSES)
    campaign_replay = campaign_commands.add_parser('replay')
    campaign_replay.add_argument('directory')
    campaign_replay.add_argument('run', help='Run artifact directory relative to campaign')
    campaign_replay.add_argument('reproducer', help='Operator-owned file containing the replay command')
    campaign_replay.add_argument('--timeout', type=float, default=600)


def add_advisories_parser(commands):
    advisories_parser = commands.add_parser('advisories')
    advisory_commands = advisories_parser.add_subparsers(dest='advisory_command', required=True)
    advisory_fetch = advisory_commands.add_parser('fetch', help='Download a dated OSV snapshot (needs network)')
    advisory_fetch.add_argument('snapshot', help='Snapshot directory to create or update')
    advisory_fetch.add_argument('--ecosystem', action='append', dest='ecosystems', choices=advisories.ECOSYSTEMS,
                                help='Repeatable; defaults to all supported ecosystems')
    advisory_scan = advisory_commands.add_parser('scan', help='Scan a prepared project offline against a snapshot')
    advisory_scan.add_argument('state')
    advisory_scan.add_argument('snapshot')
    advisory_scan.add_argument('--output', help='Write the JSON report here')
    advisory_scan.add_argument('--max-age-days', type=float, default=7)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    build_parser = commands.add_parser('build')
    build_parser.add_argument('profile', choices=PROFILES)
    build_parser.add_argument('--ca', help='Optional combined CA bundle for build proxy trust')
    build_parser.add_argument('--proxy', help='Credential-free http(s) proxy for build steps')
    prepare_parser = commands.add_parser('prepare')
    prepare_parser.add_argument('manifest')
    prepare_parser.add_argument('--state', required=True)
    prepare_parser.add_argument('--ca')
    prepare_parser.add_argument('--proxy', help='Credential-free http(s) proxy for preparation')
    inference = inference_options()
    run_parser = commands.add_parser('run', parents=[inference])
    run_parser.add_argument('state')
    run_parser.add_argument('task')
    run_parser.add_argument('--artifacts', default='artifacts/runs')
    add_campaign_parser(commands, inference)
    verify_parser = commands.add_parser('verify')
    verify_parser.add_argument('state')
    verify_parser.add_argument('--candidate')
    check_parser = commands.add_parser('check')
    check_parser.add_argument('state')
    add_advisories_parser(commands)
    return parser


def main():
    if sys.version_info < MIN_PYTHON:
        raise SystemExit(f'sandbox.py requires Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer; '
                         f'found {sys.version_info[0]}.{sys.version_info[1]}')
    import signal
    signal.signal(signal.SIGTERM, interrupt)
    parser = build_parser()
    args = parser.parse_args()
    try:
        run_command(args)
    except KeyboardInterrupt:
        parser.exit(130, 'Interrupted\n')
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        # Input files are checked when loaded; any other exception is a bug and keeps its traceback.
        parser.exit(exc.returncode if isinstance(exc, subprocess.CalledProcessError) else 1, printable(f'{exc}\n'))


def run_advisories_command(args):
    if args.advisory_command == 'fetch':
        metadata = advisories.fetch(args.snapshot, tuple(args.ecosystems or advisories.ECOSYSTEMS))
        print(f"Snapshot {args.snapshot} fetched at {metadata['fetched_at']}: "
              f"{', '.join(sorted(metadata['databases']))}")
        return
    record = load_state(args.state)
    report = advisories.scan_image(record['image'], args.snapshot, args.max_age_days)
    text = json.dumps(report, indent=2) + '\n'
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(text)
    print(advisories.summarize(report))
    raise SystemExit(advisories.report_status(report))


def run_campaign_create(args):
    load_state(args.state)  # campaign.create adds its own verification requirements
    campaign.create(args.directory, args.state, args.tasks)


def run_campaign_status(args):
    print(json.dumps(campaign.status(args.directory), indent=2))


def run_campaign_review(args):
    ref = campaign.ProposalRef(args.target, args.attempt, args.finding)
    print(campaign.review(args.directory, ref, args.status))


def run_campaign_replay(args):
    load_state(Path(args.directory) / campaign.PREPARED_FILE)
    reproducer = campaign.Reproducer(Path(args.reproducer).read_text(), args.timeout)
    print(campaign.replay(args.directory, args.run, reproducer))


def run_campaign_finding(args):
    print(campaign.record_finding(args.directory, json.loads(Path(args.finding).read_text())))


def run_campaign_resume(args):
    load_state(Path(args.directory) / campaign.PREPARED_FILE)
    limits = campaign.CampaignLimits(args.max_runs, args.timeout, args.steps, max_attempts=args.max_attempts,
                                     budget=args.budget, stall_limit=args.stall_limit,
                                     continue_on_failure=args.continue_on_failure)
    settings = campaign.RunSettings(base_url=args.base_url, model=args.model, text_actions=args.text_actions,
                                    command_timeout=args.command_timeout)
    reason = campaign.resume(args.directory, limits, settings)
    print(f'Campaign stopped: {reason}')
    raise SystemExit(0 if reason == 'all_completed' else 1)


CAMPAIGN_COMMANDS = {'create': run_campaign_create, 'status': run_campaign_status, 'review': run_campaign_review,
                     'replay': run_campaign_replay, 'finding': run_campaign_finding, 'resume': run_campaign_resume}


def run_campaign_command(args):
    CAMPAIGN_COMMANDS[args.campaign_command](args)


def run_verify_command(args):
    from execution import transfer, verify
    record = load_state(args.state)
    candidate = None
    if args.candidate:
        # Bound the read before parsing: the candidate file's contents are untrusted.
        with open(args.candidate, 'rb') as stream:
            candidate = transfer.load(stream)
    code, output = verify(record, candidate)
    print(printable(output))
    raise SystemExit(code)


def run_controller_command(args):
    from controller import RunRequest, run
    record = load_state(args.state)
    request = RunRequest(args.task, base_url=args.base_url, model=args.model, steps=args.steps,
                         timeout=args.timeout, text_actions=args.text_actions,
                         command_timeout=args.command_timeout)
    outcome = run(record, request, args.artifacts)
    raise SystemExit(outcome)


COMMANDS = {
    'campaign': run_campaign_command,
    'advisories': run_advisories_command,
    'build': lambda args: build(args.profile, args.ca, args.proxy),
    'prepare': lambda args: prepare(args.manifest, args.state, args.ca, args.proxy),
    'verify': run_verify_command,
    'check': lambda args: check_image(load_state(args.state)),
    'run': run_controller_command,
}


def run_command(args):
    COMMANDS[args.command](args)


if __name__ == '__main__':
    main()
