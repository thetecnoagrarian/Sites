"""Isolated failure-path controls for the native provenance preflight."""

from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import platform
import runpy
import select
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import ANY, Mock, patch


HERE = Path(__file__).resolve()
PROBE = runpy.run_path(str(HERE.parent / "fixtures/native-census-provenance.py"))
WORKER_LIMIT = 8
CONTAINMENT_SECONDS = 4
CANCELLATION_SIGNALS = (signal.SIGINT, signal.SIGTERM)
CASE_ERRORS = (Exception, SystemExit, KeyboardInterrupt)


class CleanupFailure(Exception):
    pass


class ContainmentFailure(CleanupFailure):
    def __init__(self, timeout_observed):
        super().__init__("containment-failed")
        self.timeout_observed = timeout_observed


def check(condition):
    if not condition:
        raise AssertionError


def require_active(interrupted):
    if interrupted():
        raise PROBE["ProbeFailure"]("interrupted")


def require_cleanup(result):
    status, _ = result
    if result != ("verified", False):
        raise CleanupFailure("cleanup-timeout" if status == "cleanup-timeout" else "cleanup-indeterminate")


def release_and_reap(child, release):
    try:
        try:
            release.close()
        finally:
            require_cleanup(PROBE["finish_probe"](child, None, False, lambda: False))
    except CleanupFailure:
        raise
    except CASE_ERRORS as error:
        raise CleanupFailure("cleanup-indeterminate") from error


def released(fd):
    ready, _, _ = select.select([fd], [], [], WORKER_LIMIT)
    return bool(ready) and os.read(fd, 1) == b""


def worker(kind, lifeline):
    if kind == "adoption":
        descendant = os.fork()
        if descendant == 0:
            os.setsid()
            for fd in (0, 1, 2):
                os.close(fd)
            os._exit(0 if released(lifeline) else 1)
        os.close(lifeline)
        print(descendant, flush=True)
        os.close(1)
        # The supervisor exits unexpectedly before its detached descendant.
        return 17 if released(0) else 1
    if kind == "cancel-probe":
        # The controller must take the failure path while this child is live.
        check(PROBE["read_pipe"](sys.stdin.buffer, time.monotonic() + 3, lambda: False))
        print('["process-exited", []]', flush=True)
    elif kind == "cancel-report":
        print('{"result":"interrupted","cleanup":"unverified"}', flush=True)
    elif kind != "silent-resident":
        print("ready", flush=True)
    os.close(1)
    if kind == "cancel-report":
        return 1 if released(lifeline) else 2
    if kind == "exited":
        return 0
    return 0 if released(lifeline) else 1


@contextmanager
def owned_fixture(interrupted, mode, *args, shell=False, finalize=release_and_reap):
    require_active(interrupted)
    # EOF releases the fixture even if verification aborts. The worker also
    # has an independent deadline if the lifeline stays open.
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb", buffering=0) as release:
        child = None
        primary = None
        try:
            try:
                check(read_fd > 2 and write_fd > 2)
                command = [sys.executable, "-I", "-B", str(HERE), mode, *args, str(read_fd)]
                if shell:
                    command = ["/bin/bash", "-c", 'exec "$@"', "fault-test", *command]
                child = subprocess.Popen(
                    command, pass_fds=(read_fd,), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0,
                )
            finally:
                os.close(read_fd)
            require_active(interrupted)
            yield child, release
        except CASE_ERRORS as error:
            primary = error
            raise
        finally:
            if child is not None:
                try:
                    finalize(child, release)
                except CASE_ERRORS as cleanup:
                    if primary is not None:
                        raise primary from cleanup
                    raise


def read_frame(child, interrupted, seconds=3):
    return PROBE["read_pipe"](child.stdout, time.monotonic() + seconds, interrupted)


def require_adoption(before, after, subreaper, session):
    check(after == before._replace(parent=subreaper) and session == before.pid)


def observe_adoption(child, interrupted):
    # EOF proves the diagnostic pipe is closed while both processes live.
    descendant = int(read_frame(child, interrupted))
    anchor = PROBE["read_task"](os.getpid())
    before, parent = PROBE["ancestry"](descendant, (anchor.pid, anchor.started), child.pid)
    check(before.parent == parent.pid and os.getsid(descendant) == descendant)
    check(child.poll() is None)
    require_active(interrupted)
    child.stdin.close()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        require_active(interrupted)
        try:
            after = PROBE["read_task"](descendant)
        except PROBE["ProbeFailure"] as error:
            if error.args != ("reparented",):
                raise
        else:
            if after.parent != parent.pid:
                require_adoption(before, after, os.getpid(), os.getsid(descendant))
                return after
            check(after == before)
        PROBE["pause"](deadline)
    raise AssertionError


def adoption(interrupted):
    waitpid = os.waitpid
    reaped = []

    def observe_reaping(pid, options):
        result = waitpid(pid, options)
        if pid == -1 and result[0]:
            reaped.append(result)
        return result

    with patch.object(os, "waitpid", observe_reaping), \
            owned_fixture(interrupted, "--worker", "adoption") as (child, _):
        descendant = observe_adoption(child, interrupted)
    check(child.returncode == 17 and reaped == [(descendant.pid, 0)])


def require_live_child(expected):
    # waitid proves child ownership and distinguishes an unreaped exit from
    # liveness. Bracket it with the same kernel identity on both sides.
    check(PROBE["read_task"](expected.pid) == expected)
    check(os.waitid(os.P_PID, expected.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None)
    check(PROBE["read_task"](expected.pid) == expected)


def require_held(lifeline):
    check(not select.select([lifeline], [], [], 0)[0])


def require_live_timeout(result, child, expected, lifeline, interrupted):
    require_active(interrupted)
    check(result == ("cleanup-timeout", False) and child.returncode == 17)
    require_held(lifeline)
    require_live_child(expected)
    with unittest.TestCase().assertRaisesRegex(PROBE["ProbeFailure"], "^cleanup-timeout$"):
        PROBE["require_outcome"](PROBE["Outcome"]("direct-and-descendant", "observed", result[0]),
                                 {"direct-and-descendant"}, {})


def orphan_timeout_controller(lifeline):
    interrupted = latch_cancellation()
    PROBE["enable_subreaper"]()
    require_active(interrupted)
    require_held(lifeline)
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", str(HERE), "--worker", "adoption", str(lifeline)],
        pass_fds=(lifeline,), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, bufsize=0,
    )
    try:
        descendant = observe_adoption(child, interrupted)
        require_live_child(descendant)
        require_held(lifeline)
    finally:
        # The writer belongs to the outer controller. The reaper under test
        # gets one attempt even on assertion failure or controlled cancellation.
        result = PROBE["finish_probe"](child, None, False, lambda: False)
    require_live_timeout(result, child, descendant, lifeline, interrupted)
    PROBE["prepare_terminal_exit"]()
    require_active(interrupted)
    # Private frame to the containment owner. A validated timeout exits 1.
    print(json.dumps([result[0], descendant]), flush=True)
    return 1


def decode_orphan_timeout(frame, controller):
    result, (pid, started, parent, namespace, executable) = json.loads(frame)
    check(result == "cleanup-timeout" and parent == controller)
    check(all(type(value) is int and value > 0 for value in (pid, started, parent)))
    check(pid != controller and all(len(value) == 2 for value in (namespace, executable)))
    check(all(type(value) is int and value >= 0 for value in (*namespace, *executable)))
    return PROBE["Task"](pid, started, parent, tuple(namespace), tuple(executable))


def reap_containment_tree(controller, deadline):
    reaped = []
    while time.monotonic() < deadline:
        # Preserve Popen's exit status. Only drain adopted children after
        # it has reaped the controller that launched the synthetic tree.
        if controller.poll() is not None:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG | PROBE["WAIT_ALL"])
            except ChildProcessError:
                return reaped
            if pid:
                reaped.append((pid, status))
                continue
        PROBE["pause"](deadline)
    raise TimeoutError


def contain_timed_out_orphan(controller, release, expected, interrupted):
    deadline = time.monotonic() + CONTAINMENT_SECONDS
    try:
        try:
            controller.stdout.close()
            controller.stdin.close()
            if expected is not None:
                while time.monotonic() < deadline and controller.poll() is None:
                    require_active(interrupted)
                    PROBE["pause"](deadline)
                check(controller.returncode == 1 and not release.closed)
                require_live_child(expected._replace(parent=os.getpid()))
        finally:
            try:
                release.close()
            finally:
                reaped = reap_containment_tree(controller, deadline)
        if expected is not None:
            check(reaped == [(expected.pid, 0)])
    except CASE_ERRORS as error:
        raise ContainmentFailure(expected is not None) from error


def live_orphan_timeout(interrupted):
    if not hasattr(os, "waitid"):
        raise CleanupFailure("test-unavailable")
    expected = None

    def finalize(controller, release):
        contain_timed_out_orphan(controller, release, expected, interrupted)

    with owned_fixture(interrupted, "--adoption-timeout", finalize=finalize) as (controller, _):
        expected = decode_orphan_timeout(read_frame(controller, interrupted, seconds=8), controller.pid)
    return ("adoption=adoption-verified\nadopted-worker=adopted-worker-live\n"
            "cleanup-under-test=cleanup-timeout-observed\ncleanup-verification=cleanup-unverified\n"
            "containment-release=containment-released\ncontainment=containment-reaped")


def pidfd_delivery(interrupted):
    pidfd = None
    authorized = False

    def finalize(child, release):
        if not authorized or interrupted():
            release_and_reap(child, release)
            return
        try:
            require_cleanup(PROBE["finish_probe"](child, pidfd, True, lambda: False))
        finally:
            release.close()

    try:
        with patch.object(signal, "pidfd_send_signal", wraps=signal.pidfd_send_signal) as send, \
                owned_fixture(interrupted, "--worker", "resident", finalize=finalize) as (child, _):
            check(read_frame(child, interrupted) == b"ready\n")
            before = PROBE["read_task"](child.pid)
            check(before.parent == os.getpid())
            # Acquire the handle before the first poll can reap the child.
            pidfd = os.pidfd_open(child.pid)
            check(PROBE["read_task"](child.pid) == before and child.poll() is None)
            require_active(interrupted)
            authorized = True
        require_active(interrupted)
        send.assert_called_once_with(pidfd, signal.SIGKILL)
        check(child.returncode == -signal.SIGKILL)
        # The same handle must reject delivery after exit and reaping.
        with unittest.TestCase().assertRaises(ProcessLookupError):
            signal.pidfd_send_signal(pidfd, signal.SIGTERM)
    finally:
        if pidfd is not None:
            os.close(pidfd)
    try:
        signal.pidfd_send_signal(pidfd, 0)
    except OSError as closed_signal:
        check(closed_signal.errno == errno.EBADF)
    else:
        raise AssertionError
    with unittest.TestCase().assertRaises(OSError) as closed:
        os.fstat(pidfd)
    check(closed.exception.errno == errno.EBADF)


def require_signal_target(child, pidfd, stop):
    check(stop and pidfd is not None and child.poll() is None)


def finish_cancel_probe(child, pidfd, stop, interrupted, number, release):
    try:
        require_signal_target(child, pidfd, stop)
    except CASE_ERRORS as primary:
        # The test did not verify its signaling preconditions. Release by
        # EOF, reap through the normal deadline, and keep the original fault.
        try:
            release_and_reap(child, release)
        except CASE_ERRORS as cleanup:
            raise primary from cleanup
        raise

    delivered = False

    def deliver():
        nonlocal delivered
        if not delivered:
            delivered = True
            signal.raise_signal(number)
        return interrupted()

    try:
        result = PROBE["finish_probe"](child, pidfd, stop, deliver)
    finally:
        release.close()
    status, was_interrupted = result
    require_cleanup((status, False))
    check(delivered and was_interrupted and child.returncode == -signal.SIGKILL)
    return result


def cancel_controller(signame, lifeline):
    number = {"SIGINT": signal.SIGINT, "SIGTERM": signal.SIGTERM}[signame]
    run_probe = PROBE["run_probe"]
    popen = subprocess.Popen
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb", buffering=0) as release:
        def launch(command, **options):
            return popen(command, pass_fds=(read_fd,), **options)

        def run_fixture(command, interrupted):
            check(command[-1] == "--parent")

            def stopped():
                return interrupted() or bool(select.select([lifeline], [], [], 0)[0])

            return run_probe([sys.executable, "-I", "-B", str(HERE), "--worker",
                              "cancel-probe", str(read_fd)], stopped)

        def cancel_during_cleanup(child, pidfd, stop, interrupted):
            return finish_cancel_probe(child, pidfd, stop, interrupted, number, release)

        try:
            with patch.dict(run_probe.__globals__, run_probe=run_fixture, finish_probe=cancel_during_cleanup), \
                    patch.object(subprocess, "Popen", launch):
                sys.argv = [str(HERE)]
                PROBE["cli"]()
        finally:
            os.close(read_fd)


def cancellation(interrupted, signame):
    with owned_fixture(interrupted, "--cancel-controller", signame) as (child, _):
        report = json.loads(read_frame(child, interrupted))
    check(child.returncode == 1)
    check(report["result"] == "interrupted" and report["cleanup"] == "unverified")


def pidfd_unavailable(interrupted):
    # Exercise the controller's ENOSYS handling with a real disposable child.
    namespace = PROBE["run_probe"].__globals__
    with patch.dict(namespace, status=lambda _: (b"S", 100, 1), WAIT_ALL=0), \
            patch.object(os, "pidfd_open", side_effect=OSError(errno.ENOSYS, "fixture"), create=True):
        outcome = PROBE["run_probe"]([sys.executable, "-I", "-B", "-c", "pass"], interrupted)
    check(outcome.result == "containment-unavailable" and outcome.cleanup in ("verified", "signal-unavailable"))
    with unittest.TestCase().assertRaises(ChildProcessError):
        os.waitpid(-1, os.WNOHANG)
    with unittest.TestCase().assertRaises(PROBE["ProbeFailure"]):
        PROBE["require_outcome"](outcome, {"direct-and-descendant"}, {})


def portable_lifeline(interrupted):
    with patch.dict(PROBE["finish_probe"].__globals__, WAIT_ALL=0):
        with owned_fixture(interrupted, "--worker", "resident") as (child, _):
            check(read_frame(child, interrupted) == b"ready\n" and child.poll() is None)
        check(child.returncode == 0)


def outer_control(scenario):
    if scenario in ("orphan-int", "orphan-term"):
        number = signal.SIGINT if scenario == "orphan-int" else signal.SIGTERM
        return report_cases((("orphan-control", lambda interrupted: portable_live_timeout_controls(interrupted, number)),))
    if scenario == "orphan-containment-failure":
        return report_cases((("orphan-control", lambda interrupted: portable_containment_controls(interrupted, True)),))

    finish_probe = PROBE["finish_probe"]
    popen = subprocess.Popen
    waitpid = os.waitpid
    cleanup_started = False

    def launch(*args, **options):
        child = popen(*args, **options)
        if scenario == "launch-term":
            signal.raise_signal(signal.SIGTERM)
        return child

    def finish(child, *args):
        nonlocal cleanup_started
        check(not cleanup_started)
        cleanup_started = True
        poll = child.poll
        signals = {
            "reap-term": [signal.SIGTERM],
            "repeat-term": [signal.SIGTERM, signal.SIGTERM],
            "int-then-term": [signal.SIGTERM],
        }.get(scenario, [])

        def poll_during_cleanup():
            while signals:
                signal.raise_signal(signals.pop())
            return poll()

        def unavailable_wait(pid, options):
            # Withhold the final no-child observation after the direct
            # child is reaped. The real cleanup loop must expire once.
            return (0, 0) if pid == -1 else waitpid(pid, options)

        with patch.object(child, "poll", poll_during_cleanup):
            if scenario == "cleanup-timeout":
                with patch.dict(finish_probe.__globals__, CLEANUP_SECONDS=0.3), \
                        patch.object(os, "waitpid", unavailable_wait):
                    result = finish_probe(child, *args)
                check(result == ("cleanup-timeout", False) and child.returncode == 0)
                no_owned_workers()
                print("cleanup-deadline=expired-once", flush=True)
                return result
            result = finish_probe(child, *args)
        check(not signals)
        require_cleanup(result)
        check(child.returncode == 0)
        no_owned_workers()
        print("worker-reaping=verified", flush=True)
        if scenario == "cleanup-error":
            raise OSError("synthetic cleanup error")
        return result

    def exercise(interrupted):
        kind = "silent-resident" if scenario == "launch-term" else "resident"
        with owned_fixture(interrupted, "--worker", kind) as (child, _):
            check(read_frame(child, interrupted) == b"ready\n" and child.poll() is None)
            if scenario in ("int", "int-then-term"):
                signal.raise_signal(signal.SIGINT)
            elif scenario in ("term", "cleanup-error"):
                signal.raise_signal(signal.SIGTERM)
            if scenario == "callback-zero":
                raise SystemExit(0)
            if scenario == "callback-error":
                raise ValueError
            check(scenario != "failed")

    with patch.object(subprocess, "Popen", launch), patch.dict(PROBE, finish_probe=finish), \
            patch.dict(finish_probe.__globals__, WAIT_ALL=0):
        return report_cases((("fixture", exercise),))


def outer_signal_controls(interrupted):
    verified = b"worker-reaping=verified\n"
    outcomes = {
        "normal": (0, verified + b"fixture=passed\n"),
        "failed": (1, verified + b"fixture=failed\n"),
        "callback-zero": (1, verified + b"fixture=failed\n"),
        "callback-error": (1, verified + b"fixture=failed\n"),
        "int": (1, verified + b"controller=interrupted\n"),
        "term": (1, verified + b"controller=interrupted\n"),
        "launch-term": (1, verified + b"fixture=failed\ncontroller=interrupted\n"),
        "reap-term": (1, verified + b"controller=interrupted\n"),
        "repeat-term": (1, verified + b"controller=interrupted\n"),
        "int-then-term": (1, verified + b"controller=interrupted\n"),
        "cleanup-error": (1, verified + b"fixture-cleanup=cleanup-indeterminate\nfixture=failed\ncontroller=interrupted\n"),
        "cleanup-timeout": (1, b"cleanup-deadline=expired-once\nfixture-cleanup=cleanup-timeout\nfixture=failed\n"),
        "orphan-int": (1, b"orphan-control=failed\ncontroller=interrupted\n"),
        "orphan-term": (1, b"orphan-control=failed\ncontroller=interrupted\n"),
        "orphan-containment-failure": (1, b"cleanup-under-test=cleanup-timeout-observed\n"
                                        b"cleanup-verification=cleanup-unverified\n"
                                        b"containment=containment-failed\norphan-control=failed\n"),
    }
    finish_probe = PROBE["finish_probe"]
    with patch.dict(finish_probe.__globals__, WAIT_ALL=0), \
            patch.dict(PROBE, finish_probe=Mock(wraps=finish_probe)):
        reaper = PROBE["finish_probe"]
        for scenario, (status, report) in outcomes.items():
            reaper.reset_mock()
            with owned_fixture(interrupted, "--outer-control", scenario, shell=True) as (controller, _):
                check(read_frame(controller, interrupted) == report)
            reaper.assert_called_once_with(controller, None, False, ANY)
            check(controller.returncode == status)


def cancellation_report_control(interrupted):
    popen = subprocess.Popen
    finish_probe = PROBE["finish_probe"]
    fdopen = os.fdopen
    lifelines = []

    def launch(command, **options):
        check(command[-3] == "--cancel-controller")
        return popen([*command[:-3], "--worker", "cancel-report", command[-1]], **options)

    def observe_lifeline(*args, **options):
        lifeline = fdopen(*args, **options)
        lifelines.append(lifeline)
        return lifeline

    def finish(child, *args):
        check(len(lifelines) == 1 and lifelines[0].closed)
        return finish_probe(child, *args)

    with patch.object(subprocess, "Popen", launch), patch.object(os, "fdopen", observe_lifeline), \
            patch.dict(finish_probe.__globals__, WAIT_ALL=0), \
            patch.dict(PROBE, finish_probe=Mock(side_effect=finish)):
        cancellation(interrupted, "SIGTERM")
        PROBE["finish_probe"].assert_called_once()
    no_owned_workers()


def inner_finalization_controls(interrupted):
    failure = PROBE["ProbeFailure"]("identity-conflict")
    before = PROBE["Task"](30, 10, 20, (1, 1), (2, 2))

    def failed_adoption(*_):
        require_adoption(before, before, 10, 30)

    errors = (failure, KeyboardInterrupt(), SystemExit(0), SystemExit(3), ValueError("fixture"))
    scenarios = [(False, None, None, AssertionError, None), (True, None, None, AssertionError, None),
                 (True, 9, failed_adoption, AssertionError, None)]
    for error in errors:
        def reject(*_, error=error):
            raise error
        scenarios.append((True, 9, reject, type(error), error))

    finish_probe = PROBE["finish_probe"]
    with patch.dict(finish_probe.__globals__, WAIT_ALL=0):
        for stop, pidfd, verify, error_type, original in scenarios:
            def finalize(child, release):
                finish_cancel_probe(child, pidfd, stop, interrupted, signal.SIGTERM, release)

            verify = verify or require_signal_target
            reaper = Mock(wraps=finish_probe)
            with patch.dict(finish_cancel_probe.__globals__, require_signal_target=verify), \
                    patch.dict(PROBE, finish_probe=reaper), \
                    patch.object(signal, "pidfd_send_signal", create=True) as send, \
                    unittest.TestCase().assertRaises(error_type) as caught, \
                    owned_fixture(interrupted, "--worker", "resident", finalize=finalize) as (child, release):
                check(read_frame(child, interrupted) == b"ready\n" and child.poll() is None)
            if original is not None:
                check(caught.exception is original)
            send.assert_not_called()
            reaper.assert_called_once_with(child, None, False, ANY)
            check(release.closed and child.returncode == 0)
            no_owned_workers()

        # A second failure inside cleanup must preserve the primary fault.
        def fail_after_reaping(child, *args):
            require_cleanup(finish_probe(child, *args))
            raise RuntimeError("fixture")

        def finalize(child, release):
            finish_cancel_probe(child, None, False, interrupted, signal.SIGTERM, release)

        reaper = Mock(side_effect=fail_after_reaping)
        with patch.dict(PROBE, finish_probe=reaper), \
                unittest.TestCase().assertRaises(AssertionError) as caught, \
                owned_fixture(interrupted, "--worker", "resident", finalize=finalize) as (child, release):
            check(read_frame(child, interrupted) == b"ready\n")
        check(isinstance(caught.exception.__cause__, CleanupFailure) and release.closed)
        reaper.assert_called_once_with(child, None, False, ANY)
        check(child.returncode == 0)
        no_owned_workers()


def portable_cleanup_states(interrupted):
    finish_probe = PROBE["finish_probe"]
    can_observe_exit = hasattr(os, "waitid")
    check(can_observe_exit or sys.platform == "darwin")
    with patch.dict(finish_probe.__globals__, WAIT_ALL=0):
        with owned_fixture(interrupted, "--worker", "exited") as (child, release):
            check(read_frame(child, interrupted) == b"ready\n" and not release.closed)
            # WNOWAIT observes exit without consuming the wait status.
            if can_observe_exit:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    require_active(interrupted)
                    terminal = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
                    if terminal is not None and terminal.si_pid == child.pid:
                        check(terminal.si_status == 0)
                        break
                    time.sleep(0.01)
                else:
                    raise AssertionError
            check(child.returncode is None)
        check(child.returncode == 0)
        no_owned_workers()
    return "pre-reap-exit-observation=" + ("verified" if can_observe_exit else "unavailable")


def adoption_identity_faults(_interrupted):
    before = PROBE["Task"](30, 10, 20, (1, 1), (2, 2))
    adopted = before._replace(parent=10)
    require_adoption(before, adopted, 10, before.pid)
    for after, session in ((before, 30), (None, 30), (adopted._replace(started=11), 30),
                           (adopted._replace(namespace=(1, 2)), 30), (adopted, 20)):
        with unittest.TestCase().assertRaises(AssertionError):
            require_adoption(before, after, 10, session)


def portable_live_timeout_controls(interrupted, cancellation_signal=None):
    reaper = PROBE["finish_probe"]
    waitpid = os.waitpid
    delivered = False

    def during_timeout(pid, options):
        nonlocal delivered
        if cancellation_signal is not None and not delivered and pid == -1:
            delivered = True
            signal.raise_signal(cancellation_signal)
        return waitpid(pid, options)

    supervisor = Mock(returncode=17)
    supervisor.poll.return_value = 17
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(write_fd, "wb", buffering=0) as hold, \
                patch.dict(reaper.__globals__, WAIT_ALL=0), \
                owned_fixture(interrupted, "--worker", "resident") as (worker, _):
            check(read_frame(worker, interrupted) == b"ready\n" and worker.poll() is None)
            expected = PROBE["Task"](worker.pid, 20, 30, (1, 1), (2, 2))
            with patch.dict(PROBE, read_task=Mock(return_value=expected)), \
                    patch.object(os, "waitid", return_value=None, create=True) as waitid:
                require_live_child(expected)
                with patch.dict(reaper.__globals__, CLEANUP_SECONDS=0.05), \
                        patch.dict(PROBE, finish_probe=Mock(wraps=reaper)), \
                        patch.object(os, "waitpid", during_timeout):
                    result = PROBE["finish_probe"](supervisor, None, False, lambda: False)
                    PROBE["finish_probe"].assert_called_once()
                check(delivered == (cancellation_signal is not None))
                check(worker.poll() is None)
                require_live_timeout(result, supervisor, expected, read_fd, interrupted)
                with unittest.TestCase().assertRaises(AssertionError):
                    require_live_timeout(("verified", False), supervisor, expected, read_fd, interrupted)
                # A fake timeout with an exited child must fail the live test.
                waitid.return_value = object()
                with unittest.TestCase().assertRaises(AssertionError):
                    require_live_timeout(result, supervisor, expected, read_fd, interrupted)
                waitid.return_value = None
                PROBE["read_task"].side_effect = [expected, expected._replace(started=21)]
                with unittest.TestCase().assertRaises(AssertionError):
                    require_live_timeout(result, supervisor, expected, read_fd, interrupted)
                hold.close()
                with unittest.TestCase().assertRaises(AssertionError):
                    require_live_timeout(result, supervisor, expected, read_fd, interrupted)
    finally:
        os.close(read_fd)


def portable_containment_controls(interrupted, propagate_timeout=False):
    reaper = PROBE["finish_probe"]
    task = PROBE["Task"](30, 20, 10, (1, 1), (2, 2))
    check(decode_orphan_timeout(json.dumps(["cleanup-timeout", task]), 10) == task)
    for frame, controller in ((b"", 10), (json.dumps(["verified", task]), 10),
                              (json.dumps(["cleanup-timeout", task]), 11)):
        with unittest.TestCase().assertRaises((AssertionError, ValueError)):
            decode_orphan_timeout(frame, controller)

    # Use real children and pipes for release and reaping. Inject only the
    # Linux identity/transfer observation and the already exited controller.
    for scenario in ("reaped", "identity-failed", "unexpected-exit"):
        controller = Mock(returncode=0 if scenario == "unexpected-exit" else 1)
        controller.poll.return_value = controller.returncode

        def finalize(worker, release):
            expected = task._replace(pid=worker.pid)
            evidence = Mock(side_effect=AssertionError if scenario == "identity-failed" else None)
            with patch.dict(PROBE, WAIT_ALL=0, finish_probe=Mock()), \
                    patch.dict(contain_timed_out_orphan.__globals__, require_live_child=evidence):
                if scenario == "reaped":
                    contain_timed_out_orphan(controller, release, expected, interrupted)
                    evidence.assert_called_once_with(expected._replace(parent=os.getpid()))
                else:
                    with unittest.TestCase().assertRaises(ContainmentFailure) as caught:
                        contain_timed_out_orphan(controller, release, expected, interrupted)
                    check(caught.exception.timeout_observed)
                PROBE["finish_probe"].assert_not_called()
            check(release.closed)
            no_owned_workers()
            # The actual waitpid above consumed the status for this fixture.
            worker.returncode = 0

        with owned_fixture(interrupted, "--worker", "resident", finalize=finalize) as (worker, _):
            check(read_frame(worker, interrupted) == b"ready\n" and worker.poll() is None)

    for error_type in (TimeoutError, OSError):
        with patch.dict(reaper.__globals__, WAIT_ALL=0), \
                owned_fixture(interrupted, "--worker", "resident") as (worker, release):
            check(read_frame(worker, interrupted) == b"ready\n" and worker.poll() is None)
            writer = os.dup(release.fileno())
            controller = Mock(returncode=1)
            controller.poll.return_value = 1
            expected = task._replace(pid=worker.pid)
            try:
                with patch.dict(PROBE, WAIT_ALL=0, finish_probe=Mock()), \
                        patch.dict(contain_timed_out_orphan.__globals__, CONTAINMENT_SECONDS=0.05,
                                   require_live_child=Mock()), \
                        patch.object(os, "waitpid", side_effect=error_type if error_type is OSError else os.waitpid), \
                        unittest.TestCase().assertRaises(ContainmentFailure) as caught:
                    contain_timed_out_orphan(controller, release, expected, interrupted)
                check(isinstance(caught.exception.__cause__, error_type) and caught.exception.timeout_observed)
                check(release.closed and worker.poll() is None)
            finally:
                os.close(writer)
        check(worker.returncode == 0)
        no_owned_workers()
        if propagate_timeout:
            raise caught.exception


def injected_controls(_interrupted):
    tests = runpy.run_path(str(HERE.with_name("native-census-provenance.test.py")))
    cases = {
        "ProvenanceTests": (
            "test_reparenting_before_or_during_bracket", "test_parent_exit", "test_pid_reuse",
            "test_unavailable_metadata_cannot_prove_identity", "test_surviving_or_unreaped_worker_blocks_barrier",
        ),
        "CleanupTests": ("test_kill_denied_and_stalled_child_keep_the_deadline",),
        "UnexpectedExitTests": (
            "test_system_exit_cannot_override_real_cleanup_timeout",
            "test_reporting_fault_keeps_gate_closed_with_absent_partial_or_complete_output",
        ),
    }
    suite = unittest.TestSuite(tests[group](name) for group, names in cases.items() for name in names)
    result = unittest.TestResult()
    suite.run(result)
    check(result.wasSuccessful() and not result.skipped and result.testsRun == 8)


def workflow_isolation(_interrupted):
    workflow = (HERE.parents[1] / ".github/workflows/native-amd64-validation.yml").read_text()
    header, job = workflow.split("\n  census-provenance-fault:\n", 1)
    check(header.count("- census-provenance-fault") == 1 and "  workflow_dispatch:" in header)
    check("inputs.suite == 'census-provenance-fault'" in job and "runs-on: ubuntu-24.04" in job)
    check('"$GITHUB_REF" == refs/heads/dev/phase2-media-infrastructure-wip' in job)
    check('"$TARGET_REVISION" =~ ^[0-9a-f]{40}$ && "$TARGET_REVISION" == "$GITHUB_SHA"' in job)
    check('checkout_revision=$(git rev-parse HEAD) || exit 1' in job)
    check('[[ "$checkout_revision" == "$TARGET_REVISION" ]] || exit 1' in job)
    check("native-census-provenance-fault.test.py --native" in job)
    check(not any(word in job.lower() for word in ("census-self-test", "docker", "secrets.", "sudo",
                                                  "continue-on-error", "always()", "retry")))


def no_owned_workers():
    with unittest.TestCase().assertRaises(ChildProcessError):
        options = PROBE["WAIT_ALL"] if sys.platform == "linux" else 0
        os.waitpid(-1, os.WNOHANG | options)


def latch_cancellation():
    cancelled = False

    def cancel(_number, _frame):
        nonlocal cancelled
        cancelled = True

    def interrupted():
        return cancelled

    # Latch signals across launch and teardown so the child can always enter
    # its cleanup scope, including when a signal arrives during Popen.
    signal.pthread_sigmask(signal.SIG_BLOCK, CANCELLATION_SIGNALS)
    for number in CANCELLATION_SIGNALS:
        signal.signal(number, cancel)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, CANCELLATION_SIGNALS)
    return interrupted


def report_cases(cases):
    if sys.stdout is None:
        return 1
    interrupted = latch_cancellation()

    outcomes = []
    status = 0
    for name, function in cases:
        if interrupted():
            break
        try:
            evidence = function(interrupted)
        except CASE_ERRORS as error:
            cleanup = error if isinstance(error, CleanupFailure) else error.__cause__
            if isinstance(cleanup, ContainmentFailure):
                if cleanup.timeout_observed:
                    outcomes.extend(("cleanup-under-test=cleanup-timeout-observed",
                                     "cleanup-verification=cleanup-unverified"))
                outcomes.append("containment=containment-failed")
            elif isinstance(cleanup, CleanupFailure):
                outcomes.append(f"fixture-cleanup={cleanup.args[0]}")
            outcomes.append(f"{name}=failed")
            status = 1
            break
        if evidence is not None:
            outcomes.append(evidence)
        if interrupted():
            break
        outcomes.append(f"{name}=passed")
    try:
        no_owned_workers()
    except (AssertionError, OSError):
        outcomes.append("owned-workers=unverified")
        status = 1
    # Use the existing terminal output deadline after all fixture cleanup.
    PROBE["prepare_terminal_exit"]()
    if interrupted():
        outcomes.append("controller=interrupted")
        status = 1
    try:
        print("\n".join(outcomes), flush=True)
    except (OSError, ValueError):
        return 1
    return status


def main(args):
    worker_modes = ("adoption", "resident", "silent-resident", "cancel-probe", "cancel-report", "exited")
    if len(args) == 3 and args[0] == "--worker" and args[1] in worker_modes:
        return worker(args[1], int(args[2]))
    if len(args) == 3 and args[0] == "--cancel-controller":
        cancel_controller(args[1], int(args[2]))
        return 1
    if len(args) == 3 and args[0] == "--outer-control":
        return outer_control(args[1])
    if len(args) == 2 and args[0] == "--adoption-timeout":
        return orphan_timeout_controller(int(args[1])) if sys.platform == "linux" else 1
    portable = (("workflow-isolation", workflow_isolation), ("portable-lifeline", portable_lifeline),
                ("adoption-identity-faults", adoption_identity_faults), ("unsupported-pidfd", pidfd_unavailable),
                ("injected-fault-controls", injected_controls), ("outer-signal-and-shell-controls", outer_signal_controls),
                ("inner-finalization-controls", inner_finalization_controls), ("portable-cleanup-states", portable_cleanup_states),
                ("report-eof-single-cleanup", cancellation_report_control),
                ("portable-live-orphan-timeout-controls", portable_live_timeout_controls),
                ("portable-orphan-containment-controls", portable_containment_controls))
    if args == ["--portable"]:
        return report_cases(portable)
    if args != ["--native"] or sys.platform != "linux" or platform.machine() != "x86_64":
        return report_cases((("native-capabilities", lambda _: check(False)),))
    return report_cases(portable + (
        ("native-subreaper-and-pidfd-capabilities", lambda _: PROBE["enable_subreaper"]()),
        ("detached-adoption-and-reaping", adoption),
        ("live-orphan-timeout-and-containment", live_orphan_timeout),
        ("owned-pidfd-delivery-exit-and-close", pidfd_delivery),
        ("sigint-cleanup-and-gate", lambda interrupted: cancellation(interrupted, "SIGINT")),
        ("sigterm-cleanup-and-gate", lambda interrupted: cancellation(interrupted, "SIGTERM")),
    ))


if __name__ == "__main__":
    args = sys.argv[1:]
    if args in (["--native"], ["--portable"]) or (args and args[0] in ("--outer-control", "--adoption-timeout")):
        # Avoid a second flush after a failed write and prevent an unexpected
        # SystemExit(0) from passing.
        try:
            status = main(args)
        except (Exception, SystemExit, KeyboardInterrupt):
            status = 1
        os._exit(status)
    sys.exit(main(args))
