"""Bind short-lived fixture processes before the separate native census step."""

import ctypes
import json
import os
from pathlib import Path
import runpy
import selectors
import signal
import subprocess
import sys
import time
from typing import NamedTuple


PROC = Path("/proc")
HERE = Path(__file__).resolve()
PYTHON = "/usr/bin/python3"
SUDO = "/usr/bin/sudo"
TIMEOUT = "/usr/bin/timeout"
MAX_CHAIN = 8
MAX_FRAME = 1024
WORK_SECONDS = 9
CLEANUP_SECONDS = 2
REPORT_SECONDS = 2
POLL_SECONDS = 0.05
CANCELLATION_SIGNALS = (signal.SIGINT, signal.SIGTERM)
PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37
WAIT_ALL = 0x40000000  # Linux __WALL includes non-SIGCHLD clone children.
IDENTITY_FAILURES = frozenset(("identity-unavailable", "identity-conflict", "pid-reused",
                               "reparented", "process-exited", "interrupted"))


class ProbeFailure(Exception):
    pass


class Outcome(NamedTuple):
    role: str
    result: str
    cleanup: str


class Task(NamedTuple):
    pid: int
    started: int
    parent: int
    namespace: tuple
    executable: tuple


def identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


def status(pid):
    task = PROC / str(pid)
    try:
        fields = (task / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        return fields[0], int(fields[19]), int(fields[1])
    except FileNotFoundError:
        # Distinguish a gone PID from incomplete procfs metadata.
        try:
            task.stat()
        except FileNotFoundError:
            return None
        raise


def read_task(pid):
    first = status(pid)
    if first is None:
        raise ProbeFailure("identity-unavailable")
    if first[0] in (b"Z", b"X", b"x"):
        raise ProbeFailure("process-exited")
    task = PROC / str(pid)
    try:
        namespace = identity(task / "ns/pid")
        executable = identity(task / "exe")
    except FileNotFoundError:
        if status(pid) is None:
            raise ProbeFailure("process-exited") from None
        raise
    current = status(pid)
    if current is None or current[0] in (b"Z", b"X", b"x"):
        raise ProbeFailure("process-exited")
    if current[1] != first[1]:
        raise ProbeFailure("pid-reused")
    if current[2] != first[2]:
        raise ProbeFailure("reparented")
    return Task(pid, first[1], first[2], namespace, executable)


def ancestry(leaf, anchor, launched, lookup=read_task):
    """Bracket a bounded chain rooted in an identity and a real child launch."""
    rows = []
    pid = leaf
    for _ in range(MAX_CHAIN):
        if pid < 1 or any(row.pid == pid for row in rows):
            raise ProbeFailure("identity-conflict")
        row = lookup(pid)
        if row is None:
            raise ProbeFailure("identity-unavailable")
        rows.append(row)
        if pid == anchor[0]:
            break
        pid = row.parent
    if rows[-1].pid == anchor[0] and rows[-1].started != anchor[1]:
        raise ProbeFailure("pid-reused")
    if (len(rows) < 2 or rows[-1].pid != anchor[0] or rows[-2].pid != launched
            or any(row.namespace != rows[-1].namespace for row in rows)):
        raise ProbeFailure("identity-conflict")
    for row in reversed(rows):
        try:
            observed = lookup(row.pid)
        except ProbeFailure as error:
            if error.args != ("identity-unavailable",):
                raise
            observed = None
        if observed is None:
            raise ProbeFailure("process-exited")
        if observed.started != row.started:
            raise ProbeFailure("pid-reused")
        if observed.parent != row.parent:
            raise ProbeFailure("reparented")
        if observed != row:
            raise ProbeFailure("identity-conflict")
    return rows[:-1]


def roles(rows, executables):
    python, sudo, timeout = executables
    shape = [row.executable for row in rows]
    if shape == [python, python]:
        return "direct-and-descendant"
    if shape == [python, timeout]:
        return "supervised-without-separate-sudo"
    if len(shape) >= 3 and shape[:2] == [python, timeout] and shape[-1] == sudo:
        monitors = shape[2:-1]
        if all(executable == sudo for executable in monitors):
            return "supervised-with-monitor" if monitors else "supervised"
    return "unknown"


def probe(mode):
    # The controller sends a short request and closes the pipe.
    request = read_pipe(sys.stdin.buffer, time.monotonic() + 3, lambda: False)
    if not request.endswith(b"\n"):
        raise ProbeFailure("identity-unavailable")
    if mode == "--parent":
        pid = os.fork()
        if pid == 0:
            os._exit(report_identity("--leaf", request))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            reaped_pid, code = os.waitpid(pid, os.WNOHANG)
            if reaped_pid:
                return int(code != 0)
            pause(deadline)
        # The controller subreaper adopts a surviving leaf and fails closed.
        return 1
    return report_identity(mode, request)


def report_identity(mode, request):
    try:
        role, rows = observe_identity(mode, request)
    except ProbeFailure as error:
        role = error.args[0] if error.args[0] in IDENTITY_FAILURES else "identity-unavailable"
        rows = []
    except KeyboardInterrupt:
        role, rows = "interrupted", []
    except (OSError, RuntimeError, ValueError, IndexError):
        role, rows = "identity-unavailable", []
    # Only this private pipe carries process identities.
    sys.stdout.write(json.dumps([role, rows]) + "\n")
    sys.stdout.flush()
    return 0


def observe_identity(mode, request):
    anchor, started, launched = map(int, request.split())
    if mode == "--scanner":
        guard = runpy.run_path(str(HERE.with_name("native-recovery-host.py")))["require_host_procfs"]
        guard()
    rows = ancestry(os.getpid(), (anchor, started), launched)
    executables = tuple(identity(Path(executable)) for executable in (PYTHON, SUDO, TIMEOUT))
    return roles(rows, executables), [[row.pid, row.started] for row in rows]


def decode_frame(data, launched):
    if len(data) > MAX_FRAME:
        raise ValueError
    role, rows = json.loads(data)
    if isinstance(role, str) and role in IDENTITY_FAILURES and rows == []:
        return role, rows
    sizes = {"direct-and-descendant": (2,), "supervised": (3,), "supervised-with-monitor": range(4, MAX_CHAIN),
             "supervised-without-separate-sudo": (2,), "unknown": range(2, MAX_CHAIN)}
    if (not isinstance(role, str) or role not in sizes
            or not isinstance(rows, list) or len(rows) not in sizes[role]
            or any(not isinstance(row, list) or len(row) != 2
                   or any(type(value) is not int or value <= 0 for value in row) for row in rows)
            or len({row[0] for row in rows}) != len(rows) or rows[-1][0] != launched):
        raise ValueError
    return role, rows


def enable_subreaper():
    if (not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal")
            or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL):
        raise ProbeFailure("containment-unavailable")
    libc = ctypes.CDLL(None, use_errno=True)
    enabled = ctypes.c_int()
    if (libc.prctl(PR_SET_CHILD_SUBREAPER, ctypes.c_ulong(1), 0, 0, 0)
            or libc.prctl(PR_GET_CHILD_SUBREAPER, ctypes.byref(enabled), 0, 0, 0)
            or enabled.value != 1):
        raise ProbeFailure("containment-unavailable")
    # A standalone controller must start with no children of any kind.
    try:
        os.waitpid(-1, os.WNOHANG | WAIT_ALL)
    except ChildProcessError:
        return
    raise ProbeFailure("containment-unavailable")


def pause(deadline):
    time.sleep(max(0, min(POLL_SECONDS, deadline - time.monotonic())))


def read_pipe(stream, deadline, interrupted):
    data = bytearray()
    os.set_blocking(stream.fileno(), False)
    with selectors.DefaultSelector() as reader:
        reader.register(stream, selectors.EVENT_READ)
        while not interrupted():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProbeFailure("timeout")
            if not reader.select(min(remaining, POLL_SECONDS)):
                continue
            try:
                chunk = os.read(stream.fileno(), MAX_FRAME + 1 - len(data))
            except BlockingIOError:
                continue
            if not chunk:
                return bytes(data)
            data.extend(chunk)
            if len(data) > MAX_FRAME:
                raise ProbeFailure("invalid-frame")
    raise ProbeFailure("interrupted")


def finish_probe(child, pidfd, stop, interrupted):
    """Reap the launched child, then drain the entire adopted child tree."""
    deadline = time.monotonic() + CLEANUP_SECONDS
    failure = None
    was_interrupted = False
    signaled = False
    for stream in (child.stdin, child.stdout):
        try:
            stream.close()
        except KeyboardInterrupt:
            was_interrupted = True
        except OSError:
            failure = "cleanup-failed"
    while time.monotonic() < deadline:
        try:
            was_interrupted |= interrupted()
            if child.poll() is None:
                if (stop or was_interrupted) and not signaled:
                    signaled = True
                    if pidfd is None:
                        failure = "signal-unavailable"
                    else:
                        try:
                            signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        except OSError:
                            failure = "signal-denied"
            else:
                try:
                    adopted, _ = os.waitpid(-1, os.WNOHANG | WAIT_ALL)
                except ChildProcessError:
                    return failure or "verified", was_interrupted or interrupted()
                if adopted:
                    continue
            pause(deadline)
        except KeyboardInterrupt:
            # Keep the same deadline, with no second signal attempt.
            was_interrupted = True
        except OSError:
            return "cleanup-failed", was_interrupted or interrupted()
    return failure or "cleanup-timeout", was_interrupted or interrupted()


def run_probe(command, interrupted):
    child = pidfd = None
    role, result, cleanup = "unknown", "identity-unavailable", "unverified"
    try:
        if interrupted():
            raise ProbeFailure("interrupted")
        deadline = time.monotonic() + WORK_SECONDS
        parent = os.getpid()
        started = status(parent)[1]
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, bufsize=0)
        # This process is the sole waiter and SIGCHLD does not auto-reap.
        # Acquire the kernel reference before polling or waiting on the child.
        try:
            pidfd = os.pidfd_open(child.pid)
        except OSError:
            raise ProbeFailure("containment-unavailable") from None
        request = f"{parent} {started} {child.pid}\n".encode()
        os.set_blocking(child.stdin.fileno(), False)
        if os.write(child.stdin.fileno(), request) != len(request):
            raise ProbeFailure("invalid-frame")
        child.stdin.close()
        data = read_pipe(child.stdout, deadline, interrupted)
        if not data:
            raise ProbeFailure("process-exited")
        try:
            role, _ = decode_frame(data, child.pid)
        except (ValueError, TypeError):
            raise ProbeFailure("invalid-frame") from None
        if role in IDENTITY_FAILURES:
            result = role
        elif role == "unknown":
            result = "identity-conflict"
        else:
            result = "observed"
    except ProbeFailure as error:
        result = error.args[0]
    except SystemExit:
        result = "unexpected-exit"
    except KeyboardInterrupt:
        result = "interrupted"
    except (OSError, ValueError, IndexError, TypeError, subprocess.SubprocessError):
        result = "probe-failed"
    finally:
        try:
            if child is not None:
                cleanup, was_interrupted = finish_probe(child, pidfd, result != "observed", interrupted)
                if was_interrupted:
                    result = "interrupted"
                elif result == "observed" and cleanup == "verified" and child.returncode != 0:
                    result = "process-exited"
        finally:
            if pidfd is not None:
                os.close(pidfd)
    return Outcome(role, result, cleanup)


def preflight(interrupted=lambda: False, prepare_exit=lambda: None):
    report = dict.fromkeys(("direct_child", "descendant", "sudo", "timeout", "scanner", "sudo_monitor"), "unknown")
    report.update(docker_worker="unavailable", later_attribution="unavailable", cleanup="unverified",
                  result="containment-unavailable")
    try:
        try:
            enable_subreaper()
        except (OSError, AttributeError):
            raise ProbeFailure("containment-unavailable") from None
        direct = run_probe([PYTHON, "-I", "-B", HERE, "--parent"], interrupted)
        require_outcome(direct, {"direct-and-descendant"}, report)
        report.update(direct_child="verified", descendant="verified")
        supervised = run_probe([SUDO, "-n", TIMEOUT, "--foreground", "-k", "1s", "6s",
                                PYTHON, "-I", "-B", HERE, "--scanner"], interrupted)
        require_outcome(supervised, {"supervised-without-separate-sudo", "supervised",
                                     "supervised-with-monitor"}, report)
        if supervised.role == "supervised-without-separate-sudo":
            report["sudo"] = "not-observed"
        else:
            report["sudo"] = "verified"
        report.update(timeout="verified", scanner="verified",
                      sudo_monitor="verified" if supervised.role == "supervised-with-monitor" else "not-observed")
        report.update(cleanup="verified", result="passed")
    except ProbeFailure as error:
        report["result"] = error.args[0]
    except SystemExit:
        report["result"] = "unexpected-exit"
    except KeyboardInterrupt:
        report["result"] = "interrupted"
    except (OSError, ValueError, IndexError, TypeError, subprocess.SubprocessError):
        report["result"] = "probe-failed"
    prepare_exit()
    if interrupted() and report["result"] == "passed":
        report.update(cleanup="unverified", result="interrupted")
    if sys.stdout is None:
        return 1
    try:
        print(json.dumps(report, separators=(",", ":")), flush=True)
    except (OSError, ValueError):
        return 1
    return 0 if (report["result"], report["cleanup"]) == ("passed", "verified") else 1


def require_outcome(outcome, roles_allowed, report):
    if outcome.cleanup != "verified":
        report["cleanup"] = outcome.cleanup
    if outcome.result != "observed":
        raise ProbeFailure(outcome.result)
    if outcome.cleanup != "verified":
        raise ProbeFailure(outcome.cleanup)
    if outcome.role not in roles_allowed:
        raise ProbeFailure("identity-conflict")


def prepare_terminal_exit():
    # Cleanup is complete or has failed. Switch both dispositions while
    # masked so a pending cancellation cannot pass through the handoff.
    # Default kernel actions remain in force through publication and exit.
    signal.pthread_sigmask(signal.SIG_BLOCK, CANCELLATION_SIGNALS)
    for number in CANCELLATION_SIGNALS:
        signal.signal(number, signal.SIG_DFL)
    # A blocked output pipe must also fail when no cancellation arrives.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, (*CANCELLATION_SIGNALS, signal.SIGALRM))
    signal.setitimer(signal.ITIMER_REAL, REPORT_SECONDS)


def main():
    if sys.platform != "linux":
        return 1
    if len(sys.argv) == 1:
        interrupted = False

        def interrupt(_number, _frame):
            nonlocal interrupted
            interrupted = True

        for number in CANCELLATION_SIGNALS:
            signal.signal(number, interrupt)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, CANCELLATION_SIGNALS)
        return preflight(lambda: interrupted, prepare_terminal_exit)
    if len(sys.argv) == 2 and sys.argv[1] in ("--parent", "--scanner"):
        try:
            return probe(sys.argv[1])
        except (KeyboardInterrupt, ProbeFailure, OSError, ValueError, IndexError, TypeError):
            return 1
    return 1


def cli():
    if len(sys.argv) != 1:
        sys.exit(main())
    try:
        status = main()
    except KeyboardInterrupt:
        status = 130
    except (SystemExit, Exception):
        # Only the verified, flushed controller path may authorize exit 0.
        status = 1
    # The report was explicitly flushed or delivery failed. Do not retry a
    # broken stream during interpreter shutdown or emit an implicit traceback.
    os._exit(status)


if __name__ == "__main__":
    cli()
