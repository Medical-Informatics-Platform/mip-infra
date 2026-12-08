"""Copy the snapshot repository to a volume that Elasticsearch never mounts.

Runs as the CronJob <release>-snapshot-copy (templates/snapshot-copy-cronjob.yaml), with the
repository mounted read-only at /repository and the copy at /copy.

Rules:
- A file in the copy is never overwritten. A snapshot that is changed or deleted in the
  repository therefore stays in the copy, with the older index-N generations that list it.
- index.latest is not copied: it is the only file Elasticsearch rewrites. Without it,
  Elasticsearch reads the highest index-N generation.
- Files changed in the last MIN_AGE_MINUTES are skipped: Elasticsearch may still write them.
- Data files are copied first and the index-N generations last, so a generation is copied
  only after the files it lists.
- A file is deleted from the copy when it is older than KEEP_DAYS and Elasticsearch has deleted
  it from the repository too. A file that the repository still has is still needed by a
  snapshot there. The cleanup runs before the copy, so a full volume can recover.
"""

import os
import shutil
import sys
import time
from pathlib import Path

SOURCE = Path("/repository")
COPY = Path("/copy")
PARTIAL = ".part"


def is_generation(path: Path) -> bool:
    """An index-N file at the top of the repository."""
    return path.parent == Path(".") and path.name.startswith("index-")


def clean_up(keep_seconds: float, now: float) -> int:
    deleted = 0
    for path in COPY.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(COPY)
        if path.name.endswith(PARTIAL):
            # Left by a run that stopped during a copy.
            path.unlink()
            continue
        if now - path.stat().st_mtime > keep_seconds and not (SOURCE / relative).exists():
            path.unlink()
            deleted += 1
    # Empty directories, deepest first.
    for directory, _, _ in sorted(os.walk(COPY), key=lambda entry: -entry[0].count(os.sep)):
        if Path(directory) != COPY and not os.listdir(directory):
            os.rmdir(directory)
    return deleted


def files_to_copy(min_age_seconds: float, now: float) -> list[Path]:
    files = []
    for path in SOURCE.rglob("*"):
        relative = path.relative_to(SOURCE)
        if not path.is_file() or relative.name == "index.latest":
            continue
        try:
            changed = path.stat().st_mtime
        except FileNotFoundError:
            continue
        if now - changed >= min_age_seconds and not (COPY / relative).exists():
            files.append(relative)
    # Data first, generations last.
    return sorted(files, key=lambda relative: (is_generation(relative), str(relative)))


def copy_file(relative: Path) -> None:
    source = SOURCE / relative
    target = COPY / relative
    partial = target.with_name(target.name + PARTIAL)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(source, partial)
        # Keep the time Elasticsearch wrote the file: the cleanup counts from it.
        stat = source.stat()
        os.utime(partial, (stat.st_atime, stat.st_mtime))
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def main() -> int:
    min_age_seconds = int(os.environ["MIN_AGE_MINUTES"]) * 60
    keep_days = int(os.environ["KEEP_DAYS"])
    now = time.time()

    deleted = clean_up(keep_days * 86400, now)
    print(f"deleted {deleted} files older than {keep_days} days that the repository no longer has")

    copied = gone = 0
    for relative in files_to_copy(min_age_seconds, now):
        try:
            copy_file(relative)
            copied += 1
        except FileNotFoundError:
            # Elasticsearch deleted it during the run: no snapshot needs it any more.
            gone += 1
    print(f"copied {copied} files; {gone} deleted by Elasticsearch during the run")

    snapshots = len(list(COPY.glob("snap-*.dat")))
    size = sum(path.stat().st_size for path in COPY.rglob("*") if path.is_file())
    print(f"snapshots in the copy: {snapshots}")
    print(f"size of the copy: {size / 2**30:.1f} GiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
