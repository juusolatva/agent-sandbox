"""Bounded handling of untrusted investigation reports and repeated actions."""
import base64
import collections
import hashlib
import json

REPORT_NAME = 'investigation-findings.json'
REPORT_LIMIT = 65536
REPORT_PROMPT = '''
Investigate only the assigned scope. State a concrete hypothesis and necessary
conditions, test it under the available budgets, and retain diagnostic evidence.
Before requesting completion, write investigation-findings.json as a JSON object:
{"summary":"examined scope and evidence", "disposition":"finding|no_finding|blocked",
 "findings":[{"title":"...", "location":"path:function", "root_cause":"...",
 "hypothesis":"...", "conditions":"...", "reproducer":"description or command for operator review"}]}.
Use an empty findings list for no_finding or blocked. This report is an untrusted
proposal; acceptance and confirmation require independent operator review.
'''


class Stalled(RuntimeError):
    pass


class RepetitionGuard:
    """Stop a run that keeps repeating one command with the same result.

    Only the last `window` commands count. The prompt tells the model to re-run
    commands whose output has left its context window, so an old repeat is not a loop.
    """

    def __init__(self, limit=3, window=10):
        self.limit = limit
        self.recent = collections.deque(maxlen=window)

    def observe(self, command, code, output):
        """Count a command result; output should identify the full, untruncated stream."""
        identity = (command.strip(), code, hashlib.sha256(output.encode()).hexdigest())
        self.recent.append(identity)
        if self.recent.count(identity) >= self.limit:
            raise Stalled('Repeated identical command and result reached the stall limit')


PROPOSAL_FIELDS = ('title', 'location', 'root_cause', 'hypothesis', 'conditions', 'reproducer')


def is_text(value):
    """True for a string that is not blank."""
    return isinstance(value, str) and bool(value.strip())


def is_bounded_text(value):
    """A nonblank string of at most 8000 characters."""
    return is_text(value) and len(value) <= 8000


def has_bounded_fields(finding):
    return isinstance(finding, dict) and all(is_bounded_text(finding.get(k)) for k in PROPOSAL_FIELDS)


def proposal(finding, evidence):
    """Convert one untrusted reported finding into a suspected, controller-evidenced proposal."""
    if not has_bounded_fields(finding):
        raise ValueError('Finding requires bounded nonempty descriptive fields')
    identity = [finding['location'].strip(), finding['root_cause'].strip()]
    return dict({k: finding[k] for k in PROPOSAL_FIELDS}, status='suspected',
                id=hashlib.sha256(json.dumps(identity).encode()).hexdigest(), evidence=[evidence])


def encoded_report(entry):
    """The report entry's base64 text, rejected before decoding when it is malformed or too large."""
    data = entry.get('data') if isinstance(entry, dict) else None
    if not isinstance(data, str) or len(data) > REPORT_LIMIT * 2:
        raise ValueError('Investigation report exceeds its size limit or has an invalid entry')
    return data


def decode_report(entry):
    """Decode the report's snapshot entry, bounding its size before and after base64 decoding."""
    raw = base64.b64decode(encoded_report(entry), validate=True)
    if len(raw) > REPORT_LIMIT:
        raise ValueError('Investigation report exceeds its size limit')
    return json.loads(raw)


def check_report(report):
    """Require a summary, a known disposition, and findings that agree with it."""
    if not isinstance(report, dict) or not is_text(report.get('summary')):
        raise ValueError('Report requires a summary')
    if report.get('disposition') not in ('finding', 'no_finding', 'blocked'):
        raise ValueError('Report requires a valid disposition')
    check_findings(report)


def check_findings(report):
    findings = report.get('findings')
    if not isinstance(findings, list) or len(findings) > 100:
        raise ValueError('Report requires at most 100 findings')
    if bool(findings) != (report['disposition'] == 'finding'):
        raise ValueError('Report disposition conflicts with its findings')


def import_report(bundle, evidence):
    """Validate data only; never execute a report's reproducer or accept its status."""
    if not isinstance(bundle, dict):
        raise ValueError('Candidate snapshot must be a JSON object')
    entry = bundle.get(REPORT_NAME)
    if entry is None:
        return {'status': 'missing', 'findings': []}
    report = decode_report(entry)
    check_report(report)
    proposals = [proposal(finding, evidence) for finding in report['findings']]
    return {'status': 'imported', 'summary': report['summary'], 'claimed_disposition': report['disposition'],
            'findings': proposals}
