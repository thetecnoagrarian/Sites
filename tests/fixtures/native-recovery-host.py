"""Host-side checks for the disposable Linux recovery rehearsal."""
import argparse
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import tarfile
import time
from typing import NamedTuple
from unittest.mock import Mock, patch


def members(archive):
    seen = set()
    for member in archive.getmembers():
        parts = member.name.split("/")
        if (parts[0] != "uploads" or any(p in ("", ".", "..") for p in parts)
                or not (member.isfile() or member.isdir()) or member.name in seen):
            raise ValueError("Unsafe backup archive member")
        seen.add(member.name)
    root = archive.getmember("uploads")
    if not root.isdir():
        raise ValueError("Missing uploads directory")


def archive_check(file):
    # Read to EOF, including the gzip trailer, before trusting the member list.
    with gzip.open(file, "rb") as stream:
        while stream.read(1024 * 1024):
            pass
    with tarfile.open(file, "r:gz") as archive:
        members(archive)


DB_CATEGORIES = {"blog.db": "database", "blog.db-wal": "wal", "blog.db-shm": "shm", "blog.db-journal": "journal"}


def identity(info):
    return info.st_dev, info.st_ino


def publication_identities(volume, categorize=None):
    """Collect current inodes without traversing symlinks or other filesystems."""
    volume_stat = volume.stat()
    device = volume_stat.st_dev
    entries = {identity(volume_stat): categorize(Path(".")) if categorize else "volume-root"}

    def add(entry, category):
        info = entry.lstat()
        if (info.st_dev != device
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
            raise ValueError("Unexpected file type or mount in publication tree")
        inode = identity(info)
        value = categorize(entry.relative_to(volume)) if categorize else category
        prior = entries.setdefault(inode, value)
        if categorize and prior != value:
            entries[inode] = ("publication-other", None)

    def walk_error(error):
        raise error

    for name, category in DB_CATEGORIES.items():
        try:
            add(volume / name, category)
        except FileNotFoundError:
            if name == "blog.db":
                raise
    root = volume / "uploads"
    add(root, "uploads")
    for directory, subdirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        for name in (*subdirs, *files):
            add(Path(directory) / name, "uploads")
    return entries


def publication_category(relative):
    if relative.parts[:1] == ("uploads",):
        return "uploads"
    if len(relative.parts) == 1:
        return DB_CATEGORIES.get(relative.name)
    return None


def deleted_publication(fd, proc, info, volume, volume_id):
    # A deleted inode vanishes from the walk. Use its kernel-reported path only
    # on the volume's device and, for the container alias, verify the bind root.
    if info.st_dev != volume_id[0]:
        return None
    target = os.readlink(fd)
    if not target.endswith(" (deleted)"):
        return None
    deleted = Path(target.removesuffix(" (deleted)"))
    if deleted.is_relative_to(volume):
        return publication_category(deleted.relative_to(volume))
    alias = Path("/app/data")
    if deleted.is_relative_to(alias):
        category = publication_category(deleted.relative_to(alias))
        if category and identity((proc / "root/app/data").stat()) == volume_id:
            return category
    return None


PROC = Path("/proc")
EXIT_STATES = {b"Z", b"X", b"x"}
GONE = (FileNotFoundError, ProcessLookupError)


class CensusIncomplete(RuntimeError):
    """A live task or the procfs view could not be classified."""

    def __init__(self, message, *, events=None):
        super().__init__(message)
        self.events = events or {}
        self.observer = False


class CensusUnstable(CensusIncomplete):
    """Observed membership changed and a fresh sweep is required."""

    def __init__(self, message, category=None, *, events=None):
        super().__init__(message, events=events)
        self.category = category
        self.owner = None


class TaskState(NamedTuple):
    state: bytes
    threads: int
    started: int


def check_proc_mount(mountinfo):
    proc_mounts = []
    for line in mountinfo.splitlines():
        fields, fs = (part.split() for part in line.split(" - ", 1))
        mountpoint = Path(fields[4])
        if mountpoint == PROC:
            proc_mounts.append((fields[3], fs[0], set(fs[2].split(",") + fields[5].split(","))))
        elif (mountpoint.parts[:2] == ("/", "proc") and len(mountpoint.parts) > 2
              and (mountpoint.parts[2].isdecimal() or mountpoint.parts[2] in ("self", "thread-self"))):
            raise CensusIncomplete("A mount obscures procfs process entries")
    if len(proc_mounts) != 1:
        raise CensusIncomplete("Expected one host procfs mount at /proc")
    root, filesystem, options = proc_mounts[0]
    if root != "/" or filesystem != "proc" or any(
            option.startswith("subset=")
            or (option.startswith("hidepid=") and option not in ("hidepid=0", "hidepid=off"))
            for option in options):
        raise CensusIncomplete("Host procfs is restricted")


def require_host_procfs():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise CensusIncomplete("A privileged Linux host procfs view is required")
    check_proc_mount((PROC / "self/mountinfo").read_text())
    # Linux nsfs initial namespace inodes. Matching only PID 1 would also
    # accept the init process of an isolated PID namespace.
    for namespace, inode in (("pid", 0xEFFFFFFC), ("user", 0xEFFFFFFD)):
        own = (PROC / "self/ns" / namespace).stat()
        initial = (PROC / "1/ns" / namespace).stat()
        if own.st_ino != inode or identity(own) != identity(initial):
            raise CensusIncomplete(f"Initial Linux {namespace} namespace is required")
    status = (PROC / "self/status").read_text()
    capabilities = next(line.split()[1] for line in status.splitlines() if line.startswith("CapEff:"))
    if not int(capabilities, 16) & (1 << 19):  # CAP_SYS_PTRACE
        raise CensusIncomplete("CAP_SYS_PTRACE is required to inspect host descriptors")


def task_state(task):
    try:
        # proc_pid_stat(5) fields 3, 20, and 22. The comm field may contain
        # spaces, parentheses, and non-UTF-8 bytes.
        fields = (task / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        return TaskState(fields[0], int(fields[17]), int(fields[19]))
    except GONE:
        # The proc directory must also have disappeared. A missing stat file
        # in a still-visible task directory leaves the census incomplete.
        try:
            task.stat()
        except GONE:
            return None
        raise CensusIncomplete(f"Process state unavailable for {task}")
    except (OSError, ValueError, IndexError) as error:
        raise CensusIncomplete(f"Cannot read process state for {task}") from error


def same_task(task, before):
    after = task_state(task)
    if after is not None and before.started != after.started:
        event = "thread-identity-change" if task.parent.name == "task" else "pid-reuse"
        raise CensusIncomplete(f"Process identity changed while inspecting {task}", events={event: 1})
    return after


def live_leader(process, state):
    if state is None:
        return False
    if state.state in EXIT_STATES:
        if state.threads > 1:
            raise CensusIncomplete(f"Leader {process.name} exited with live sibling threads",
                                   events={"process-liveness-change": 1})
        return False
    return True


def list_live(directory, task, before, *, task_missing=None):
    try:
        return list(directory.iterdir())
    except OSError as error:
        if isinstance(error, GONE) and same_task(task, before) is None:
            if task_missing is not None:
                task_missing[0] = True
            return []
        raise CensusIncomplete(f"Cannot enumerate descriptors or tasks at {directory}") from error


def volume_relative(target, task, volume, volume_id):
    path = Path(target)
    alias = Path("/app/data")
    if path.is_relative_to(volume):
        relative = path.relative_to(volume)
    elif path.is_relative_to(alias) and identity((task / "root/app/data").stat()) == volume_id:
        relative = path.relative_to(alias)
    else:
        return None
    if ".." in relative.parts:
        raise CensusIncomplete("Invalid descriptor path in publication volume")
    return relative


def volume_entry(volume, volume_id, relative):
    # Walk from the known mount through directory FDs without following
    # symlinks or crossing filesystem devices.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(volume, flags)
    try:
        if identity(os.fstat(directory)) != volume_id:
            raise CensusIncomplete("Publication volume root changed")
        for name in relative.parts[:-1]:
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
            if os.fstat(directory).st_dev != volume_id[0]:
                raise CensusIncomplete("Descriptor path crossed a filesystem")
        return (os.stat(relative.name, dir_fd=directory, follow_symlinks=False)
                if relative.parts else os.fstat(directory))
    finally:
        os.close(directory)


def diagnostic_fdinfo(task, fd, inode):
    fields = dict(line.split(":", 1) for line in (task / "fdinfo" / fd.name).read_text().splitlines() if ":" in line)
    if "flags" not in fields:
        raise CensusIncomplete("Descriptor status is incomplete")
    if "ino" in fields and int(fields["ino"]) != inode[1]:
        raise CensusIncomplete("Descriptor inode changed during inspection")
    return int(fields["flags"], 8), fields.get("mnt_id")


def diagnostic_descriptor(fd, task, info, identities, volume, volume_id, categorize):
    inode = identity(info)
    if info.st_dev != volume_id[0]:
        return None
    target = os.readlink(fd)
    relative = volume_relative(target, task, volume, volume_id)
    deleted = info.st_nlink == 0
    if target.endswith(" (deleted)") and relative is not None:
        try:
            literal = volume_entry(volume, volume_id, relative)
        except FileNotFoundError:
            literal = None
        if literal is None or identity(literal) != inode:
            relative = volume_relative(target.removesuffix(" (deleted)"), task, volume, volume_id)
            deleted = True
        else:
            raise CensusIncomplete("Linked descriptor has an ambiguous deleted suffix")
    category = categorize(relative) if relative is not None else None
    if category is None:
        if inode not in identities:
            if identity(fd.stat()) != inode or os.readlink(fd) != target:
                raise CensusIncomplete("Descriptor changed before publication membership was ruled out")
            return None
        if not deleted and target.endswith(" (deleted)"):
            raise CensusIncomplete("Descriptor deletion cannot be verified outside the publication mount")
        category = ("publication-other", None)
    elif not deleted:
        entry = volume_entry(volume, volume_id, relative)
        if identity(entry) != inode or stat.S_IFMT(entry.st_mode) != stat.S_IFMT(info.st_mode):
            raise CensusIncomplete("Publication descriptor path identity changed", events={"relevant-descriptors": 1})
    flags, mount = diagnostic_fdinfo(task, fd, inode)
    confirmed = fd.stat()
    if (identity(confirmed) != inode or confirmed.st_nlink != info.st_nlink
            or stat.S_IFMT(confirmed.st_mode) != stat.S_IFMT(info.st_mode)
            or os.readlink(fd) != target or diagnostic_fdinfo(task, fd, inode) != (flags, mount)):
        raise CensusIncomplete("Descriptor changed during diagnostic inspection", events={"relevant-descriptors": 1})
    kind = descriptor_kind(info)
    if kind == "directory":
        category = (category[0], None)
    access = None if flags & os.O_PATH else flags & os.O_ACCMODE
    return (fd.name, inode, access), (category, kind, deleted)


def diagnostic_slot_exists(fd):
    try:
        fd.lstat()
    except GONE:
        return False
    except OSError:
        raise CensusIncomplete("Live descriptor metadata could not be classified") from None
    return True


def descriptor_slots(task, before, task_missing=None):
    slots = []
    for fd in list_live(task / "fd", task, before, task_missing=task_missing):
        if not fd.name.isdecimal():
            raise CensusIncomplete("Invalid descriptor number")
        if diagnostic_slot_exists(fd):
            slots.append(fd)
        else:
            # Listing our own FD directory can expose the short-lived FD used
            # by the iterator. Only retain entries still visible afterwards.
            if same_task(task, before) is None and task_missing is not None:
                task_missing[0] = True
    return sorted(slots, key=lambda fd: int(fd.name))


def task_descriptors(task, before, identities, volume, volume_id, categorize=None, leader_started=None, table=None,
                     *, capture_owner=False):
    found = {}
    task_missing = [False] if capture_owner else None
    slots = descriptor_slots(task, before, task_missing) if categorize else list_live(task / "fd", task, before)
    for fd in slots:
        try:
            info = fd.stat()
            if categorize:
                entry = diagnostic_descriptor(fd, task, info, identities, volume, volume_id, categorize)
                if entry is not None:
                    key, value = entry
                    found[key] = (*value, leader_started)
                continue
            inode = identity(info)
            category = identities.get(inode) or deleted_publication(fd, task, info, volume, volume_id)
            if category is None:
                continue
            flags_line = next(line for line in (task / "fdinfo" / fd.name)
                              .read_text().splitlines() if line.startswith("flags:"))
            flags = int(flags_line.split()[1], 8)
            access = None if flags & os.O_PATH else flags & os.O_ACCMODE
            found[(fd.name, inode, access)] = category
        except GONE as error:
            current = same_task(task, before)
            if current is None or (categorize and current.state in EXIT_STATES):
                if task_missing is not None:
                    task_missing[0] = True
                break
            if categorize:
                if not diagnostic_slot_exists(fd):
                    current = same_task(task, before)
                    if current is None and task_missing is not None:
                        task_missing[0] = True
                    if current is not None and diagnostic_slot_exists(fd):
                        raise CensusIncomplete("Descriptor number reappeared during inspection") from error
                    continue
            else:
                try:
                    fd.lstat()
                except GONE:
                    continue
            raise CensusIncomplete(f"Live descriptor {fd} could not be classified") from error
        except (OSError, ValueError, StopIteration) as error:
            raise CensusIncomplete(f"Live descriptor {fd} could not be classified") from error
    if categorize:
        after = same_task(task, before)
        if after is None or after.state in EXIT_STATES:
            raise CensusUnstable("Descriptor table membership changed", "task-membership")
        if descriptor_slots(task, after, task_missing) != slots:
            error = CensusUnstable("Descriptor table membership changed", "descriptor-table")
            if capture_owner and not task_missing[0] and leader_started is not None and task.parent.parent.name.isdecimal():
                # The sweep is already rejected. This optional final identity
                # probe can establish ownership but cannot change its outcome.
                try:
                    final = same_task(task, after)
                except (CensusIncomplete, OSError):
                    final = None
                if final is not None and final.state not in EXIT_STATES:
                    error.owner = (int(task.parent.parent.name), leader_started)
            raise error
        if table is not None:
            table[task.name] = (before.started, tuple(fd.name for fd in slots))
    return found


def group_descriptors(process, identities, volume, volume_id, categorize=None, tables=None, *, capture_owner=False):
    for _ in range(3):
        before = task_state(process)
        if not live_leader(process, before):
            return {}
        task_dir = process / "task"
        scanned = {}
        found = {}
        current_tables = {} if categorize else None
        for task in list_live(task_dir, process, before):
            state = task_state(task)
            if state is not None and state.state not in EXIT_STATES:
                entries = task_descriptors(task, state, identities, volume, volume_id,
                                           categorize, before.started, current_tables, capture_owner=capture_owner)
                if categorize and scanned and found != entries:
                    # Procfs alone does not establish whether these tasks
                    # share a table. Do not union conflicting observations.
                    raise CensusUnstable("Publication FD table differed between sibling tasks",
                                         "sibling-publication-descriptors", events={"relevant-descriptors": 1})
                found.update(entries)
                scanned[task.name] = state.started
            elif categorize and state is not None:
                current_tables[task.name] = (state.started, None)
            elif categorize:
                raise CensusUnstable("Task membership changed during descriptor census", "task-membership")
        after = same_task(process, before)
        if not live_leader(process, after):
            if categorize:
                event = "process-disappeared" if after is None else "process-liveness-change"
                raise CensusUnstable("Process exited during descriptor census", "host-process-membership",
                                     events={event: 1})
            return found
        current = list_live(task_dir, process, after)
        if len(current) != after.threads or not any(task.name == process.name for task in current):
            continue
        states = [(task.name, task_state(task)) for task in current]
        final = same_task(process, after)
        if not live_leader(process, final):
            if categorize:
                event = "process-disappeared" if final is None else "process-liveness-change"
                raise CensusUnstable("Process exited during descriptor census", "host-process-membership",
                                     events={event: 1})
            return found
        if (final.threads == len(current) and all(
                state is not None and (state.state in EXIT_STATES or scanned.get(name) == state.started)
                for name, state in states)):
            if categorize:
                observed = {name: (state.started, state.state in EXIT_STATES) for name, state in states}
                expected = {name: (started, slots is None) for name, (started, slots) in current_tables.items()}
                if observed != expected:
                    raise CensusUnstable("Task membership changed during descriptor census", "task-membership")
                if tables is not None:
                    tables.update(current_tables)
            return found
    raise CensusIncomplete(f"Thread visibility for process {process.name} did not stabilize",
                           events={"task-membership": 1})


def diagnostic_sweep(volume, volume_id, categorize, *, capture_owner=False):
    def processes():
        return sorted((p for p in PROC.iterdir() if p.name.isdecimal()), key=lambda p: int(p.name))

    before = processes()
    identities = publication_identities(volume, categorize)
    snapshot = {}
    for process in before:
        state = task_state(process)
        if state is None:
            raise CensusUnstable("Process membership changed during descriptor census", "host-process-membership",
                                 events={"process-disappeared": 1})
        live = live_leader(process, state)
        tables = {}
        try:
            found = group_descriptors(process, identities, volume, volume_id, categorize, tables,
                                      capture_owner=capture_owner) if live else {}
            final = same_task(process, state)
            if final is None or live_leader(process, final) != live:
                event = "process-disappeared" if final is None else "process-liveness-change"
                raise CensusUnstable("Process membership changed during descriptor census", "host-process-membership",
                                     events={event: 1})
        except CensusIncomplete as error:
            error.observer = process.name == str(os.getpid())
            raise
        snapshot[int(process.name)] = (state.started, live, tables, found)
    after = processes()
    if after != before:
        old, new = set(before), set(after)
        raise CensusUnstable("Process membership or publication volume changed", "host-process-membership",
                             events={"process-appeared": len(new - old), "process-disappeared": len(old - new)})
    if publication_identities(volume, categorize) != identities:
        raise CensusUnstable("Process membership or publication volume changed", "publication-volume")
    return identities, snapshot


def census_snapshot_changes(previous, observed, counts=None, owners=None):
    """Classify completed-sweep differences without reporting snapshot values."""
    old_volume, old_hosts = previous
    new_volume, new_hosts = observed
    changes = set()

    def note(category):
        changes.add(category)
        if counts is not None:
            counts[category] = min(9999, counts.get(category, 0) + 1)

    if old_volume != new_volume:
        note("publication-volume")
    if old_hosts.keys() != new_hosts.keys():
        note("host-process-membership")
    for pid in old_hosts.keys() | new_hosts.keys():
        old = old_hosts.get(pid)
        new = new_hosts.get(pid)
        if old == new:
            continue
        old_found = old[3] if old else {}
        new_found = new[3] if new else {}
        if pid == os.getpid():
            note("observer-process")
        elif not old_found and not new_found:
            note("host-process-without-observed-publication-handles")
        if bool(old_found) != bool(new_found):
            note("relevant-holder-membership")
        elif old_found != new_found:
            note("relevant-descriptors")
        if counts is not None:
            if old is None:
                note("process-appeared")
            elif new is None:
                note("process-disappeared")
        if old is None or new is None:
            continue
        if old[:2] != new[:2]:
            note("process-identity-or-liveness")
            if counts is not None:
                if old[0] != new[0]:
                    note("pid-reuse")
                elif old[1] != new[1]:
                    note("process-liveness-change")
        old_tasks, new_tasks = old[2], new[2]
        if old_tasks.keys() != new_tasks.keys():
            note("task-membership")
        for task in old_tasks.keys() & new_tasks.keys():
            old_started, old_slots = old_tasks[task]
            new_started, new_slots = new_tasks[task]
            if old_started != new_started or (old_slots is None) != (new_slots is None):
                note("task-membership")
            if old_slots != new_slots:
                note("descriptor-table")
                if owners is not None:
                    stable = old[:2] == new[:2] and old_started == new_started and None not in (old_slots, new_slots)
                    key = (pid, old[0]) if stable else (pid, None)
                    owners[key] = owners.get(key, 0) + 1
    return sorted(changes)


def census_attempt_details(error):
    counts = {category: min(9999, count) for category, count in error.events.items() if count}
    if error.observer:
        counts["observer-process"] = 1
    if isinstance(error, CensusUnstable):
        counts[error.category or "unclassified-instability"] = 1
    return {"phase": "within-sweep", "counts": counts}


def primary_database_identity(volume):
    try:
        primary = (volume / "blog.db").lstat()
    except OSError:
        raise CensusIncomplete("Primary database identity unavailable") from None
    if not stat.S_ISREG(primary.st_mode):
        raise CensusIncomplete("Primary database is not a regular file")
    return identity(primary)


def census_groups(volume, categorize=None, *, deadline=None, sweep_diagnostics=None, experiment=False,
                  owner_attempts=None, bind_primary=False):
    require_host_procfs()
    volume = volume.resolve(strict=True)
    volume_id = identity(volume.stat())
    if categorize:
        previous = None
        owner_options = {"capture_owner": True} if owner_attempts is not None else {}
        for _ in range(4):
            if deadline is not None:
                remaining_time(deadline, "observation-timeout")
            try:
                observed = diagnostic_sweep(volume, volume_id, categorize, **owner_options)
            except CensusUnstable as error:
                if deadline is not None:
                    remaining_time(deadline, "observation-timeout")
                if sweep_diagnostics is not None:
                    categories = [error.category or "unclassified-instability"]
                    if error.observer:
                        categories.append("observer-process")
                    attempt = {"interrupted": categories}
                    if experiment:
                        attempt.update(census_attempt_details(error))
                    if owner_attempts is not None and error.category == "descriptor-table":
                        owner_attempts[len(sweep_diagnostics)] = {error.owner or (0, None): 1}
                    sweep_diagnostics.append(attempt)
                previous = None
                continue
            except CensusIncomplete as error:
                if sweep_diagnostics is not None:
                    attempt = {"incomplete": True}
                    if experiment:
                        attempt.update(census_attempt_details(error))
                    sweep_diagnostics.append(attempt)
                raise
            if deadline is not None:
                remaining_time(deadline, "observation-timeout")
            if observed == previous:
                if experiment and sweep_diagnostics is not None:
                    sweep_diagnostics.append({"matched": True, "phase": "between-sweeps"})
                for pid, (_, _, _, found) in observed[1].items():
                    yield pid, found
                return
            if sweep_diagnostics is not None:
                if previous is None:
                    sweep_diagnostics.append({"baseline": True})
                elif experiment:
                    counts = {}
                    owners = {} if owner_attempts is not None else None
                    mismatch = census_snapshot_changes(previous, observed, counts, owners)
                    if owners:
                        owner_attempts[len(sweep_diagnostics)] = owners
                    sweep_diagnostics.append({"mismatch": mismatch, "phase": "between-sweeps", "counts": counts})
                else:
                    sweep_diagnostics.append({"mismatch": census_snapshot_changes(previous, observed)})
            previous = observed
        raise CensusUnstable("Descriptor census did not stabilize")
    primary = primary_database_identity(volume) if bind_primary else None
    identities = publication_identities(volume, categorize)
    if bind_primary and identities.get(primary) != "database":
        raise CensusIncomplete("Primary database identity differs from the publication inventory")
    for process in PROC.iterdir():
        if process.name.isdecimal():
            # Most threads share an fd table. Count the same descriptor
            # identity only once per group, while inspecting each live task.
            found = group_descriptors(process, identities, volume, volume_id, categorize)
            if bind_primary:
                # Keep deleted database descriptors visible without treating them as the current primary.
                found = {key: "stale-database" if category == "database" and key[1] != primary else category
                         for key, category in found.items()}
            yield int(process.name), found
    if bind_primary and primary_database_identity(volume) != primary:
        raise CensusIncomplete("Primary database identity changed during the census")


def census(volume, *, detailed=False, bind_primary=False):
    holders = [(pid, access, category) for pid, found in census_groups(volume, bind_primary=bind_primary)
               for (_, _, access), category in found.items()]
    holders.sort(key=lambda handle: (handle[0], -1 if handle[1] is None else handle[1], handle[2]))
    return holders if detailed else [(pid, access) for pid, access, _ in holders]


class DiagnosticError(RuntimeError):
    """Fixed, safe reason for an unavailable lifetime observation."""


MILESTONES = ("article-receipt", "hero-redirect", "hero-receipt")
IDLE_SECONDS = (0, 0.25, 1, 3, 10)
IDLE_STAGES = ("idle-0", "idle-250ms", "idle-1s", "idle-3s", "idle-10s")
STAGES = ("startup", *MILESTONES, "publication-complete", *IDLE_STAGES, "after-stop", "after-removal")
STOP_STAGES = {"after-stop", "after-removal"}
DIAGNOSTIC_ROWS = 32
DIAGNOSTIC_BYTES = 16384
LIFETIME_FAILURE_BYTES = 4096
LIFETIME_CENSUS_FAILURES = {2: "incomplete-procfs", 3: "unstable-descriptor-census"}
LIVE_OWNER_STAGES = {"hero-redirect", "hero-receipt"}
OWNER_STAGES = LIVE_OWNER_STAGES | {"after-removal"}
OWNER_LIMIT = 5
OWNER_ROLES = {"ffg", "scanner-supervisor", "docker", "runner-host", "unknown"}
DOCKER_GROUPS = ("/system.slice/docker.service", "/system.slice/containerd.service")
CGROUP_ROOT = Path("/sys/fs/cgroup")
SCAN_TIMEOUT = 5
FIXTURE_TIMEOUT = 180
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
OPAQUE_ID = re.compile(r"[0-9a-f]{32}")
ACCESS = {None: "path-only", os.O_RDONLY: "read-only", os.O_WRONLY: "write-only", os.O_RDWR: "read-write"}
CATEGORIES = {*DB_CATEGORIES.values(), "volume-root", "hero", "gallery", "post-media", "temporary-upload",
              "other-uploads", "publication-other"}
HERO_ROLES = {"current-hero.webp": "display-derivative", "current-hero-og.webp": "social-derivative"}


def descriptor_kind(info):
    if stat.S_ISREG(info.st_mode):
        return "file"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    raise CensusIncomplete("Unrecognized publication descriptor type")


def diagnostic_category(relative, gallery):
    parts = relative.parts
    category = publication_category(relative)
    if not parts:
        return "volume-root", None
    if category != "uploads":
        return (category, None) if category else None
    if parts[:3] == ("uploads", ".media", "hero") or parts[:2] == ("uploads", "hero"):
        return "hero", HERO_ROLES.get(relative.name)
    if parts[:3] == ("uploads", ".media", "post"):
        # Gallery and highlight derivatives share the post store. The fixture
        # supplies fingerprints of only the gallery members it just published.
        gallery_member = len(parts) > 3 and hashlib.sha256(os.fsencode(parts[3])).hexdigest() in gallery
        return ("gallery" if gallery_member else "post-media"), None
    return ("temporary-upload" if parts[:2] == ("uploads", "temp") else "other-uploads"), None


def opaque_id(salt, *parts):
    return hashlib.blake2b(repr(parts).encode("ascii"), key=salt, digest_size=16).hexdigest()


def valid_opaque_id(value):
    return isinstance(value, str) and OPAQUE_ID.fullmatch(value) is not None


def owner_read(path, limit=4096):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("owner metadata exceeded its bound")
    return data


def owner_process(pid):
    fields = owner_read(PROC / str(pid) / "stat").rsplit(b") ", 1)[1].split()
    if fields[0] in EXIT_STATES:
        raise ValueError("owner exited")
    return (pid, int(fields[19])), int(fields[1])


def owner_group(process):
    data = owner_read(process / "cgroup")
    if data.startswith(b"0::/") and data.count(b"\n") == 1 and data.endswith(b"\n"):
        return data[3:-1].decode("ascii")
    raise ValueError("unrecognized cgroup evidence")


def owner_evidence(request, salt, deadline):
    """Read only bounded identity evidence outside the strict sweep."""
    limit = min(deadline, clock() + 0.08)
    evidence = {}
    unavailable = (OSError, ValueError, IndexError)

    def note(key, role, proof):
        evidence.setdefault(key, set()).add((role, proof))

    try:
        scanner, parent = owner_process(os.getpid())
        note(scanner, "scanner-supervisor", scanner)
        chain = [scanner]
        for _ in range(16):
            if parent <= 0 or clock() >= limit:
                break
            ancestor, parent = owner_process(parent)
            if ancestor[1] > chain[-1][1] or ancestor in chain:
                break
            chain.append(ancestor)
        controller_pid, controller_start, shell_pid = request["attribution"]
        controller = (controller_pid, controller_start)
        shell = next((key for key in chain if key[0] == shell_pid), None)
        if controller in chain and shell and 0 < chain.index(controller) < chain.index(shell):
            boundary = chain.index(shell)
            for index, key in enumerate(chain[1:], start=1):
                role = "scanner-supervisor" if index < boundary else "runner-host"
                note(key, role, tuple(chain[1:index + 1]))
    except unavailable:
        pass

    groups = [(path, "docker", None) for path in DOCKER_GROUPS]
    if request["request"]["stage"] in LIVE_OWNER_STAGES:
        try:
            app, _ = owner_process(request["pid"])
            path = owner_group(PROC / str(app[0]))
            if (opaque_id(salt, *app) == request["application"]
                    and re.fullmatch(r"/(?:system\.slice/docker-[0-9a-f]{64}\.scope|docker/[0-9a-f]{64})", path)):
                groups.insert(0, (path, "ffg", app))
        except unavailable:
            pass
    for path, role, app in groups:
        if clock() >= limit:
            break
        directory = CGROUP_ROOT / path.lstrip("/")
        try:
            group = identity(directory.stat())
            members = owner_read(directory / "cgroup.procs").splitlines()
            if len(members) > 64 or len(set(members)) != len(members):
                continue
            verified = []
            for member in members:
                if clock() >= limit:
                    break
                try:
                    pid = int(member)
                    before = owner_process(pid)
                    if owner_group(PROC / str(pid)) == path and owner_process(pid) == before:
                        verified.append(before[0])
                except unavailable:
                    continue
            if identity(directory.stat()) == group and (app is None or app in verified):
                for key in verified:
                    note(key, role, (group, app))
        except unavailable:
            continue
    return evidence


def owner_report(attempts, owner_attempts, before, after, salt):
    for index, owners in owner_attempts.items():
        rows = []
        role_totals = {}
        for key, changes in owners.items():
            stable = before.get(key)
            role = next(iter(stable))[0] if stable and len(stable) == 1 and stable == after.get(key) else "unknown"
            groups, task_changes = role_totals.get(role, (0, 0))
            role_totals[role] = [groups + 1, task_changes + changes]
            rows.append([opaque_id(salt, "owner", *key) if key[1] is not None else None, role, changes])
        rows.sort(key=lambda row: (row[1] == "unknown", row[1], row[0] or "", row[2]))
        displayed = rows[:OWNER_LIMIT]
        attempts[index]["owners"] = {"rows": displayed, "omitted": sum(row[2] for row in rows[OWNER_LIMIT:]),
                                     "role_totals": dict(sorted(role_totals.items()))}


def lifetime_rows(groups, salt):
    rows = []
    total = 0
    for pid, found in groups:
        for (fd, inode, access), ((category, role), kind, deleted, started) in found.items():
            if access not in ACCESS:
                raise CensusIncomplete("Unrecognized publication descriptor access mode")
            total += 1
            if len(rows) < DIAGNOSTIC_ROWS:
                rows.append({"pid": pid, "process": opaque_id(salt, pid, started),
                             "descriptor": opaque_id(salt, pid, started, fd, inode, access),
                             "category": category, "role": role, "kind": kind, "access": ACCESS[access], "deleted": deleted})
    rows.sort(key=lambda row: (row["pid"], row["descriptor"]))
    return {"total": total, "omitted": total - len(rows), "rows": rows}


def check_gallery(gallery):
    if (not isinstance(gallery, list) or len(gallery) != 65
            or any(not isinstance(item, str) or not FINGERPRINT.fullmatch(item) for item in gallery)
            or len(set(gallery)) != len(gallery)):
        raise DiagnosticError("invalid-gallery-membership")
    return gallery


def require_marker(payload, run, seq, stage):
    marker = decode_report(payload, "invalid-milestone")
    fields = {"run", "seq", "stage", "nonce"}
    expected = fields | {"gallery"} if stage == MILESTONES[0] else fields
    if (not isinstance(marker, dict) or marker.keys() != expected or marker["run"] != run
            or type(marker["seq"]) is not int or marker["seq"] != seq or marker["stage"] != stage
            or not valid_opaque_id(marker["nonce"])):
        raise DiagnosticError("invalid-milestone")
    ack = {key: marker[key] for key in ("run", "seq", "stage", "nonce")}
    gallery = check_gallery(marker["gallery"]) if "gallery" in marker else None
    return ack, gallery


def decode_report(payload, reason="invalid-observation-report"):
    def unique_keys(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return fields

    def invalid_constant(_):
        raise ValueError("Invalid JSON constant")

    if len(payload) <= DIAGNOSTIC_BYTES:
        try:
            return json.loads(payload, object_pairs_hook=unique_keys, parse_constant=invalid_constant)
        except (ValueError, RecursionError):
            pass
    raise DiagnosticError(reason)


def read_rows(rows):
    fields = {"pid", "process", "descriptor", "category", "role", "kind", "access", "deleted"}
    if not isinstance(rows, list) or len(rows) > DIAGNOSTIC_ROWS:
        raise DiagnosticError("invalid-observation-report")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != fields
                or type(row["pid"]) is not int or not 0 < row["pid"] < 2**31
                or not all(valid_opaque_id(row[key]) for key in ("process", "descriptor"))
                or not isinstance(row["category"], str) or row["category"] not in CATEGORIES
                or (row["role"] is not None and (
                    row["category"] != "hero" or row["kind"] != "file" or row["role"] not in tuple(HERO_ROLES.values())))
                or row["kind"] not in ("file", "directory") or row["access"] not in tuple(ACCESS.values())
                or type(row["deleted"]) is not bool or row["descriptor"] in seen):
            raise DiagnosticError("invalid-observation-report")
        seen.add(row["descriptor"])
    return rows


def clock_ns():
    # Use the same host epoch in the controller and its scanner subprocess.
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def clock():
    return clock_ns() / 1e9


def remaining_time(deadline, reason):
    remaining = deadline - clock()
    if remaining <= 0:
        raise DiagnosticError(reason)
    return remaining


def write_line(stream, payload, deadline, timeout):
    if len(payload) + 1 > DIAGNOSTIC_BYTES:
        raise DiagnosticError("observation-output-limit")
    fd = stream.fileno()
    pending = memoryview(payload + b"\n")
    was_blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        # SelectSelector also supports regular-file output in local tests.
        with selectors.SelectSelector() as selector:
            selector.register(fd, selectors.EVENT_WRITE)
            while pending:
                if not selector.select(remaining_time(deadline, timeout)):
                    raise DiagnosticError(timeout)
                remaining_time(deadline, timeout)
                try:
                    pending = pending[os.write(fd, pending):]
                except BlockingIOError:
                    continue
        remaining_time(deadline, timeout)
    finally:
        os.set_blocking(fd, was_blocking)


def lifetime_error(reason):
    try:
        write_line(sys.stderr, f"FFG lifetime observation failed: {reason}".encode("ascii"),
                   clock() + 0.25, "diagnostic-error-delivery-timeout")
    except (DiagnosticError, OSError, ValueError, AttributeError):
        pass


@contextmanager
def bounded_child(command, *, stdin, stderr=subprocess.DEVNULL):
    # Avoid Popen.__exit__, which calls wait() without a timeout. An owned
    # process group also allows pipe-holding descendants to be terminated.
    child = subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=stderr,
                             bufsize=0, start_new_session=True)
    primary_failed = False
    try:
        yield child
    except BaseException:
        primary_failed = True
        raise
    finally:
        try:
            try:
                if child.returncode is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        child.kill()
            finally:
                for stream in (child.stdin, child.stdout):
                    if stream is not None:
                        stream.close()
                child.wait(timeout=1)
        except Exception as error:
            if not primary_failed and isinstance(error, DiagnosticError):
                raise
            reason = ("diagnostic-child-cleanup-timeout" if isinstance(error, subprocess.TimeoutExpired)
                      else "diagnostic-child-cleanup-failed")
            if not primary_failed:
                raise DiagnosticError(reason) from error
            lifetime_error(f"secondary cleanup failure: {reason}")


def bounded_line(stream, deadline, timeout, invalid):
    # Both children send one message at a time. Reject oversized or surplus
    # bytes while reading and never copy child output to the logs.
    pending = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while True:
            if not selector.select(remaining_time(deadline, timeout)):
                raise DiagnosticError(timeout)
            chunk = os.read(stream.fileno(), DIAGNOSTIC_BYTES + 1 - len(pending))
            if not chunk:
                if pending:
                    raise DiagnosticError(invalid)
                return None
            pending.extend(chunk)
            if len(pending) > DIAGNOSTIC_BYTES or b"\n" in pending[:-1]:
                raise DiagnosticError(invalid)
            if pending.endswith(b"\n"):
                return bytes(pending[:-1])


def lifetime_publish(container, run, sample):
    command = ["docker", "exec", "-i", container, "node", "/recovery.mjs", "publish", "ffg", "--observe-lifetime", run]
    exchange_milestones(command, run, sample, FIXTURE_TIMEOUT)


def wait_child(child, deadline, reason):
    try:
        return child.wait(timeout=remaining_time(deadline, reason))
    except subprocess.TimeoutExpired as error:
        raise DiagnosticError(reason) from error


def exchange_milestones(command, run, sample, seconds):
    deadline = clock() + seconds
    timeout = "milestone-timeout"
    with bounded_child(command, stdin=subprocess.PIPE) as child:
        nonces = set()
        for seq, stage in enumerate(MILESTONES, start=1):
            line = bounded_line(child.stdout, deadline, timeout, "invalid-milestone")
            if line is None:
                reason = "publication-fixture-failed" if wait_child(child, deadline, timeout) else "missing-milestone"
                raise DiagnosticError(reason)
            ack, gallery = require_marker(line, run, seq, stage)
            if ack["nonce"] in nonces:
                raise DiagnosticError("duplicate-milestone-nonce")
            nonces.add(ack["nonce"])
            sample(stage, gallery=gallery, deadline=deadline)
            remaining_time(deadline, timeout)
            try:
                write_line(child.stdin, json.dumps(ack, separators=(",", ":")).encode("ascii"), deadline, timeout)
            except BrokenPipeError as error:
                reason = "publication-fixture-failed" if wait_child(child, deadline, timeout) else "ack-channel-closed"
                raise DiagnosticError(reason) from error
        child.stdin.close()
        if bounded_line(child.stdout, deadline, timeout, "invalid-milestone") is not None:
            raise DiagnosticError("unexpected-milestone")
        if wait_child(child, deadline, timeout):
            raise DiagnosticError("publication-fixture-failed")


def require_shutdown_rows(total):
    if total:
        raise DiagnosticError("surviving-publication-descriptors")


def observation_request(run, stage, deadline):
    return {"run": run, "seq": STAGES.index(stage) + 1, "stage": stage, "nonce": secrets.token_hex(16),
            "requested_ns": clock_ns(), "deadline_ns": int(deadline * 1e9)}


def valid_observation_request(request):
    return (isinstance(request, dict) and request.keys() == {"run", "seq", "stage", "nonce", "requested_ns", "deadline_ns"}
            and valid_opaque_id(request["run"]) and valid_opaque_id(request["nonce"])
            and request["stage"] in STAGES and type(request["seq"]) is int
            and request["seq"] == STAGES.index(request["stage"]) + 1
            and type(request["requested_ns"]) is int and type(request["deadline_ns"]) is int
            and 0 <= request["requested_ns"] < request["deadline_ns"])


def read_scan(payload, expected):
    report = decode_report(payload)
    if (not isinstance(report, dict)
            or report.keys() != {"request", "start", "end", "application", "total", "omitted", "rows"}
            or not valid_observation_request(report["request"])
            or type(report["start"]) is not int or type(report["end"]) is not int
            or type(report["total"]) is not int or type(report["omitted"]) is not int
            or not 0 <= report["omitted"] <= report["total"]
            or (report["application"] is not None and not valid_opaque_id(report["application"]))):
        raise DiagnosticError("invalid-observation-report")
    if report["request"] != expected:
        raise DiagnosticError("observation-request-mismatch")
    now = clock_ns()
    if now >= expected["deadline_ns"] or report["end"] >= expected["deadline_ns"]:
        raise DiagnosticError("observation-timeout")
    if not expected["requested_ns"] <= report["start"] <= report["end"] <= now:
        raise DiagnosticError("invalid-observation-timing")
    rows = read_rows(report["rows"])
    if len(rows) != min(DIAGNOSTIC_ROWS, report["total"]) or len(rows) + report["omitted"] != report["total"]:
        raise DiagnosticError("invalid-observation-report")
    return report


def observation_report(stage, scan, state, idle, *, redact_pid=False):
    started, ended, rows = scan["start"], scan["end"], scan["rows"]
    elapsed = round((started - state["start"]) / 1e6, 3)
    for row in rows:
        observed = {"stage": stage, "elapsed_ms": elapsed}
        first = state["history"].setdefault(row["descriptor"], observed)
        app_holder = row["pid"] == state["pid"] and row["process"] == state["application"]
        row.update(first=first, last=observed, observed_again=first != observed,
                   holder="application" if app_holder else "unexpected")
        if redact_pid:
            del row["pid"]
    report = {"site": "ffg", "stage": stage, "elapsed_ms": elapsed,
              "scan_ms": round((ended - started) / 1e6, 3), "total": scan["total"], "omitted": scan["omitted"],
              "complete": scan["omitted"] == 0, "rows": rows}
    if idle:
        report.update(idle_target_ms=idle[0], idle_elapsed_ms=round((started - idle[1]) / 1e6, 3))
    encoded = json.dumps(report, separators=(",", ":"))
    if len(encoded) > DIAGNOSTIC_BYTES:
        raise DiagnosticError("observation-output-limit")
    return encoded


def write_lifetime_failure(report, deadline):
    # One nonblocking write. Failure diagnostics never wait for a reader or
    # get a fresh time budget. A partial frame is unusable by the controller.
    try:
        payload = json.dumps(report, separators=(",", ":")).encode("ascii") + b"\n"
        if len(payload) > LIFETIME_FAILURE_BYTES:
            return
        fd = sys.stderr.fileno()
        blocking = os.get_blocking(fd)
        os.set_blocking(fd, False)
        try:
            if clock() < deadline:
                os.write(fd, payload)
        finally:
            os.set_blocking(fd, blocking)
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def valid_lifetime_failure_attempts(attempts, reason):
    """Validate evidence against the categorized sweep loop in census_groups()."""
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= 4:
        return False
    has_baseline = False
    for index, attempt in enumerate(attempts):
        if not isinstance(attempt, dict):
            return False
        core = {key: value for key, value in attempt.items() if key != "owners"}
        if not valid_census_attempt(core) or ("owners" in attempt and not valid_owner_report(attempt)):
            return False
        if "incomplete" in attempt:
            return reason == LIFETIME_CENSUS_FAILURES[2] and index == len(attempts) - 1
        if "matched" in attempt:
            return reason == "stable-descriptor-census" and has_baseline and index == len(attempts) - 1
        if "interrupted" in attempt:
            has_baseline = False
        else:
            # A complete sweep records a baseline without a predecessor, or a
            # mismatch with one. Either becomes the next comparison baseline.
            if ("mismatch" in attempt) != has_baseline:
                return False
            has_baseline = True
    return reason == LIFETIME_CENSUS_FAILURES[3] and len(attempts) == 4


def valid_owner_report(attempt):
    report = attempt["owners"]
    total = attempt.get("counts", {}).get("descriptor-table", 0)
    if (not total or not ({"mismatch", "interrupted"} & attempt.keys())
            or not isinstance(report, dict) or report.keys() != {"rows", "omitted", "role_totals"}
            or not isinstance(report["rows"], list) or not 1 <= len(report["rows"]) <= OWNER_LIMIT
            or type(report["omitted"]) is not int or not 0 <= report["omitted"] <= sys.maxsize):
        return False
    totals = report["role_totals"]
    if (not isinstance(totals, dict) or not totals.keys() <= OWNER_ROLES or not totals
            or any(not isinstance(pair, list) or len(pair) != 2 or any(type(n) is not int for n in pair)
                   or not 1 <= pair[0] <= pair[1] <= sys.maxsize for pair in totals.values())):
        return False
    seen = set()
    visible = {role: [0, 0] for role in totals}
    for row in report["rows"]:
        if not isinstance(row, list) or len(row) != 3:
            return False
        token, role, count = row
        if (not isinstance(role, str) or role not in totals or type(count) is not int
                or not 1 <= count <= totals[role][1] or (token is None and role != "unknown")
                or (token is not None and (not valid_opaque_id(token) or token in seen))):
            return False
        seen.add(token)
        visible[role][0] += 1
        visible[role][1] += count
    task_total = sum(pair[1] for pair in totals.values())
    groups_total = sum(pair[0] for pair in totals.values())
    return (min(task_total, 9999) == total and report["omitted"] == task_total - sum(pair[1] for pair in visible.values())
            and len(report["rows"]) == min(OWNER_LIMIT, groups_total)
            and visible.get("unknown", [0])[0] == max(0, len(report["rows"]) - sum(
                pair[0] for role, pair in totals.items() if role != "unknown"))
            and all(0 <= totals[role][0] - groups <= totals[role][1] - changes
                    and (groups != totals[role][0] or changes == totals[role][1])
                    for role, (groups, changes) in visible.items()))


def read_lifetime_failure(fd, binding, reason, deadline, *, attribution=False):
    if clock() >= deadline:
        return None
    try:
        os.set_blocking(fd, False)
        raw = os.read(fd, LIFETIME_FAILURE_BYTES + 1)
        if (not raw.endswith(b"\n") or len(raw) > LIFETIME_FAILURE_BYTES
                or b"\n" in raw[:-1] or os.read(fd, 1)):
            return None
        report = decode_report(raw)
        if (isinstance(report, dict) and report.keys() == {"request", "failure", "attempts"}
                and valid_observation_request(report["request"]) and report["request"] == binding
                and report["failure"] == reason and valid_lifetime_failure_attempts(report["attempts"], reason)
                and (attribution or all("owners" not in attempt for attempt in report["attempts"]))
                and clock() < deadline):
            return report["attempts"]
    except (DiagnosticError, OSError, ValueError, AttributeError):
        pass
    return None


def close_lifetime_failure_fd(fd):
    if fd is not None:
        try:
            os.close(fd)
            return True
        except OSError:
            pass
    return False


def run_lifetime_scan(volume, request, deadline, *, stable_report=None):
    timeout = "observation-timeout"
    budget = min(SCAN_TIMEOUT, remaining_time(deadline, timeout))
    command = ["sudo", "-n", "timeout", "--foreground", "-k", "1s", f"{budget:.9f}s", "python3",
               __file__, "lifetime-scan", str(volume)]
    # The request is bounded synthetic metadata. A regular input file avoids
    # a blocking pipe write while the scanner is starting under sudo.
    with tempfile.TemporaryFile() as source:
        source.write(request)
        source.seek(0)
        # Allocate a fresh, optional failure channel before launching the scan.
        # If allocation fails, the scanner still runs with its usual status.
        try:
            reader, writer = os.pipe()
        except OSError:
            reader = writer = None
        binding = None
        attempts = None
        attribution = False
        try:
            with bounded_child(command, stdin=source, stderr=writer if writer is not None else subprocess.DEVNULL) as child:
                ready = close_lifetime_failure_fd(writer)
                writer = None
                line = bounded_line(child.stdout, deadline, timeout, "invalid-observation-report")
                if line is not None and bounded_line(child.stdout, deadline, timeout, "invalid-observation-report") is not None:
                    raise DiagnosticError("invalid-observation-report")
                status = wait_child(child, deadline, timeout)
                if status in LIFETIME_CENSUS_FAILURES or status == 0:
                    try:
                        actual_request = decode_report(request)
                    except DiagnosticError:
                        actual_request = None
                    if isinstance(actual_request, dict):
                        binding = actual_request.get("request")
                        attribution = "attribution" in actual_request
                        if ready and (status or attribution):
                            reason = LIFETIME_CENSUS_FAILURES.get(status, "stable-descriptor-census")
                            attempts = read_lifetime_failure(reader, binding, reason, deadline, attribution=attribution)
        finally:
            close_lifetime_failure_fd(writer)
            if not close_lifetime_failure_fd(reader):
                attempts = None
        if status in LIFETIME_CENSUS_FAILURES:
            reason = LIFETIME_CENSUS_FAILURES[status]
            if valid_observation_request(binding):
                report = {"stage": binding["stage"], "failure": reason}
                if attempts is None:
                    report["diagnostics"] = "unavailable"
                else:
                    report["attempts"] = attempts
                write_lifetime_failure(report, deadline)
            raise DiagnosticError(reason)
        if status:
            reason = {4: "application-identity-unverified", 124: timeout, 137: timeout}.get(status, "classification-failed")
            raise DiagnosticError(reason)
        if line is None:
            raise DiagnosticError("invalid-observation-report")
        if stable_report is not None and attribution and valid_observation_request(binding):
            stable_report.update(stage=binding["stage"], result="stable-descriptor-census")
            stable_report.update({"diagnostics": "unavailable"} if attempts is None else {"attempts": attempts})
        return line


def lifetime_command(action, state_file, volume=None, argument=None):
    if action == "init":
        if not re.fullmatch(r"[1-9][0-9]{0,9}", argument) or int(argument) >= 2**31:
            raise DiagnosticError("invalid-application-pid")
        with state_file.open("x") as stream:
            json.dump({"salt": secrets.token_hex(32), "run": secrets.token_hex(16), "start": clock_ns(),
                       "pid": int(argument), "application": None,
                       "gallery": [], "history": {}}, stream)
        return
    state = json.loads(state_file.read_text())
    experiment_shell = os.environ.get("RECOVERY_ATTRIBUTION_SHELL", "")
    experiment = re.fullmatch(r"[1-9][0-9]{0,9}", experiment_shell) is not None

    def sample(stage, *, gallery=None, idle=None, deadline=None):
        assert stage in STAGES
        if gallery is not None:
            state["gallery"] = gallery
        try:
            scan_deadline = clock() + SCAN_TIMEOUT + 3
            if deadline is not None:
                scan_deadline = min(deadline, scan_deadline)
            remaining_time(scan_deadline, "observation-timeout")
            expected = observation_request(state["run"], stage, scan_deadline)
            request = {key: state[key] for key in ("salt", "gallery", "pid", "application")}
            request["request"] = expected
            stable_report = {}
            scan_options = {}
            if experiment and stage in OWNER_STAGES:
                try:
                    controller, _ = owner_process(os.getpid())
                except (OSError, ValueError, IndexError):
                    controller = (os.getpid(), 0)
                request["attribution"] = [*controller, int(experiment_shell)]
                scan_options["stable_report"] = stable_report
            raw = run_lifetime_scan(volume, json.dumps(request).encode("ascii"), scan_deadline, **scan_options)
            scan = read_scan(raw, expected)
            updated = state | {"history": state["history"].copy()}
            if stage == "startup":
                updated["application"] = scan["application"]
                if updated["application"] is None:
                    raise DiagnosticError("application-identity-unverified")
            elif scan["application"] != (None if stage in STOP_STAGES else state["application"]):
                raise DiagnosticError("application-identity-unverified")
            report = observation_report(stage, scan, updated, idle, redact_pid=experiment)
            serialized = json.dumps(updated)
            write_line(sys.stdout, report.encode("ascii"), scan_deadline, "observation-output-timeout")
            state_file.write_text(serialized)
            remaining_time(scan_deadline, "observation-timeout")
            state.update(updated)
            if scan["omitted"]:
                raise DiagnosticError("observation-rows-omitted")
            if stage in STOP_STAGES:
                require_shutdown_rows(scan["total"])
            if stable_report:
                write_lifetime_failure(stable_report, scan_deadline)
        except DiagnosticError as error:
            raise DiagnosticError(f"{stage}: {error}") from error

    if action == "publish":
        lifetime_publish(argument, state["run"], sample)
    elif action == "idle":
        idle_start = clock_ns()
        failed = False
        for stage, target in zip(IDLE_STAGES, IDLE_SECONDS):
            time.sleep(max(0, target - (clock_ns() - idle_start) / 1e9))
            try:
                sample(stage, idle=(int(target * 1000), idle_start))
            except DiagnosticError as error:
                lifetime_error(str(error))
                failed = True
        if failed:
            raise DiagnosticError("idle-observations-incomplete")
    elif action == "sample" and argument in STAGES:
        sample(argument)
    else:
        raise DiagnosticError("unknown-observation-action")


def scan_application(pid, salt, expected, stage, volume, scan):
    process = PROC / str(pid)

    def identify():
        state = task_state(process)
        if not live_leader(process, state):
            return None
        if stage == "startup":
            # Bind the initial PID identity to the app's isolated data mount
            # before treating that identity as the expected holder.
            try:
                mounted = identity((process / "root/app/data").stat()) == identity(volume.stat())
            except OSError as error:
                raise DiagnosticError("application-identity-unverified") from error
            if not mounted or not live_leader(process, same_task(process, state)):
                raise DiagnosticError("application-identity-unverified")
        return opaque_id(salt, pid, state.started)

    before = identify()
    stopped = stage in STOP_STAGES
    if ((stopped and (expected is None or expected == before))
            or (not stopped and (before is None or (stage != "startup" and before != expected)))):
        raise DiagnosticError("application-identity-unverified")
    result = scan()
    if identify() != before:
        raise DiagnosticError("application-identity-unverified")
    return result | {"application": None if stopped else before}


def lifetime_scan(volume):
    request = decode_report(sys.stdin.buffer.read(DIAGNOSTIC_BYTES + 1))
    if (not isinstance(request, dict)
            or request.keys() - {"attribution"} != {"salt", "gallery", "pid", "application", "request"}
            or not isinstance(request["salt"], str) or not FINGERPRINT.fullmatch(request["salt"])
            or type(request["pid"]) is not int or not 0 < request["pid"] < 2**31
            or not valid_observation_request(request["request"])
            or (request["application"] is not None and not valid_opaque_id(request["application"]))):
        raise DiagnosticError("invalid-observation-request")
    binding = request["request"]
    attribution = request.get("attribution")
    if "attribution" in request and (binding["stage"] not in OWNER_STAGES or not isinstance(attribution, list)
                                     or len(attribution) != 3 or any(type(i) is not int for i in attribution)
                                     or not 0 < attribution[0] < 2**31 or attribution[1] < 0
                                     or not 0 < attribution[2] < 2**31):
        raise DiagnosticError("invalid-observation-request")
    started = clock_ns()
    if started < binding["requested_ns"]:
        raise DiagnosticError("invalid-observation-timing")
    deadline = binding["deadline_ns"] / 1e9
    remaining_time(deadline, "observation-timeout")
    salt = bytes.fromhex(request["salt"])
    gallery = set() if request["gallery"] == [] else set(check_gallery(request["gallery"]))
    categorize = lambda relative: diagnostic_category(relative, gallery)
    # The outer timeout can be earlier than the request deadline. Skip
    # optional reads as that budget runs out.
    owner_deadline = min(deadline, binding["requested_ns"] / 1e9 + SCAN_TIMEOUT) - 0.15
    attempts = []
    owner_attempts = {} if attribution else None
    before = {}

    def report_census(reason):
        if owner_attempts and clock() < owner_deadline:
            try:
                after = owner_evidence(request, salt, owner_deadline)
                owner_report(attempts, owner_attempts, before, after, salt)
            except Exception:
                # Optional evidence must never replace the census result.
                for attempt in attempts:
                    attempt.pop("owners", None)
        write_lifetime_failure({"request": binding, "failure": reason, "attempts": attempts}, deadline)

    def scan_descriptors():
        if attribution and clock() < owner_deadline:
            try:
                before.update(owner_evidence(request, salt, owner_deadline))
            except Exception:
                pass
        return lifetime_rows(census_groups(volume, categorize, deadline=deadline, sweep_diagnostics=attempts,
                                          experiment=True, owner_attempts=owner_attempts), salt)

    try:
        require_host_procfs()
        scan = scan_application(request["pid"], salt, request["application"], binding["stage"], volume, scan_descriptors)
    except CensusIncomplete as error:
        reason = LIFETIME_CENSUS_FAILURES[3 if isinstance(error, CensusUnstable) else 2]
        report_census(reason)
        raise
    encoded = json.dumps(scan | {"request": binding, "start": started, "end": clock_ns()}, separators=(",", ":"))
    write_line(sys.stdout, encoded.encode("ascii"), deadline, "observation-timeout")
    if attribution:
        report_census("stable-descriptor-census")


WRITER_REPORT_ROWS = 8
WRITER_REPORT_BYTES = 2048
WRITER_CATEGORIES = {*DB_CATEGORIES.values(), "uploads", "volume-root", "stale-database"}


def functional_writer_admitted(holders, expected_pid):
    primary = (expected_pid, os.O_RDWR, "database")
    upload = (expected_pid, os.O_RDONLY, "uploads")
    return holders.count(primary) == 1 and all(
        row in (primary, upload) and type(row[0]) is int and type(row[1]) is int
        for row in holders
    )


def emit_writer_census(holders):
    print(json.dumps([(pid, access) for pid, access, _ in holders]))
    # The gate has its entire result on stdout. Even a formatting or write
    # error on the optional channel must leave the census exit status alone.
    try:
        categories = [category for _, _, category in holders[:WRITER_REPORT_ROWS]]
        os.write(2, (json.dumps(categories) + "\n").encode("ascii"))
    except Exception:
        pass


def read_writer_categories(path, count):
    try:
        if not path.is_file():
            return None, "unavailable"
        with path.open("rb") as stream:
            payload = stream.read(WRITER_REPORT_BYTES + 1)
    except OSError:
        return None, "unavailable"
    if not payload:
        return None, "unavailable"
    try:
        if len(payload) > WRITER_REPORT_BYTES:
            return None, "invalid"
        categories = json.loads(payload.decode("ascii"))
        if (type(categories) is list and len(categories) == count
                and all(type(category) is str and category in WRITER_CATEGORIES for category in categories)):
            return categories, "available"
    except (ValueError, RecursionError):
        pass
    return None, "invalid"


def emit_writer_report(path, expected_pid):
    # Rebuild the log from typed census rows and allowlisted categories.
    # Never echo the auxiliary input or raw stderr.
    try:
        rows = json.load(sys.stdin)
        if (type(rows) is not list or any(
                type(row) is not list or len(row) != 2
                or type(row[0]) is not int or not 0 < row[0] < 2**31
                or (row[1] is not None and (type(row[1]) is not int or row[1] not in (0, 1, 2, 3)))
                for row in rows)):
            raise ValueError
    except (ValueError, RecursionError):
        print("diagnostic report unavailable: malformed census stdout")
        return

    sampled = rows[:WRITER_REPORT_ROWS]
    categories, report_status = read_writer_categories(path, len(sampled))
    if categories is None:
        print(f"diagnostic report {report_status}")
        categories = [None] * len(sampled)

    conditions = []
    if not rows:
        conditions.append("zero-relevant-descriptors")
    if len(rows) > 1:
        conditions.append("unexpected-descriptor-count-or-grouping")
    if any(pid != expected_pid for pid, _ in rows):
        conditions.append("unexpected-process-identity")
    if len({pid for pid, access in rows if access in (os.O_WRONLY, os.O_RDWR)}) > 1:
        conditions.append("multiple-writer-processes")
    if any(access != os.O_RDWR for _, access in rows):
        conditions.append("unexpected-access-mode")
    report = {
        "conditions": conditions,
        "descriptorCount": len(rows),
        "observed": sampled,
        "details": [{"pid": pid, "access": access, "category": category, "expectedProcess": pid == expected_pid}
                    for (pid, access), category in zip(sampled, categories)],
        "omitted": len(rows) - len(sampled),
    }
    print("writer-census-report " + json.dumps(report, separators=(",", ":")))


def functional_writer_identity_self_test(scratch):
    volume = scratch / "volume"
    uploads = volume / "uploads"
    uploads.mkdir(parents=True)
    database = volume / "blog.db"
    database.touch()
    image = uploads / "photo"
    image.touch()
    proc = scratch / "proc"
    task = proc / "321"
    (task / "fdinfo").mkdir(parents=True)
    real_readlink = os.readlink
    descriptors = []
    replace_after_inspection = False

    class Descriptor(NamedTuple):
        name: str
        fd: int
        path: Path

        def stat(self):
            return os.fstat(self.fd)

    def readlink(fd, *args, **kwargs):
        if isinstance(fd, Descriptor):
            return str(fd.path) + (" (deleted)" if fd.stat().st_nlink == 0 else "")
        return real_readlink(fd, *args, **kwargs)

    def group(process, identities, root, volume_id, categorize):
        assert process == task
        found = task_descriptors(task, None, identities, root, volume_id, categorize)
        if replace_after_inspection:
            database.unlink()
            database.touch()
        return found

    def verdict():
        out = io.StringIO()
        with patch.object(sys, "argv", ["host", "functional-writer-census", str(volume), "321"]), \
                patch.object(sys, "stdout", out), patch.object(sys, "stderr", io.StringIO()), \
                patch.object(os, "write"):
            status = main()
        return status, out.getvalue()

    def add(file, path, access):
        slot = str(file.fileno())
        (task / "fdinfo" / slot).write_text(f"flags:\t{access:o}\n")
        descriptors.append(Descriptor(slot, file.fileno(), path))

    admitted = (0, "functional-writer-admitted:321\n")
    with patch.dict(globals(), PROC=proc, require_host_procfs=lambda: None, group_descriptors=group,
                    list_live=lambda *_args: descriptors), patch.object(os, "readlink", readlink), \
            patch.object(os, "O_PATH", 0o10000000, create=True), database.open("r+b") as original:
        add(original, database, os.O_RDWR)
        assert verdict() == admitted, "The current primary was rejected"
        database.unlink()
        database.touch()
        assert os.fstat(original.fileno()).st_nlink == 0
        assert identity(os.fstat(original.fileno())) != identity(database.stat())
        assert census(volume) == [(321, os.O_RDWR)], "Closure missed the unlinked database descriptor"
        assert verdict() == (None, "[[321, 2]]\n"), "The unlinked predecessor must be reported and rejected"
        assert census(volume, detailed=True, bind_primary=True) == [(321, os.O_RDWR, "stale-database")]
        with database.open("r+b") as current, image.open("rb") as upload, image.open("rb") as second_upload:
            add(current, database, os.O_RDWR)
            assert verdict() == (None, "[[321, 2], [321, 2]]\n"), "The stale descriptor must still prevent admission"
            del descriptors[0]
            add(upload, image, os.O_RDONLY)
            add(second_upload, image, os.O_RDONLY)
            assert verdict() == admitted, "Read-only uploads prevented the valid primary from qualifying"
            with patch.dict(globals(), publication_identities=lambda *_args: {}):
                assert verdict() == (2, ""), "A missing primary inventory identity was not rejected"
            replace_after_inspection = True
            assert verdict() == (2, ""), "A primary replacement during the census was not rejected"
            replace_after_inspection = False
            database.unlink()
            assert verdict() == (2, ""), "A missing primary was not rejected"
    print("Functional writer identity controls passed: current database, stale handles, mixed descriptors, and primary changes")


def expect_incomplete(check, message):
    try:
        check()
    except CensusIncomplete as error:
        assert message in str(error), str(error)
    else:
        raise AssertionError(f"Census unexpectedly completed: {message}")


def leader_exit_control(scratch, volume, publication):
    # Keep a real worker and its inherited upload fd alive after pthread_exit
    # in the group leader. Closing stdin ends the worker on every test path.
    program = scratch / "leader-exit"
    source = scratch / "leader-exit.c"
    source.write_text("""
#include <fcntl.h>
#include <pthread.h>
#include <unistd.h>

static void *hold(void *unused) {
    (void)unused;
    char byte;
    return read(STDIN_FILENO, &byte, 1) < 0 ? (void *)1 : 0;
}

int main(int argc, char **argv) {
    pthread_t worker;
    if (argc != 2 || open(argv[1], O_RDWR) < 0
        || pthread_create(&worker, 0, hold, 0) != 0)
        return 1;
    pthread_exit(0);
}
""")
    subprocess.run(["cc", "-pthread", "-o", str(program), str(source)], check=True, timeout=30)
    with subprocess.Popen([str(program), str(publication)], stdin=subprocess.PIPE) as process:
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and process.poll() is None:
                state = task_state(PROC / str(process.pid))
                if state is not None and state.state in EXIT_STATES and state.threads > 1:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("Synthetic live worker with an exited leader was not observed")
            expect_incomplete(lambda: census(volume), f"Leader {process.pid} exited with live sibling threads")
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    assert process.returncode == 0, "Synthetic leader fixture exited unsuccessfully"
    assert census(volume) == []


def census_policy_self_test():
    unrestricted = "21 20 0:9 / /proc rw,nosuid - proc proc rw"
    check_proc_mount(unrestricted)
    expect_incomplete(lambda: check_proc_mount(unrestricted + ",hidepid=2"), "Host procfs is restricted")
    expect_incomplete(lambda: check_proc_mount(unrestricted + ",subset=pid"), "Host procfs is restricted")
    overlay = "\n30 21 0:9 /123 /proc/123/fd ro - proc proc rw"
    expect_incomplete(lambda: check_proc_mount(unrestricted + overlay), "A mount obscures procfs process entries")
    # These controls inject errors and process state. Native procfs semantics
    # are independently exercised by census-self-test on the hosted runner.
    with tempfile.TemporaryDirectory(prefix="recovery-census-policy-") as directory:
        process = Path(directory) / "123"
        process.mkdir()
        state_file = process / "stat"
        fields = [b"0"] * 20
        fields[0], fields[17], fields[19] = b"S", b"1", b"12345"
        state_file.write_bytes(b"123 (fixture ) task) " + b" ".join(fields))
        state = task_state(process)
        assert state == TaskState(b"S", 1, 12345)
        for error in (PermissionError("synthetic permission denial"), FileNotFoundError("synthetic loss")):
            with patch.object(Path, "iterdir", side_effect=error):
                expect_incomplete(lambda: list_live(process / "fd", process, state), "Cannot enumerate")
        fields[19] = b"12346"
        state_file.write_bytes(b"123 (fixture ) task) " + b" ".join(fields))
        expect_incomplete(lambda: same_task(process, state), "Process identity changed")
        fields[0], fields[17] = b"Z", b"2"
        state_file.write_bytes(b"123 (fixture ) task) " + b" ".join(fields))
        expect_incomplete(lambda: group_descriptors(process, set(), process, (0, 0)), "exited with live sibling threads")
        state_file.unlink()
        process.rmdir()
        assert list_live(process / "fd", process, state) == []
    print("Portable procfs policy controls passed: restricted mounts, live inspection errors, PID reuse, leader exit, and task disappearance")


def census_self_test(*, sweep_diagnostics=None, experiment=False, strict_window=None):
    require_host_procfs()
    with tempfile.TemporaryDirectory(prefix="recovery-census-") as directory:
        scratch = Path(directory)
        volume = scratch / "volume"
        uploads = volume / "uploads"
        hero = uploads / ".media/hero"
        hero.mkdir(parents=True)
        db = volume / "blog.db"
        db.touch()
        sidecar = volume / "blog.db-wal"
        ordinary = uploads / "photo.jpg"
        nested = hero / "current-hero.webp"
        removed = uploads / "temporary"
        for file in (sidecar, ordinary, nested, removed):
            file.touch()
        controls = ((db, os.O_RDWR), (sidecar, os.O_RDWR), (ordinary, os.O_WRONLY),
                    (nested, os.O_RDONLY), (uploads, os.O_RDONLY | os.O_DIRECTORY),
                    (removed, os.O_RDWR))
        for entry, mode in controls:
            fd = os.open(entry, mode)
            try:
                if entry == removed:
                    entry.unlink()
                assert census(volume) == [(os.getpid(), mode & os.O_ACCMODE)], entry.name
            finally:
                os.close(fd)
            assert census(volume) == [], entry.name
        unrelated = scratch / "unrelated"
        unrelated.touch()
        with unrelated.open("rb"):
            assert census(volume) == []
        real_iterdir = Path.iterdir
        own_fd_dir = PROC / str(os.getpid()) / "task" / str(os.getpid()) / "fd"
        with ordinary.open("r+b"):
            for error in (PermissionError("synthetic permission denial"), FileNotFoundError("synthetic loss")):
                def interrupted_listing(directory):
                    if directory == own_fd_dir:
                        raise error
                    return real_iterdir(directory)

                with patch.object(Path, "iterdir", interrupted_listing):
                    expect_incomplete(lambda: census(volume), f"Cannot enumerate descriptors or tasks at {own_fd_dir}")
        assert census(volume) == []
        # An actual shared thread table must not duplicate either independent open.
        from threading import Event, Thread
        stop = Event()
        thread = Thread(target=stop.wait)
        thread.start()
        try:
            categorize = lambda relative: diagnostic_category(relative, set())
            with nested.open("rb"), nested.open("rb"), ordinary.open("r+b"):
                groups = census_groups(volume, categorize, sweep_diagnostics=sweep_diagnostics, experiment=experiment)
                if strict_window is not None:
                    strict_window.append(time.time_ns() // 1000)
                try:
                    rows = lifetime_rows(groups, bytes(32))["rows"]
                finally:
                    if strict_window is not None:
                        strict_window.append(time.time_ns() // 1000)
                if sweep_diagnostics is not None and not experiment:
                    sweep_diagnostics.clear()
                assert len(rows) == 3 and {row["pid"] for row in rows} == {os.getpid()}
                assert len({row["descriptor"] for row in rows if row["category"] == "hero"}) == 2
                assert [row["access"] for row in rows if row["category"] == "other-uploads"] == ["read-write"]
        finally:
            stop.set()
            thread.join(5)
        assert not thread.is_alive()
        leader_exit_control(scratch, volume, ordinary)
        link = uploads / "outside"
        link.symlink_to(unrelated)
        try:
            census(volume)
        except ValueError as error:
            assert str(error) == "Unexpected file type or mount in publication tree"
        else:
            raise AssertionError("Publication census accepted a symlink")
    if not experiment:
        print("Linux census controls passed: 6 relevant handles, unrelated handle, 2 injected enumeration errors, "
              "independent opens across a shared thread table, real leader exit, symlink, and post-close checks")


def sampler_batches_in_census(timing_file, window):
    if len(window) != 2:
        return 0
    with timing_file.open("rb") as stream:
        payload = stream.read(4097)
    if len(payload) > 4096 or not payload.endswith(b"\n"):
        raise DiagnosticError("invalid-sampler-timing")
    count = 0
    for row in payload.splitlines():
        if not re.fullmatch(rb"[0-9]{10}\.[0-9]{6} [0-9]{10}\.[0-9]{6}", row):
            raise DiagnosticError("invalid-sampler-timing")
        start, end = (int(value.replace(b".", b"")) for value in row.split())
        if end < start:
            raise DiagnosticError("invalid-sampler-timing")
        # Count only completed batches entirely inside the strict census.
        count += window[0] <= start <= end <= window[1]
    return count


def experiment_census_self_test(timing_file=None):
    started = clock_ns()
    attempts = []
    window = []
    try:
        require_host_procfs()
    except CensusIncomplete:
        result, status = "procfs-guard-rejected", 2
    else:
        try:
            census_self_test(sweep_diagnostics=attempts, experiment=True,
                             strict_window=window if timing_file is not None else None)
        except CensusUnstable:
            result, status = "unstable-census", 1
        except CensusIncomplete:
            result, status = "incomplete-census", 1
        else:
            result, status = "passed", 0
    report = {"result": result, "duration-ms": (clock_ns() - started) // 1_000_000, "attempts": attempts}
    try:
        if timing_file is not None:
            report["sampler-batches-in-census"] = sampler_batches_in_census(timing_file, window)
        write_line(sys.stdout, json.dumps(report).encode("ascii"), clock() + 0.25, "diagnostic-error-delivery-timeout")
    except (DiagnosticError, OSError, ValueError, AttributeError):
        return 3
    return status


CENSUS_REPORT_CATEGORIES = frozenset((
    "host-process-membership", "host-process-without-observed-publication-handles", "observer-process",
    "process-appeared", "process-disappeared", "pid-reuse", "process-identity-or-liveness",
    "process-liveness-change", "task-membership", "thread-identity-change", "descriptor-table",
    "relevant-holder-membership", "relevant-descriptors", "sibling-publication-descriptors",
    "publication-volume", "unclassified-instability",
))


def valid_census_attempt(attempt):
    if not isinstance(attempt, dict):
        return False
    if ((set(attempt) == {"baseline"} and attempt["baseline"] is True)
            or (attempt == {"matched": True, "phase": "between-sweeps"} and attempt["matched"] is True)):
        return True
    for state, phase in (("mismatch", "between-sweeps"), ("interrupted", "within-sweep"),
                         ("incomplete", "within-sweep")):
        if set(attempt) != {state, "phase", "counts"} or attempt["phase"] != phase:
            continue
        counts, value = attempt["counts"], attempt[state]
        return (isinstance(counts, dict) and counts.keys() <= CENSUS_REPORT_CATEGORIES
                and all(type(n) is int and 1 <= n <= 9999 for n in counts.values())
                and (value is True if state == "incomplete" else isinstance(value, list) and bool(value)
                     and all(isinstance(name, str) and name in counts for name in value)))
    return False


def census_experiment_result(path, status, condition):
    results = {"0": {"passed"}, "1": {"unstable-census", "incomplete-census"},
               "2": {"procfs-guard-rejected"}}
    if status not in results or condition not in ("quiet", "sampler-active"):
        return 2
    try:
        with path.open("rb") as stream:
            report = decode_report(stream.read(DIAGNOSTIC_BYTES + 1))
        expected = {"result", "duration-ms", "attempts"}
        if condition == "sampler-active":
            expected.add("sampler-batches-in-census")
        if (not isinstance(report, dict) or set(report) != expected or report["result"] not in results[status]
                or type(report["duration-ms"]) is not int or not 0 <= report["duration-ms"] <= 63000
                or not isinstance(report["attempts"], list) or len(report["attempts"]) > 4
                or not all(map(valid_census_attempt, report["attempts"]))):
            return 2
        attempts = report["attempts"]
        if status == "0" and (len(attempts) < 2 or attempts[-1].get("matched") is not True
                              or not ({"baseline", "mismatch"} & attempts[-2].keys())):
            return 2
        batches = report.get("sampler-batches-in-census", 1)
        if type(batches) is not int or not 0 <= batches <= 64:
            return 2
        write_line(sys.stdout, json.dumps(report).encode("ascii"), clock() + 0.25, "diagnostic-error-delivery-timeout")
    except (DiagnosticError, OSError, ValueError, TypeError):
        return 2
    return 1 if status == "2" else 3 if batches == 0 else 0



def rejected_diagnostic(check, reason):
    try:
        check()
    except DiagnosticError as error:
        assert str(error) == reason, (str(error), reason)
    else:
        raise AssertionError("Diagnostic control was accepted")


def milestone_self_test(gallery):
    run = "a" * 32
    events = [{"run": run, "seq": i, "stage": stage, "nonce": f"{i:032x}"}
              for i, stage in enumerate(MILESTONES, 1)]
    first = events[0] | {"gallery": gallery}
    marker = json.dumps(first).encode()
    assert require_marker(marker, run, 1, MILESTONES[0]) == (events[0], gallery)
    for changed in (first | {"seq": 2}, first | {"run": "b" * 32}, first | {"stage": "wrong"}, first | {"extra": 1}):
        rejected_diagnostic(lambda: require_marker(json.dumps(changed).encode(), run, 1, MILESTONES[0]), "invalid-milestone")
    rejected_diagnostic(lambda: require_marker(b'{"stage":"wrong",' + marker[1:], run, 1, MILESTONES[0]),
                        "invalid-milestone")
    rejected_diagnostic(lambda: check_gallery(gallery[:-1] + gallery[:1]), "invalid-gallery-membership")
    # Exercise the production pipe exchange with a synthetic child.
    child = (
        "import json,sys\nfor marker in json.loads(sys.argv[1]):\n"
        " print(json.dumps(marker),flush=True)\n"
        " ack = {k:v for k,v in marker.items() if k != 'gallery'}\n"
        " assert sys.stdin.readline() == json.dumps(ack,separators=(',',':')) + '\\n'\n"
    )

    def command(markers):
        return [sys.executable, "-c", child, json.dumps(markers)]

    received = []

    def record(stage, *, gallery, deadline):
        assert clock() < deadline
        received.append((stage, gallery))

    exchange_milestones(command([first, *events[1:]]), run, record, 5)
    assert received == [(MILESTONES[0], gallery), (MILESTONES[1], None), (MILESTONES[2], None)]
    rejected_diagnostic(lambda: exchange_milestones(command([first, events[1] | {"nonce": first["nonce"]}]),
                                                    run, record, 5), "duplicate-milestone-nonce")
    for script, reason, seconds in (("pass", "missing-milestone", 5),
                                    ("raise SystemExit(7)", "publication-fixture-failed", 5),
                                    ("import time; time.sleep(5)", "milestone-timeout", 0.1)):
        rejected_diagnostic(lambda: exchange_milestones([sys.executable, "-c", script], run, record, seconds), reason)

    expired = []

    def consume_budget(stage, *, gallery, deadline):
        assert stage == MILESTONES[0] and gallery
        expired.append(stage)
        time.sleep(max(0, deadline - clock()) + 0.01)

    writer = Mock(wraps=write_line)
    with patch.dict(exchange_milestones.__globals__, write_line=writer):
        rejected_diagnostic(lambda: exchange_milestones(command([first]), run, consume_budget, 0.5),
                            "milestone-timeout")
        rejected_diagnostic(lambda: exchange_milestones(command([first]), run,
                                                        lambda *a, **kw: require_shutdown_rows(1), 5),
                            "surviving-publication-descriptors")
    writer.assert_not_called()
    assert expired == [MILESTONES[0]]

    reached = []

    def fail_at_redirect(stage, *, gallery, deadline):
        reached.append(stage)
        if stage == "hero-redirect":
            raise DiagnosticError("unstable-descriptor-census")

    writer.reset_mock()
    with patch.dict(exchange_milestones.__globals__, write_line=writer):
        rejected_diagnostic(lambda: exchange_milestones(command([first, *events[1:]]), run, fail_at_redirect, 5),
                            "unstable-descriptor-census")
    assert reached == ["article-receipt", "hero-redirect"]
    writer.assert_called_once()
    assert json.loads(writer.call_args.args[1])["stage"] == "article-receipt"


def publication_cleanup_precedence_self_test(root, gallery, failed_stage, reason):
    state_file = root / f"publication-cleanup-{failed_stage}.json"
    lifetime_command("init", state_file, argument="321")
    state = json.loads(state_file.read_text()) | {"application": "a" * 32}
    markers = [{"run": state["run"], "seq": seq, "stage": stage, "nonce": f"{seq:032x}"}
               for seq, stage in enumerate(MILESTONES, 1)]
    markers[0]["gallery"] = gallery
    lines = [json.dumps(marker).encode("ascii") for marker in markers]

    for census_failed, cleanup_failed, report_channel in (
            (True, True, "open"), (True, False, "open"), (False, True, "open"), (False, False, "open"),
            (True, True, "closed"), (True, True, "missing")):
        state_file.write_text(json.dumps(state))
        sampled = []

        def scan(_volume, request, _deadline, **_options):
            request = json.loads(request)
            binding = request["request"]
            stage = binding["stage"]
            sampled.append(stage)
            if census_failed and stage == failed_stage:
                raise DiagnosticError(reason)
            now = clock_ns()
            return json.dumps({"request": binding, "start": now, "end": now, "application": request["application"],
                               "total": 0, "omitted": 0, "rows": []}).encode("ascii")

        with tempfile.TemporaryFile() as child_input, tempfile.TemporaryFile() as child_output, \
                tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            child = Mock(pid=987654, returncode=None, stdin=child_input, stdout=child_output)

            def wait(*, timeout):
                if timeout == 1 and cleanup_failed:
                    raise subprocess.TimeoutExpired(["/private-fixture/command", "987654"], timeout)
                child.returncode = 0
                return 0

            child.wait.side_effect = wait
            if report_channel == "closed":
                stderr.close()
            with patch.object(subprocess, "Popen", return_value=child) as launch, \
                    patch.object(os, "killpg") as kill, patch.object(signal, "signal"), \
                    patch.dict(os.environ, RECOVERY_ATTRIBUTION_SHELL="321"), \
                    patch.dict(main.__globals__, bounded_line=Mock(side_effect=[*lines, None]), run_lifetime_scan=scan), \
                    patch.object(sys, "stdout", stdout), \
                    patch.object(sys, "stderr", None if report_channel == "missing" else stderr), \
                    patch.object(sys, "argv", ["fixture", "lifetime", str(state_file), str(root), "publish:fixture"]):
                assert main() == (1 if census_failed or cleanup_failed else None)

            launch.assert_called_once()
            assert launch.call_args.kwargs["start_new_session"] is True
            assert child.wait.call_args.kwargs == {"timeout": 1}
            assert child.wait.call_count == (1 if census_failed else 2)
            assert child_input.closed and child_output.closed
            if census_failed:
                kill.assert_called_once_with(child.pid, signal.SIGKILL)
                assert sampled == list(MILESTONES[:MILESTONES.index(failed_stage) + 1])
            else:
                kill.assert_not_called()
                assert sampled == list(MILESTONES)
            if report_channel == "open":
                expected = []
                if cleanup_failed:
                    secondary = "secondary cleanup failure: " if census_failed else ""
                    expected.append(f"FFG lifetime observation failed: {secondary}diagnostic-child-cleanup-timeout")
                if census_failed:
                    expected.append(f"FFG lifetime observation failed: {failed_stage}: {reason}")
                stderr.seek(0)
                assert stderr.read().decode("ascii").splitlines() == expected


def descriptor_race_self_test(volume, category):
    task = volume / "proc" / "321"
    fd = task / "fd" / "3"
    fd.parent.mkdir(parents=True)
    fdinfo = task / "fdinfo" / "3"
    fdinfo.parent.mkdir()
    fields = [b"0"] * 20
    fields[0], fields[17], fields[19] = b"S", b"1", b"100"
    status = task / "stat"

    def write_status():
        status.write_bytes(b"321 (fixture) " + b" ".join(fields))

    write_status()
    state = task_state(task)
    uploads = volume / "uploads" / "temp"
    uploads.mkdir(parents=True)
    database = volume / "blog.db"
    database.touch()
    volume_id = identity(volume.stat())
    identities = publication_identities(volume, category)
    assert identities[volume_id] == ("volume-root", None)
    fixture = uploads / "new-after-inventory"
    fixture.touch()
    fd.symlink_to(fixture)

    def scan():
        return task_descriptors(task, state, identities, volume, volume_id, category, state.started)

    fdinfo.write_text("flags:\t01\n")
    with patch.object(os, "O_PATH", 0o10000000, create=True):
        table = scan()
        assert list(table.values()) == [(("temporary-upload", None), "file", False, 100)]
        assert lifetime_rows([(321, {**table, **table})], bytes(32))["total"] == 1
        real_stat = Path.stat

        def denied_slot(entry):
            if entry == fd:
                raise PermissionError("Synthetic live descriptor denial")
            return real_lstat(entry)

        real_lstat = Path.lstat
        with patch.object(Path, "lstat", denied_slot):
            expect_incomplete(scan, "Live descriptor metadata could not be classified")

        def denied(entry, *args, **kwargs):
            if entry == fd and kwargs.get("follow_symlinks", True):
                raise PermissionError("Synthetic live descriptor denial")
            return real_stat(entry, *args, **kwargs)

        with patch.object(Path, "stat", denied):
            expect_incomplete(scan, "could not be classified")
        fdinfo.write_text("bad flags")
        expect_incomplete(scan, "Descriptor status is incomplete")
        fdinfo.write_text("flags:\t01\n")

        read_fdinfo = diagnostic_fdinfo

        def replaced(task, fd, inode):
            result = read_fdinfo(task, fd, inode)
            fd.unlink()
            fd.symlink_to(database)
            return result

        with patch.dict(diagnostic_descriptor.__globals__, diagnostic_fdinfo=replaced):
            expect_incomplete(scan, "Descriptor changed during diagnostic inspection")
        assert fd.resolve() == database

        alias = uploads / "hardlink"
        os.link(database, alias)
        identities = publication_identities(volume, category)
        assert identities[identity(database.stat())] == ("publication-other", None)
        fd.unlink()
        fd.symlink_to(alias)
        assert list(scan().values()) == [(("temporary-upload", None), "file", False, 100)]
        fd.unlink()
        fd.symlink_to(database)
        alias.unlink()
        real_readlink = os.readlink

        def deleted_link(entry, *args, **kwargs):
            return str(alias) + " (deleted)" if entry == fd else real_readlink(entry, *args, **kwargs)

        with patch.object(os, "readlink", deleted_link):
            assert list(scan().values()) == [(("temporary-upload", None), "file", True, 100)]

        fd.unlink()
        fd.symlink_to(uploads)
        assert list(scan().values()) == [(("temporary-upload", None), "directory", False, 100)]
        moved = task.with_name("gone")

        def disappears(entry, *args, **kwargs):
            if entry == fd and kwargs.get("follow_symlinks", True):
                if disappears.exit_process:
                    task.rename(moved)
                else:
                    fd.unlink()
                raise FileNotFoundError()
            return real_stat(entry, *args, **kwargs)

        for exit_process in (False, True):
            disappears.exit_process = exit_process
            with patch.object(Path, "stat", disappears):
                expect_incomplete(scan, "Descriptor table membership changed")
            if not exit_process:
                assert scan() == {}
                fd.symlink_to(fixture)
        moved.rename(task)
        fields[19] = b"101"
        write_status()
        expect_incomplete(scan, "Process identity changed")



def descriptor_table_self_test(scratch, categorize):
    volume = scratch / "volume"
    uploads = volume / "uploads"
    uploads.mkdir(parents=True)
    (volume / "blog.db").touch()
    first, second = uploads / "first", uploads / "second"
    first.touch()
    second.touch()
    proc = scratch / "proc"
    leader = proc / "321"
    left, right = leader / "task/321", leader / "task/322"

    def task(path, threads, started):
        path.mkdir(parents=True, exist_ok=True)
        fields = [b"0"] * 20
        fields[0], fields[17], fields[19] = b"S", str(threads).encode(), str(started).encode()
        (path / "stat").write_bytes(b"0 (fixture) " + b" ".join(fields))

    def descriptor(thread, path, flags="00"):
        (thread / "fd").mkdir(exist_ok=True)
        (thread / "fdinfo").mkdir(exist_ok=True)
        fd = thread / "fd/3"
        if fd.is_symlink():
            fd.unlink()
        fd.symlink_to(path)
        (thread / "fdinfo/3").write_text(f"flags:\t{flags}\n")

    task(leader, 1, 100)
    task(left, 1, 100)
    (left / "fd").mkdir()
    real_iterdir = Path.iterdir

    def opened_after_listing(path):
        entries = list(real_iterdir(path))
        if path == left / "fd" and not entries:
            descriptor(left, first)
        return iter(entries)

    def census(iterdir, deadline=None, sweep_diagnostics=None, *, experiment=False):
        with patch.dict(census_groups.__globals__, PROC=proc, require_host_procfs=lambda: None), \
                patch.object(os, "O_PATH", 0o10000000, create=True), patch.object(Path, "iterdir", iterdir):
            return list(census_groups(volume, categorize, deadline=deadline, sweep_diagnostics=sweep_diagnostics,
                                      experiment=experiment))

    assert list(census(opened_after_listing)[0][1])[0][1] == identity(first.stat())
    task(leader, 2, 100)
    task(right, 2, 101)
    descriptor(right, first)
    seen = set()

    def reused_between_threads(path):
        if path in (left / "fd", right / "fd") and path not in seen:
            seen.add(path)
            if len(seen) == 2:
                descriptor(left, second, "01")
                descriptor(right, second, "01")
        return real_iterdir(path)

    assert list(census(reused_between_threads)[0][1]) == [("3", identity(second.stat()), os.O_WRONLY)]

    other = proc / "400"
    parked = scratch / "parked-process"
    task(parked, 1, 200)
    parked_thread = parked / "task/400"
    task(parked_thread, 1, 200)
    (parked_thread / "fd").mkdir()
    # Process creation or exit during a sweep must invalidate that sweep.
    for experiment, exits in ((False, False), (False, True), (True, False), (True, True)):
        changed = False

        def move_after_process_listing(path):
            nonlocal changed
            entries = list(real_iterdir(path))
            if path == proc and not changed:
                changed = True
                if exits:
                    other.rename(parked)
                else:
                    parked.rename(other)
            return iter(entries)

        attempts = []
        rows = census(move_after_process_listing, sweep_diagnostics=attempts, experiment=experiment)
        assert [pid for pid, found in rows if found] == [321]
        interruption = {"interrupted": ["host-process-membership"]}
        expected = [interruption, {"baseline": True}]
        if experiment:
            event = "process-disappeared" if exits else "process-appeared"
            interruption.update(phase="within-sweep", counts={"host-process-membership": 1, event: 1})
            expected.append({"matched": True, "phase": "between-sweeps"})
        assert attempts == expected

    def added_process_and_thread(path):
        entries = list(real_iterdir(path))
        if path == proc and not other.exists():
            task(other, 1, 200)
            other_thread = other / "task/400"
            task(other_thread, 1, 200)
            descriptor(other_thread, first)
        elif path == leader / "task" and len(entries) == 2:
            third = leader / "task/323"
            task(third, 3, 102)
            descriptor(third, second, "01")
            task(leader, 3, 100)
        return iter(entries)

    assert [pid for pid, _ in census(added_process_and_thread)] == [321, 400]
    attempts = 0

    def changing_mode(path):
        nonlocal attempts
        if path == left / "fd":
            attempts += 1
            if attempts % 2:
                flag = "01" if attempts % 4 == 1 else "00"
                for thread in (left, right, leader / "task/323"):
                    descriptor(thread, second, flag)
        return real_iterdir(path)

    expect_incomplete(lambda: census(changing_mode), "Descriptor census did not stabilize")
    assert attempts == 8

    def slow_churn(path):
        if path == left / "fd":
            time.sleep(0.04)
        return changing_mode(path)

    rejected_diagnostic(lambda: census(slow_churn, clock() + 0.03), "observation-timeout")


def departing_holder_self_test(scratch, categorize, *, reuse_slot):
    volume = scratch / "volume"
    uploads = volume / "uploads"
    uploads.mkdir(parents=True)
    (volume / "blog.db").touch()
    publication = uploads / "fixture"
    publication.touch()
    unrelated = scratch / "unrelated"
    unrelated.touch()
    proc = scratch / "proc"
    holder, bystander = proc / "321", proc / "322"
    for process in (holder, bystander):
        thread = process / "task" / process.name
        (thread / "fd").mkdir(parents=True)
        fields = [b"0"] * 20
        fields[0], fields[17], fields[19] = b"S", b"1", process.name.encode()
        for entry in (process, thread):
            (entry / "stat").write_bytes(b"0 (fixture) " + b" ".join(fields))

    slot = holder / "task/321/fd/7"
    fdinfo = holder / "task/321/fdinfo"
    fdinfo.mkdir()
    (fdinfo / "7").write_text("flags:\t00\n")
    if reuse_slot:
        slot.symlink_to(unrelated)

    parked = scratch / "departed"
    completed = []
    real_iterdir, real_stat = Path.iterdir, Path.stat
    real_sweep = diagnostic_sweep

    def observe(volume, volume_id, categorize):
        if not holder.exists():
            result = real_sweep(volume, volume_id, categorize)
            assert 321 not in result[1]
            completed.append(False)
            parked.rename(holder)
            return result

        def open_after_inspection(path):
            entries = list(real_iterdir(path))
            if path == bystander / "task/322/fd" and not slot.is_symlink():
                # The holder sorts before the bystander and has been inspected.
                slot.symlink_to(publication)
            return iter(entries)

        def reuse_during_inspection(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == slot and kwargs.get("follow_symlinks", True) and slot.readlink() == unrelated:
                slot.unlink()
                slot.symlink_to(publication)
                # Model metadata already obtained for an unrelated FD on a
                # different device, regardless of the fixture's filesystem.
                fields = list(info)
                fields[stat.ST_DEV] = volume_id[0] + 1
                return os.stat_result(fields)
            return info

        with (patch.object(Path, "stat", reuse_during_inspection) if reuse_slot else
              patch.object(Path, "iterdir", open_after_inspection)):
            result = real_sweep(volume, volume_id, categorize)
        assert slot.readlink() == publication and result[1][321][3] == {}
        assert result[1][321][2]["321"][1] == (("7",) if reuse_slot else ())
        completed.append(True)
        holder.rename(parked)
        parked_slot = parked / "task/321/fd/7"
        parked_slot.unlink()
        if reuse_slot:
            parked_slot.symlink_to(unrelated)
        return result

    namespace = census_groups.__globals__
    with patch.dict(namespace, PROC=proc, require_host_procfs=lambda: None, diagnostic_sweep=observe), \
            patch.object(os, "O_PATH", 0o10000000, create=True):
        groups = census_groups(volume, categorize)
        expect_incomplete(lambda: next(groups), "Descriptor census did not stabilize")
    assert completed == [True, False, True, False]


def census_stability_diagnostics_self_test(volume, categorize):
    observer = os.getpid()
    other = observer + 1
    rows = {("3", (1, 2), os.O_RDONLY): (("hero", None), "file", False, 100),
            ("4", (1, 2), os.O_RDONLY): (("hero", None), "file", False, 100),
            ("5", (1, 3), os.O_RDWR): (("other-uploads", None), "file", False, 100)}
    tasks = {"11": (100, ("3", "4", "5")), "12": (101, ("3", "4", "5"))}
    own = (100, True, tasks, rows)
    inventory = {(1, 1): ("volume-root", None)}
    stable = (inventory, {observer: own})
    bystander = (200, True, {"21": (200, ("3",))}, {})
    cases = (
        ((inventory, {observer: own, other: bystander}),
         {"host-process-membership", "host-process-without-observed-publication-handles"}),
        ((inventory, {observer: own, other: (*bystander[:3], rows)}),
         {"host-process-membership", "relevant-holder-membership"}),
        ((inventory, {observer: (*own[:3], {})}), {"observer-process", "relevant-holder-membership"}),
        ((inventory, {observer: (*own[:3], dict(list(rows.items())[:-1]))}),
         {"observer-process", "relevant-descriptors"}),
        ((inventory, {observer: (200, *own[1:])}), {"observer-process", "process-identity-or-liveness"}),
        ((inventory, {observer: (100, False, {}, {})}),
         {"observer-process", "process-identity-or-liveness", "relevant-holder-membership", "task-membership"}),
        ((inventory, {observer: (*own[:2], {"11": tasks["11"]}, rows)}),
         {"observer-process", "task-membership"}),
        ((inventory, {observer: (*own[:2], tasks | {"11": (100, ("3", "4", "5", "6"))}, rows)}),
         {"observer-process", "descriptor-table"}),
        (({(1, 9): ("volume-root", None)}, {observer: own}), {"publication-volume"}),
    )
    namespace = census_groups.__globals__
    with patch.dict(namespace, require_host_procfs=lambda: None):
        # Alternate complete snapshots in both directions so appearance and
        # disappearance are classified and no rows from an unstable pair escape.
        for changed, categories in cases:
            attempts = []
            with patch.dict(namespace, diagnostic_sweep=Mock(side_effect=[stable, changed] * 2)):
                groups = census_groups(volume, categorize, sweep_diagnostics=attempts)
                expect_incomplete(lambda: next(groups), "Descriptor census did not stabilize")
            assert attempts == [{"baseline": True}] + [{"mismatch": sorted(categories)}] * 3

        interrupted = CensusUnstable("private-path-sentinel", "descriptor-table")
        interrupted.observer = True
        attempts = []
        sweeps = Mock(side_effect=[stable, interrupted, stable, stable])
        with patch.dict(namespace, diagnostic_sweep=sweeps):
            groups = census_groups(volume, categorize, sweep_diagnostics=attempts)
            report = lifetime_rows(groups, bytes(32))
        assert report["total"] == 3 and report["omitted"] == 0 and sweeps.call_count == 4
        assert attempts == [{"baseline": True}, {"interrupted": ["descriptor-table", "observer-process"]},
                            {"baseline": True}]

        changed, categories = cases[0]
        baseline = {"baseline": True}
        mismatch = {"mismatch": sorted(categories)}
        failure = CensusIncomplete("synthetic path: /fixture/private-proc/123/fd")
        for prior, expected in (([], []), ([stable], [baseline]), ([stable, changed], [baseline, mismatch])):
            attempts = []
            sweeps = Mock(side_effect=[*prior, failure, stable])
            with patch.dict(namespace, diagnostic_sweep=sweeps):
                try:
                    next(census_groups(volume, categorize, sweep_diagnostics=attempts))
                except CensusIncomplete as error:
                    assert error is failure
                else:
                    raise AssertionError("Hard incomplete sweep yielded a result")
            assert attempts == [*expected, {"incomplete": True}]
            assert sweeps.call_count == len(prior) + 1

        interruption = {"interrupted": ["descriptor-table", "observer-process"]}
        attempts = []
        sweeps = Mock(side_effect=[interrupted, interrupted, stable, stable])
        with patch.dict(namespace, diagnostic_sweep=sweeps):
            groups = census_groups(volume, categorize, sweep_diagnostics=attempts)
            assert lifetime_rows(groups, bytes(32))["total"] == 3
        assert sweeps.call_count == 4 and attempts == [interruption, interruption, baseline]

        attempts = []
        sweeps = Mock(side_effect=[interrupted] * 4)
        with patch.dict(namespace, diagnostic_sweep=sweeps):
            groups = census_groups(volume, categorize, sweep_diagnostics=attempts)
            expect_incomplete(lambda: next(groups), "Descriptor census did not stabilize")
        assert sweeps.call_count == 4 and attempts == [interruption] * 4


def census_failure_reporting_self_test():
    attempts = [{"baseline": True}, {"mismatch": ["relevant-descriptors"]}, {"incomplete": True}]
    failure = CensusIncomplete("synthetic path: /fixture/private-proc/123/fd/gallery.jpg")

    def check(stderr):
        def fail(*, sweep_diagnostics):
            sweep_diagnostics.extend(attempts)
            raise failure

        with patch.dict(main.__globals__, census_self_test=fail), \
                patch.object(sys, "argv", ["fixture", "census-self-test"]), patch.object(sys, "stderr", stderr):
            assert main() == 1

    with tempfile.TemporaryFile() as stderr:
        check(stderr)
        stderr.seek(0)
        lines = stderr.read().splitlines()
    assert len(lines) == 1 and len(lines[0]) < DIAGNOSTIC_BYTES
    prefix = b"Census self-test failed: "
    assert lines[0].startswith(prefix)
    assert json.loads(lines[0][len(prefix):]) == {"failure": "incomplete-census", "attempts": attempts}
    check(stderr)  # Closed stream.
    check(None)  # The interpreter can omit stderr when its descriptor is closed.
    with open(os.devnull, "rb") as readonly:
        check(readonly)

    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0), os.fdopen(write_fd, "wb", buffering=0) as blocked:
        os.set_blocking(write_fd, False)
        try:
            while True:
                os.write(write_fd, b"x" * 512)
        except BlockingIOError:
            pass
        os.set_blocking(write_fd, True)
        check(blocked)
        assert os.get_blocking(write_fd)


def census_experiment_reporting_self_test(volume, categorize):
    observer = os.getpid()
    reused, exited, appeared = range(observer + 1, observer + 4)
    own = (1, True, {}, {})
    stable = ({}, {observer: own, reused: own, exited: own})
    changed = ({(1, 2): ("volume-root", None)}, {
        observer: (1, True, {"10": (1, ("9",))}, {}),
        reused: (2, True, {}, {("7", (1, 2), os.O_RDONLY): "hero"}),
        exited: (1, False, {}, {}),
        appeared: own,
    })
    scrubbed = CensusIncomplete("/private-fixture/photo.jpg", events={"pid-reuse": 99999})
    namespace = census_groups.__globals__

    def observe(*, sweep_diagnostics, experiment, strict_window):
        assert experiment
        assert strict_window is None
        list(census_groups(volume, categorize, sweep_diagnostics=sweep_diagnostics, experiment=experiment))

    with tempfile.TemporaryFile() as sink, patch.object(sys, "stdout", sink), \
            patch.dict(namespace, require_host_procfs=lambda: None, census_self_test=observe,
                       diagnostic_sweep=Mock(side_effect=[stable, changed, scrubbed])):
        assert experiment_census_self_test() == 1
        sink.seek(0)
        raw = sink.read()
    assert b"private-fixture" not in raw and b"photo.jpg" not in raw
    report = json.loads(raw)
    assert report["result"] == "incomplete-census"
    baseline, mismatch, incomplete = report["attempts"]
    assert baseline == {"baseline": True}
    assert mismatch["phase"] == "between-sweeps"
    assert all(mismatch["counts"][event] == 1 for event in (
        "process-appeared", "pid-reuse", "process-liveness-change", "task-membership",
        "observer-process", "relevant-holder-membership", "publication-volume",
    ))
    assert incomplete == {"incomplete": True, "phase": "within-sweep", "counts": {"pid-reuse": 9999}}

    timing = volume / "synthetic-sampler-timing"
    timing.write_bytes(b"1700000000.000001 1700000000.000002\n"
                       b"1700000000.000003 1700000000.000005\n"
                       b"1700000000.000006 1700000000.000008\n")
    assert sampler_batches_in_census(timing, [1700000000000003, 1700000000000007]) == 1
    assert sampler_batches_in_census(timing, [1700000000000004, 1700000000000007]) == 0
    assert sampler_batches_in_census(timing, []) == 0
    timing.write_bytes(b"/private-fixture/photo.jpg\n")
    rejected_diagnostic(lambda: sampler_batches_in_census(timing, [1, 2]), "invalid-sampler-timing")

    report_path = volume / "synthetic-census-report"
    for batches, status in ((0, 3), (1, 0)):
        report["sampler-batches-in-census"] = batches
        report_path.write_text(json.dumps(report))
        with tempfile.TemporaryFile() as sink, patch.object(sys, "stdout", sink):
            assert census_experiment_result(report_path, "1", "sampler-active") == status
            sink.seek(0)
            assert json.load(sink) == report
    report["attempts"][1]["counts"]["/private-fixture/photo.jpg"] = 1
    report_path.write_text(json.dumps(report))
    with tempfile.TemporaryFile() as sink, patch.object(sys, "stdout", sink):
        assert census_experiment_result(report_path, "1", "sampler-active") == 2
        assert sink.tell() == 0


def wire_report(request, *, application=None, data=None):
    now = clock_ns()
    scan = {"total": 0, "omitted": 0, "rows": []} if data is None else data
    return scan | {"request": request, "start": now, "end": now, "application": application}


def report_freshness_self_test(scratch):
    run = "a" * 32
    binding = observation_request(run, "article-receipt", clock() + 5)
    scan = wire_report(binding)
    previous_stage = observation_request(run, "startup", clock() + 5)
    replayed = observation_request(run, "article-receipt", clock() + 5)
    end = binding["requested_ns"] - 1
    cases = (
        (scan | {"request": previous_stage}, "observation-request-mismatch"),
        (scan | {"request": replayed}, "observation-request-mismatch"),
        (scan | {"request": binding | {"run": "b" * 32}}, "observation-request-mismatch"),
        (scan | {"request": binding | {"nonce": "c" * 32}}, "observation-request-mismatch"),
        (scan | {"request": binding | {"seq": binding["seq"] + 1}}, "invalid-observation-report"),
        (scan | {"request": binding | {"stage": "hero-receipt"}}, "invalid-observation-report"),
        (scan | {"start": end, "end": end}, "invalid-observation-timing"),
        (scan | {"start": end}, "invalid-observation-timing"),
        (scan | {"start": scan["end"] + 1}, "invalid-observation-timing"),
        (scan | {"end": binding["deadline_ns"]}, "observation-timeout"),
        ({key: value for key, value in scan.items() if key != "request"}, "invalid-observation-report"),
    )
    for report, reason in cases:
        rejected_diagnostic(lambda: read_scan(json.dumps(report).encode(), binding), reason)
    duplicated = b'{"request":null,' + json.dumps(scan).encode()[1:]
    rejected_diagnostic(lambda: read_scan(duplicated, binding), "invalid-observation-report")
    cutoff = clock_ns() - 1
    expired = binding | {"requested_ns": cutoff - 2, "deadline_ns": cutoff}
    timely_body = scan | {"request": expired, "start": cutoff - 1, "end": cutoff - 1}
    rejected_diagnostic(lambda: read_scan(json.dumps(timely_body).encode(), expired), "observation-timeout")

    state_file = scratch / "state"
    lifetime_command("init", state_file, argument="321")
    state = json.loads(state_file.read_text())
    state["application"] = "d" * 32
    state_file.write_text(json.dumps(state))
    gallery = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(65)]

    def publish(_, run, sample):
        marker = {"run": run, "seq": 1, "stage": "article-receipt", "nonce": "a" * 32, "gallery": gallery}
        command = [sys.executable, "-c", "import sys; print(sys.argv[1],flush=True); sys.stdin.readline()", json.dumps(marker)]
        exchange_milestones(command, run, sample, 5)

    def stale(_, request, __):
        expected = json.loads(request)["request"]
        return json.dumps(wire_report(expected, application=state["application"]) | {"start": 0, "end": 0}).encode()

    writer = Mock(wraps=write_line)
    with patch.dict(lifetime_command.__globals__, lifetime_publish=publish, run_lifetime_scan=stale, write_line=writer):
        rejected_diagnostic(lambda: lifetime_command("publish", state_file, scratch, "synthetic"),
                            "article-receipt: invalid-observation-timing")
    writer.assert_not_called()


def transport_self_test(scratch):
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0), os.fdopen(write_fd, "wb", buffering=0) as sink:
        os.set_blocking(write_fd, False)
        try:
            while True:
                os.write(write_fd, b"x" * 512)
        except BlockingIOError:
            pass
        os.set_blocking(write_fd, True)
        rejected_diagnostic(lambda: write_line(sink, b'{"complete":true}', clock() + 0.05,
                                               "observation-output-timeout"), "observation-output-timeout")
        assert os.get_blocking(write_fd)
        rejected_diagnostic(lambda: write_line(sink, b"X" * DIAGNOSTIC_BYTES, clock() + 1,
                                               "observation-output-timeout"), "observation-output-limit")

    launch = subprocess.Popen
    for script, reason, seconds in (
            ("import sys; sys.stdout.write('{')", "invalid-observation-report", 5),
            (f"print('x' * {DIAGNOSTIC_BYTES + 1}, flush=True)", "invalid-observation-report", 5),
            ("import time; time.sleep(5)", "observation-timeout", 0.15)):
        children = []

        def scan_child(_, **kwargs):
            child = launch([sys.executable, "-c", script], **kwargs)
            children.append(child)
            return child

        with patch.object(subprocess, "Popen", side_effect=scan_child):
            rejected_diagnostic(lambda: run_lifetime_scan(scratch, b"{}", clock() + seconds), reason)
        assert all(child.returncode is not None for child in children)


def lifetime_failure_census_self_test(volume):
    observer = os.getpid()
    holder, newcomer = observer + 1, observer + 2
    empty = (1, True, {}, {})
    handle = (("hero", "display-derivative"), "file", False, 1)
    first = ({}, {
        observer: (1, True, {"1": (1, ("3",)), "2": (1, ("4",))}, {}),
        holder: (1, True, {}, {("3", (1, 2), os.O_RDONLY): handle}),
        newcomer: empty,
    })
    changed = ({(1, 3): ("hero", None)}, {
        observer: (1, True, {"1": (1, ("4",))}, {}),
        holder: (2, True, {}, {("3", (1, 3), os.O_RDONLY): handle}),
        newcomer: (1, True, {}, {("9", (1, 4), os.O_RDONLY): handle}),
    })
    interrupted = CensusUnstable("/private-fixture/photo.jpg", "host-process-membership",
                                 events={"process-appeared": 1, "process-disappeared": 2})
    interrupted.observer = True
    unknown = CensusUnstable("/private-fixture/another.jpg")
    incomplete = CensusIncomplete("/private-fixture/photo.jpg", events={"task-membership": 99999})
    binding = observation_request("a" * 32, "hero-redirect", clock() + 5)
    request = json.dumps({"request": binding, "salt": "0" * 64, "gallery": [],
                          "pid": holder, "application": "b" * 32}).encode("ascii")

    def scan_app(_pid, _salt, application, _stage, _volume, scan):
        return scan() | {"application": application}

    namespace = lifetime_scan.__globals__
    for sweeps, status in (
            ([first, changed, interrupted, unknown], 3),
            ([first, incomplete], 2),
            ([first, first], None)):
        sweep = Mock(side_effect=sweeps)
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors, \
                patch.dict(namespace, require_host_procfs=lambda: None, scan_application=scan_app,
                           diagnostic_sweep=sweep), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(request))), \
                patch.object(sys, "stdout", output), patch.object(sys, "stderr", errors), \
                patch.object(sys, "argv", ["fixture", "lifetime-scan", str(volume)]):
            assert main() == status
            assert sweep.call_count == len(sweeps)
            output.seek(0)
            errors.seek(0)
            if status is None:
                assert not errors.read()
                assert read_scan(output.read(), binding)["total"] == 1
                continue
            assert not output.read()
            raw = errors.read()
            assert b"/private-fixture" not in raw and b"photo.jpg" not in raw
            errors.seek(0)
            attempts = read_lifetime_failure(errors.fileno(), binding, LIFETIME_CENSUS_FAILURES[status], clock() + 1)
            if status == 2:
                assert attempts == [{"baseline": True}, {"incomplete": True, "phase": "within-sweep",
                                                           "counts": {"task-membership": 9999}}]
                continue
            baseline, mismatch, churn, unclassified = attempts
            assert baseline == {"baseline": True}
            assert mismatch["phase"] == "between-sweeps"
            assert set(mismatch["mismatch"]) >= {"descriptor-table", "relevant-holder-membership",
                                                 "relevant-descriptors", "pid-reuse", "task-membership",
                                                 "publication-volume", "observer-process"}
            assert churn == {"interrupted": ["host-process-membership", "observer-process"], "phase": "within-sweep",
                             "counts": {"host-process-membership": 1, "observer-process": 1,
                                        "process-appeared": 1, "process-disappeared": 2}}
            assert unclassified == {"interrupted": ["unclassified-instability"], "phase": "within-sweep",
                                    "counts": {"unclassified-instability": 1}}


def lifetime_failure_transport_self_test(volume):
    binding = observation_request("a" * 32, "hero-redirect", clock() + 15)
    request = json.dumps({"request": binding}).encode("ascii")
    unstable = LIFETIME_CENSUS_FAILURES[3]
    incomplete = LIFETIME_CENSUS_FAILURES[2]
    baseline = {"baseline": True}
    mismatch = {"mismatch": ["descriptor-table"], "phase": "between-sweeps", "counts": {"descriptor-table": 1}}
    interrupted = {"interrupted": ["host-process-membership"], "phase": "within-sweep",
                   "counts": {"host-process-membership": 1}}
    matched = {"matched": True, "phase": "between-sweeps"}
    terminal = {"incomplete": True, "phase": "within-sweep", "counts": {}}
    exhausted = [baseline, mismatch, mismatch, mismatch]
    valid = {"request": binding, "failure": unstable, "attempts": exhausted}
    hard = valid | {"failure": incomplete, "attempts": [terminal]}

    def wire(record):
        return json.dumps(record).encode("ascii") + b"\n"

    sequence_cases = (
        ("unstable with hard incomplete", 3, [baseline, mismatch, mismatch, terminal], False),
        ("unstable with match and trailing attempts", 3, [baseline, matched, mismatch, mismatch], False),
        ("unstable with match at the limit", 3, [baseline, mismatch, mismatch, matched], False),
        ("short unstable sequence", 3, [baseline, mismatch, mismatch], False),
        ("four completed attempts without a match", 3, exhausted, True),
        ("incomplete first attempt", 2, [terminal], True),
        ("incomplete after a replacement baseline", 2, [baseline, interrupted, baseline, terminal], True),
        ("trailing attempt after incomplete", 2, [baseline, terminal, interrupted], False),
        ("mismatch without baseline", 3, [mismatch, mismatch, mismatch, mismatch], False),
        ("interruption resets baseline", 3, [baseline, interrupted, baseline, mismatch], True),
        ("mismatch after interruption without replacement baseline", 3, [baseline, interrupted, mismatch, mismatch], False),
        ("repeated interruptions exhaust attempts", 3, [interrupted] * 4, True),
        ("duplicate baseline without interruption", 3, [baseline, baseline, mismatch, mismatch], False),
        ("hard failure after matching sweep", 2, [baseline, matched, terminal], False),
        ("zero unstable attempts", 3, [], False),
        ("hard failure outside observed sweeps", 2, [], False),
        ("more than four attempts", 3, [interrupted] * 5, False),
        ("unstable sequence under hard exit status", 2, exhausted, False),
    )
    cases = (
        (wire(valid), 0, None, False),
        (wire(valid), 4, None, False),
        (b"", 3, None, False),
        (b'{"private":"/private-fixture/photo.jpg"}\n', 3, None, False),
        (b"x" * (LIFETIME_FAILURE_BYTES + 1), 3, None, False),
        (wire(valid) + b"surplus", 3, None, False),
        (wire(valid)[:-1], 3, None, False),
        (wire(valid | {"request": binding | {"nonce": "c" * 32}}), 3, None, False),
        (wire(valid | {"request": observation_request(binding["run"], "hero-receipt", clock() + 1)}), 3, None, False),
        (wire(valid | {"attempts": [{"interrupted": ["/private-fixture"], "phase": "within-sweep",
                                     "counts": {"/private-fixture": 1}}]}), 3, None, False),
        (wire(hard), 3, None, False),
        (wire(valid), 2, None, False),
        (wire(valid), 3, None, "close"),
        (wire(valid), 3, None, "allocate"),
    )
    launch = subprocess.Popen
    pipe = os.pipe
    close = os.close
    checks = [("transport", *case) for case in cases]
    checks.extend((label, wire(valid | {"failure": LIFETIME_CENSUS_FAILURES[status], "attempts": attempts}),
                   status, attempts if accepted else None, False)
                  for label, status, attempts, accepted in sequence_cases)
    for label, raw, status, accepted, fault in checks:
        reader = None
        first_pipe = True

        def diagnostic_pipe():
            nonlocal first_pipe, reader
            if not first_pipe:
                return pipe()
            first_pipe = False
            if fault == "allocate":
                raise OSError("/private-fixture/no-pipe")
            reader, writer = pipe()
            return reader, writer

        def close_diagnostic(fd):
            close(fd)
            if fault == "close" and fd == reader:
                raise OSError("/private-fixture/failed-close")

        def scan_child(_, **kwargs):
            script = ("import os, sys; status = int(sys.argv[2]); os.set_blocking(2, False); "
                      "os.write(2, bytes.fromhex(sys.argv[1])); "
                      "os.write(1, b'{\"success\":true}\\n') if not status else None; sys.exit(status)")
            return launch([sys.executable, "-c", script, raw.hex(), str(status)], **kwargs)

        with tempfile.TemporaryFile() as log, patch.object(subprocess, "Popen", side_effect=scan_child), \
                patch.object(sys, "stderr", log), patch.object(os, "pipe", diagnostic_pipe), \
                patch.object(os, "close", close_diagnostic):
            if not status:
                assert run_lifetime_scan(volume, request, clock() + 1) == b'{"success":true}'
                assert log.tell() == 0
                continue
            if status == 4:
                rejected_diagnostic(lambda: run_lifetime_scan(volume, request, clock() + 1),
                                    "application-identity-unverified")
                assert log.tell() == 0
                continue
            reason = LIFETIME_CENSUS_FAILURES[status]
            rejected_diagnostic(lambda: run_lifetime_scan(volume, request, clock() + 1), reason)
            log.seek(0)
            report = {"stage": "hero-redirect", "failure": reason}
            assert json.load(log) == report | ({"diagnostics": "unavailable"} if accepted is None
                                              else {"attempts": accepted}), label

    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as source, os.fdopen(write_fd, "wb", buffering=0) as sink:
        os.set_blocking(write_fd, False)
        try:
            while True:
                os.write(write_fd, b"x" * 512)
        except BlockingIOError:
            pass
        with patch.object(sys, "stderr", source):
            write_lifetime_failure(valid, clock() + 1)
        os.set_blocking(write_fd, True)
        with patch.object(sys, "stderr", sink):
            write_lifetime_failure(valid, clock() + 1)
            assert os.get_blocking(write_fd)
            sink.close()
            write_lifetime_failure(valid, clock() + 1)
        assert set(source.read()) == {ord("x")}
    with tempfile.TemporaryFile() as log, patch.object(sys, "stderr", log):
        write_lifetime_failure(valid, clock() - 1)
        assert log.tell() == 0


def owner_attribution_self_test(root):
    proc, groups = root / "proc", root / "groups"
    ffg = "/system.slice/docker-" + "a" * 64 + ".scope"
    docker = DOCKER_GROUPS[0]
    salt = bytes(32)
    request = {"attribution": [32, 32, 31], "pid": 50, "application": opaque_id(salt, 50, 50),
               "request": {"stage": "hero-receipt"}}

    def process(pid, parent, group="/other", *, started=None):
        directory = proc / str(pid)
        directory.mkdir(parents=True, exist_ok=True)
        fields = [b"S", str(parent).encode(), *([b"0"] * 17), str(started or pid).encode()]
        (directory / "stat").write_bytes(b"0 (same private name) " + b" ".join(fields))
        (directory / "cgroup").write_text(f"0::{group}\n")

    for pid, parent in ((30, 0), (31, 30), (32, 31), (33, 32), (70, 0)):
        process(pid, parent)
    process(50, 0, ffg)
    process(51, 50, ffg)
    process(60, 0, docker)
    process(61, 0, docker)
    for group, members in ((ffg, "50\n51\n"), (docker, "60\n")):
        directory = groups / group.lstrip("/")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "cgroup.procs").write_text(members)
    namespace = owner_evidence.__globals__
    with patch.dict(namespace, PROC=proc, CGROUP_ROOT=groups, clock=lambda: 1), patch.object(os, "getpid", return_value=33):
        before = owner_evidence(request, salt, 2)
        unchanged = owner_evidence(request, salt, 2)
        redirect = owner_evidence(request | {"request": {"stage": "hero-redirect"}}, salt, 2)
        process(51, 0)
        process(32, 30, started=320)
        (proc / "60" / "stat").unlink()
        changed = owner_evidence(request, salt, 2)
        removed = owner_evidence(request | {"request": {"stage": "after-removal"}}, salt, 2)
    roles = {pid: next(iter(proof))[0] for (pid, _), proof in before.items()}
    assert roles == {30: "runner-host", 31: "runner-host", 32: "scanner-supervisor", 33: "scanner-supervisor",
                     50: "ffg", 51: "ffg", 60: "docker"}
    assert before == unchanged == redirect
    assert not ({(30, 30), (31, 31), (32, 32), (51, 51), (60, 60)} & changed.keys())
    assert (33, 33) in changed and (50, 50) not in removed

    first = ({}, {51: (51, True, {str(i): (i, ("7",)) for i in range(12)}, {})})
    second = ({}, {51: (51, True, {str(i): (i, ("8",)) for i in range(12)}, {})})
    counts, owners = {}, {}
    mismatch = census_snapshot_changes(first, second, counts, owners)
    assert counts == {"host-process-without-observed-publication-handles": 1, "descriptor-table": 12}
    assert owners == {(51, 51): 12}
    attempt = {"mismatch": mismatch, "counts": counts, "phase": "between-sweeps"}
    owner_report([attempt], {0: owners}, before, unchanged, salt)
    token = opaque_id(salt, "owner", 51, 51)
    assert attempt["owners"] == {"rows": [[token, "ffg", 12]], "omitted": 0, "role_totals": {"ffg": [1, 12]}}
    assert valid_owner_report(attempt)
    for altered in ([51, "ffg", 12], [token, "/private-path", 12], [token, "ffg", 11]):
        assert not valid_owner_report(attempt | {"owners": attempt["owners"] | {"rows": [altered]}})
    owner_report([attempt], {0: owners}, before, changed, salt)
    assert attempt["owners"]["rows"] == [[token, "unknown", 12]]
    owner_report([attempt], {0: {(70, 70): 12}}, before, unchanged, salt)
    assert attempt["owners"]["rows"][0][1] == "unknown"

    for replacement in ((90, True, second[1][51][2], {}), (51, True, {}, {}), None):
        counts, owners = {}, {}
        categories = census_snapshot_changes(first, ({}, {} if replacement is None else {51: replacement}), counts, owners)
        if replacement is not None and replacement[0] == 90:
            assert "pid-reuse" in categories and owners == {(51, None): 12}
        else:
            assert categories and not owners

    hosts = range(100, 106)
    snapshots = [({}, {pid: (pid, True, {"1": (1, (slot,))}, {}) for pid in hosts}) for slot in ("3", "4")]
    counts, owners = {}, {}
    mismatch = census_snapshot_changes(*snapshots, counts, owners)
    assert counts["descriptor-table"] == len(owners) == 6
    proof = {(105, 105): {("docker", "bounded-proof")}}
    many = {"mismatch": mismatch, "counts": counts, "phase": "between-sweeps"}
    owner_report([many], {0: owners}, proof, proof, salt)
    assert many["owners"]["rows"][0] == [opaque_id(salt, "owner", 105, 105), "docker", 1]
    assert many["owners"]["role_totals"] == {"docker": [1, 1], "unknown": [5, 5]}
    assert many["owners"]["omitted"] == 1 and valid_owner_report(many)
    proof.update({(pid, pid): {("docker", "bounded-proof")} for pid in range(100, 106)})
    proof[(100, 100)] = {("ffg", "bounded-proof")}
    owner_report([many], {0: owners}, proof, proof, salt)
    capped = many["owners"]
    assert len(capped["rows"]) == 5 and all(row[1] == "docker" for row in capped["rows"])
    assert capped["role_totals"] == {"docker": [5, 5], "ffg": [1, 1]}
    assert capped["omitted"] == 1 and valid_owner_report(many)
    owner_report([many], {0: dict(reversed(tuple(owners.items())))}, proof, proof, salt)
    assert many["owners"] == capped

    interruptions = task_owner_continuity_self_test(proc, before, salt)

    binding = observation_request("b" * 32, "hero-receipt", clock() + 5)
    payload = request | {"request": binding, "salt": salt.hex(), "gallery": []}
    incomplete = CensusIncomplete("/private-path")
    mixed = [({}, {pid: (pid, True, {str(i): (i, (slot,)) for i in range(12 if pid == 51 else 1)}, {})
                   for pid in (31, 33, 51, 60, 61, 70)}) for slot in ("3", "4")]
    mixed_totals = {"ffg": [1, 12], "docker": [1, 1], "runner-host": [1, 1], "scanner-supervisor": [1, 1],
                    "unknown": [2, 2]}
    for sequence, status, totals in (
            ([first, first], None, None), ([*mixed, mixed[-1]], None, mixed_totals),
            ([first, second, interruptions["gone"], first], 3, {"ffg": [1, 12]}),
            ([first, second, interruptions["live"], first], 3, {"ffg": [1, 12]}),
            ([first, second, incomplete], 2, {"ffg": [1, 12]}),
            ([first, second, incomplete], 2, None)):
        for enabled in (False, True):
            probe = Mock(return_value=before)
            sweep = Mock(side_effect=sequence)
            body = payload if enabled else {key: value for key, value in payload.items() if key != "attribution"}
            capture = Mock(wraps=owner_report, side_effect=ValueError("/private-path") if status == 2 and not totals else None)
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, \
                    patch.dict(namespace, require_host_procfs=lambda: None, diagnostic_sweep=sweep, owner_evidence=probe,
                               owner_report=capture,
                               scan_application=lambda _p, _s, app, _stage, _v, scan: scan() | {"application": app}), \
                    patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(body).encode()))), \
                    patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr), \
                    patch.object(sys, "argv", ["fixture", "lifetime-scan", str(root)]):
                observed = main()
                assert (observed, sweep.call_count) == (status, len(sequence)), (status, enabled, observed, sweep.call_count)
                expected_probes = 1 + (len(sequence) > 2) if enabled else 0
                assert probe.call_count == expected_probes
                stdout.seek(0)
                assert bool(stdout.read()) == (status is None)
                stderr.seek(0)
                raw = stderr.read()
                assert not any(value in raw for value in (b"/private-path", b"same private name", ffg.encode()))
                if enabled or status is not None:
                    report = json.loads(raw)
                    expected_reason = LIFETIME_CENSUS_FAILURES.get(status, "stable-descriptor-census")
                    assert report["failure"] == expected_reason
                    assert valid_lifetime_failure_attempts(report["attempts"], report["failure"])
                    attempts = report["attempts"]
                    if len(sequence) == 2:
                        assert attempts == [{"baseline": True}, {"matched": True, "phase": "between-sweeps"}]
                    assert ("owners" in attempts[1]) == (enabled and totals is not None)
                    if enabled and totals:
                        reported = attempts[1]["owners"]
                        assert reported["role_totals"] == totals
                        assert len(reported["rows"]) == (5 if totals == mixed_totals else 1)
                        assert reported["omitted"] == (1 if totals == mixed_totals else 0)
                    if status == 3:
                        assert "interrupted" in attempts[2] and attempts[3] == {"baseline": True}
                        if enabled:
                            missing = sequence[2] is interruptions["gone"]
                            expected = [None, "unknown", 1] if missing else [token, "ffg", 1]
                            assert attempts[2]["owners"]["rows"] == [expected]
                    if status == 2:
                        assert attempts[-1]["incomplete"] and "owners" not in attempts[-1]
                    stderr.seek(0)
                    assert read_lifetime_failure(stderr.fileno(), binding, report["failure"], clock() + 1,
                                                 attribution=enabled) == attempts
                    if enabled and totals:
                        stderr.seek(0)
                        assert read_lifetime_failure(stderr.fileno(), binding, report["failure"], clock() + 1) is None
                        stderr.seek(0)
                        report["attempts"][1]["owners"]["rows"][0][0] = "/private-path"
                        stderr.write(json.dumps(report).encode("ascii") + b"\n")
                        stderr.truncate()
                        stderr.seek(0)
                        assert read_lifetime_failure(stderr.fileno(), binding, report["failure"], clock() + 1,
                                                     attribution=True) is None


def task_owner_continuity_self_test(proc, evidence, salt):
    task = proc / "51" / "task" / "52"
    directory = task / "fd"
    directory.mkdir(parents=True)
    target = proc / "unrelated"
    target.touch()
    (directory / "12").symlink_to(target)
    state = TaskState(b"S", 1, 52)
    original_iterdir = Path.iterdir
    interruptions = {}
    for case, final in (("gone", None), ("unverified", CensusIncomplete("private task")), ("live", state)):
        second = FileNotFoundError() if case == "gone" else iter(())
        listings = Mock(side_effect=[original_iterdir(directory), second])
        verify = Mock(side_effect=[state, final])

        def list_directory(path):
            return listings() if path == directory else original_iterdir(path)

        with patch.object(Path, "iterdir", list_directory), \
                patch.dict(task_descriptors.__globals__, same_task=verify, diagnostic_descriptor=lambda *_: None):
            try:
                task_descriptors(task, state, {}, proc, (0, 0), True, 51, capture_owner=True)
            except CensusUnstable as error:
                assert error.category == "descriptor-table" and listings.call_count == verify.call_count == 2
                owner = (51, 51) if case == "live" else None
                assert error.owner == owner
                attempt = {"interrupted": ["descriptor-table"], "phase": "within-sweep", "counts": {"descriptor-table": 1}}
                owner_report([attempt], {0: {error.owner or (0, None): 1}}, evidence, evidence, salt)
                assert attempt["owners"]["rows"][0][1] == ("ffg" if owner else "unknown")
                interruptions[case] = error
            else:
                raise AssertionError("changing slots were accepted")
    return interruptions


def stable_attribution_transport_self_test(root, stage):
    state_file = root / f"attribution-state-{stage}.json"
    lifetime_command("init", state_file, argument="321")
    state = json.loads(state_file.read_text()) | {"application": "a" * 32}
    child_code = """
import json, sys, time
case = sys.argv[1]
request = json.load(sys.stdin)
binding = request["request"]
now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
report = {"request": binding, "start": now, "end": now, "total": 0, "omitted": 0, "rows": [],
          "application": request["application"]}
if case == "invalid-application":
    report["application"] = "b" * 32
if case in ("invalid-with-sideband", "success"):
    print(json.dumps({"request": binding, "failure": "stable-descriptor-census",
                      "attempts": [{"baseline": True}, {"matched": True, "phase": "between-sweeps"}]}),
          file=sys.stderr, flush=True)
if case != "missing":
    text = {"empty-object":"{}", "malformed":"{bad", "invalid-with-sideband":"{}"}.get(case, json.dumps(report))
    print(text, end="" if case == "truncated" else "\\n")
sys.exit(3 if case == "nonzero" else 0)
"""
    launch = subprocess.Popen
    for case, error in (
            ("empty-object", "invalid-observation-report"), ("malformed", "invalid-observation-report"),
            ("invalid-application", "application-identity-unverified"),
            ("invalid-with-sideband", "invalid-observation-report"), ("missing", "invalid-observation-report"),
            ("truncated", "invalid-observation-report"), ("nonzero", "unstable-descriptor-census"),
            ("success", None)):
        state_file.write_text(json.dumps(state))

        def scan_child(_command, **kwargs):
            return launch([sys.executable, "-c", child_code, case], **kwargs)

        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, \
                patch.object(subprocess, "Popen", side_effect=scan_child), \
                patch.dict(os.environ, RECOVERY_ATTRIBUTION_SHELL="321"), \
                patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
            observe = lambda: lifetime_command("sample", state_file, root, stage)
            if error:
                rejected_diagnostic(observe, f"{stage}: {error}")
                stdout.seek(0)
                assert not stdout.read()
                stderr.seek(0)
                assert b"stable-descriptor-census" not in stderr.read().replace(b"unstable-descriptor-census", b"")
            else:
                observe()
                stderr.seek(0)
                report = json.load(stderr)
                assert report["stage"] == stage and report["result"] == "stable-descriptor-census"
                assert report["attempts"][-1]["matched"]


def owner_stage_selection_self_test(root):
    state_file = root / "owner-stage-state.json"
    lifetime_command("init", state_file, argument="321")
    state = json.loads(state_file.read_text()) | {"application": "a" * 32}
    expected_stages = {"hero-redirect", "hero-receipt", "after-removal"}

    def scan(_volume, request, _deadline, **options):
        request = json.loads(request)
        binding = request["request"]
        assert binding["stage"] == stage
        assert ("attribution" in request) == ("stable_report" in options) == enabled, (stage, enabled)
        now = clock_ns()
        application = None if stage in STOP_STAGES else state["application"]
        return json.dumps({"request": binding, "start": now, "end": now, "total": 0, "omitted": 0,
                           "rows": [], "application": application}).encode("ascii")

    for shell in ("", "321"):
        for stage in STAGES:
            enabled = bool(shell) and stage in expected_stages
            state_file.write_text(json.dumps(state))
            with tempfile.TemporaryFile() as stdout, patch.object(sys, "stdout", stdout), \
                    patch.dict(os.environ, RECOVERY_ATTRIBUTION_SHELL=shell), \
                    patch.dict(lifetime_command.__globals__, run_lifetime_scan=Mock(side_effect=scan)) as bindings:
                lifetime_command("sample", state_file, root, stage)
                bindings["run_lifetime_scan"].assert_called_once()


def lifetime_self_test():
    salt = bytes(32)
    gallery = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(65)]
    category = lambda relative: diagnostic_category(relative, set(gallery))
    assert category(Path("uploads", ".media", "post", "0")) == ("gallery", None)
    assert category(Path("uploads", ".media", "post", "different")) == ("post-media", None)
    assert category(Path("uploads", "hero", "current-hero-og.webp")) == ("hero", "social-derivative")
    assert category(Path("uploads", "temp", "fixture")) == ("temporary-upload", None)
    assert category(Path("blog.db-wal")) == ("wal", None)
    milestone_self_test(gallery)

    value = (("temporary-upload", None), "file", True, 100)
    original = ("3", (1, 2), os.O_WRONLY)
    reused = ("3", (1, 9), os.O_WRONLY)
    directory = ("5", (1, 3), os.O_RDONLY)
    scan = lifetime_rows([(123, {original: value, ("4", (1, 2), os.O_WRONLY): value, reused: value,
                                 directory: (("other-uploads", None), "directory", False, 100)}),
                          (456, {original: value})], salt)
    app = opaque_id(salt, 123, 100)
    expected = observation_request("a" * 32, "startup", clock() + 5)
    scan.update(request=expected, start=clock_ns(), end=clock_ns(), application=app)
    rows = scan["rows"]
    assert scan["total"] == len({row["descriptor"] for row in rows}) == 5
    assert len({row["process"] for row in rows}) == 2
    assert len([row for row in rows if row["deleted"] and row["access"] == "write-only"]) == 4
    assert len([row for row in rows if row["kind"] == "directory"]) == 1
    assert read_scan(json.dumps(scan).encode(), expected) == scan
    for malformed in (b"<invalid>", b" " * (DIAGNOSTIC_BYTES + 1),
                      json.dumps(scan | {"omitted": 1}).encode(),
                      json.dumps(scan | {"rows": [dict(rows[0], descriptor="unexpected")]}).encode(),
                      json.dumps(scan | {"rows": [rows[0]] * 5}).encode()):
        rejected_diagnostic(lambda: read_scan(malformed, expected), "invalid-observation-report")
    many = {(str(i), (1, i), os.O_WRONLY): value for i in range(DIAGNOSTIC_ROWS + 1)}
    overflow = lifetime_rows([(123, many), (456, {original: value})], salt)
    assert overflow["total"] == DIAGNOSTIC_ROWS + 2 and overflow["omitted"] == 2
    assert len(overflow["rows"]) == DIAGNOSTIC_ROWS
    rejected_diagnostic(lambda: require_shutdown_rows(scan["total"]), "surviving-publication-descriptors")
    require_shutdown_rows(0)
    state = {"start": 0, "pid": 123, "application": app, "history": {}}
    first = json.loads(observation_report("startup", scan, state, None))
    assert [row["pid"] for row in first["rows"] if row["holder"] == "unexpected"] == [456]
    assert not any(row["observed_again"] for row in first["rows"])
    with patch.dict(observation_report.__globals__, DIAGNOSTIC_BYTES=64):
        rejected_diagnostic(lambda: observation_report("startup", scan, state, None), "observation-output-limit")
    new_process = rows[0] | {"process": opaque_id(salt, 123, 101), "descriptor": "b" * 32}
    later_scan = scan | {"start": 10**9, "end": 10**9, "total": 2, "rows": [rows[0], new_process]}
    later = json.loads(observation_report("idle-1s", later_scan, state, (1000, 0)))
    assert later["idle_elapsed_ms"] == 1000 and later["rows"][0]["observed_again"]
    assert later["rows"][0]["first"]["stage"] == "startup" and later["rows"][0]["last"]["stage"] == "idle-1s"
    assert later["rows"][1]["holder"] == "unexpected"
    sample_id = lifetime_rows([(123, {original: value})], salt)["rows"][0]["descriptor"]
    assert sample_id != lifetime_rows([(123, {original: value})], bytes([1]) * 32)["rows"][0]["descriptor"]
    assert sample_id != lifetime_rows([(123, {reused: value})], salt)["rows"][0]["descriptor"]

    old, recycled = TaskState(b"S", 1, 100), TaskState(b"S", 1, 101)
    namespace = scan_application.__globals__
    with patch.dict(namespace, task_state=lambda _: recycled):
        rejected_diagnostic(lambda: scan_application(123, salt, app, "hero-receipt", None, lambda: {}),
                            "application-identity-unverified")
        assert scan_application(123, salt, app, "after-stop", None, lambda: {}) == {"application": None}
    states = iter([old, recycled])
    with patch.dict(namespace, task_state=lambda _: next(states)):
        rejected_diagnostic(lambda: scan_application(123, salt, app, "hero-receipt", None, lambda: {}),
                            "application-identity-unverified")

    with tempfile.TemporaryDirectory(prefix="recovery-lifetime-") as temp:
        volume = Path(temp)
        mount = volume / "mock-proc" / "123" / "root/app/data"
        mount.parent.mkdir(parents=True)
        mount.symlink_to(volume)
        with patch.dict(namespace, PROC=volume / "mock-proc", task_state=lambda _: old):
            assert scan_application(123, salt, None, "startup", volume, lambda: {}) == {"application": app}
            rejected_diagnostic(lambda: scan_application(123, salt, None, "startup", mount.parent, lambda: {}),
                                "application-identity-unverified")
        state_file = volume / "state.json"
        lifetime_command("init", state_file, argument="321")
        for reason in ("observation-timeout", "invalid-observation-report"):
            def unavailable(*args):
                raise DiagnosticError(reason)
            with patch.dict(lifetime_command.__globals__, run_lifetime_scan=unavailable):
                rejected_diagnostic(lambda: lifetime_command("sample", state_file, volume, "startup"), "startup: " + reason)
        launch = subprocess.Popen
        for script, reason, seconds in (
                (f"print('x' * {DIAGNOSTIC_BYTES + 1}, flush=True)", "invalid-observation-report", 5),
                ("import time; time.sleep(5)", "observation-timeout", 0.1)):
            def scan_child(_, **kwargs):
                return launch([sys.executable, "-c", script], **kwargs)
            with patch.object(subprocess, "Popen", side_effect=scan_child):
                rejected_diagnostic(lambda: run_lifetime_scan(volume, b"{}", clock() + seconds), reason)
        def with_overflow(_, request, deadline):
            formatted = overflow | {"request": json.loads(request)["request"], "start": clock_ns(),
                                    "end": clock_ns(), "application": app}
            return json.dumps(formatted).encode()

        with tempfile.TemporaryFile() as captured:
            with patch.dict(lifetime_command.__globals__, run_lifetime_scan=with_overflow), patch.object(sys, "stdout", captured):
                rejected_diagnostic(lambda: lifetime_command("sample", state_file, volume, "startup"),
                                    "startup: observation-rows-omitted")
            captured.seek(0)
            report = json.load(captured)
            assert report["total"] == DIAGNOSTIC_ROWS + 2 and report["omitted"] == 2 and not report["complete"]
        descriptor_race_self_test(volume, category)
        descriptor_table_self_test(volume / "descriptor-table", category)
        departing_holder_self_test(volume / "late-holder", category, reuse_slot=False)
        departing_holder_self_test(volume / "reused-holder-slot", category, reuse_slot=True)
        census_stability_diagnostics_self_test(volume, category)
        census_failure_reporting_self_test()
        census_experiment_reporting_self_test(volume, category)
        report_freshness_self_test(volume)
        transport_self_test(volume)
        lifetime_failure_census_self_test(volume)
        lifetime_failure_transport_self_test(volume)
        owner_stage_selection_self_test(volume)
        owner_attribution_self_test(volume / "owners")
        for stage, reason in (("hero-redirect", "observation-timeout"), ("hero-receipt", "unstable-descriptor-census")):
            stable_attribution_transport_self_test(volume, stage)
            publication_cleanup_precedence_self_test(volume, gallery, stage, reason)

    census_policy_self_test()
    print("Portable lifetime controls passed: milestone binding and deadlines, descriptor races and identity, "
          "strict counts and reports, and surviving descriptors")


def volume_tree(volume):
    entries = [volume, *sorted(volume.rglob("*"))]
    counts = {"files": 0, "directories": 0, "logicalBytes": 0, "allocatedBytes": 0}
    for entry in entries:
        info = entry.lstat()
        if stat.S_ISDIR(info.st_mode):
            counts["directories"] += 1
        elif stat.S_ISREG(info.st_mode):
            counts["files"] += 1
            counts["logicalBytes"] += info.st_size
        else:
            raise ValueError("Unexpected non-file/non-directory in disposable data")
        counts["allocatedBytes"] += info.st_blocks * 512
    return counts


def digest(file):
    with file.open("rb") as stream:
        result = hashlib.sha256()
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


def require_digest(file, expected, label):
    if digest(file) != expected:
        raise ValueError(label + " checksum mismatch")


def expect_truncated(original):
    with original.open("rb") as source:
        prefix = source.read(128)
        if len(prefix) != 128 or not source.read(1):
            raise ValueError("Expected a complete source archive longer than 128 bytes")
    with tempfile.TemporaryDirectory(prefix="recovery-archive-") as directory:
        truncated = Path(directory) / "truncated.tar.gz"
        truncated.write_bytes(prefix)
        try:
            archive_check(truncated)
        except EOFError:
            print("Truncated gzip rejected at the archive validator")
        else:
            raise AssertionError("Truncated gzip archive was accepted")


def uploads_inventory(volume):
    root = volume / "uploads"
    entries = []
    for entry in sorted(root.rglob("*")):
        info = entry.lstat()
        name = entry.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            entries.append([name, "directory"])
        elif stat.S_ISREG(info.st_mode):
            entries.append([name, info.st_size, digest(entry)])
        else:
            raise ValueError("Unexpected entry in uploads inventory")
    return entries


def check_private(volume):
    for entry in (volume, *volume.rglob("*")):
        info = entry.lstat()
        if stat.S_ISDIR(info.st_mode):
            expected = 0o700
        elif stat.S_ISREG(info.st_mode):
            expected = 0o600
        else:
            raise ValueError("Unexpected entry in restored volume")
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (1001, 1001, expected):
            raise ValueError("Unexpected restored ownership or mode")
    print("Volume ownership and private modes verified")


def self_test():
    census_policy_self_test()

    def fixture(name, kind=tarfile.REGTYPE):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            root = tarfile.TarInfo("uploads")
            root.type = tarfile.DIRTYPE
            archive.addfile(root)
            member = tarfile.TarInfo(name)
            member.type = kind
            archive.addfile(member)
        stream.seek(0)
        return tarfile.open(fileobj=stream, mode="r")

    with fixture("uploads/example.webp") as archive:
        members(archive)
    # In-memory records only. Extraction is never attempted.
    for name, kind in (("/synthetic-example", tarfile.REGTYPE),
                       ("uploads/example", tarfile.SYMTYPE),
                       ("uploads/hardlink", tarfile.LNKTYPE)):
        with fixture(name, kind) as archive:
            try:
                members(archive)
            except ValueError as error:
                assert str(error) == "Unsafe backup archive member"
                continue
            raise AssertionError("Unsafe backup metadata was accepted")
    with tempfile.TemporaryDirectory(prefix="recovery-checksums-") as directory:
        for label in ("Backup artifact", "Restored database"):
            file = Path(directory) / "synthetic"
            file.write_bytes(b"expected")
            expected = digest(file)
            require_digest(file, expected, label)
            file.write_bytes(b"modified")
            try:
                require_digest(file, expected, label)
            except ValueError as error:
                assert str(error) == label + " checksum mismatch"
            else:
                raise AssertionError("Modified synthetic file passed " + label + " verification")
    print("Archive metadata (absolute member, symlink, hardlink) and source/target digest controls passed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("archive", "archive-truncation", "census", "writer-census",
                                             "functional-writer-census", "writer-report", "census-self-test",
                                             "census-experiment-result",
                                             "lifetime", "lifetime-scan", "lifetime-self-test",
                                             "tree", "db-digest", "verify-digest", "uploads", "private", "self-test"))
    parser.add_argument("path", nargs="?", type=Path)
    parser.add_argument("expected", nargs="?")
    parser.add_argument("label", nargs="?")
    parser.add_argument("--experiment-report", action="store_true")
    parser.add_argument("--sampler-timing", type=Path)
    args = parser.parse_args()
    if args.experiment_report and args.mode != "census-self-test":
        parser.error("--experiment-report requires census-self-test")
    if args.sampler_timing is not None and not args.experiment_report:
        parser.error("--sampler-timing requires --experiment-report")
    if args.mode == "self-test":
        self_test()
    elif args.mode == "archive":
        archive_check(args.path)
    elif args.mode == "archive-truncation":
        expect_truncated(args.path)
    elif args.mode == "census-experiment-result":
        return census_experiment_result(args.path, args.expected, args.label)
    elif args.mode == "census-self-test":
        if args.experiment_report:
            return experiment_census_self_test(args.sampler_timing)
        attempts = []
        try:
            census_self_test(sweep_diagnostics=attempts)
        except CensusIncomplete as error:
            if sys.stderr is not None:
                failure = "unstable-census" if isinstance(error, CensusUnstable) else "incomplete-census"
                report = {"failure": failure, "attempts": attempts}
                try:
                    write_line(sys.stderr, ("Census self-test failed: " + json.dumps(report)).encode("ascii"),
                               clock() + 0.25, "diagnostic-error-delivery-timeout")
                except (DiagnosticError, OSError, ValueError):
                    pass
            return 1
    elif args.mode == "lifetime-self-test":
        lifetime_self_test()
    elif args.mode == "lifetime-scan":
        try:
            lifetime_scan(args.path)
        except CensusUnstable:
            return 3
        except CensusIncomplete:
            return 2
        except DiagnosticError as error:
            return {"application-identity-unverified": 4, "observation-timeout": 124}.get(str(error), 1)
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            return 1
    elif args.mode == "lifetime":
        # This command is called only by the isolated recovery runner.
        if args.label is None:
            parser.error("lifetime requires an action")
        action, _, argument = args.label.partition(":")
        def controller_timeout(_signal, _frame):
            raise DiagnosticError("controller-timeout")
        signal.signal(signal.SIGTERM, controller_timeout)
        try:
            lifetime_command(action, args.path, args.expected, argument)
        except DiagnosticError as error:
            lifetime_error(str(error))
            return 1
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            lifetime_error("command-or-state-error")
            return 1
    elif args.mode == "verify-digest":
        require_digest(args.path, args.expected, args.label)
    elif args.mode == "census":
        try:
            print(json.dumps(census(args.path)))
        except (CensusIncomplete, OSError, ValueError, IndexError, StopIteration) as error:
            print(f"Incomplete Linux handle census: {error}", file=sys.stderr)
            return 2
    elif args.mode in ("writer-census", "functional-writer-census"):
        try:
            functional = args.mode == "functional-writer-census"
            holders = census(args.path, detailed=True, bind_primary=functional)
            if functional:
                expected_pid = int(args.expected or "")
                if not 0 < expected_pid < 2**31:
                    return 1
                # Decide from the complete census before emitting any bounded diagnostics.
                if functional_writer_admitted(holders, expected_pid):
                    print(f"functional-writer-admitted:{expected_pid}")
                    return 0
            emit_writer_census(holders)
        except CensusIncomplete:
            print("incomplete-process-enumeration", file=sys.stderr)
            return 2
        except (OSError, ValueError, IndexError, StopIteration):
            return 1
    elif args.mode == "writer-report":
        emit_writer_report(args.path, int(args.expected))
    elif args.mode == "tree":
        print(json.dumps(volume_tree(args.path)))
    elif args.mode == "db-digest":
        print(digest(args.path / "blog.db"))
    elif args.mode == "uploads":
        print(json.dumps(uploads_inventory(args.path)))
    else:
        check_private(args.path)


if __name__ == "__main__":
    raise SystemExit(main())
