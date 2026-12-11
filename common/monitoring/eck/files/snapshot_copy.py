"""Copy the snapshot repository to a volume that Elasticsearch never mounts, and back for a restore.

Commands:
- copy: runs in the CronJob <release>-snapshot-copy. Copies from the view of the repository
  that the sidecar snapshot_view.py opened (/run/copy/view.json) to /copy/<repository>.
- stage: runs in the CronJob <release>-snapshot-stage, started by hand for a restore. Copies
  /copy/<repository> to /restore/<repository>, the staging volume that Elasticsearch mounts.
  With MAX_GENERATION set, the index-N generations above it are left out, and removed from
  the staging volume, so Elasticsearch reads generation MAX_GENERATION.

Rules of the copy:
- Only the directory <repository> on each volume is read or written. Other entries, such as
  lost+found on an ext4 volume, are not touched.
- The view does not change during the run. Data files are copied first and the index-N
  generations last, so a run that is stopped leaves no generation without its files. The next
  run continues.
- A file in the copy is never overwritten. A snapshot that is changed or deleted in the
  repository therefore stays in the copy, with the older generations that list it.
- index.latest is not copied: it is the only file Elasticsearch rewrites. Without it,
  Elasticsearch reads the highest index-N generation. The tests-* directories of a repository
  verification are not copied either.
- A file is deleted from the copy when it is older than KEEP_DAYS and the repository no longer
  has it. A file that the repository still has is still needed by a snapshot there. The
  cleanup runs before the copy, so a full volume can recover.
"""

import json
import os
import shutil
import sys
import time
from pathlib import Path

VIEW_FILE = Path("/run/copy/view.json")
COPY_ROOT = Path("/copy")
RESTORE_ROOT = Path("/restore")
PARTIAL = ".part"


def generation(relative: Path) -> int | None:
    """N of an index-N file at the top of the repository, else None."""
    if relative.parent == Path(".") and relative.name.startswith("index-"):
        suffix = relative.name.removeprefix("index-")
        return int(suffix) if suffix.isdigit() else None
    return None


def skipped(relative: Path) -> bool:
    return relative.name == "index.latest" or relative.parts[0].startswith("tests-")


def clean_up(source: Path, target: Path, keep_seconds: float, now: float) -> int:
    deleted = 0
    for path in target.rglob("*"):
        if not path.is_file():
            continue
        if path.name.endswith(PARTIAL):
            # Left by a run that stopped during a copy.
            path.unlink()
            continue
        relative = path.relative_to(target)
        if (
            now - path.stat().st_mtime > keep_seconds
            and not (source / relative).exists()
        ):
            path.unlink()
            deleted += 1
    # Empty directories, deepest first.
    for directory, _, _ in sorted(
        os.walk(target), key=lambda entry: -entry[0].count(os.sep)
    ):
        if Path(directory) != target and not os.listdir(directory):
            os.rmdir(directory)
    return deleted


def files_to_copy(
    source: Path, target: Path, max_generation: int | None = None
) -> list[Path]:
    files = []
    for path in source.rglob("*"):
        relative = path.relative_to(source)
        if not path.is_file() or skipped(relative) or (target / relative).exists():
            continue
        number = generation(relative)
        if (
            max_generation is not None
            and number is not None
            and number > max_generation
        ):
            continue
        files.append(relative)
    # Data first, generations last.
    return sorted(
        files, key=lambda relative: (generation(relative) is not None, str(relative))
    )


def copy_file(source: Path, target: Path, relative: Path) -> None:
    origin = source / relative
    destination = target / relative
    partial = destination.with_name(destination.name + PARTIAL)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(origin, partial)
        # Keep the time Elasticsearch wrote the file: the cleanup counts from it.
        stat = origin.stat()
        os.utime(partial, (stat.st_atime, stat.st_mtime))
        os.replace(partial, destination)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def copy_all(source: Path, target: Path, max_generation: int | None = None) -> int:
    copied = 0
    for relative in files_to_copy(source, target, max_generation):
        copy_file(source, target, relative)
        copied += 1
    return copied


def summary(target: Path) -> None:
    generations = sorted(
        n for path in target.iterdir() if (n := generation(Path(path.name))) is not None
    )
    size = sum(path.stat().st_size for path in target.rglob("*") if path.is_file())
    print(f"snapshots in the copy: {len(list(target.glob('snap-*.dat')))}")
    print(
        f"generations: {generations[0]} to {generations[-1]}"
        if generations
        else "generations: none"
    )
    print(f"size: {size / 2**30:.1f} GiB")


def copy(repository: str) -> int:
    view = json.loads(VIEW_FILE.read_text())
    if "error" in view:
        print(f"No consistent view of the repository: {view['error']}", file=sys.stderr)
        return 1
    source = Path(view["path"])
    target = COPY_ROOT / repository
    print(f"Copy {source} ({view['mode']}) to {target}")
    target.mkdir(exist_ok=True)
    keep_days = int(os.environ["KEEP_DAYS"])
    deleted = clean_up(source, target, keep_days * 86400, time.time())
    print(
        f"deleted {deleted} files older than {keep_days} days that the repository no longer has"
    )
    print(f"copied {copy_all(source, target)} files")
    summary(target)
    return 0


def stage(repository: str) -> int:
    source = COPY_ROOT / repository
    target = RESTORE_ROOT / repository
    value = os.environ.get("MAX_GENERATION", "")
    max_generation = int(value) if value else None
    print(
        f"Copy {source} to {target}" + (f", generations up to {value}" if value else "")
    )
    target.mkdir(exist_ok=True)
    if max_generation is not None:
        # From an earlier run with a higher MAX_GENERATION, or none.
        for path in target.iterdir():
            number = generation(Path(path.name))
            if number is not None and number > max_generation:
                path.unlink()
                print(f"removed {path.name} from the staging volume")
    print(f"copied {copy_all(source, target, max_generation)} files")
    summary(target)
    return 0


def main() -> int:
    repository = os.environ["REPOSITORY"]
    commands = {"copy": copy, "stage": stage}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print(f"usage: snapshot_copy.py {'|'.join(commands)}", file=sys.stderr)
        return 2
    return commands[sys.argv[1]](repository)


if __name__ == "__main__":
    sys.exit(main())
