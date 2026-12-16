#!/usr/bin/env python3
"""Pulls the copy of the Elasticsearch snapshots to a directory on a server outside the cluster
(common/monitoring/eck/README.md, "Off-site copy"). Run it on that server, on a schedule, with a
kubeconfig that holds the token of the account eck-snapshot-puller
(base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml).

Usage:
  eck-pull-copy.py <target>
      Pull into <target>, with the kubeconfig in KUBECONFIG. ACCEPT_LINEAGE=<lineage> lets
      the current lineage move to <lineage>.
  eck-pull-copy.py view <target> <lineage> <directory> [<time>]
      Make <directory> a repository to restore from: the files of <lineage> that the pulls up
      to <time> hold, decrypted. Without <time>, the newest complete restore point: newer
      pulls that miss files of a pull which stopped are left out. Each file is checked
      against its sha256 in the journal and against its tag; the directory is made only when
      every file is right and a generation (index-N) is among them. Only its owner can read
      it. <time> is the time in the name of a journal in <target>/.pulls, such as
      20261214T100000Z. Asks for the key, or reads it from the file in KEY_FILE. The target
      can come from a server that is not trusted: view takes only valid paths from the
      journals, opens files inside the target only, and follows no link there.

Settings in the environment: NAMESPACE (elastic-system), STATEFULSET (eck-snapshot-export),
WAIT_MINUTES (60: how long to wait for the export pod, which waits for a copy or stage job),
RETENTION_DAYS (400; keep it equal to lifecycle.copy.keepDays of the chart).
Needs Python 3.9 or later, standard library only, and kubectl 1.30 or later.

The server decides what a pull may do. The cluster can only add files, never change one:
- A file of the target is never written again. A file that a journal names, and that is
  missing in the target, is fetched again in any lineage, and taken only with the sha256 of
  its journal.
- A pull deletes a file only when the copy no longer has it and it is older than
  RETENTION_DAYS, as the copy job does, and only after the copy has not had it for
  EXPIRY_GRACE_DAYS (7): a copy run that stopped after its cleanup, before its new
  generation, has been completed by then. The journal names each deletion.
- Only the current lineage receives new files. The current lineage is in the journal of the
  server. It moves to another lineage only in a pull with ACCEPT_LINEAGE set to that lineage:
  after a reinstall, after the repository was set back, or when someone changed the copy, a
  person decides. The other lineages are closed: they keep their files and get no new one.
- Files arrive in <target>/.incoming. Only regular files that the pull asked for, with the
  listed size, are taken. They are linked into the target after the whole transfer: data
  files first, index-N generations after.
- The list and the files come from one window of the export pod, in which the copy does not
  change. The pod ends a transfer that outlasts the window, and the pull fails.

Each pull checks that the copy in the cluster still holds what the target holds: the newest
generation of each lineage that both have, and the content of their newest generations and of
some random older files. The copy never rewrites a file, so a difference means a change or
damage. A file that the copy lists with another size counts the same.

The export pod encrypts every file but `current` with a key that stays in the cluster
(files/snapshot_export.py has the format). The target holds no readable log: only file names,
sizes and encrypted content. A pull takes only files with the header of the key in its
journal; another key is a problem, as the earlier pulls need the earlier key.

A pull first finishes the pending journal of a pull that stopped (below). A pull that then
finds a problem in the list or in the files changes nothing in the target. Otherwise it writes
a journal, <target>/.pulls/<time>-01.pending, with the key, the current lineage, the size and
sha256 of each file it adds, the files that may expire, and the files it deletes. It links the
new files, deletes the old ones, and then commits the journal as <time>-01.json. A pull that stops in between, for
example on a full disk, leaves the pending journal. The next pull commits it with the files
that arrived; the others stay in it as missing, and that pull fetches them. A file that
arrived with other content stops the pulls until someone deletes it. Only committed journals
count.

A pull succeeds, and writes <target>/.last-pull, only when the copy has files of its current
lineage, and that lineage has a generation (index-N) in the target. Otherwise it keeps what it
took, and fails. Alert when .last-pull is older than two days.
"""

from __future__ import annotations

import base64
import calendar
import ctypes
import errno
import fcntl
import filecmp
import getpass
import hashlib
import hmac
import json
import os
import random
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

CURRENT = "current"
INCOMING = ".incoming"
CHECKED = ".check"
JOURNAL = ".pulls"
LOCK = ".pull.lock"
LAST_PULL = ".last-pull"
EXPORT = ["python", "/etc/lifecycle/snapshot_export.py"]
WINDOW_ENDED = 3
EPOCH = re.compile(r"[0-9a-f]{32}")
# A repository uuid, with the suffix of a later lineage of the same repository.
LINEAGE = re.compile(r"[A-Za-z0-9_-]{1,64}(\.[0-9]{1,6})?")
GENERATION = re.compile(r"index-([0-9]{1,18})")
TIME = re.compile(r"[0-9]{8}T[0-9]{6}Z")
CHUNK = 1024 * 1024
KEY_ID = re.compile(r"[0-9a-f]{16}")
MAGIC = b"ECK1"
HEADER = 4 + 8 + 16
TAG = 32
OVERHEAD = HEADER + TAG
# What each pull fetches again to compare: the newest generations of each lineage that the
# target and the copy both have, and random older files within a size budget.
CHECK_GENERATIONS = 5
CHECK_FILES = 20
CHECK_BYTES = 64 * 1024 * 1024
# A file that the copy no longer has is deleted only after this time of absence (pull_locked).
EXPIRY_GRACE_DAYS = 7


class Failed(Exception):
    pass


def valid_path(path: str) -> bool:
    """`current`, or a file in a lineage. No hidden component: the target keeps its own state
    in hidden files."""
    if path == CURRENT:
        return True
    parts = path.split("/")
    return (
        len(path) <= 4096
        and len(parts) >= 2
        and LINEAGE.fullmatch(parts[0]) is not None
        and all(
            part
            and not part.startswith(".")
            and part.isprintable()
            and len(part) <= 255
            for part in parts[1:]
        )
    )


def lineage_of(path: str) -> str:
    return path.split("/", 1)[0]


def generation_of(path: str) -> int | None:
    """N of an index-N file at the top of a lineage, else None."""
    match = GENERATION.fullmatch(path.partition("/")[2])
    return int(match.group(1)) if match else None


def generation_key(path: str) -> tuple:
    """Data files first, then the index-N generations of each lineage in order."""
    number = generation_of(path)
    return (0, path, 0) if number is None else (1, lineage_of(path), number)


def parse_list(output: str) -> tuple[str, str, dict[str, int]]:
    lines = output.splitlines()
    if not lines or not lines[0].startswith("epoch\t"):
        raise Failed("the list of the export pod has no epoch")
    epoch = lines[0].split("\t", 1)[1]
    if not EPOCH.fullmatch(epoch):
        raise Failed(f"the epoch {epoch!r} is not valid")
    if len(lines) < 2 or not lines[1].startswith("key\t"):
        raise Failed("the list of the export pod has no key id")
    key = lines[1].split("\t", 1)[1]
    if not KEY_ID.fullmatch(key):
        raise Failed(f"the key id {key!r} is not valid")
    inventory: dict[str, int] = {}
    for line in lines[2:]:
        size, _, path = line.partition("\t")
        valid = size.isdigit() and valid_path(path) and path not in inventory
        if not valid or (path != CURRENT and int(size) < OVERHEAD):
            raise Failed(
                f"the list of the export pod has an entry that is not valid: {line!r}"
            )
        inventory[path] = int(size)
    if CURRENT not in inventory:
        raise Failed("the copy has no current lineage yet")
    return epoch, key, inventory


def local_files(target: Path) -> dict[str, int]:
    """Files of the lineages in the target, with their sizes."""
    files = {}
    for directory, directories, names in os.walk(target, followlinks=True):
        directories[:] = [d for d in directories if not d.startswith(".")]
        relative = Path(directory).relative_to(target)
        if relative == Path("."):
            continue
        for name in names:
            info = os.stat(Path(directory) / name)
            if not name.startswith(".") and stat.S_ISREG(info.st_mode):
                files[str(relative / name)] = info.st_size
    return files


def lineage_directories(target: Path) -> set[str]:
    return {
        entry.name
        for entry in target.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    }


def journals(target: Path) -> list[Path]:
    """The committed journals, oldest first. A pending journal is not one of them."""
    return sorted((target / JOURNAL).glob("*.json"))


def newest_journal(target: Path) -> dict:
    """The newest committed journal: the current lineage and the key of the target. Empty
    before the first pull."""
    found = journals(target)
    return json.loads(found[-1].read_text()) if found else {}


def named(entry: dict) -> dict[str, dict]:
    """The files that a journal names: those it added, and those missing (recover)."""
    return {**entry.get("missing", {}), **entry["files"]}


def journaled(target: Path) -> dict[str, dict]:
    """Every file that a committed journal names, with its size, its sha256 and the time of
    its pull, but not the files that a later journal deleted."""
    files: dict[str, dict] = {}
    for journal in journals(target):
        entry = json.loads(journal.read_text())
        for path, info in named(entry).items():
            files[path] = {**info, "time": entry["time"]}
        for path in entry.get("deleted", []):
            files.pop(path, None)
    return files


def sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_new(path: Path, source) -> tuple[int, str]:
    """Writes a new file from a file object, never over an existing one. Returns its size
    and sha256."""
    digest = hashlib.sha256()
    size = 0
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o644), "wb") as file:
        for chunk in iter(lambda: source.read(CHUNK), b""):
            digest.update(chunk)
            file.write(chunk)
            size += len(chunk)
        file.flush()
        os.fsync(file.fileno())
    return size, digest.hexdigest()


def receive(stream, wanted: dict[str, int], staging: Path, key: str) -> dict[str, str]:
    """Writes the files of a tar stream into staging, and returns their sha256. Fails on
    anything but the wanted regular files with their listed sizes, and on a file that does not
    start with the header of the key."""
    header = MAGIC + bytes.fromhex(key)
    hashes: dict[str, str] = {}
    now = time.time()
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            name = member.name
            if name not in wanted or name in hashes:
                raise Failed(
                    f"the transfer has an entry that was not asked for: {name!r}"
                )
            if not member.isreg():
                raise Failed(f"the transfer has {name!r} as another type than a file")
            if member.size != wanted[name]:
                raise Failed(
                    f"the transfer has {name!r} with {member.size} bytes,"
                    f" listed with {wanted[name]}"
                )
            path = staging / name
            path.parent.mkdir(parents=True, exist_ok=True)
            size, hashes[name] = write_new(path, tar.extractfile(member))
            if size != member.size:
                raise Failed(f"the transfer of {name!r} is incomplete")
            if name != CURRENT:
                with open(path, "rb") as file:
                    if file.read(len(header)) != header:
                        raise Failed(f"{name!r} is not encrypted with the key {key}")
            # The time of the copy, for the retention on the server, never in the future.
            mtime = min(member.mtime, now)
            os.utime(path, (mtime, mtime))
    missing = sorted(set(wanted) - set(hashes))
    if missing:
        raise Failed(f"{len(missing)} files did not arrive, for example {missing[0]!r}")
    return hashes


def link_new(source: Path, final: Path) -> bool:
    """Links a file to a new name, never over an existing file. False if the name exists."""
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, final)
    except FileExistsError:
        return False
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # Another file system: copy, still never over a file.
        try:
            with open(source, "rb") as file:
                write_new(final, file)
        except FileExistsError:
            return False
        shutil.copystat(source, final)
    return True


def publish(staging: Path, target: Path, paths: list[str], problems: list[str]) -> None:
    """Links the received files into the target, never over an existing file."""
    directories = set()
    for path in sorted(paths, key=generation_key):
        final = target / path
        if not link_new(staging / path, final):
            problems.append(f"{path} appeared in the target during the pull")
            continue
        directories.add(final.parent)
    for directory in directories:
        sync(directory)


def checks(
    local: dict[str, int], inventory: dict[str, int]
) -> tuple[list[str], list[str]]:
    """The files to fetch again and compare, and the problems that the list shows already:
    a lineage whose newest generation in the target is missing in the copy."""
    problems = []
    shared = {lineage_of(path) for path in local} & {
        lineage_of(path) for path in inventory if path != CURRENT
    }
    chosen = []
    for lineage in sorted(shared):
        generations = sorted(
            (number, path)
            for path in local
            if lineage_of(path) == lineage
            and (number := generation_of(path)) is not None
        )
        if not generations:
            continue
        newest = generations[-1][1]
        if newest not in inventory:
            problems.append(
                f"the copy in the cluster has no {newest}, the newest generation in the"
                " target: the copy was set back or changed"
            )
        chosen += [
            path
            for _, path in generations[-CHECK_GENERATIONS:]
            if inventory.get(path) == local[path]
        ]
    taken = set(chosen)
    rest = [p for p in local if p not in taken and inventory.get(p) == local[p]]
    random.SystemRandom().shuffle(rest)
    budget = CHECK_BYTES
    for path in rest[: CHECK_FILES * 10]:
        if len(chosen) - len(taken) >= CHECK_FILES:
            break
        if local[path] <= budget:
            chosen.append(path)
            budget -= local[path]
    return chosen, problems


def write_atomically(path: Path, entry: dict) -> None:
    partial = path.with_name(f".{path.name}.partial")
    with open(partial, "w") as file:
        json.dump(entry, file, indent=1, sort_keys=True)
        file.flush()
        os.fsync(file.fileno())
    os.replace(partial, path)
    sync(path.parent)


def write_pending(target: Path, entry: dict) -> Path:
    """Writes a journal as pending, before the files are linked. <time>-01, <time>-02: the
    names sort in the order of the pulls."""
    directory = target / JOURNAL
    directory.mkdir(exist_ok=True)
    number = 1
    while any(
        (directory / f"{entry['time']}-{number:02d}{suffix}").exists()
        for suffix in (".json", ".pending")
    ):
        number += 1
    path = directory / f"{entry['time']}-{number:02d}.pending"
    write_atomically(path, entry)
    return path


def commit(pending: Path) -> Path:
    committed = pending.with_suffix(".json")
    os.rename(pending, committed)
    sync(pending.parent)
    return committed


def recover(target: Path) -> list[str]:
    """Finishes the journal of a pull that stopped while it linked or deleted files. It keeps
    the files that arrived, and the move of the current lineage, which that pull had accepted.
    The files that did not arrive stay in the journal as missing: the next pull fetches them,
    in any lineage, with the same sha256. A file that arrived with other content keeps the
    journal pending, and the pulls stop until someone deletes that file."""
    for pending in sorted((target / JOURNAL).glob("*.pending")):
        entry = json.loads(pending.read_text())
        listed = named(entry)
        arrived: dict[str, dict] = {}
        missing: dict[str, dict] = {}
        problems = []
        for path, info in listed.items():
            final = target / path
            if not final.is_file() or final.stat().st_size != info["size"]:
                missing[path] = info
            elif sha256_of(final) == info["sha256"]:
                arrived[path] = info
            else:
                problems.append(
                    f"{path} in the target is not the file that the pull of"
                    f" {pending.name} received: delete it, and the next pull fetches it"
                    " again"
                )
        if problems:
            return problems
        entry["files"] = arrived
        entry["missing"] = missing
        entry["deleted"] = [
            path for path in entry.get("deleted", []) if not (target / path).exists()
        ]
        entry["recovered"] = True
        write_atomically(pending, entry)
        committed = commit(pending)
        print(
            f"Finished the journal {committed.name} of a pull that did not end:"
            f" {len(arrived)} of {len(listed)} files had arrived"
        )
    return []


def retention_days() -> int:
    text = os.environ.get("RETENTION_DAYS", "400")
    if not text.isdigit() or int(text) < 1:
        raise Failed(f"RETENTION_DAYS={text!r} is not a number of days")
    return int(text)


def journal_time(entry: dict) -> float:
    return calendar.timegm(time.strptime(entry["time"], "%Y%m%dT%H%M%SZ"))


def expiring_since(target: Path) -> dict[str, float]:
    """For each file that the committed journals record as expiring, without a break up to
    the newest journal, the time of the first of them."""
    since: dict[str, float] = {}
    for journal in journals(target):
        entry = json.loads(journal.read_text())
        at = journal_time(entry)
        since = {path: since.get(path, at) for path in entry.get("expiring", [])}
    return since


def expired_files(
    target: Path,
    known: dict[str, dict],
    inventory: dict[str, int],
    local: dict[str, int],
    days: int,
) -> list[str]:
    """The files that may expire, by the rule of the copy job: the journaled files that the
    copy no longer has, older than days. The time of a file is the time of its copy, kept in
    the target; for a file missing in the target, the time of its pull. A pull deletes them
    only after EXPIRY_GRACE_DAYS of being expiring (pull_locked)."""
    limit = time.time() - days * 86400
    expired = []
    for path, info in known.items():
        if path in inventory:
            continue
        if path in local:
            since = os.stat(target / path).st_mtime
        else:
            since = journal_time(info)
        if since < limit:
            expired.append(path)
    return sorted(expired)


def delete_files(target: Path, paths: list[str]) -> None:
    """Deletes files of the target, and the directories that they leave empty."""
    directories = set()
    for path in paths:
        try:
            (target / path).unlink()
        except FileNotFoundError:
            continue
        directories.add((target / path).parent)
    for directory in sorted(directories, key=lambda d: len(d.parts), reverse=True):
        while directory != target:
            try:
                directory.rmdir()
            except OSError:
                break
            directory = directory.parent
    for directory in directories | {target}:
        if directory.is_dir():
            sync(directory)


def discard(stream) -> None:
    for _ in iter(lambda: stream.read(CHUNK), b""):
        pass


class Source:
    """The export pod, through kubectl."""

    def __init__(self):
        self.namespace = os.environ.get("NAMESPACE", "elastic-system")
        self.statefulset = os.environ.get("STATEFULSET", "eck-snapshot-export")
        self.wait_minutes = int(os.environ.get("WAIT_MINUTES", "60"))
        self.pod = f"{self.statefulset}-0"

    def kubectl(self, *args: str, **kwargs) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["kubectl", "--namespace", self.namespace, *args], **kwargs
        )

    def scale(self, replicas: int) -> None:
        self.kubectl(
            "scale",
            "statefulset",
            self.statefulset,
            f"--replicas={replicas}",
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def wait_deleted(self) -> None:
        self.kubectl(
            "wait",
            "pod",
            self.pod,
            "--for=delete",
            "--timeout=120s",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def start(self) -> None:
        # A fresh pod: one left by a pull that did not end, or still stopping, holds no locks.
        self.scale(0)
        self.wait_deleted()
        self.scale(1)
        deadline = time.monotonic() + self.wait_minutes * 60
        while self.kubectl("get", "pod", self.pod, capture_output=True).returncode != 0:
            if time.monotonic() > deadline:
                raise Failed(f"the pod {self.pod} was not created")
            time.sleep(5)
        remaining = max(1, int(deadline - time.monotonic()))
        waited = self.kubectl(
            "wait",
            "pod",
            self.pod,
            "--for=condition=Ready",
            f"--timeout={remaining}s",
            stdout=subprocess.DEVNULL,
        )
        if waited.returncode != 0:
            raise Failed(
                f"the pod {self.pod} did not get ready: no copy yet, or the copy volume"
                " in use"
            )

    def stop(self) -> None:
        try:
            self.scale(0)
            self.wait_deleted()
        except (OSError, subprocess.CalledProcessError) as error:
            print(
                f"WARNING: could not scale {self.statefulset} to 0: {error}",
                file=sys.stderr,
            )

    def exec_args(self, *command: str, stdin: bool = False) -> list[str]:
        return [
            "kubectl",
            "--namespace",
            self.namespace,
            "exec",
            *(["-i"] if stdin else []),
            "--container",
            "export",
            self.pod,
            "--",
            *EXPORT,
            *command,
        ]

    def list(self) -> tuple[str, str, dict[str, int]]:
        result = subprocess.run(self.exec_args("list"), capture_output=True)
        if result.returncode != 0:
            message = result.stderr.decode(errors="replace").strip()
            raise Failed(f"the list of the export pod failed: {message}")
        return parse_list(result.stdout.decode())

    def fetch(
        self, epoch: str, key: str, wanted: dict[str, int], staging: Path
    ) -> dict[str, str]:
        process = subprocess.Popen(
            self.exec_args("send", epoch, stdin=True),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

        def feed() -> None:
            try:
                process.stdin.write(
                    "".join(f"{path}\n" for path in sorted(wanted)).encode()
                )
            except BrokenPipeError:
                pass
            finally:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass

        writer = threading.Thread(target=feed, daemon=True)
        writer.start()
        error: Exception | None = None
        hashes: dict[str, str] = {}
        try:
            hashes = receive(process.stdout, wanted, staging, key)
        except (Failed, tarfile.TarError) as caught:
            error = caught
        except BaseException:
            process.kill()
            process.wait()
            raise
        # Read what is left, so that kubectl can end and give the exit code of send.
        drain = threading.Thread(target=discard, args=(process.stdout,), daemon=True)
        drain.start()
        try:
            code = process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            code = process.wait()
        writer.join(timeout=5)
        if code == WINDOW_ENDED:
            raise Failed("the window of the export pod ended during the transfer")
        if error is not None:
            raise Failed(f"the transfer was refused: {error}")
        if code != 0:
            raise Failed(f"the export pod ended the transfer with exit code {code}")
        return hashes


def pull(source, target: Path, accept: str | None = None) -> int:
    target.mkdir(parents=True, exist_ok=True)
    with open(target / LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failed(f"another pull into {target} runs") from None
        staging = target / INCOMING
        # Left by a pull that did not end. Nothing in it was published.
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir()
        try:
            return pull_locked(source, target, staging, accept)
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def pull_locked(source, target: Path, staging: Path, accept: str | None) -> int:
    days = retention_days()
    stopped = recover(target)
    if stopped:
        for problem in stopped[:20]:
            print(f"PROBLEM: {problem}", file=sys.stderr)
        print("Nothing changed in the target.", file=sys.stderr)
        return 1
    problems: list[str] = []
    warnings: list[str] = []
    local = local_files(target)
    known = journaled(target)
    # A lineage that a journal names is not new, also when none of its files arrived.
    present = (
        {lineage_of(path) for path in local}
        | lineage_directories(target)
        | {lineage_of(path) for path in known}
    )
    last = newest_journal(target)
    old_current = last.get("current")
    wanted: dict[str, int] = {}
    again: set[str] = set()
    hashes: dict[str, str] = {}
    expired: list[str] = []

    try:
        source.start()
        epoch, key, inventory = source.list()
        if last.get("key") not in (None, key):
            raise Failed(
                f"the key in the cluster changed from {last['key']} to {key}. The pulls in"
                f" {target} need the key {last['key']}: keep it, and pull into a new"
                " directory"
            )
        source.fetch(epoch, key, {CURRENT: inventory[CURRENT]}, staging)
        copy_current = (staging / CURRENT).read_text().strip()
        if not LINEAGE.fullmatch(copy_current):
            raise Failed(
                f"the current lineage of the copy is not a valid name: {copy_current!r}"
            )
        listed = {lineage_of(path) for path in inventory if path != CURRENT}
        current = old_current
        if copy_current not in listed:
            pass  # the target keeps its current lineage, and the pull fails at the end
        elif old_current is None or copy_current == old_current:
            current = copy_current
        elif copy_current in present:
            problems.append(
                f"the copy names {copy_current} as current, a lineage that the target"
                " closed: pull this installation into a new directory"
            )
        elif accept == copy_current:
            current = copy_current
        else:
            problems.append(
                f"the current lineage of the copy moved from {old_current} to"
                f" {copy_current}. That happens after a reinstall, when the repository"
                " was set back, or when someone changed the copy. Check it, then pull"
                f" once with ACCEPT_LINEAGE={copy_current}"
            )
        # The first pull takes every lineage. After that only the current one gets files,
        # and lineages new to the target only when the current lineage moves.
        moved = current != old_current
        if old_current is None:
            open_lineages = set(listed)
        elif moved:
            open_lineages = {current} | {x for x in listed if x not in present}
        else:
            open_lineages = {current}
            # The copy job starts a lineage only to make it current.
            if copy_current == old_current:
                for lineage in sorted(listed - present):
                    problems.append(
                        f"the copy has the new lineage {lineage}, but its current"
                        f" lineage is still {current}: check the cluster"
                    )

        closed: set[str] = set()
        for path, size in inventory.items():
            if path == CURRENT:
                continue
            if path in local:
                if local[path] != size:
                    problems.append(
                        f"{path} has {local[path]} bytes in the target and {size} in the"
                        " copy in the cluster"
                    )
            elif path in known:
                # Deleted from the target, as a damaged file: fetched again in any
                # lineage, and taken only with the content that its journal names.
                if known[path]["size"] != size:
                    problems.append(
                        f"{path} has {size} bytes in the copy in the cluster and"
                        f" {known[path]['size']} in its journal"
                    )
                else:
                    wanted[path] = size
                    again.add(path)
            elif lineage_of(path) in open_lineages:
                wanted[path] = size
            elif lineage_of(path) in present:
                closed.add(path)
        if closed:
            warnings.append(
                f"{len(closed)} files of closed lineages not taken, for example"
                f" {min(closed)}. The copy adds no file to a closed lineage: check the"
                " cluster"
            )

        chosen, found = checks(local, inventory)
        problems += found
        if chosen:
            checked = staging / CHECKED
            source.fetch(epoch, key, {p: inventory[p] for p in chosen}, checked)
            for path in chosen:
                if not filecmp.cmp(checked / path, target / path, shallow=False):
                    problems.append(
                        f"{path} has other content in the copy in the cluster than in"
                        " the target"
                    )
        # A copy run cleans up before it copies the new generation. If it stopped in between,
        # the newest generation of the copy can still need a file it deleted. After the grace
        # time a complete run has replaced that generation: only then the file goes.
        expiring = expired_files(target, known, inventory, local, days)
        since = expiring_since(target)
        listed_at = time.time()
        expired = [
            path
            for path in expiring
            if listed_at - since.get(path, listed_at) >= EXPIRY_GRACE_DAYS * 86400
        ]
        print(f"Files listed: {len(inventory)}")
        print(f"Files compared: {len(chosen)}")
        print(f"Files to pull: {0 if problems else len(wanted)}")
        print(f"Files to delete: {0 if problems else len(expired)}")
        if wanted and not problems:
            hashes = source.fetch(epoch, key, wanted, staging)
            for path in sorted(again):
                if hashes[path] != known[path]["sha256"]:
                    problems.append(
                        f"{path} has other content in the copy in the cluster than when"
                        " it was pulled"
                    )
    finally:
        source.stop()

    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    if problems:
        for problem in problems[:20]:
            print(f"PROBLEM: {problem}", file=sys.stderr)
        if len(problems) > 20:
            print(f"PROBLEM: and {len(problems) - 20} more", file=sys.stderr)
        print("Nothing changed in the target.", file=sys.stderr)
        return 1

    now = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    entry = {
        "time": now,
        "key": key,
        "current": current,
        "previous_current": old_current,
        "files": {
            path: {"size": wanted[path], "sha256": hashes[path]} for path in wanted
        },
        "expiring": expiring,
        "deleted": expired,
    }
    # Pending until every file is linked and deleted. A pull that stops before leaves it to
    # the next pull, which finishes it (recover).
    pending = write_pending(target, entry)
    publish(staging, target, list(wanted), problems)
    if problems:
        # A pull with a problem deletes nothing, and its journal says so.
        entry["deleted"] = []
        write_atomically(pending, entry)
    else:
        delete_files(target, expired)
    local = local_files(target)
    for path, size in inventory.items():
        taken = path in wanted or lineage_of(path) in open_lineages
        if path != CURRENT and taken and path not in closed and local.get(path) != size:
            problems.append(f"{path} is missing in the target, or has another size")
    if problems:
        for problem in problems[:20]:
            print(f"PROBLEM: {problem}", file=sys.stderr)
        return 1
    journal = commit(pending)
    if moved:
        print(f"Current lineage: {old_current} -> {current}")
    if expired:
        print(
            f"Deleted {len(expired)} files that the copy no longer has, older than {days}"
            " days"
        )
    if current != copy_current:
        print(
            f"PROBLEM: the copy has no file of its current lineage {copy_current} yet:"
            " .last-pull is not renewed",
            file=sys.stderr,
        )
        return 1
    if not any(
        lineage_of(path) == current and generation_of(path) is not None
        for path in local
    ):
        print(
            f"PROBLEM: the current lineage {current} has no generation (index-N) in the"
            " target: nothing to restore from yet",
            file=sys.stderr,
        )
        return 1
    state = {
        "time": now,
        "journal": journal.name,
        "current": current,
        "pulled": len(wanted),
    }
    partial = target / (LAST_PULL + ".partial")
    partial.write_text(json.dumps(state) + "\n")
    os.replace(partial, target / LAST_PULL)
    print(f"OK: lineage {current} in {target}, journal {journal.name}")
    return 0


def libcrypto() -> ctypes.CDLL:
    """The OpenSSL library that Python uses for hashlib. As in files/snapshot_export.py."""
    import _hashlib  # noqa: F401  (maps the library into the process)

    paths = []
    try:
        with open("/proc/self/maps") as maps:
            for line in maps:
                path = line.split()[-1]
                if path.startswith("/") and "libcrypto" in path and path not in paths:
                    paths.append(path)
    except OSError:
        pass
    paths += [
        "libcrypto.so.3",
        "libcrypto.so.1.1",
        "/opt/homebrew/opt/openssl@3/lib/libcrypto.3.dylib",
        "/usr/local/opt/openssl@3/lib/libcrypto.3.dylib",
    ]
    for path in paths:
        try:
            library = ctypes.CDLL(path)
        except OSError:
            continue
        if hasattr(library, "EVP_aes_256_ctr"):
            library.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
            library.EVP_CIPHER_CTX_new.argtypes = []
            library.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
            library.EVP_aes_256_ctr.restype = ctypes.c_void_p
            library.EVP_aes_256_ctr.argtypes = []
            library.EVP_EncryptInit_ex.restype = ctypes.c_int
            library.EVP_EncryptInit_ex.argtypes = [ctypes.c_void_p] * 3 + [
                ctypes.c_char_p
            ] * 2
            library.EVP_EncryptUpdate.restype = ctypes.c_int
            library.EVP_EncryptUpdate.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_char_p,
                ctypes.c_int,
            ]
            return library
    raise OSError("no OpenSSL library with AES-256-CTR")


class Ctr:
    """AES-256-CTR. Encryption and decryption are the same operation."""

    library = None

    def __init__(self, key: bytes, iv: bytes):
        Ctr.library = Ctr.library or libcrypto()
        self.context = Ctr.library.EVP_CIPHER_CTX_new()
        cipher = Ctr.library.EVP_aes_256_ctr()
        if (
            not self.context
            or Ctr.library.EVP_EncryptInit_ex(self.context, cipher, None, key, iv) != 1
        ):
            raise OSError("AES-256-CTR could not start")

    def update(self, data: bytes) -> bytes:
        out = ctypes.create_string_buffer(len(data) + 16)
        length = ctypes.c_int(0)
        if (
            Ctr.library.EVP_EncryptUpdate(
                self.context, out, ctypes.byref(length), data, len(data)
            )
            != 1
        ):
            raise OSError("AES-256-CTR failed")
        return out.raw[: length.value]

    def __del__(self):
        if getattr(self, "context", None):
            Ctr.library.EVP_CIPHER_CTX_free(self.context)


class Keys:
    def __init__(self, key: bytes):
        self.encryption = hmac.digest(key, b"eck-export encryption", "sha256")
        self.authentication = hmac.digest(key, b"eck-export authentication", "sha256")
        self.id = hmac.digest(key, b"eck-export key id", "sha256")[:8]


def read_key() -> Keys:
    """The key, from the file in KEY_FILE, or typed in. It is not saved."""
    path = os.environ.get("KEY_FILE")
    text = Path(path).read_text() if path else getpass.getpass("Key: ")
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise Failed("the key is not 32 bytes in base64")
    return Keys(key)


def private(path: str, flags: int) -> int:
    """Opens a new file that only its owner can read: it holds logs in clear."""
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


def open_inside(root: int, path: str):
    """A file of the target, opened for reading relative to the target directory, with no
    link followed in any component: the target can come from a server that is not trusted,
    and change while view reads it. None when the file is missing, a link or not a regular
    file. O_NONBLOCK: a FIFO in its place does not block the open."""
    parts = path.split("/")
    opened = []
    try:
        directory = root
        for part in parts[:-1]:
            directory = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
            )
            opened.append(directory)
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError:
        return None
    finally:
        for directory in opened:
            os.close(directory)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        return None
    return os.fdopen(descriptor, "rb")


def decrypt(file, final: Path, name: str, keys: Keys) -> tuple[str, bool]:
    """Writes the decrypted content of an open file to final. Returns the sha256 of the
    encrypted file, and whether it is complete, of this key, and its tag right."""
    digest = hashlib.sha256()
    encoded = name.encode()
    remaining = os.fstat(file.fileno()).st_size - OVERHEAD
    with open(final, "xb", opener=private) as out:
        header = file.read(HEADER)
        digest.update(header)
        if remaining < 0 or header[: len(MAGIC) + 8] != MAGIC + keys.id:
            return digest.hexdigest(), False
        length = len(encoded).to_bytes(2, "big")
        mac = hmac.new(keys.authentication, header + length + encoded, "sha256")
        cipher = Ctr(keys.encryption, header[len(MAGIC) + 8 :])
        while remaining > 0:
            chunk = file.read(min(CHUNK, remaining))
            if not chunk:
                break
            digest.update(chunk)
            mac.update(chunk)
            out.write(cipher.update(chunk))
            remaining -= len(chunk)
        tag = file.read(TAG)
        digest.update(tag)
    return digest.hexdigest(), remaining == 0 and hmac.compare_digest(mac.digest(), tag)


def selected(
    target: Path, lineage: str, until: str | None, keys: Keys
) -> tuple[dict[str, dict], str | None, bool]:
    """The files of a lineage at a restore point: the pulls up to a time, or without a time
    the newest complete point. A pull that stopped leaves files missing in its journal until a
    later pull fetches them; a point with a missing file is not complete. Returns the files,
    the last journal of the point, and whether newer journals were left out. The journals
    can come from a server that is not trusted: a path that is not valid stops view."""
    files: dict[str, dict] = {}
    missing: set[str] = set()
    point = None
    complete: tuple[dict[str, dict], str | None] = ({}, None)
    for journal in journals(target):
        if until is not None and journal.name[:16] > until:
            break
        try:
            entry = json.loads(journal.read_text())
            for path, info in named(entry).items():
                if path == CURRENT or not valid_path(path):
                    raise Failed(
                        f"{journal.name} names a path that is not valid: {path!r}"
                    )
                if lineage_of(path) != lineage:
                    continue
                if entry.get("key") != keys.id.hex():
                    raise Failed(
                        f"{journal.name} took files of {lineage} with the key"
                        f" {entry.get('key')}, not with this one ({keys.id.hex()})"
                    )
                files[path] = {"size": int(info["size"]), "sha256": str(info["sha256"])}
                if path in entry["files"]:
                    missing.discard(path)
                else:
                    missing.add(path)
            for path in entry.get("deleted", []):
                files.pop(path, None)
                missing.discard(path)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise Failed(f"{journal.name} is not a valid journal: {error!r}") from None
        point = journal.name
        if not missing:
            complete = (dict(files), point)
    if until is None and missing:
        if complete[1] is None:
            raise Failed(
                f"the pulls of {lineage} miss {len(missing)} files that a pull which"
                " stopped did not fetch, and no earlier restore point is complete. Pull"
                " again: it fetches them"
            )
        return complete[0], complete[1], True
    return files, point, False


def view(
    target: Path, lineage: str, directory: Path, until: str | None, keys: Keys
) -> int:
    if not LINEAGE.fullmatch(lineage):
        raise Failed(f"{lineage!r} is not a lineage name")
    if until is not None and not TIME.fullmatch(until):
        raise Failed(f"{until!r} is not a time such as 20261214T100000Z")
    if directory.exists():
        raise Failed(f"{directory} exists: give a new directory")
    files, point, older = selected(target, lineage, until, keys)
    if not files:
        raise Failed(f"the pulls up to that time hold no file of {lineage}")
    if not any(generation_of(path) is not None for path in files):
        raise Failed(
            f"the pulls up to that time hold no generation (index-N) of {lineage}:"
            " nothing to restore from"
        )
    if older:
        print(
            f"The newer pulls miss files that a pull which stopped did not fetch yet: the"
            f" restore point is the pulls up to {point}"
        )
    root = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    directory.parent.mkdir(parents=True, exist_ok=True)
    # Built aside, readable only by its owner, and renamed at the end: the directory exists
    # only when every file is right, so a restore cannot start from a part of a lineage.
    work = Path(
        tempfile.mkdtemp(
            prefix=f".{directory.name}.", suffix=".partial", dir=directory.parent
        )
    )
    damaged = []
    try:
        for path, info in sorted(files.items()):
            source = open_inside(root, path)
            if source is None:
                damaged.append(path)
                continue
            final = work / path.split("/", 1)[1]
            final.parent.mkdir(parents=True, exist_ok=True)
            partial = final.with_name(f".{final.name}.partial")
            with source:
                sha256, right = decrypt(source, partial, path, keys)
            if sha256 != info["sha256"] or not right:
                partial.unlink()
                damaged.append(path)
                continue
            os.rename(partial, final)
        if not damaged:
            os.rename(work, directory)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    finally:
        os.close(root)
    if damaged:
        shutil.rmtree(work, ignore_errors=True)
        for path in damaged[:20]:
            print(
                f"PROBLEM: {path} is missing in the target, a link, does not match its"
                " journal, or has a wrong tag",
                file=sys.stderr,
            )
        print(
            f"PROBLEM: {len(damaged)} files are not right: no directory made. Give an"
            " earlier time, or delete the damaged files and pull, which fetches them"
            " again",
            file=sys.stderr,
        )
        return 1
    print(
        f"{len(files)} files of {lineage} in {directory}, decrypted, as pulled up to {point}"
    )
    return 0


def main() -> int:
    # Cron stops a job with SIGTERM: scale the StatefulSet back to 0 first.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    args = sys.argv[1:]
    try:
        if len(args) == 1:
            accept = os.environ.get("ACCEPT_LINEAGE") or None
            return pull(Source(), Path(args[0]), accept)
        if len(args) in (4, 5) and args[0] == "view":
            until = args[4] if len(args) == 5 else None
            return view(Path(args[1]), args[2], Path(args[3]), until, read_key())
    except (Failed, OSError, subprocess.CalledProcessError) as error:
        print(f"PROBLEM: {error}", file=sys.stderr)
        return 1
    print(
        "usage: eck-pull-copy.py <target>\n"
        "       eck-pull-copy.py view <target> <lineage> <directory> [<time>]",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
