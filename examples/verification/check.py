"""Protected verification supervisor: owns the verdict; candidate code runs only in a child.

Usage: python3 -I check.py HARNESS [ARGS...]

The harness reads one "left right" case per line on stdin and answers each with
a line "answer: <add(left, right)>". Success requires every expected answer, in
order, checked here, so a candidate that exits early (even with status 0),
crashes, or answers wrongly fails. Other output lines are ignored. Child output
is read incrementally and only bounded parts are kept, so a noisy candidate
cannot exhaust the supervisor's memory. The harness runs in its own process
group, which is killed as soon as the harness exits, so a background process it
started cannot hold the pipes open until the timeout.
"""
import contextlib
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time

CASES = [(2, 2), (-1, 1), (0, 0), (40, 2), (-7, -8), (123456, 654321), (-1000000, 999999)]
TIMEOUT = 300
MAX_LINE = 4096      # Longer stdout lines are discarded (an answer line is short).
MAX_ANSWERS = len(CASES) + 1  # One extra proves "too many answers" without storing more.
ERROR_TAIL = 2000    # Diagnostics kept from the end of stderr.


class Collector:
    """Bounded view of the harness output: answer lines and a stderr tail."""

    def __init__(self):
        self.answers, self.partial, self.overlong, self.errors = [], b'', False, b''

    def stdout(self, chunk):
        lines = (self.partial + chunk).split(b'\n')
        self.partial = lines.pop()
        for line in lines:
            if not self.overlong:
                self.answer(line)
            self.overlong = False
        if len(self.partial) > MAX_LINE:
            self.partial, self.overlong = b'', True

    def answer(self, line):
        if line.startswith(b'answer:') and len(self.answers) < MAX_ANSWERS:
            self.answers.append(line.removeprefix(b'answer:').strip().decode('utf-8', 'replace'))

    def stderr(self, chunk):
        self.errors = (self.errors + chunk)[-ERROR_TAIL:]

    def finish(self):
        if self.partial and not self.overlong:
            self.answer(self.partial)


def run_harness(harness, collector):
    """Run the harness with the cases on stdin; return its exit status (124 on timeout)."""
    # Cases come from a file, not a pipe, so a harness that answers before reading
    # everything cannot deadlock against a supervisor still writing its input.
    with tempfile.TemporaryFile() as cases:
        cases.write(''.join(f'{left} {right}\n' for left, right in CASES).encode())
        cases.seek(0)
        process = subprocess.Popen(harness, stdin=cases, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
    try:
        finished = drain(process, collector, time.monotonic() + TIMEOUT)
    finally:
        # The harness is not reaped before this point, so its PID (and process group ID)
        # cannot have been reused when the group is killed.
        kill_group(process)
        process.wait()
        process.stdout.close()
        process.stderr.close()
    return process.returncode if finished else 124


def drain(process, collector, deadline):
    """Read both pipes until they close and the harness exits; False at the deadline."""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, collector.stdout)
        selector.register(process.stderr, selectors.EVENT_READ, collector.stderr)
        while selector.get_map():
            if not read_round(selector, process, deadline):
                return False
    collector.finish()
    return wait_for_exit(process, deadline)


def read_round(selector, process, deadline):
    """Pass ready output to the collector once; False if the deadline has already passed."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    if exited(process):
        kill_group(process)  # leftover children must not keep the pipes open
    for key, _ in selector.select(min(remaining, 1)):
        chunk = os.read(key.fd, 65536)
        if chunk:
            key.data(chunk)
        else:
            selector.unregister(key.fileobj)
    return True


def wait_for_exit(process, deadline):
    """Wait, without reaping, for a harness whose pipes closed but which may still be running."""
    while not exited(process):
        if time.monotonic() >= deadline:
            return False
        time.sleep(.01)
    return True


def exited(process):
    """Whether the harness has exited, without reaping it (its PID stays reserved)."""
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def kill_group(process):
    """Kill the harness and every process it started (they share its session)."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


def main(harness):
    if not harness:
        print('usage: check.py HARNESS [ARGS...]', file=sys.stderr)
        return 2
    collector = Collector()
    try:
        code = run_harness(harness, collector)
    except OSError as exc:
        print(f'Protected check failed: harness did not run: {exc}')
        return 1
    expected = [str(left + right) for left, right in CASES]
    if code != 0 or collector.answers != expected:
        mismatch = next((pair for pair in zip(expected, collector.answers) if pair[0] != pair[1]), None)
        print(f'Protected check failed: exit {code}, {len(collector.answers)}/{len(expected)} answers, '
              f'first mismatch: {mismatch}')
        print(collector.errors.decode('utf-8', 'replace'), end='')
        return 1
    print(f'Protected checks passed ({len(expected)} cases)')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
