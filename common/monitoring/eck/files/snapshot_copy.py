"""Copy the snapshot repository to a volume that Elasticsearch never mounts, and stage the
copy back for a restore.

Commands:
- copy: runs in the CronJob <release>-snapshot-copy. Copies from the view of the repository
  that the sidecar snapshot_view.py opened (/run/copy/view.json).
- staging: runs in the CronJob <release>-snapshot-stage, started by hand for a restore. ACTION
  list prints the generations in the copy and their snapshots; stage copies a lineage of the
  copy to the staging directory on the repository volume, with MAX_GENERATION set only up to
  that index-N; clear deletes the staging directory. list and stage take the locks of the copy
  job: they fail while a copy job runs.

The copy volume:
  /copy/<repository>/.lock      held by a copy run; a second run stops at once
  /copy/<repository>/current    the lineage that the repository is copied to
  /copy/<repository>/<lineage>  the files of one repository, as Elasticsearch wrote them

A lineage is named after the uuid of the repository, read from its newest index-N. Only index-N
names repeat in a repository. When the uuid changes (the repository volume was emptied or
replaced), or an index-N of the same name has other content (the volume was set back to an
older state), the copy starts a new lineage: <uuid>, or <uuid>.2, .3 and so on. The old one
stays, and is deleted as a whole when its newest file is older than KEEP_DAYS.

Rules of the copy:
- Only the directory <repository> on the copy volume and the repository view are read or
  written. Other entries, such as lost+found on an ext4 volume, are not touched.
- The view does not change during the run. Data files are copied first and the index-N
  generations last, so a run that is stopped leaves no generation without its files.
- A file in the copy is never overwritten. A file that is in the copy with another size than
  in the repository is reported and fails the run: Elasticsearch never rewrites a file.
- Each file is written to <name>.part, synced to disk, and then renamed.
- index.latest is not copied: it is the only file Elasticsearch rewrites. Without it,
  Elasticsearch reads the highest index-N generation. The tests-* directories of a repository
  verification are not copied either.
- A file of the current lineage is deleted when it is older than KEEP_DAYS and the repository
  no longer has it. The cleanup
  runs before the copy, so a full volume can recover.
- A directory or file that cannot be read fails the run.
"""

import fcntl
import filecmp
import json
import os
import shutil
import signal
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

VIEW_FILE = Path("/run/copy/view.json")
RESULT_FILE = Path("/run/copy/result.json")
COPY_ROOT = Path("/copy")
REPOSITORY_ROOT = Path("/repository")
PARTIAL = ".part"
LOCK = ".lock"
CURRENT = "current"


def generation(relative: Path) -> int | None:
    """N of an index-N file at the top of the repository, else None."""
    if relative.parent == Path(".") and relative.name.startswith("index-"):
        suffix = relative.name.removeprefix("index-")
        return int(suffix) if suffix.isdigit() else None
    return None


def skipped(relative: Path) -> bool:
    return relative.name == "index.latest" or relative.parts[0].startswith("tests-")


def walk(root: Path) -> dict[Path, os.stat_result]:
    """All files under root, relative, with their stat. An error fails the run."""

    def fail(error: OSError) -> None:
        raise error

    files = {}
    for directory, _, names in os.walk(root, onerror=fail):
        for name in names:
            path = Path(directory) / name
            files[path.relative_to(root)] = path.stat()
    return files


def repository_uuid(source: Path, files: dict) -> str | None:
    numbers = [n for relative in files if (n := generation(relative)) is not None]
    if not numbers:
        return None
    return json.loads((source / f"index-{max(numbers)}").read_bytes())["uuid"]


def read_current(base: Path) -> str | None:
    try:
        return (base / CURRENT).read_text().strip() or None
    except FileNotFoundError:
        return None


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_current(base: Path, lineage: str) -> None:
    partial = base / (CURRENT + PARTIAL)
    with open(partial, "w") as file:
        file.write(lineage + "\n")
        file.flush()
        os.fsync(file.fileno())
    os.replace(partial, base / CURRENT)
    sync_directory(base)


def next_lineage(base: Path, uuid: str) -> str:
    if not (base / uuid).exists():
        return uuid
    number = 2
    while (base / f"{uuid}.{number}").exists():
        number += 1
    return f"{uuid}.{number}"


def choose_lineage(
    base: Path, source: Path, source_files: dict, uuid: str
) -> tuple[str, str]:
    """The lineage to copy to, and why a new one starts (empty if it does not)."""
    current = read_current(base)
    if current is None:
        return next_lineage(base, uuid), ""
    if current.split(".")[0] != uuid:
        return next_lineage(base, uuid), f"the repository uuid changed to {uuid}"
    for relative in source_files:
        if generation(relative) is None:
            continue
        copied = base / current / relative
        if copied.exists() and not filecmp.cmp(
            source / relative, copied, shallow=False
        ):
            return (
                next_lineage(base, uuid),
                f"{relative} differs from the copy: the repository was set back",
            )
    return current, ""


def clean_up(
    base: Path, current: str, source_files: dict, keep_seconds: float, now: float
) -> int:
    deleted = 0
    for lineage in sorted(entry for entry in base.iterdir() if entry.is_dir()):
        files = walk(lineage)
        if lineage.name != current:
            # An old lineage goes as a whole: its newest generations may still need old files.
            newest = max((stat.st_mtime for stat in files.values()), default=0)
            if now - newest > keep_seconds:
                shutil.rmtree(lineage)
                deleted += len(files)
            continue
        for relative, stat in files.items():
            path = lineage / relative
            if path.name.endswith(PARTIAL):
                # Left by a run that stopped during a copy.
                path.unlink()
                continue
            if now - stat.st_mtime > keep_seconds and relative not in source_files:
                path.unlink()
                deleted += 1
        # Empty directories, deepest first.
        for directory, _, _ in sorted(
            os.walk(lineage), key=lambda entry: -entry[0].count(os.sep)
        ):
            if not os.listdir(directory) and Path(directory) != lineage:
                os.rmdir(directory)
    return deleted


def files_to_copy(
    source_files: dict, target_files: dict, max_generation: int | None = None
) -> tuple[list[Path], list[Path]]:
    """The files to copy, data first and generations last, and the files that are in the
    target with another size."""
    todo, mismatched = [], []
    for relative, stat in source_files.items():
        number = generation(relative)
        if (
            max_generation is not None
            and number is not None
            and number > max_generation
        ):
            continue
        copied = target_files.get(relative)
        if copied is None:
            todo.append(relative)
        elif number is None and copied.st_size != stat.st_size:
            mismatched.append(relative)
    todo.sort(key=lambda relative: (generation(relative) is not None, str(relative)))
    return todo, sorted(mismatched)


def copy_file(source: Path, target: Path, relative: Path) -> None:
    origin = source / relative
    destination = target / relative
    partial = destination.with_name(destination.name + PARTIAL)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(origin, "rb") as reader, open(partial, "wb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
        # Keep the time Elasticsearch wrote the file: the cleanup counts from it.
        stat = origin.stat()
        os.utime(partial, (stat.st_atime, stat.st_mtime))
        os.replace(partial, destination)
        sync_directory(destination.parent)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def generations(target: Path) -> list[tuple[int, int, str, str]]:
    """Each index-N: N, number of snapshots, newest snapshot and its start time."""
    rows = []
    for path in target.glob("index-*"):
        number = generation(Path(path.name))
        if number is None:
            continue
        snapshots = json.loads(path.read_bytes()).get("snapshots", [])
        newest = max(snapshots, key=lambda s: s.get("start_time_millis", 0), default={})
        millis = newest.get("start_time_millis")
        when = (
            datetime.fromtimestamp(millis / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC")
            if millis
            else ""
        )
        rows.append((number, len(snapshots), newest.get("name", ""), when))
    return sorted(rows)


def summary(target: Path) -> None:
    rows = generations(target)
    size = sum(stat.st_size for stat in walk(target).values())
    print(f"snapshots in the copy: {len(list(target.glob('snap-*.dat')))}")
    if rows:
        print(f"generations: {rows[0][0]} to {rows[-1][0]}")
    else:
        print("generations: none")
    print(f"size: {size / 2**30:.1f} GiB")


def view_source(path: str, repository: str) -> Path | None:
    """The path of the view, if it is the repository on its read-only mount, or the repository
    in a CephFS snapshot of that mount. The sidecar writes the path, but cannot create such a
    directory, so it cannot point the copy anywhere else."""
    source = Path(os.path.normpath(path))
    if source == REPOSITORY_ROOT / repository:
        return source
    try:
        parts = source.relative_to(REPOSITORY_ROOT).parts
    except ValueError:
        return None
    if len(parts) == 3 and parts[0] == ".snap" and parts[2] == repository:
        return source
    return None


def copy(repository: str) -> int:
    view = json.loads(VIEW_FILE.read_text())
    if "error" in view:
        print(f"No consistent view of the repository: {view['error']}", file=sys.stderr)
        return 1
    source = view_source(view["path"], repository)
    if source is None:
        print(f"The view {view['path']} is not the repository: stop", file=sys.stderr)
        return 1
    base = COPY_ROOT / repository
    base.mkdir(exist_ok=True)
    with open(base / LOCK, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another copy run holds the lock: stop", file=sys.stderr)
            return 1
        return copy_locked(source, base, view["mode"])


def copy_locked(source: Path, base: Path, mode: str) -> int:
    source_files = {
        relative: stat
        for relative, stat in walk(source).items()
        if not skipped(relative)
    }
    uuid = repository_uuid(source, source_files)
    if uuid is None:
        print("The repository has no snapshot yet: nothing to copy")
        return 0
    lineage, reason = choose_lineage(base, source, source_files, uuid)
    if reason:
        print(f"New lineage {lineage}: {reason}")
    target = base / lineage
    target.mkdir(exist_ok=True)
    write_current(base, lineage)
    print(f"Copy {source} ({mode}) to {target}")

    keep_days = int(os.environ["KEEP_DAYS"])
    deleted = clean_up(base, lineage, source_files, keep_days * 86400, time.time())
    print(f"deleted {deleted} files older than {keep_days} days")
    todo, mismatched = files_to_copy(source_files, walk(target))
    for relative in todo:
        copy_file(source, target, relative)
    print(f"copied {len(todo)} files")
    summary(target)
    for relative in mismatched:
        print(f"PROBLEM: {relative} has another size in the copy", file=sys.stderr)
    if mismatched:
        return 1
    # For the sidecar: it stores the time of the last successful copy in Elasticsearch, where
    # the lifecycle job checks it.
    result = {"time": time.time(), "lineage": lineage, "mode": mode}
    partial = RESULT_FILE.with_suffix(PARTIAL)
    partial.write_text(json.dumps(result))
    os.replace(partial, RESULT_FILE)
    return 0


def try_lock(path: Path) -> int | None:
    """An exclusive lock on a file or directory, read-only. None when it is held elsewhere."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


def staging(repository: str) -> int:
    action = os.environ.get("ACTION", "stage")
    base = COPY_ROOT / repository
    lineage = os.environ.get("LINEAGE") or read_current(base)
    staging_name = os.environ["STAGING_DIRECTORY"]
    if (
        not staging_name
        or staging_name == repository
        or "/" in staging_name
        or staging_name.startswith(".")
    ):
        print(f"The staging directory {staging_name!r} is not allowed", file=sys.stderr)
        return 2
    target = REPOSITORY_ROOT / staging_name
    # The lock of the sidecar of the copy job, and the lock of its copy container, which the
    # copy container holds for the whole copy, also while the sidecar restarts. Every action
    # takes them, so no two stage jobs, and no stage and copy job, run at once.
    paths = [COPY_ROOT] + ([base / LOCK] if (base / LOCK).exists() else [])
    descriptors = []
    try:
        for path in paths:
            descriptor = try_lock(path)
            if descriptor is None:
                print(
                    "A copy or stage job uses the copy volume: start again later",
                    file=sys.stderr,
                )
                return 1
            descriptors.append(descriptor)
        return stage_locked(action, base, lineage, target)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def stage_locked(action: str, base: Path, lineage: str | None, target: Path) -> int:
    marker = target.with_name(target.name + ".lineage")
    if action == "clear":
        # Only a directory that the stage job wrote, with its marker, or an empty one.
        staged = marker.read_text().strip() if marker.is_file() else ""
        valid = staged and "/" not in staged and not staged.startswith(".")
        if target.exists() and any(target.iterdir()) and not valid:
            print(f"{target} has no valid staging marker: not deleted", file=sys.stderr)
            return 1
        if target.exists():
            shutil.rmtree(target)
        marker.unlink(missing_ok=True)
        print(f"Deleted {target}")
        return 0
    if lineage is None or not (base / lineage).is_dir():
        print(f"No lineage {lineage} in {base}", file=sys.stderr)
        return 1
    source = base / lineage
    lineages = sorted(entry.name for entry in base.iterdir() if entry.is_dir())
    print(f"Lineages: {', '.join(lineages)}; current: {read_current(base)}")
    print(f"Generations of {lineage}:")
    for number, count, newest, when in generations(source):
        print(f"  index-{number}: {count} snapshots, newest {newest} {when}")
    if action == "list":
        return 0
    if action != "stage":
        print(f"Unknown ACTION {action}: list, stage or clear", file=sys.stderr)
        return 2

    value = os.environ.get("MAX_GENERATION", "")
    max_generation = int(value) if value else None
    if max_generation is not None and not os.environ.get("LINEAGE"):
        # A generation number means something only in one lineage, and a copy run can switch
        # the current lineage between the list and the stage job.
        print("Set LINEAGE together with MAX_GENERATION", file=sys.stderr)
        return 2
    source_files = walk(source)
    if max_generation is not None and Path(f"index-{value}") not in source_files:
        print(f"The copy has no index-{value} in {lineage}", file=sys.stderr)
        return 1
    # The lineage in the staging directory, in a file next to it: index-N names repeat across
    # lineages, so a staging directory of another lineage cannot be reused.
    staged = marker.read_text().strip() if marker.exists() else None
    if target.exists() and any(target.iterdir()) and staged != lineage:
        print(
            f"{target} holds the lineage {staged}, not {lineage}: run ACTION=clear first",
            file=sys.stderr,
        )
        return 1
    marker.write_text(lineage + "\n")
    target.mkdir(exist_ok=True)
    if max_generation is not None:
        # From an earlier run with a higher MAX_GENERATION, or none.
        for path in target.iterdir():
            number = generation(Path(path.name))
            if number is not None and number > max_generation:
                path.unlink()
                print(f"removed {path.name} from {target}")
    todo, mismatched = files_to_copy(source_files, walk(target), max_generation)
    needed = sum(source_files[relative].st_size for relative in todo)
    free = shutil.disk_usage(target).free
    if needed > free * 0.95:
        print(
            f"The copy needs {needed / 2**30:.1f} GiB, the repository volume has"
            f" {free / 2**30:.1f} GiB free: grow it first",
            file=sys.stderr,
        )
        return 1
    print(f"Copy {source} to {target}" + (f", up to index-{value}" if value else ""))
    for relative in todo:
        copy_file(source, target, relative)
    print(f"copied {len(todo)} files")
    summary(target)
    for relative in mismatched:
        print(f"PROBLEM: {relative} has another size in {target}", file=sys.stderr)
    return 1 if mismatched else 0


def main() -> int:
    # As PID 1 the container gets no default SIGTERM handling. SystemExit removes the file
    # being copied (copy_file) and releases the lock.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    repository = os.environ["REPOSITORY"]
    commands = {"copy": copy, "staging": staging}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        print(f"usage: snapshot_copy.py {'|'.join(commands)}", file=sys.stderr)
        return 2
    return commands[sys.argv[1]](repository)


if __name__ == "__main__":
    sys.exit(main())
