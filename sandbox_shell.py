"""Command execution inside the legacy Compose sandbox container, for agent.py.

Each command runs under bash in its own session with merged, size-capped output and a
timeout, and its process group is killed afterwards. Printed text has its terminal control
characters escaped (printable), so untrusted output cannot drive the operator's terminal. With SANDBOX_REAP_STRAYS set, every
other process in the container is killed before and after each command. Standard library
only: Compose mounts it next to agent.py.
"""
import os
import re
import selectors
import signal
import subprocess
import time

MAX_OUTPUT_CHARS = 8000
WORKSPACE = os.environ.get("WORKSPACE", "/home/agent/workspace")
# Legacy Compose only: kill every process left by earlier actions before the next one.
PROC = "/proc"
REAP_STRAYS = os.environ.get("SANDBOX_REAP_STRAYS", "0").strip().lower() in {"1", "true", "yes"}

# C0 and C1 controls except newline and tab, bidirectional overrides, and lone surrogates
# (which cannot be encoded, so printing one would raise).
UNPRINTABLE = re.compile('[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]')


def escape_character(match) -> str:
    code = ord(match.group())
    return f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}"


def printable(text) -> str:
    """Untrusted text made safe for the operator's terminal; for display only, not evidence."""
    return UNPRINTABLE.sub(escape_character, str(text).replace("\r\n", "\n"))


def parent_pid(pid: int, proc: str = PROC) -> int:
    """Parent PID from /proc/<pid>/stat (the command name may contain spaces or parens)."""
    with open(f"{proc}/{pid}/stat") as stream:
        return int(stream.read().rsplit(")", 1)[1].split()[1])


def protected_pids(proc: str = PROC, self_pid: int | None = None) -> set[int]:
    """This process and its ancestors, which a stray sweep must never signal."""
    keep, pid = set(), self_pid or os.getpid()
    while pid > 0 and pid not in keep:
        keep.add(pid)
        try:
            pid = parent_pid(pid, proc)
        except (OSError, ValueError, IndexError):
            break
    return keep


def signal_others(keep: set[int], proc: str = PROC, kill=os.kill) -> int:
    """SIGKILL every listed process outside keep; return how many were signalled."""
    signalled = 0
    for entry in os.listdir(proc):
        if not entry.isdigit() or int(entry) in keep:
            continue
        try:
            kill(int(entry), signal.SIGKILL)
            signalled += 1
        except (ProcessLookupError, PermissionError):
            pass
    return signalled


def reap_strays(proc: str = PROC, kill=os.kill, self_pid: int | None = None) -> int:
    """Kill every process except this one and its ancestors; return how many were signalled.

    The legacy Compose loop reuses one container for every action, so a command
    that escapes its process group (setsid, daemonizing) would otherwise keep
    running into later actions and verification. Only safe inside that
    container's PID namespace, so it runs only when SANDBOX_REAP_STRAYS is set.
    """
    keep = protected_pids(proc, self_pid)
    total = 0
    for _ in range(10):  # Repeat: a stray may fork while it is being swept.
        signalled = signal_others(keep, proc, kill)
        total += signalled
        if not signalled:
            break
    return total


def ready_chunks(selector, deadline: float, command: str):
    """Chunks from streams ready before the deadline; streams at EOF are unregistered.

    Raises TimeoutExpired at once (not lazily) when the deadline has passed.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return read_ready(selector, min(remaining, 0.1))


def read_ready(selector, timeout: float):
    for key, _ in selector.select(timeout):
        chunk = os.read(key.fileobj.fileno(), 65536)
        if chunk:
            yield chunk
        else:
            selector.unregister(key.fileobj)


def retain(retained: bytearray, chunk: bytes) -> bool:
    """Keep what fits within MAX_OUTPUT_CHARS; return whether part of the chunk was cut."""
    available = MAX_OUTPUT_CHARS - len(retained)
    retained.extend(chunk[:available])
    return len(chunk) > available


def drain_output(process, command: str, timeout: float) -> tuple[bytearray, bool]:
    """Read merged output until EOF within timeout seconds; return (retained, truncated)."""
    retained, truncated = bytearray(), False
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map():
            for chunk in ready_chunks(selector, deadline, command):
                truncated |= retain(retained, chunk)
        process.wait(timeout=max(0.001, deadline - time.monotonic()))
    return retained, truncated


def stop_process_group(process) -> None:
    """Kill the command's process group (including background children) and reap it."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
    process.stdout.close()


def execute_bash(command: str, label: str, timeout: float) -> tuple[int, str]:
    """Run command in the workspace for at most timeout seconds; drain merged output with
    bounded storage and clean up the process group."""
    if REAP_STRAYS:
        reap_strays()
    print(printable(f"\n[{label}] {command}"))
    retained, truncated = bytearray(), False
    process = None
    try:
        process = subprocess.Popen(
            ["/bin/bash", "-c", command], cwd=WORKSPACE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        retained, truncated = drain_output(process, command, timeout)
        returncode = process.returncode
        status = f"Exit code: {returncode}"
    except subprocess.TimeoutExpired:
        returncode = 124
        status = f"Error: Command timed out after {timeout} seconds."
    except Exception as exc:
        returncode = 1
        status = f"Error executing command: {exc}"
    finally:
        if process is not None:
            stop_process_group(process)
        if REAP_STRAYS:
            reap_strays()
    output = retained.decode("utf-8", errors="replace").strip() or "(no output)"
    full_output = f"{status}\n{output}"
    if truncated:
        full_output += "\n... [output truncated]"
    print(printable(full_output))
    return returncode, full_output
