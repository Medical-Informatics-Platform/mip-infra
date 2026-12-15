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
      Make <directory> a repository to restore from: hard links to the files of <lineage>
      that the pulls up to <time> added, or all pulls without <time>. Each file is checked
      against its sha256 in the journal. <time> is the time in the name of a journal in
      <target>/.pulls, such as 20261214T100000Z.

Settings in the environment: NAMESPACE (elastic-system), STATEFULSET (eck-snapshot-export),
WAIT_MINUTES (60: how long to wait for the export pod, which waits for a copy or stage job).
Needs Python 3.9 or later, standard library only, and kubectl 1.30 or later.

The server decides what a pull may do. The cluster can only add files, never change one:
- A file of the target is never written again or deleted.
- Only the current lineage receives files. The current lineage is in the journal of the
  server. It moves to another lineage only in a pull with ACCEPT_LINEAGE set to that lineage:
  after a reinstall, after the repository was set back, or when someone changed the copy, a
  person decides. The other lineages are closed: they keep their files and get no new one.
- Files arrive in <target>/.incoming. Only regular files that the pull asked for, with the
  listed size, are taken. They are linked into the target after the whole transfer: data files first,
  index-N generations after.
- The list and the files come from one window of the export pod, in which the copy does not
  change. The pod ends a transfer that outlasts the window, and the pull fails.

Each pull checks that the copy in the cluster still holds what the target holds: the newest
generation of each lineage that both have, and the content of their newest generations and of
some random older files. The copy never rewrites a file, so a difference means a change or
damage. A file that the copy lists with another size counts the same.

A pull with a problem changes nothing in the target. A successful pull writes a journal,
<target>/.pulls/<time>-01.json, with the current lineage and the size and sha256 of each file
it added, and then <target>/.last-pull. Alert when .last-pull is older than two days.
"""

from __future__ import annotations

import errno
import fcntl
import filecmp
import hashlib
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
# What each pull fetches again to compare: the newest generations of each lineage that the
# target and the copy both have, and random older files within a size budget.
CHECK_GENERATIONS = 5
CHECK_FILES = 20
CHECK_BYTES = 64 * 1024 * 1024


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


def parse_list(output: str) -> tuple[str, dict[str, int]]:
    lines = output.splitlines()
    if not lines or not lines[0].startswith("epoch\t"):
        raise Failed("the list of the export pod has no epoch")
    epoch = lines[0].split("\t", 1)[1]
    if not EPOCH.fullmatch(epoch):
        raise Failed(f"the epoch {epoch!r} is not valid")
    inventory: dict[str, int] = {}
    for line in lines[1:]:
        size, _, path = line.partition("\t")
        if not size.isdigit() or not valid_path(path) or path in inventory:
            raise Failed(
                f"the list of the export pod has an entry that is not valid: {line!r}"
            )
        inventory[path] = int(size)
    if CURRENT not in inventory:
        raise Failed("the copy has no current lineage yet")
    return epoch, inventory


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
    return sorted((target / JOURNAL).glob("*.json"))


def journal_current(target: Path) -> str | None:
    """The current lineage of the target: the one in its newest journal."""
    found = journals(target)
    return json.loads(found[-1].read_text())["current"] if found else None


def sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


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


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def receive(stream, wanted: dict[str, int], staging: Path) -> dict[str, str]:
    """Writes the files of a tar stream into staging, and returns their sha256. Fails on
    anything but the wanted regular files with their listed sizes."""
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


def write_journal(target: Path, entry: dict) -> Path:
    directory = target / JOURNAL
    directory.mkdir(exist_ok=True)
    # <time>-01, <time>-02: names sort in the order of the pulls.
    number = 1
    while (directory / f"{entry['time']}-{number:02d}.json").exists():
        number += 1
    name = f"{entry['time']}-{number:02d}"
    partial = directory / f".{name}.partial"
    with open(partial, "w") as file:
        json.dump(entry, file, indent=1, sort_keys=True)
        file.flush()
        os.fsync(file.fileno())
    path = directory / f"{name}.json"
    os.replace(partial, path)
    sync(directory)
    return path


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

    def list(self) -> tuple[str, dict[str, int]]:
        result = subprocess.run(self.exec_args("list"), capture_output=True)
        if result.returncode != 0:
            message = result.stderr.decode(errors="replace").strip()
            raise Failed(f"the list of the export pod failed: {message}")
        return parse_list(result.stdout.decode())

    def fetch(
        self, epoch: str, wanted: dict[str, int], staging: Path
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
            hashes = receive(process.stdout, wanted, staging)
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
    problems: list[str] = []
    warnings: list[str] = []
    local = local_files(target)
    present = {lineage_of(path) for path in local} | lineage_directories(target)
    old_current = journal_current(target)
    wanted: dict[str, int] = {}
    hashes: dict[str, str] = {}

    try:
        source.start()
        epoch, inventory = source.list()
        source.fetch(epoch, {CURRENT: inventory[CURRENT]}, staging)
        copy_current = (staging / CURRENT).read_text().strip()
        if not LINEAGE.fullmatch(copy_current):
            raise Failed(
                f"the current lineage of the copy is not a valid name: {copy_current!r}"
            )
        listed = {lineage_of(path) for path in inventory if path != CURRENT}
        current = old_current
        if copy_current not in listed:
            warnings.append(
                f"the current lineage {copy_current} of the copy has no file yet"
            )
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
            source.fetch(epoch, {path: inventory[path] for path in chosen}, checked)
            for path in chosen:
                if not filecmp.cmp(checked / path, target / path, shallow=False):
                    problems.append(
                        f"{path} has other content in the copy in the cluster than in"
                        " the target"
                    )
        print(f"Files listed: {len(inventory)}")
        print(f"Files compared: {len(chosen)}")
        print(f"Files to pull: {0 if problems else len(wanted)}")
        if wanted and not problems:
            hashes = source.fetch(epoch, wanted, staging)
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
        "current": current,
        "previous_current": old_current,
        "files": {
            path: {"size": wanted[path], "sha256": hashes[path]} for path in wanted
        },
    }
    journal = write_journal(target, entry)
    publish(staging, target, list(wanted), problems)
    if moved:
        print(f"Current lineage: {old_current} -> {current}")

    local = local_files(target)
    for path, size in inventory.items():
        taken = lineage_of(path) in open_lineages and path not in closed
        if path != CURRENT and taken and local.get(path) != size:
            problems.append(f"{path} is missing in the target, or has another size")
    if problems:
        for problem in problems[:20]:
            print(f"PROBLEM: {problem}", file=sys.stderr)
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


def view(target: Path, lineage: str, directory: Path, until: str | None) -> int:
    if not LINEAGE.fullmatch(lineage):
        raise Failed(f"{lineage!r} is not a lineage name")
    if until is not None and not TIME.fullmatch(until):
        raise Failed(f"{until!r} is not a time such as 20261214T100000Z")
    if directory.exists():
        raise Failed(f"{directory} exists: give a new directory")
    files: dict[str, dict] = {}
    for journal in journals(target):
        if until is not None and journal.name[:16] > until:
            break
        for path, info in json.loads(journal.read_text())["files"].items():
            if lineage_of(path) == lineage:
                files[path] = info
    if not files:
        raise Failed(f"no pull added a file of {lineage} up to that time")
    directory.mkdir(parents=True)
    damaged = []
    for path, info in sorted(files.items()):
        source = target / path
        if not source.is_file() or sha256_of(source) != info["sha256"]:
            damaged.append(path)
            continue
        link_new(source, directory / path.split("/", 1)[1])
    for path in damaged[:20]:
        print(f"PROBLEM: {path} is missing in the target or does not match its journal")
    print(f"{len(files) - len(damaged)} files of {lineage} in {directory}")
    return 1 if damaged else 0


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
            return view(Path(args[1]), args[2], Path(args[3]), until)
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
