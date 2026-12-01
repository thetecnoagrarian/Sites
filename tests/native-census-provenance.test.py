import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests/fixtures/native-census-provenance.py"
PROBE = runpy.run_path(str(SCRIPT))
Task = PROBE["Task"]
Outcome = PROBE["Outcome"]
ProbeFailure = PROBE["ProbeFailure"]
NAMESPACE, PYTHON, SUDO, TIMEOUT = [(1, n) for n in range(4)]


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.rows = {
            10: Task(10, 100, 5, NAMESPACE, PYTHON),
            11: Task(11, 101, 10, NAMESPACE, PYTHON),
            12: Task(12, 102, 11, NAMESPACE, PYTHON),
        }

    def observe(self, lookup=None):
        return PROBE["ancestry"](12, (10, 100), 11, lookup or self.rows.get)

    def test_direct_child_and_stable_descendant(self):
        self.assertEqual(self.observe(), [self.rows[12], self.rows[11]])
        self.assertEqual(PROBE["roles"](self.observe(), (PYTHON, SUDO, TIMEOUT)), "direct-and-descendant")
        with self.assertRaisesRegex(ProbeFailure, "^identity-conflict$"):
            PROBE["ancestry"](12, (10, 100), 13, self.rows.get)

    def test_parent_exit(self):
        del self.rows[11]
        with self.assertRaisesRegex(ProbeFailure, "^identity-unavailable$"):
            self.observe()

    def test_reparenting_before_or_during_bracket(self):
        original = self.rows[12]
        self.rows[12] = original._replace(parent=10)
        with self.assertRaisesRegex(ProbeFailure, "^identity-conflict$"):
            self.observe()
        self.rows[12] = original
        leaf_states = iter((original, original._replace(parent=10)))
        with self.assertRaisesRegex(ProbeFailure, "^reparented$"):
            self.observe(lambda pid: next(leaf_states) if pid == 12 else self.rows.get(pid))

    def test_pid_reuse(self):
        self.rows[10] = self.rows[10]._replace(started=999)
        with self.assertRaisesRegex(ProbeFailure, "^pid-reused$"):
            self.observe()
        self.rows[10] = self.rows[10]._replace(started=100)
        states = iter((self.rows[12], self.rows[12]._replace(started=999)))
        with self.assertRaisesRegex(ProbeFailure, "^pid-reused$"):
            self.observe(lambda pid: next(states) if pid == 12 else self.rows.get(pid))

    def test_process_group_change_is_not_ownership_evidence(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(PROBE["status"].__globals__, PROC=Path(directory)):
            task = Path(directory, "12")
            task.mkdir()
            first = None
            for pgid in (99, 101):
                fields = [b"0"] * 20
                fields[0], fields[1], fields[2], fields[19] = b"S", b"11", str(pgid).encode(), b"102"
                (task / "stat").write_bytes(b"12 (fixture ) worker) " + b" ".join(fields))
                observed = PROBE["status"](12)
                self.assertEqual(observed, (b"S", 102, 11))
                first = observed if first is None else first
                self.assertEqual(first, observed)

    def test_descriptor_table_and_cgroup_access_are_not_used(self):
        status = lambda pid: (b"S", self.rows[pid].started, self.rows[pid].parent)

        def read_identity(path):
            if path.name == "pid":
                return NAMESPACE
            if path.name == "exe":
                return PYTHON
            raise PermissionError

        with patch.dict(PROBE["read_task"].__globals__, status=status, identity=read_identity):
            self.assertIsNotNone(self.observe(PROBE["read_task"]))
        # Two locators with the same executable and namespace still need a
        # positively bound launch. Shared FD-table evidence cannot supply it.
        with self.assertRaisesRegex(ProbeFailure, "^identity-conflict$"):
            PROBE["ancestry"](12, (10, 100), 33, self.rows.get)

    def test_sudo_and_timeout_identity(self):
        self.rows[11] = self.rows[11]._replace(executable=SUDO)
        self.rows[12] = self.rows[12]._replace(executable=TIMEOUT)
        self.rows[13] = Task(13, 103, 12, NAMESPACE, PYTHON)
        observed = PROBE["ancestry"](13, (10, 100), 11, self.rows.get)
        classify = lambda rows: PROBE["roles"](rows, (PYTHON, SUDO, TIMEOUT))
        self.assertEqual(classify(observed), "supervised")
        self.assertEqual(classify(observed[:-1]), "supervised-without-separate-sudo")
        monitor = self.rows[11]._replace(pid=14, parent=11)
        self.assertEqual(classify([*observed[:-1], monitor, observed[-1]]), "supervised-with-monitor")
        self.assertEqual(classify([observed[0], observed[1]._replace(executable=(9, 9)), observed[-1]]), "unknown")

    def test_container_worker_across_pid_namespace_is_unknown(self):
        self.rows[12] = self.rows[12]._replace(namespace=(4, 5))
        with self.assertRaisesRegex(ProbeFailure, "^identity-conflict$"):
            self.observe()

    def test_unavailable_metadata_cannot_prove_identity(self):
        with self.assertRaisesRegex(ProbeFailure, "^identity-unavailable$"):
            self.observe(lambda pid: self.rows.get(pid) if pid != 11 else None)
        observations = iter((self.rows[11], None))
        with self.assertRaisesRegex(ProbeFailure, "^process-exited$"):
            self.observe(lambda pid: next(observations) if pid == 11 else self.rows.get(pid))
        with tempfile.TemporaryDirectory() as directory, patch.dict(PROBE["status"].__globals__, PROC=Path(directory)):
            self.assertIsNone(PROBE["status"](12))
            Path(directory, "12").mkdir()
            with self.assertRaises(FileNotFoundError):
                PROBE["status"](12)

    def test_surviving_or_unreaped_worker_blocks_barrier(self):
        child = MagicMock()
        child.poll.return_value = 0
        with patch.dict(PROBE["finish_probe"].__globals__, CLEANUP_SECONDS=0.01), \
                patch.object(os, "waitpid", return_value=(0, 0)):
            self.assertEqual(PROBE["finish_probe"](child, None, False, lambda: False), ("cleanup-timeout", False))
        with patch.object(os, "waitpid", side_effect=[(12, 0), ChildProcessError()]) as wait:
            self.assertEqual(PROBE["finish_probe"](child, None, False, lambda: False), ("verified", False))
            self.assertEqual(wait.call_count, 2)

    def test_probe_waits_then_checks_exact_fixture_identities(self):
        fixture = PROBE["subprocess"]
        child = MagicMock()
        child.pid = 11
        child.returncode = 0
        child.poll.return_value = 0
        child.stdin.fileno.return_value = 8
        frame = b'["direct-and-descendant", [[12, 102], [11, 101]]]'
        with patch.object(fixture, "Popen", return_value=child), patch.object(os, "getpid", return_value=10), \
                patch.object(os, "pidfd_open", return_value=100, create=True), patch.object(os, "close") as close, \
                patch.object(os, "set_blocking"), patch.object(os, "write", side_effect=lambda _, b: len(b)) as write, \
                patch.object(os, "waitpid", side_effect=ChildProcessError), \
                patch.dict(PROBE["run_probe"].__globals__, status=lambda _: (b"S", 100, 9),
                           read_pipe=lambda *args: frame):
            self.assertEqual(PROBE["run_probe"](["fixture"], lambda: False),
                             Outcome("direct-and-descendant", "observed", "verified"))
        write.assert_called_once_with(8, b"10 100 11\n")
        close.assert_called_once_with(100)
        child.__exit__.assert_not_called()
        child.wait.assert_not_called()

    def run_controller(self, fixtures):
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture), patch.dict(PROBE["preflight"].__globals__,
                                                            run_probe=fixtures, enable_subreaper=lambda: None):
            result = PROBE["preflight"]()
        return result, capture.getvalue()

    def test_cleanup_failure_stops_before_another_probe(self):
        def fixture(command, _):
            self.assertEqual(command[-1], "--parent")
            return Outcome("direct-and-descendant", "observed", "cleanup-timeout")

        result, logged = self.run_controller(fixture)
        self.assertEqual(result, 1)
        self.assertEqual(json.loads(logged)["cleanup"], "cleanup-timeout")

    def test_report_is_bounded_and_categorical(self):
        fixtures = iter((Outcome("direct-and-descendant", "observed", "verified"),
                         Outcome("supervised-with-monitor", "observed", "verified")))
        result, logged = self.run_controller(lambda *_: next(fixtures))
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(logged), {
            "direct_child": "verified", "descendant": "verified", "sudo": "verified",
            "timeout": "verified", "scanner": "verified", "sudo_monitor": "verified",
            "docker_worker": "unavailable", "later_attribution": "unavailable", "cleanup": "verified", "result": "passed",
        })
        self.assertLessEqual(len(logged), 4096)
        for raw in (b"x" * 1025, b'["/private/path", [[12, 102], [11, 101]]]',
                    b'["supervised", [[12, 102], [11, 101]]]',
                    b'["direct-and-descendant", [[12, 102], [true, 101]]]'):
            with self.subTest(raw=raw[:10]), self.assertRaises(ValueError):
                PROBE["decode_frame"](raw, 11)
        with self.assertRaises(ValueError):
            PROBE["decode_frame"](b'["supervised", [[12, 102], [11, 101]]]', 13)

    def test_unavailable_classifications_are_not_success(self):
        def unavailable(*_):
            raise PermissionError("/private/path")

        result, logged = self.run_controller(unavailable)
        self.assertEqual(result, 1)
        self.assertNotIn("/private/path", logged)
        self.assertEqual(json.loads(logged)["direct_child"], "unknown")

    def test_workflow_census_is_in_a_later_success_gated_step(self):
        workflow = (ROOT / ".github/workflows/native-amd64-validation.yml").read_text()
        job = workflow.split("\n  census-provenance:\n", 1)[1].split("\n  rehearse-recovery:", 1)[0]
        preflight, census = job.split("- name: Run the unchanged strict census after verified cleanup")
        self.assertIn("tests/fixtures/native-census-provenance.py", preflight)
        self.assertIn("exec /usr/bin/python3", preflight)
        self.assertNotIn("census-self-test", preflight)
        self.assertNotIn("native-census-provenance.py", census)
        self.assertNotIn("if:", census)
        self.assertNotIn("continue-on-error:", job)
        self.assertIn("native-recovery-host.py census-self-test --experiment-report", census)
        self.assertNotIn("--sampler-timing", census)


class CleanupTests(unittest.TestCase):
    def test_kill_denied_and_stalled_child_keep_the_deadline(self):
        for pidfd, error, expected in (
                (9, PermissionError("private"), "signal-denied"),
                (9, None, "cleanup-timeout"),
                (None, None, "signal-unavailable")):
            with self.subTest(expected=expected):
                child = MagicMock()
                child.poll.return_value = None
                with patch.object(signal, "pidfd_send_signal", side_effect=error, create=True) as send, \
                        patch.object(os, "kill") as kill, patch.object(os, "killpg") as killpg, \
                        patch.dict(PROBE["finish_probe"].__globals__, CLEANUP_SECONDS=0.01):
                    self.assertEqual(PROBE["finish_probe"](child, pidfd, True, lambda: False), (expected, False))
                if pidfd is not None:
                    send.assert_called_once_with(9, signal.SIGKILL)
                else:
                    send.assert_not_called()
                kill.assert_not_called()
                killpg.assert_not_called()
                child.wait.assert_not_called()
                child.__exit__.assert_not_called()

    def test_interrupt_during_cleanup_keeps_reaping_without_resignaling(self):
        child = MagicMock()
        child.poll.side_effect = (None, 0, 0, 0)
        with patch.object(signal, "pidfd_send_signal", side_effect=KeyboardInterrupt, create=True) as send, \
                patch.object(os, "waitpid", side_effect=[KeyboardInterrupt(), (13, 0), ChildProcessError()]):
            self.assertEqual(PROBE["finish_probe"](child, 7, True, lambda: False), ("verified", True))
        send.assert_called_once_with(7, signal.SIGKILL)
        child.wait.assert_not_called()

    def test_missing_containment_permissions_prevent_launch(self):
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture), \
                patch.dict(PROBE["preflight"].__globals__, enable_subreaper=MagicMock(side_effect=PermissionError(
                    "/private/containment")), run_probe=MagicMock()) as namespace:
            self.assertEqual(PROBE["preflight"](), 1)
            namespace["run_probe"].assert_not_called()
        self.assertNotIn("/private", capture.getvalue())
        report = json.loads(capture.getvalue())
        self.assertEqual((report["result"], report["cleanup"]), ("containment-unavailable", "unverified"))

    def test_containment_requires_kernel_readback(self):
        libc = MagicMock()
        libc.prctl.return_value = 0  # The GET operation never sets the value.
        with patch.object(PROBE["ctypes"], "CDLL", return_value=libc), \
                patch.object(os, "pidfd_open", create=True), patch.object(signal, "pidfd_send_signal", create=True):
            with self.assertRaisesRegex(ProbeFailure, "^containment-unavailable$"):
                PROBE["enable_subreaper"]()

    def test_interrupt_during_preflight_is_publicly_redacted(self):
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture), \
                patch.dict(PROBE["preflight"].__globals__, enable_subreaper=lambda: None,
                           run_probe=MagicMock(side_effect=KeyboardInterrupt("/private/interrupt"))):
            self.assertEqual(PROBE["preflight"](), 1)
        report = json.loads(capture.getvalue())
        self.assertEqual((report["result"], report["cleanup"]), ("interrupted", "unverified"))
        self.assertNotIn("/private", capture.getvalue())

    def test_interrupted_cleanup_blocks_the_public_barrier_after_reaping(self):
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture), \
                patch.dict(PROBE["preflight"].__globals__, enable_subreaper=lambda: None,
                           run_probe=MagicMock(return_value=Outcome("unknown", "interrupted", "verified"))):
            self.assertEqual(PROBE["preflight"](), 1)
        report = json.loads(capture.getvalue())
        self.assertEqual((report["result"], report["cleanup"]), ("interrupted", "unverified"))

    def test_active_probe_interruption_signals_only_its_pidfd_and_reaps(self):
        child = MagicMock()
        child.pid = 11
        child.poll.side_effect = (None, -signal.SIGKILL)
        child.stdin.fileno.return_value = 8
        with patch.object(subprocess, "Popen", return_value=child), \
                patch.object(os, "pidfd_open", return_value=9, create=True), patch.object(os, "close") as close, \
                patch.object(signal, "pidfd_send_signal", create=True) as send, \
                patch.object(os, "set_blocking"), patch.object(os, "write", side_effect=lambda _, b: len(b)), \
                patch.object(os, "waitpid", side_effect=ChildProcessError), \
                patch.dict(PROBE["run_probe"].__globals__, status=lambda _: (b"S", 100, 1),
                           read_pipe=MagicMock(side_effect=KeyboardInterrupt("/private/interrupt"))):
            outcome = PROBE["run_probe"](["fixture"], lambda: False)
        self.assertEqual(outcome, Outcome("unknown", "interrupted", "verified"))
        send.assert_called_once_with(9, signal.SIGKILL)
        close.assert_called_once_with(9)
        child.wait.assert_not_called()

    def test_closed_pipes_and_reaped_supervisor_do_not_hide_live_worker(self):
        # Use real child processes and real waitpid on macOS too. Here the side
        # worker is already the test's child, as an adopted child is on Linux.
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True)
        leader = subprocess.Popen([sys.executable, "-c", "pass"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            namespace = PROBE["finish_probe"].__globals__
            with patch.dict(namespace, CLEANUP_SECONDS=0.2, WAIT_ALL=0):
                self.assertEqual(PROBE["finish_probe"](leader, None, False, lambda: False),
                                 ("cleanup-timeout", False))
                self.assertEqual(leader.returncode, 0)
                self.assertIsNone(worker.poll())
                worker.terminate()
                worker.wait(timeout=2)
                self.assertEqual(PROBE["finish_probe"](leader, None, False, lambda: False), ("verified", False))
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=2)
            if leader.poll() is None:
                leader.kill()
                leader.wait(timeout=2)

    def test_pipe_frame_is_bounded_with_real_descriptors(self):
        for content, expected in ((b"fixture", None), (b"x" * (PROBE["MAX_FRAME"] + 1), "invalid-frame")):
            with self.subTest(expected=expected):
                reader_fd, writer_fd = os.pipe()
                os.write(writer_fd, content)
                os.close(writer_fd)
                with os.fdopen(reader_fd, "rb") as reader:
                    if expected:
                        with self.assertRaisesRegex(ProbeFailure, f"^{expected}$"):
                            PROBE["read_pipe"](reader, time.monotonic() + 1, lambda: False)
                    else:
                        self.assertEqual(PROBE["read_pipe"](reader, time.monotonic() + 1, lambda: False), content)

    def test_actual_probe_transport_and_reaping_on_development_host(self):
        worker = """
import json, sys
anchor, started, child = map(int, sys.stdin.buffer.readline().split())
assert anchor > 0 and started == 100
print(json.dumps(["direct-and-descendant", [[child+1, 110], [child, 105]]]))
"""
        namespace = PROBE["run_probe"].__globals__
        # Exercise the real portable launch, pipe IO and wait operations.
        # The kernel-specific descriptor is only a stand-in on macOS.
        with patch.dict(namespace, status=lambda _: (b"S", 100, 1), WAIT_ALL=0), \
                patch.object(os, "pidfd_open", side_effect=lambda _: os.open(os.devnull, os.O_RDONLY), create=True):
            result = PROBE["run_probe"]([sys.executable, "-I", "-B", "-c", worker], lambda: False)
        self.assertEqual(result, Outcome("direct-and-descendant", "observed", "verified"))

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "pidfd_open"), "requires Linux subreaper and pidfd")
    def test_linux_reparents_detached_worker_without_probe_pipes(self):
        exercise = """
import os, runpy, subprocess, sys, tempfile, time
from pathlib import Path
from unittest.mock import patch

probe = runpy.run_path(sys.argv[1])
probe["enable_subreaper"]()
work = '''
import os, time
import sys
if os.fork() == 0:
    os.setsid()
    for fd in (0, 1, 2):
        os.close(fd)
    deadline = time.monotonic() + 4
    while not os.path.exists(sys.argv[1]) and time.monotonic() < deadline:
        time.sleep(0.01)
    os._exit(0)
os._exit(0)
'''
with tempfile.TemporaryDirectory() as directory:
    release = Path(directory, "release")
    parent = subprocess.Popen([sys.executable, "-c", work, str(release)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    pidfd = os.pidfd_open(parent.pid)
    try:
        assert parent.wait(timeout=2) == 0
        with patch.dict(probe["finish_probe"].__globals__, CLEANUP_SECONDS=0.1):
            assert probe["finish_probe"](parent, pidfd, False, lambda: False) == ("cleanup-timeout", False)
        release.touch()
        assert probe["finish_probe"](parent, pidfd, False, lambda: False) == ("verified", False)
    finally:
        release.touch()
        os.close(pidfd)
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", exercise, str(SCRIPT)], timeout=5,
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


SIGNAL_CLI_FIXTURE = r"""
import json, os, runpy, signal, subprocess, sys
from types import SimpleNamespace

source, phase, *names = sys.argv[1:]
probe = runpy.run_path(source)
namespace = probe["preflight"].__globals__
original_stdout = sys.stdout
original_exit = os._exit
original_mask = signal.pthread_sigmask
original_dumps = json.dumps
numbers = [getattr(signal, name) for name in names]


def cancel():
    for number in numbers:
        signal.raise_signal(number)
        os.write(2, b"latched\n")


def encode(value, **options):
    if phase == "serialize":
        cancel()
    text = original_dumps(value, **options)
    if phase == "constructed":
        cancel()
    return text


class ReportStream:
    first_write = True

    def write(self, text):
        if self.first_write:
            self.first_write = False
            if phase == "write":
                cancel()
            if phase == "partial":
                original_stdout.write(text[:16])
                original_stdout.flush()
                cancel()
        return original_stdout.write(text)

    def flush(self):
        if phase == "flush":
            cancel()
        if phase == "blocked":
            os.write(2, b"publishing\n")
        original_stdout.flush()


def mask(how, numbers_to_mask):
    previous = original_mask(how, numbers_to_mask)
    if phase == "handoff" and how == signal.SIG_BLOCK:
        cancel()
        assert set(numbers) <= signal.sigpending()
    return previous


def exit_process(status):
    if phase == "exit":
        cancel()
    original_exit(status)


def run_fixture(command, interrupted):
    direct = command[-1] == "--parent"
    if interrupted():
        return probe["run_probe"](command, interrupted)
    if phase in ("failed-cleanup", "failed-cleanup-cancel"):
        if phase == "failed-cleanup-cancel":
            cancel()
        return probe["Outcome"]("direct-and-descendant", "observed", "cleanup-timeout")
    if direct and phase == "identity":
        task = probe["Task"]
        rows = {10: task(10, 100, 1, (1, 1), (2, 2)),
                11: task(11, 101, 10, (1, 1), (2, 2)),
                12: task(12, 102, 11, (1, 1), (2, 2))}
        delivered = False

        def lookup(pid):
            nonlocal delivered
            if not delivered:
                delivered = True
                cancel()
            return rows.get(pid)

        probe["ancestry"](12, (10, 100), 11, lookup)
    if direct and phase == "cleanup":
        child = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        child.wait(timeout=2)
        delivered = False

        def interrupt_cleanup():
            nonlocal delivered
            if not delivered:
                delivered = True
                cancel()
            return interrupted()

        cleanup, canceled = probe["finish_probe"](child, None, False, interrupt_cleanup)
        return probe["Outcome"]("direct-and-descendant", "interrupted" if canceled else "observed", cleanup)
    role = "direct-and-descendant" if direct else "supervised"
    return probe["Outcome"](role, "observed", "verified")


# Run the real CLI and signal lifecycle on the development host. The fixture
# substitutes only the Linux inputs and controlled reporting boundary hooks.
sys.platform = "linux"
sys.argv = [source]
if original_stdout is not None:
    sys.stdout = ReportStream()
signal.pthread_sigmask = mask
os._exit = exit_process
namespace.update(enable_subreaper=lambda: None, run_probe=run_fixture, WAIT_ALL=0,
                 json=SimpleNamespace(dumps=encode))
if phase == "closed":
    os.close(1)
probe["cli"]()
"""


class SignalPublicationTests(unittest.TestCase):
    def cli_args(self, phase, *signals):
        return [sys.executable, "-I", "-B", "-c", SIGNAL_CLI_FIXTURE, str(SCRIPT), phase, *signals]

    def run_cli(self, phase, *signals):
        return subprocess.run(["/bin/bash", "-ec", 'exec "$@"', "preflight", *self.cli_args(phase, *signals)],
                              capture_output=True, timeout=4)

    def assert_terminated(self, completed, number, stderr=b""):
        self.assertEqual(completed.returncode, -number, completed)
        self.assertEqual(completed.stderr, stderr)

    def test_real_signals_terminate_through_serialization_write_flush_and_exit(self):
        for phase in ("serialize", "constructed", "write", "flush", "exit", "partial", "handoff"):
            for number in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(phase=phase, signal=number.name):
                    completed = self.run_cli(phase, number.name)
                    self.assert_terminated(completed, number, b"latched\n" if phase == "handoff" else b"")
                    if phase == "partial":
                        self.assertEqual(completed.stdout, b'{"direct_child":')
                    if phase == "exit":
                        report = json.loads(completed.stdout)
                        self.assertEqual((report["result"], report["cleanup"]), ("passed", "verified"))

    def test_actual_shell_gate_uses_exit_status(self):
        # Redirect the test shell's own child-exit message. The real workflow
        # step uses exec and has no intermediary shell generating that line.
        command = 'if { /bin/bash -ec \'exec "$@"\' preflight "$@"; } 2>/dev/null; then printf "eligible\\n"; else exit "$?"; fi'
        for phase, number in (("normal", None), ("failed-cleanup", None), ("write", signal.SIGINT),
                              ("write", signal.SIGTERM), ("exit", signal.SIGINT), ("exit", signal.SIGTERM)):
            with self.subTest(phase=phase, signal=number):
                args = self.cli_args(phase, *([number.name] if number else []))
                result = subprocess.run(["/bin/bash", "-ec", command, "gate", *args], capture_output=True, timeout=4)
                if phase == "normal":
                    self.assertEqual(result.returncode, 0, result)
                    self.assertTrue(result.stdout.endswith(b"eligible\n"))
                    report = json.loads(result.stdout.splitlines()[0])
                    self.assertEqual((report["result"], report["cleanup"]), ("passed", "verified"))
                else:
                    self.assertNotEqual(result.returncode, 0, result)
                    self.assertNotIn(b"eligible", result.stdout)
                    if phase == "failed-cleanup":
                        self.assertEqual(json.loads(result.stdout)["cleanup"], "cleanup-timeout")
                self.assertEqual(result.stderr, b"")

    def test_signals_during_identity_and_cleanup_are_latched_until_cleanup(self):
        for phase, names in (("identity", ("SIGINT",)), ("identity", ("SIGTERM",)),
                             ("cleanup", ("SIGINT",)), ("cleanup", ("SIGTERM",)),
                             ("cleanup", ("SIGINT", "SIGINT")), ("cleanup", ("SIGTERM", "SIGTERM")),
                             ("cleanup", ("SIGINT", "SIGTERM"))):
            with self.subTest(phase=phase, signals=names):
                result = self.run_cli(phase, *names)
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(result.stderr, b"latched\n" * len(names))
                report = json.loads(result.stdout)
                self.assertEqual((report["result"], report["cleanup"]), ("interrupted", "unverified"))

    def test_unavailable_stdout_exits_nonzero_without_reflush(self):
        result = self.run_cli("closed")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b"", b""))
        result = subprocess.run(["/bin/bash", "-ec", 'exec 1>&-; exec "$@"', "preflight", *self.cli_args("normal")],
                                capture_output=True, timeout=4)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (1, b"", b""))
        reader, writer = os.pipe()
        os.close(reader)
        try:
            result = subprocess.run(self.cli_args("normal"), stdout=writer, stderr=subprocess.PIPE, timeout=4)
            self.assertEqual((result.returncode, result.stderr), (1, b""))
        finally:
            os.close(writer)

    def test_cleanup_failure_remains_authoritative_when_canceled(self):
        result = self.run_cli("failed-cleanup-cancel", "SIGTERM")
        self.assertEqual((result.returncode, result.stderr), (1, b"latched\n"))
        report = json.loads(result.stdout)
        self.assertEqual((report["result"], report["cleanup"]), ("cleanup-timeout", "cleanup-timeout"))

    def test_full_stdout_pipe_cancels_or_expires(self):
        for number in (signal.SIGINT, signal.SIGTERM, None):
            with self.subTest(signal=number.name if number else None):
                reader, writer = os.pipe()
                child = None
                try:
                    os.set_blocking(writer, False)
                    for size in (4096, 1):
                        while True:
                            try:
                                os.write(writer, b"x" * size)
                            except BlockingIOError:
                                break
                    os.set_blocking(writer, True)
                    child = subprocess.Popen(self.cli_args("blocked"), stdout=writer, stderr=subprocess.PIPE)
                    with selectors.DefaultSelector() as selector:
                        selector.register(child.stderr, selectors.EVENT_READ)
                        self.assertTrue(selector.select(2), "child did not reach final flush")
                    self.assertEqual(os.read(child.stderr.fileno(), 32), b"publishing\n")
                    self.assertIsNone(child.poll())
                    if number is not None:
                        child.send_signal(number)
                    _, stderr = child.communicate(timeout=3)
                    self.assertEqual((child.returncode, stderr), (-(number or signal.SIGALRM), b""))
                finally:
                    os.close(reader)
                    os.close(writer)
                    if child is not None and child.poll() is None:
                        child.kill()
                        child.wait(timeout=2)


SYSTEMEXIT_CLI_FIXTURE = r"""
import json, os, runpy, signal, subprocess, sys
from unittest.mock import patch

source, phase = sys.argv[1:]
probe = runpy.run_path(source)
namespace = probe["run_probe"].__globals__
real_waitpid = os.waitpid
original_stdout = sys.stdout


def waitpid(pid, options):
    if pid == -1:
        if phase == "timeout":
            return (0, 0)  # Model an adopted child still alive.
        if phase == "cleanup":
            raise SystemExit(0)
        if phase == "failure-report":
            raise OSError("private failure")
    return real_waitpid(pid, options)


def read_pipe(*args):
    if phase == "identity":
        def lookup(_):
            raise SystemExit(0)

        probe["ancestry"](12, (10, 100), 11, lookup)
    if phase in ("signal-int", "signal-term"):
        signal.raise_signal(signal.SIGINT if phase == "signal-int" else signal.SIGTERM)
        raise SystemExit(0)
    if phase == "keyboard":
        raise KeyboardInterrupt("private interruption")
    if phase == "ordinary":
        raise RuntimeError("private exception")
    if phase in ("pipe", "timeout"):
        raise SystemExit(0)
    return probe["read_pipe"](*args)


def decode_frame(*args):
    if phase in ("zero", "none", "nonzero", "text"):
        raise SystemExit({"zero": 0, "none": None, "nonzero": 7, "text": "private payload"}[phase])
    return probe["decode_frame"](*args)


worker = '''
import json, sys
_, _, child = map(int, sys.stdin.buffer.readline().split())
if sys.argv[1] == "direct":
    print(json.dumps(["direct-and-descendant", [[child+1, 110], [child, 105]]]))
else:
    print(json.dumps(["supervised", [[child+2, 111], [child+1, 110], [child, 105]]]))
'''


def run_fixture(command, interrupted):
    role = "direct" if command[-1] == "--parent" else "supervised"
    if phase in ("report", "flush", "partial"):
        label = "direct-and-descendant" if role == "direct" else "supervised"
        return probe["Outcome"](label, "observed", "verified")
    with patch.dict(namespace, status=lambda _: (b"S", 100, 1), WAIT_ALL=0,
                    read_pipe=read_pipe, decode_frame=decode_frame), \
            patch.object(os, "pidfd_open", side_effect=lambda _: os.open(os.devnull, os.O_RDONLY), create=True), \
            patch.object(signal, "pidfd_send_signal", create=True), patch.object(os, "waitpid", waitpid):
        return probe["run_probe"]([sys.executable, "-I", "-B", "-c", worker, role], interrupted)


class ReportStream:
    def write(self, text):
        if phase == "failure-report":
            report = json.loads(text)
            assert (report["result"], report["cleanup"]) == ("cleanup-failed", "cleanup-failed")
            os.write(2, b"cleanup-failure-before-report\n")
            raise SystemExit(0)
        if phase == "report":
            raise SystemExit(0)
        if phase == "partial":
            original_stdout.write(text[:16])
            original_stdout.flush()
            raise SystemExit(0)
        return original_stdout.write(text)

    def flush(self):
        original_stdout.flush()
        if phase == "flush":
            raise SystemExit(0)


# Exercise the real controller and CLI with portable subprocesses and only
# substitute the host-specific identity and pidfd inputs.
sys.platform = "linux"
sys.argv = [source]
sys.stdout = ReportStream()
namespace.update(enable_subreaper=lambda: None, run_probe=run_fixture)
probe["cli"]()
"""


class UnexpectedExitTests(unittest.TestCase):
    def run_gated(self, phase):
        command = 'if "$@"; then printf "eligible\\n"; else exit "$?"; fi'
        result = subprocess.run(["/bin/bash", "-ec", command, "gate", sys.executable, "-I", "-B", "-c",
                                 SYSTEMEXIT_CLI_FIXTURE, str(SCRIPT), phase], capture_output=True, timeout=6)
        expected_stderr = b"cleanup-failure-before-report\n" if phase == "failure-report" else b""
        self.assertEqual(result.stderr, expected_stderr)
        self.assertEqual(result.returncode, 1, (phase, result.returncode, result.stdout))
        self.assertNotIn(b"eligible", result.stdout)
        return result.stdout

    def test_system_exit_cannot_override_real_cleanup_timeout(self):
        report = json.loads(self.run_gated("timeout"))
        self.assertEqual((report["result"], report["cleanup"]), ("unexpected-exit", "cleanup-timeout"))

    def test_system_exit_codes_and_faults_during_active_probe_or_cleanup(self):
        cases = (("zero", "unexpected-exit", "unverified"), ("none", "unexpected-exit", "unverified"),
                 ("nonzero", "unexpected-exit", "unverified"), ("text", "unexpected-exit", "unverified"),
                 ("identity", "unexpected-exit", "unverified"), ("pipe", "unexpected-exit", "unverified"),
                 ("cleanup", "unexpected-exit", "unverified"), ("keyboard", "interrupted", "unverified"),
                 ("signal-int", "interrupted", "unverified"), ("signal-term", "interrupted", "unverified"))
        for phase, reason, cleanup in cases:
            with self.subTest(phase=phase):
                report = json.loads(self.run_gated(phase))
                self.assertEqual((report["result"], report["cleanup"]), (reason, cleanup))

    def test_reporting_fault_keeps_gate_closed_with_absent_partial_or_complete_output(self):
        for phase in ("ordinary", "report", "failure-report", "partial", "flush"):
            with self.subTest(phase=phase):
                output = self.run_gated(phase)
                if phase == "partial":
                    self.assertEqual(output, b'{"direct_child":')
                elif phase == "flush":
                    report = json.loads(output)
                    self.assertEqual((report["result"], report["cleanup"]), ("passed", "verified"))
                else:
                    self.assertEqual(output, b"")


if __name__ == "__main__":
    unittest.main()
