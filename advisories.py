"""Dated, verifiable dependency advisory snapshots for offline scanning.

Operator-side only. ``fetch`` needs network access and writes OSV ecosystem
databases (https://osv.dev) in the layout OSV-Scanner uses for its local cache,
plus a metadata file with hashes and timestamps. ``scan`` extracts lockfiles from
a prepared image (networking disabled) and checks them against a verified
snapshot with OSV-Scanner in offline mode. A scan never falls back to the network;
checks that cannot run are reported as unavailable rather than as clean.
"""
from dataclasses import dataclass
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
from typing import NamedTuple
import urllib.request
import uuid
import zipfile

from execution import Capture, bounded_process, container_isolation_args
from sandbox_shell import printable

SOURCE = 'https://osv-vulnerabilities.storage.googleapis.com'
ECOSYSTEMS = ('Go', 'PyPI', 'crates.io', 'npm')
METADATA = 'metadata.json'
DATABASE_DIRECTORY = 'osv-scalibr'  # OSV-Scanner's cache layout: <dir>/osv-scalibr/<ecosystem>/all.zip
MAX_DATABASE_BYTES = 1 << 30
MAX_LOCKFILE_BYTES = 5 << 20
MAX_LOCKFILES = 200
MAX_TOTAL_LOCKFILE_BYTES = 64 << 20
MAX_INVENTORY_BYTES = 1 << 20
MAX_ARCHIVE_BYTES = MAX_TOTAL_LOCKFILE_BYTES + (4 << 20)  # lockfiles, inventory and tar framing
DISCOVERY_TIMEOUT = 120
INVENTORY = '.sandbox-inventory.json'
DEFAULT_MAX_AGE_DAYS = 7
WORKSPACE = '/home/agent/workspace'
EXACT_LOCKFILES = {'go.mod': 'Go', 'Cargo.lock': 'crates.io', 'package-lock.json': 'npm',
                   'poetry.lock': 'PyPI', 'uv.lock': 'PyPI', 'Pipfile.lock': 'PyPI'}
PRUNED = ('node_modules', '.venv', 'target', '.git', 'vendor', '__pycache__')


def lockfile_ecosystem(name):
    """Ecosystem for a recognised lockfile name, or None."""
    if name in EXACT_LOCKFILES:
        return EXACT_LOCKFILES[name]
    if name.startswith('requirements') and name.endswith('.txt'):
        return 'PyPI'
    return None


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def database_path(directory, ecosystem):
    return Path(directory) / DATABASE_DIRECTORY / ecosystem / 'all.zip'


def download(ecosystem, destination, opener=urllib.request.urlopen):
    """Stream one ecosystem database to destination; return (sha256, size, last_modified)."""
    digest, size = hashlib.sha256(), 0
    with opener(f'{SOURCE}/{ecosystem}/all.zip', timeout=60) as response, open(destination, 'wb') as out:
        modified = response.headers.get('Last-Modified') if response.headers else None
        for block in iter(lambda: response.read(1 << 20), b''):
            size += len(block)
            if size > MAX_DATABASE_BYTES:
                raise ValueError(f'{ecosystem} database exceeds {MAX_DATABASE_BYTES} bytes')
            digest.update(block)
            out.write(block)
    with zipfile.ZipFile(destination) as archive:
        if archive.testzip() is not None or not archive.namelist():
            raise ValueError(f'{ecosystem} database archive is corrupt or empty')
    return digest.hexdigest(), size, modified


def fetch(directory, ecosystems=ECOSYSTEMS, opener=urllib.request.urlopen):
    """Download databases into directory and write verified metadata last."""
    ecosystems = tuple(dict.fromkeys(ecosystems))  # Repeats would share one staged file.
    unknown = sorted(set(ecosystems) - set(ECOSYSTEMS))
    if unknown or not ecosystems:
        raise ValueError(f'Unsupported ecosystems: {unknown or "none selected"}')
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    databases = {}
    # Stage under root (same filesystem for os.replace) and replace nothing until every
    # requested database downloaded and validated, so a partial failure changes nothing.
    with tempfile.TemporaryDirectory(prefix='.advisories-', dir=root) as temporary:
        for ecosystem in ecosystems:
            staged = Path(temporary) / f'{ecosystem}.zip'
            sha, size, modified = download(ecosystem, staged, opener)
            databases[ecosystem] = {'sha256': sha, 'size': size, 'last_modified': modified,
                                    'fetched_at': utc_now().isoformat()}
        for ecosystem in ecosystems:
            target = database_path(root, ecosystem)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(Path(temporary) / f'{ecosystem}.zip', target)
    # Metadata describes only databases that were fully written and verified. Each
    # database keeps its own fetch time: refreshing one must not renew the others' age.
    existing = load_metadata(root) if (root / METADATA).exists() else {}
    merged = {**existing.get('databases', {}), **databases}
    metadata = {'format': 1, 'source': SOURCE, 'fetched_at': utc_now().isoformat(), 'databases': merged}
    temporary_metadata = root / (METADATA + '.tmp')
    temporary_metadata.write_text(json.dumps(metadata, indent=2, sort_keys=True) + '\n')
    os.replace(temporary_metadata, root / METADATA)
    return metadata


def load_metadata(directory):
    path = Path(directory) / METADATA
    if not path.is_file():
        raise ValueError(f'No advisory snapshot at {directory}: {METADATA} is missing')
    metadata = json.loads(path.read_text())
    if metadata.get('format') != 1 or not isinstance(metadata.get('databases'), dict):
        raise ValueError('Unsupported advisory snapshot metadata')
    return metadata


def verify_snapshot(directory):
    """Return (metadata, usable ecosystems, problems); hashes are recomputed from disk."""
    metadata = load_metadata(directory)
    usable, problems = [], {}
    for ecosystem, recorded in sorted(metadata['databases'].items()):
        path = database_path(directory, ecosystem)
        if ecosystem not in ECOSYSTEMS:
            problems[ecosystem] = 'unsupported ecosystem in snapshot'
        elif not path.is_file():
            problems[ecosystem] = 'database file is missing'
        elif sha256_file(path) != recorded.get('sha256'):
            problems[ecosystem] = 'database hash does not match metadata'
        else:
            usable.append(ecosystem)
    return metadata, usable, problems


def snapshot_age_days(metadata, now=None):
    fetched = datetime.datetime.fromisoformat(metadata['fetched_at'])
    return ((now or utc_now()) - fetched).total_seconds() / 86400


# Runs inside the prepared image with python3 -I. It reports every recognised lockfile
# it leaves out, so the host can mark discovery incomplete instead of reporting clean.
# Records past max_records bytes are only counted, and the count is itself reported.
DISCOVERY_SCRIPT = r"""
import io, json, os, stat, sys, tarfile
options = json.loads(sys.argv[1])
names, pruned = set(options['names']), set(options['pruned'])
found, omitted, errors, total = [], [], [], 0
recorded = unlisted = 0
def note(records, entry):
    global recorded, unlisted
    size = len(json.dumps(entry)) + 2
    if recorded + size > options['max_records']:
        unlisted += 1
        return
    recorded += size
    records.append(entry)
def recognised(name):
    return name in names or (name.startswith('requirements') and name.endswith('.txt'))
def failed(error):
    note(errors, f'{os.path.relpath(error.filename or ".", options["root"])}: {error.strerror}')
for directory, dirs, files in os.walk(options['root'], onerror=failed):
    dirs[:] = sorted(d for d in dirs if d not in pruned)
    for name in sorted(files):
        if not recognised(name):
            continue
        path = os.path.join(directory, name)
        relative = os.path.relpath(path, options['root'])
        try:
            info = os.lstat(path)
        except OSError as error:
            failed(error)
            continue
        reason = None
        if not stat.S_ISREG(info.st_mode):
            reason = 'not a regular file'
        elif info.st_size > options['max_bytes']:
            reason = f'larger than {options["max_bytes"]} bytes'
        elif len(found) >= options['max_files']:
            reason = f'more than {options["max_files"]} lockfiles'
        elif total + info.st_size > options['max_total']:
            reason = f'lockfiles exceed {options["max_total"]} bytes in total'
        if reason:
            note(omitted, {'lockfile': relative, 'reason': reason})
        else:
            found.append(relative)
            total += info.st_size
if unlisted:
    errors.append(f'{unlisted} more omissions or errors not listed')
with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as archive:
    for relative in found:
        archive.add(os.path.join(options['root'], relative), arcname=relative, recursive=False)
    data = json.dumps({'omitted': omitted, 'errors': errors}).encode()
    member = tarfile.TarInfo(options['inventory'])
    member.size = len(data)
    archive.addfile(member, io.BytesIO(data))
"""


class Lockfiles(NamedTuple):
    """Lockfiles copied out of an image: where they are, their relative paths, and scan gaps."""
    root: Path
    files: list
    problems: list


class ArchiveSink(Capture):
    """Writes a container's stdout to a file, raising as soon as it passes limit bytes."""

    def __init__(self, out, limit):
        super().__init__(limit=limit, separate_errors=True)
        self.out = out
        self.size = 0

    def add_output(self, chunk):
        self.size += len(chunk)
        if self.size > self.limit:
            raise ValueError('Lockfile archive exceeds its size limit')
        self.out.write(chunk)


def run_discovery(image, archive):
    """Write the image's recognised lockfiles to archive as a tar stream, without networking.

    The image is untrusted, so the host enforces the size limit while it reads the stream.
    """
    options = {'root': WORKSPACE, 'names': sorted(EXACT_LOCKFILES), 'pruned': list(PRUNED),
               'max_bytes': MAX_LOCKFILE_BYTES, 'max_files': MAX_LOCKFILES,
               'max_total': MAX_TOTAL_LOCKFILE_BYTES, 'max_records': MAX_INVENTORY_BYTES // 2,
               'inventory': INVENTORY}
    name = f'sandbox-advisories-{uuid.uuid4().hex}'
    command = ['docker', 'run', '--name', name, '--rm', '--init', '--network', 'none',
               '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges:true',
               '--memory', '1g', '--cpus', '1', '--pids-limit', '64', '--user', '1000:1000',
               *container_isolation_args(), '--workdir', '/', '--entrypoint', 'python3',
               image, '-I', '-c', DISCOVERY_SCRIPT, json.dumps(options)]
    try:
        with open(archive, 'wb') as out:
            sink = ArchiveSink(out, MAX_ARCHIVE_BYTES)
            code, _ = bounded_process(command, DISCOVERY_TIMEOUT, capture=sink)
    finally:
        # Ending the docker client does not stop its container.
        subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False, timeout=30)
    if code:
        reason = 'timed out' if code == 124 else f'exited with {code}'
        raise ValueError(f'Lockfile discovery {reason}: {sink.error_text().strip()[-1000:]}')


def is_inventory(member, relative):
    return relative == INVENTORY and member.isfile() and member.size <= MAX_INVENTORY_BYTES


def is_safe_lockfile(member):
    """A bounded regular file with a recognised lockfile name and a path that stays inside."""
    parts = Path(member.name).parts
    if not member.isfile() or member.size > MAX_LOCKFILE_BYTES:
        return False
    if Path(member.name).is_absolute() or '..' in parts:
        return False
    return lockfile_ecosystem(parts[-1] if parts else '') is not None


class LockfileArchive:
    """Unpacks a discovery archive, keeping lockfiles, the inventory, and rejected members."""

    def __init__(self, root):
        self.root = root
        self.found = []
        self.problems = []
        self.inventory = None

    def unpack(self, archive):
        with tarfile.open(archive) as bundle:
            for member in bundle.getmembers():
                self.add(bundle, member)

    def add(self, bundle, member):
        relative = Path(member.name).as_posix().removeprefix('./')
        if is_inventory(member, relative):
            self.inventory = json.loads(bundle.extractfile(member).read())
        elif is_safe_lockfile(member):
            bundle.extract(member, self.root, filter='data')
            self.found.append(relative)
        else:
            # Links, devices, oversized files and escaping paths are never extracted.
            self.problems.append({'lockfile': relative, 'reason': 'rejected archive member'})


def is_inventory_record(inventory):
    """The discovery script's {'omitted': [objects], 'errors': [...]} record."""
    if not isinstance(inventory, dict):
        return False
    omitted, errors = inventory.get('omitted'), inventory.get('errors')
    return isinstance(errors, list) and isinstance(omitted, list) and all(isinstance(i, dict) for i in omitted)


def inventory_problems(inventory):
    """Lockfiles the discovery script omitted and its traversal errors; all make a scan incomplete.

    A missing or malformed inventory is itself a problem, so it can never hide omissions.
    """
    if not is_inventory_record(inventory):
        return [{'lockfile': None, 'reason': 'lockfile discovery did not complete'}]
    errors = [{'lockfile': None, 'reason': f'traversal error: {error}'} for error in inventory['errors']]
    return inventory['omitted'] + errors


def extract_lockfiles(image, destination):
    """Copy recognised lockfiles out of a prepared image, run without networking.

    The returned problems list every recognised lockfile that was omitted and every
    traversal error, each making the scan incomplete.
    """
    archive = Path(destination) / 'lockfiles.tar'
    run_discovery(image, archive)
    root = Path(destination) / 'lockfiles'
    root.mkdir()
    unpacked = LockfileArchive(root)
    unpacked.unpack(archive)
    return Lockfiles(root, sorted(unpacked.found), unpacked.problems + inventory_problems(unpacked.inventory))


def package_vulnerabilities(entry):
    """Records for one OSV-Scanner package entry, keyed by (id, package, version)."""
    package = entry.get('package', {})
    records = {}
    for vulnerability in entry.get('vulnerabilities') or []:
        key = (vulnerability.get('id'), package.get('name'), package.get('version'))
        records[key] = {'id': key[0], 'package': key[1], 'version': key[2],
                        'aliases': sorted(vulnerability.get('aliases') or []),
                        'summary': (vulnerability.get('summary') or '')[:300]}
    return records


def parse_vulnerabilities(output):
    """Flatten OSV-Scanner JSON into stable (id, package, version, summary) records."""
    found = {}
    for result in json.loads(output).get('results') or []:
        for entry in result.get('packages') or []:
            found.update(package_vulnerabilities(entry))
    return [found[key] for key in sorted(found, key=str)]


def scan_lockfile(root, relative, cache, runner=subprocess.run):
    """Offline scan of one lockfile. Exit codes 0 (clean) and 1 (findings) are valid."""
    command = ['osv-scanner', 'scan', 'source', '--offline', '--offline-vulnerabilities',
               '--format', 'json', '-L', str(root / relative)]
    environment = {**os.environ, 'OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY': str(cache)}
    try:
        result = runner(command, capture_output=True, text=True, env=environment, timeout=300, check=False)
    except FileNotFoundError:
        return {'status': 'unavailable', 'reason': 'osv-scanner is not installed'}
    except subprocess.TimeoutExpired:
        return {'status': 'unavailable', 'reason': 'osv-scanner timed out'}
    if result.returncode not in (0, 1):
        return {'status': 'unavailable', 'reason': f'osv-scanner exited with {result.returncode}'}
    try:
        vulnerabilities = parse_vulnerabilities(result.stdout)
    except (ValueError, AttributeError):
        return {'status': 'unavailable', 'reason': 'osv-scanner output was not valid JSON'}
    if result.returncode == 1 and not vulnerabilities:
        # Exit 1 means findings; an empty parse means output we do not understand.
        return {'status': 'unavailable', 'reason': 'osv-scanner reported findings that could not be parsed'}
    return {'status': 'scanned', 'vulnerabilities': vulnerabilities}


def is_finite_number(value):
    """A finite int or float; a boolean is not a number here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def validate_max_age(max_age_days):
    if not is_finite_number(max_age_days) or max_age_days < 0:
        raise ValueError('Maximum snapshot age must be a finite, non-negative number of days')


def database_ages(metadata, now=None):
    """Days since each database was fetched; None when its age was never recorded."""
    ages = {}
    for ecosystem, recorded in metadata['databases'].items():
        stamp = recorded.get('fetched_at') if isinstance(recorded, dict) else None
        ages[ecosystem] = snapshot_age_days({'fetched_at': stamp}, now) if stamp else None
    return ages


@dataclass(frozen=True)
class ReportOptions:
    """How build_report scans and judges staleness; checked when created.

    scan(root, relative, snapshot_directory) scans one lockfile, and now (UTC) is the
    report time, defaulting to the current time.
    """
    scan: object = scan_lockfile
    max_age_days: float = DEFAULT_MAX_AGE_DAYS
    now: datetime.datetime | None = None

    def __post_init__(self):
        validate_max_age(self.max_age_days)


def stale_databases(lockfiles, usable, ages, max_age_days):
    """Databases the lockfiles need that are older than max_age_days or of unknown age."""
    used = sorted({lockfile_ecosystem(Path(relative).name) for relative in lockfiles} & set(usable))
    # Unknown age (snapshots from before per-database times) is treated as stale.
    return [e for e in used if ages.get(e) is None or ages[e] > max_age_days]


def rounded_ages(ages):
    return {ecosystem: None if age is None else round(age, 2) for ecosystem, age in ages.items()}


def build_report(found, directory, options=None):
    """Scan found lockfiles against the snapshot in directory; never clean without a database."""
    options = options or ReportOptions()
    metadata, usable, problems = verify_snapshot(directory)
    ages = database_ages(metadata, options.now)
    stale = stale_databases(found.files, usable, ages, options.max_age_days)

    def check(relative):
        ecosystem = lockfile_ecosystem(Path(relative).name)
        if ecosystem in usable:
            result = options.scan(found.root, relative, directory)
        else:
            result = {'status': 'unavailable',
                      'reason': problems.get(ecosystem) or f'snapshot has no {ecosystem} database'}
        return {'lockfile': relative, 'ecosystem': ecosystem, **result}

    return {'snapshot': {'directory': str(directory), 'fetched_at': metadata['fetched_at'],
                         'age_days': round(snapshot_age_days(metadata, options.now), 2),
                         # Compared unrounded above; rounded only for display.
                         'database_age_days': rounded_ages(ages),
                         'stale': bool(stale), 'stale_databases': stale,
                         'databases': metadata['databases'], 'problems': problems},
            'discovery': list(found.problems),
            'scanned_at': (options.now or utc_now()).isoformat(), 'checks': [check(r) for r in found.files],
            'note': 'Known-advisory matching only; this does not show the code is free of vulnerabilities.'}


def is_incomplete(report):
    """Any check unavailable, a stale snapshot, a discovery problem, or no lockfiles at all."""
    checks = report['checks']
    return (not checks or report['snapshot']['stale'] or bool(report.get('discovery'))
            or any(check['status'] != 'scanned' for check in checks))


def report_status(report):
    """0 clean, 1 known vulnerabilities, 2 any check unavailable, stale, incomplete, or no lockfiles."""
    if is_incomplete(report):
        return 2
    return 1 if any(check['vulnerabilities'] for check in report['checks']) else 0


def scan_image(image, directory, max_age_days=DEFAULT_MAX_AGE_DAYS):
    options = ReportOptions(max_age_days=max_age_days)
    with tempfile.TemporaryDirectory(prefix='advisory-scan-') as temporary:
        return build_report(extract_lockfiles(image, temporary), directory, options)


def summarize(report):
    snapshot = report['snapshot']
    lines = [f"Advisory snapshot fetched {snapshot['fetched_at']} ({snapshot['age_days']} days old"
             f"{', STALE: ' + ', '.join(snapshot['stale_databases']) if snapshot['stale'] else ''})"]
    for problem in report.get('discovery', []):
        lines.append(f"{problem.get('lockfile') or '(discovery)'}: NOT SCANNED ({problem.get('reason')})")
    for check in report['checks']:
        if check['status'] == 'scanned':
            lines.append(f"{check['lockfile']}: {len(check['vulnerabilities'])} known advisories")
            lines.extend(f"  {v['id']} {v['package']} {v['version']}" for v in check['vulnerabilities'])
        else:
            lines.append(f"{check['lockfile']}: UNAVAILABLE ({check['reason']})")
    if not report['checks']:
        lines.append('No recognised lockfiles found; dependency advisories were not checked.')
    # One line per entry: a newline in a project path must not forge another entry.
    return '\n'.join(printable(line).replace('\n', '\\n') for line in lines)
