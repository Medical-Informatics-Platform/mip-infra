"""Lets a server outside the cluster pull the copy of the snapshot repository (README, "Off-site
copy"). Standard library only.

Commands:
- serve: runs in the pod <release>-snapshot-export-0, which the server starts by scaling the
  StatefulSet to 1. Waits until a copy exists and no copy or stage job runs, takes their locks,
  and writes the ready file with a new epoch: while that file exists, the copy does not change.
  After WINDOW_MINUTES it removes the file and releases the locks, also when the server never
  scales the StatefulSet back to 0.
- ready: the readiness probe.
- list: prints "epoch\t<epoch>", then "<size>\t<path>" for each file of the copy, relative to
  /copy/<repository>.
- send <epoch>: reads paths from list on standard input, one per line, and writes these files
  as a tar stream to standard output. Exits with 3 when the window of that epoch ends, also in
  the middle of the transfer, so a transfer that ends with 0 was read in one window.

The server runs list and send with kubectl exec. An admission policy allows it no other command
(base/mip-infrastructure/rbac/eck-snapshot-export-rbac.yaml).
"""

import fcntl
import json
import os
import re
import secrets
import signal
import stat
import sys
import tarfile
import time
from pathlib import Path

COPY_ROOT = Path("/copy")
READY_FILE = Path("/run/export/ready")
# serve is PID 1 of its container. The ready file holds the start time of the serve that wrote
# it, so a file left by an earlier container of the pod (the emptyDir keeps it) is not taken.
SELF_STAT = Path("/proc/self/stat")
PID1_STAT = Path("/proc/1/stat")
LOCK = ".lock"
PARTIAL = ".part"
EPOCH = re.compile(r"[0-9a-f]{32}")
RETRY_SECONDS = 30
# Within a large file, send checks the window again after this many bytes.
CHECK_BYTES = 64 * 1024 * 1024
WINDOW_ENDED = 3


class WindowEnded(Exception):
    pass


def try_lock(path: Path) -> int | None:
    """An exclusive lock on a file or directory, read-only. None when it is held elsewhere."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


def lock_all(base: Path, deadline: float) -> list[int] | None:
    """The locks that the copy and stage jobs take (snapshot_copy.staging), waiting for a
    running job to end. None at the deadline."""
    while True:
        if (base / LOCK).exists():
            descriptors = []
            for path in (COPY_ROOT, base / LOCK):
                descriptor = try_lock(path)
                if descriptor is None:
                    break
                descriptors.append(descriptor)
            else:
                return descriptors
            for descriptor in descriptors:
                os.close(descriptor)
            message = "A copy or stage job uses the copy volume: waiting"
        else:
            # The copy job creates the lock when it first runs. Without it, a copy job can
            # start writing while the export holds only the lock of the copy volume.
            message = "No copy yet: waiting"
        if time.monotonic() > deadline:
            return None
        print(message, flush=True)
        time.sleep(RETRY_SECONDS)


def process_start(stat_file: Path) -> str:
    """The start time of a process: field 22 of /proc/<pid>/stat."""
    return stat_file.read_text().rsplit(")", 1)[1].split()[19]


def ready_state(epoch: str | None = None) -> dict | None:
    """The ready file, when the serve of this container wrote it, with this epoch if given."""
    try:
        state = json.loads(READY_FILE.read_text())
        start = process_start(PID1_STAT)
    except (OSError, ValueError, IndexError):
        return None
    if not isinstance(state, dict) or state.get("start") != start:
        return None
    if epoch is not None and state.get("epoch") != epoch:
        return None
    return state


def check(epoch: str) -> None:
    if ready_state(epoch) is None:
        raise WindowEnded


def serve(base: Path) -> int:
    # Scaling the StatefulSet to 0 is the normal end.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    READY_FILE.unlink(missing_ok=True)
    window = int(os.environ["WINDOW_MINUTES"]) * 60
    deadline = time.monotonic() + window
    descriptors = lock_all(base, deadline)
    if descriptors is None:
        print(
            "No copy, or the copy volume in use, for the whole window", file=sys.stderr
        )
    else:
        try:
            state = {"epoch": secrets.token_hex(16), "start": process_start(SELF_STAT)}
            partial = READY_FILE.with_name(READY_FILE.name + PARTIAL)
            partial.write_text(json.dumps(state))
            os.replace(partial, READY_FILE)
            remaining = max(0.0, deadline - time.monotonic())
            print(
                f"Ready: the copy does not change for {remaining / 60:.0f} minutes",
                flush=True,
            )
            time.sleep(remaining)
        finally:
            # The file first: list and send stop before the copy can change.
            READY_FILE.unlink(missing_ok=True)
            for descriptor in descriptors:
                os.close(descriptor)
        print("The window is over: locks released, not ready", flush=True)
    # Not ready until the StatefulSet is scaled to 0. Exiting would restart the container and
    # take the locks again.
    while True:
        time.sleep(3600)


def exported(relative: Path) -> bool:
    return relative.name != LOCK and not relative.name.endswith(PARTIAL)


def list_files(base: Path) -> int:
    state = ready_state()
    if state is None:
        print(
            "Not ready: scale the StatefulSet to 1 and wait for the pod",
            file=sys.stderr,
        )
        return 1
    if not base.is_dir():
        print(f"{base} does not exist: no copy yet", file=sys.stderr)
        return 1

    def fail(error: OSError) -> None:
        raise error

    lines = []
    for directory, _, names in os.walk(base, onerror=fail):
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(base)
            info = path.lstat()
            # Regular files only, as send accepts.
            if exported(relative) and stat.S_ISREG(info.st_mode):
                lines.append(f"{info.st_size}\t{relative}")
    if ready_state(state["epoch"]) is None:
        print("The window ended during the list", file=sys.stderr)
        return WINDOW_ENDED
    header = f"epoch\t{state['epoch']}\n"
    sys.stdout.write(header + "".join(f"{line}\n" for line in sorted(lines)))
    return 0


def checked(base: Path, line: str) -> Path | None:
    """The file of a requested path, or None when the path is not a file of the copy."""
    relative = Path(line)
    if (
        not line
        or relative.is_absolute()
        or ".." in relative.parts
        or "\t" in line
        or not exported(relative)
    ):
        return None
    path = base / relative
    try:
        mode = path.lstat().st_mode
    except OSError:
        return None
    # No symbolic link: the copy job writes regular files only.
    return path if stat.S_ISREG(mode) else None


class Checked:
    """A file that checks the window while it is read."""

    def __init__(self, file, epoch: str):
        self.file = file
        self.epoch = epoch
        self.unchecked = 0

    def read(self, size: int = -1) -> bytes:
        data = self.file.read(size)
        self.unchecked += len(data)
        if self.unchecked >= CHECK_BYTES:
            self.unchecked = 0
            check(self.epoch)
        return data


def send(base: Path, epoch: str) -> int:
    if ready_state(epoch) is None:
        print("Not ready, or the window of another list: list again", file=sys.stderr)
        return 1
    requested = [line.rstrip("\n") for line in sys.stdin if line.strip()]
    files = []
    for line in requested:
        path = checked(base, line)
        if path is None:
            print(f"Not a file of the copy: {line!r}", file=sys.stderr)
            return 2
        files.append((path, line))
    try:
        with tarfile.open(
            fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT
        ) as tar:
            for path, name in files:
                check(epoch)
                info = tar.gettarinfo(path, arcname=name)
                with open(path, "rb") as file:
                    tar.addfile(info, Checked(file, epoch))
            # The window is still open, so every file was read in it. If it is not, the
            # stream gets no end marker.
            check(epoch)
    except WindowEnded:
        print("The window ended during the transfer", file=sys.stderr)
        return WINDOW_ENDED
    return 0


def main() -> int:
    # As PID 1 the container gets no default SIGTERM handling.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    base = COPY_ROOT / os.environ["REPOSITORY"]
    command = sys.argv[1:]
    if command == ["serve"]:
        return serve(base)
    if command == ["ready"]:
        return 0 if ready_state() else 1
    if command == ["list"]:
        return list_files(base)
    if len(command) == 2 and command[0] == "send" and EPOCH.fullmatch(command[1]):
        return send(base, command[1])
    print("usage: snapshot_export.py serve|ready|list|send <epoch>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
