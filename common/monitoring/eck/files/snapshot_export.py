"""Lets a server outside the cluster pull the copy of the snapshot repository (README, "Off-site
copy"). Standard library only.

Commands:
- serve: runs in the pod <release>-snapshot-export-0, which the server starts by scaling the
  StatefulSet to 1. Takes the locks of the copy and stage jobs, so the copy does not change,
  and is ready while it holds them. After WINDOW_MINUTES it releases them and is no longer
  ready, also when the server never scales the StatefulSet back to 0.
- list: run by the server with kubectl exec. Prints "<size>\t<path>" for each file of the copy,
  relative to /copy/<repository>.
- send: run by the server with kubectl exec. Reads paths from list on standard input, one per
  line, and writes these files as a tar stream to standard output.

list and send work only while serve holds the locks.
"""

import fcntl
import os
import signal
import stat
import sys
import tarfile
import time
from pathlib import Path

COPY_ROOT = Path("/copy")
READY_FILE = Path("/run/export/ready")
LOCK = ".lock"
PARTIAL = ".part"
RETRY_SECONDS = 30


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
        descriptors = []
        for path in [COPY_ROOT] + ([base / LOCK] if (base / LOCK).exists() else []):
            descriptor = try_lock(path)
            if descriptor is None:
                break
            descriptors.append(descriptor)
        else:
            return descriptors
        for descriptor in descriptors:
            os.close(descriptor)
        if time.monotonic() > deadline:
            return None
        print("A copy or stage job uses the copy volume: waiting", flush=True)
        time.sleep(RETRY_SECONDS)


def serve(base: Path) -> int:
    # Scaling the StatefulSet to 0 is the normal end.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    window = int(os.environ["WINDOW_MINUTES"]) * 60
    deadline = time.monotonic() + window
    descriptors = lock_all(base, deadline)
    if descriptors is None:
        print("The copy volume stayed in use for the whole window", file=sys.stderr)
    else:
        READY_FILE.write_text(f"{os.getpid()}\n")
        print(f"Ready: the copy does not change for {window // 60} minutes", flush=True)
        try:
            time.sleep(max(0.0, deadline - time.monotonic()))
        finally:
            READY_FILE.unlink(missing_ok=True)
            for descriptor in descriptors:
                os.close(descriptor)
        print("The window is over: locks released, not ready", flush=True)
    # Not ready until the StatefulSet is scaled to 0. Exiting would restart the container and
    # take the locks again.
    while True:
        time.sleep(3600)


def ready() -> bool:
    if READY_FILE.is_file():
        return True
    print("Not ready: scale the StatefulSet to 1 and wait for the pod", file=sys.stderr)
    return False


def exported(relative: Path) -> bool:
    return relative.name != LOCK and not relative.name.endswith(PARTIAL)


def list_files(base: Path) -> int:
    if not ready():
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
    sys.stdout.write("".join(f"{line}\n" for line in sorted(lines)))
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


def send(base: Path) -> int:
    if not ready():
        return 1
    requested = [line.rstrip("\n") for line in sys.stdin if line.strip()]
    files = []
    for line in requested:
        path = checked(base, line)
        if path is None:
            print(f"Not a file of the copy: {line!r}", file=sys.stderr)
            return 2
        files.append((path, line))
    with tarfile.open(
        fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT
    ) as tar:
        for path, name in files:
            tar.add(path, arcname=name, recursive=False)
    return 0


def main() -> int:
    # As PID 1 the container gets no default SIGTERM handling.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    base = COPY_ROOT / os.environ["REPOSITORY"]
    commands = {"serve": serve, "list": list_files, "send": send}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print(f"usage: snapshot_export.py {'|'.join(commands)}", file=sys.stderr)
        return 2
    return commands[sys.argv[1]](base)


if __name__ == "__main__":
    sys.exit(main())
