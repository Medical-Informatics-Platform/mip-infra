"""Give the copy job a view of the snapshot repository that does not change during the copy.

Runs as the sidecar container `view` of the CronJob <release>-snapshot-copy, and logs in to
Elasticsearch as eck-snapshot-copy, which can only read and write the repository settings.

Elastic supports two ways to back up a repository: copy an atomic filesystem snapshot of it, or
stop all writes to it during the copy. Modes (lifecycle.copy.mode):

- snapshot: a VolumeSnapshot of the repository volume. On CephFS it appears read-only under
  .snap in the mounted volume, and the copy reads it from there. The repository is read-only
  only while the VolumeSnapshot is taken, so that it holds no half-written file. Needs a
  VolumeSnapshotClass for CephFS and the Role in
  base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml.
- readonly: the repository is read-only during the whole copy, as Elastic recommends.
  Snapshots and deletions that start during the copy fail.
- auto: snapshot when the cluster can take one, otherwise readonly.

Before anything else, the sidecar locks the copy volume, which it mounts read-only: one copy or
stage job at a time. The repository is made read-only under a lease in its settings
(es_client.py): the Job that holds it and until when. A retry pod of the same Job takes the lease over. If this container
is killed, the lifecycle job makes the repository writable after the lease.

The view is written to /run/copy/view.json, {"mode", "path"} or {"error"}. The copy container
starts after that file exists (startup probe). On SIGTERM, sent when the copy container has
ended or the job deadline has passed, the sidecar stores the time of a successful copy
(/run/copy/result.json) in the index eck-lifecycle-state, and closes the view.
"""

import fcntl
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from es_client import (
    Elasticsearch,
    ElasticsearchError,
    load_config,
    put_state,
    read_lease,
    tls_context,
    with_lease,
    without_lease,
)

VIEW_FILE = Path("/run/copy/view.json")
RESULT_FILE = Path("/run/copy/result.json")
COPY_MOUNT = Path("/copy")
REPOSITORY_MOUNT = Path("/repository")
SNAP_DIR = REPOSITORY_MOUNT / ".snap"
ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
KUBERNETES = "https://kubernetes.default.svc"
# Within the termination grace period of the pod (120 s).
WRITABLE_SECONDS = 90
stopping = False


class Unavailable(Exception):
    """No CephFS snapshot can be taken: use readonly in mode auto."""


class Stopped(Exception):
    pass


def on_sigterm(*_) -> None:
    # Only set a flag: the waits below look at it every second.
    global stopping
    stopping = True


def pause(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if stopping:
            raise Stopped()
        time.sleep(min(1.0, end - time.monotonic()))


def holder() -> str:
    """The uid of the Job: the same for its retry pods."""
    return os.environ.get("JOB_UID") or os.environ.get("HOSTNAME", "unknown")


class Kubernetes:
    def __init__(self):
        self.token = (ACCOUNT_DIR / "token").read_text().strip()
        self.namespace = (ACCOUNT_DIR / "namespace").read_text().strip()
        self.context = tls_context(ACCOUNT_DIR / "ca.crt", strict=False)

    def request(
        self, method: str, path: str, body: dict | None = None
    ) -> tuple[int, dict]:
        """Any error other than an HTTP status means that the API cannot be used."""
        request = urllib.request.Request(
            KUBERNETES + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
        )
        try:
            with urllib.request.urlopen(
                request, context=self.context, timeout=30
            ) as answer:
                return answer.status, json.loads(answer.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, {"message": error.read().decode(errors="replace")[:500]}
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise Unavailable(
                f"the Kubernetes API cannot be reached: {error}"
            ) from None


def make_read_only(es: Elasticsearch, config: dict) -> None:
    name = config["repository"]["name"]
    copy = config["copy"]
    deadline = time.monotonic() + copy["readOnlyTimeoutMinutes"] * 60
    while True:
        answer = es.request("GET", f"_snapshot/{name}")
        if not answer:
            raise RuntimeError(
                f"the repository {name} is not registered: run the lifecycle job"
            )
        current = answer[name]
        lease = read_lease(current["settings"])
        now = datetime.now(UTC)
        if lease.readonly:
            if lease.until is None:
                raise RuntimeError(
                    f"the repository {name} is read-only, not by the copy job"
                )
            if lease.until > now and lease.holder != holder():
                raise RuntimeError(
                    f"the copy Job {lease.holder} holds the repository until {lease.until}"
                )
        until = now + timedelta(minutes=copy["leaseMinutes"])
        settings = with_lease(without_lease(current["settings"]), holder(), until)
        try:
            # verify=false: a read-only repository is not written to.
            es.request(
                "PUT",
                f"_snapshot/{name}?verify=false",
                {"type": current["type"], "settings": settings},
            )
            print(f"The repository {name} is read-only, at the latest until {until}")
            return
        except ElasticsearchError as error:
            # 409: a snapshot, deletion or restore uses the repository.
            if error.status != 409 or time.monotonic() > deadline:
                raise
            print("A snapshot or deletion is running: waiting")
            pause(15)


def make_writable(config: dict) -> None:
    """Retries for WRITABLE_SECONDS. A lease of another Job is left alone."""
    name = config["repository"]["name"]
    end = time.monotonic() + WRITABLE_SECONDS
    attempt = 0
    while True:
        attempt += 1
        try:
            es = Elasticsearch(config, config["copy"]["user"])
            current = es.request("GET", f"_snapshot/{name}")[name]
            lease = read_lease(current["settings"])
            if not lease.readonly:
                print(f"The repository {name} is writable")
                return
            if lease.holder != holder():
                print(f"The copy Job {lease.holder} holds the repository: left as is")
                return
            settings = without_lease(current["settings"])
            es.request(
                "PUT",
                f"_snapshot/{name}",
                {"type": current["type"], "settings": settings},
            )
            print(f"The repository {name} is writable again")
            return
        except Exception as error:
            print(
                f"Attempt {attempt} to make {name} writable: {error}", file=sys.stderr
            )
        if time.monotonic() + 5 > end:
            print(
                "The lifecycle job makes the repository writable when the lease ends",
                file=sys.stderr,
            )
            return
        time.sleep(5)


def delete_old_snapshots(
    kube: Kubernetes, base: str, items: list, config: dict
) -> None:
    """Delete VolumeSnapshots left by killed runs: those older than a run can last. Younger
    ones may belong to a run that still reads them."""
    limit = datetime.now(UTC) - timedelta(minutes=config["copy"]["leaseMinutes"])
    for item in items:
        created = datetime.fromisoformat(item["metadata"]["creationTimestamp"])
        if created < limit:
            kube.request("DELETE", f"{base}/{item['metadata']['name']}")
            print(
                f"Deleted the VolumeSnapshot {item['metadata']['name']} of an old run"
            )


def take_volume_snapshot(config: dict) -> dict:
    copy = config["copy"]
    try:
        before = set(os.listdir(SNAP_DIR))
    except OSError:
        raise Unavailable(
            "the repository volume has no CephFS .snap directory"
        ) from None
    try:
        kube = Kubernetes()
    except OSError:
        raise Unavailable("no Kubernetes token in the pod") from None
    base = (
        f"/apis/snapshot.storage.k8s.io/v1/namespaces/{kube.namespace}/volumesnapshots"
    )
    selector = ",".join(f"{key}={value}" for key, value in copy["labels"].items())

    status, answer = kube.request("GET", f"{base}?labelSelector={selector}")
    if status == 404:
        raise Unavailable("the cluster has no VolumeSnapshot API")
    if status == 403:
        raise Unavailable(
            "no permission for VolumeSnapshots (eck-snapshot-copy-rbac.yaml)"
        )
    if status != 200:
        raise Unavailable(
            f"listing VolumeSnapshots answered {status}: {answer['message']}"
        )
    delete_old_snapshots(kube, base, answer["items"], config)

    name = f"{copy['claimName']}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    spec = {"source": {"persistentVolumeClaimName": copy["claimName"]}}
    if copy["volumeSnapshotClassName"]:
        spec["volumeSnapshotClassName"] = copy["volumeSnapshotClassName"]
    body = {
        "apiVersion": "snapshot.storage.k8s.io/v1",
        "kind": "VolumeSnapshot",
        "metadata": {"name": name, "labels": copy["labels"]},
        "spec": spec,
    }
    # No snapshot or deletion may write while the VolumeSnapshot is taken: the copy is
    # incremental and would keep a half-written file. make_writable below also ends a lease
    # that Elasticsearch set although its answer was lost.
    created = False
    try:
        make_read_only(Elasticsearch(config, config["copy"]["user"]), config)
        status, answer = kube.request("POST", base, body)
        if status not in (200, 201):
            raise Unavailable(
                f"creating a VolumeSnapshot answered {status}: {answer['message']}"
            )
        created = True
        deadline = time.monotonic() + copy["snapshotTimeoutMinutes"] * 60
        while True:
            status, answer = kube.request("GET", f"{base}/{name}")
            state = answer.get("status") or {}
            if state.get("readyToUse"):
                break
            if state.get("error"):
                raise Unavailable(
                    f"VolumeSnapshot {name}: {state['error'].get('message')}"
                )
            if time.monotonic() > deadline:
                raise Unavailable(
                    f"VolumeSnapshot {name} is not ready after the timeout"
                )
            pause(5)
        # The CephFS snapshot of the volume appears in .snap as _<name>_<inode>.
        deadline = time.monotonic() + 60
        while not (new := set(os.listdir(SNAP_DIR)) - before):
            if time.monotonic() > deadline:
                raise Unavailable(
                    f"VolumeSnapshot {name} does not appear in {SNAP_DIR}"
                )
            pause(2)
        if len(new) > 1:
            raise Unavailable(f"several new entries in {SNAP_DIR}: {sorted(new)}")
        path = SNAP_DIR / new.pop() / config["repository"]["name"]
        if not path.is_dir():
            raise Unavailable(f"{path} does not exist")
    except BaseException:
        if created:
            try:
                kube.request("DELETE", f"{base}/{name}")
            except Unavailable:
                pass
        raise
    finally:
        make_writable(config)
    print(f"Copy from the VolumeSnapshot {name}, seen at {path}")
    return {"mode": "snapshot", "path": str(path), "volumeSnapshot": name, "base": base}


def open_view(config: dict) -> dict:
    mode = config["copy"]["mode"]
    try:
        if mode in ("auto", "snapshot"):
            try:
                return take_volume_snapshot(config)
            except Unavailable as error:
                if mode == "snapshot":
                    return {"error": f"no CephFS snapshot: {error}"}
                print(
                    f"No CephFS snapshot ({error}): the repository is read-only"
                    " during the copy"
                )
        try:
            make_read_only(Elasticsearch(config, config["copy"]["user"]), config)
        except Exception:
            # Elasticsearch may have set the lease although its answer was lost: end it if it
            # is ours. A lease of another Job is left alone.
            make_writable(config)
            raise
        return {
            "mode": "readonly",
            "path": str(REPOSITORY_MOUNT / config["repository"]["name"]),
        }
    except Stopped:
        raise
    except Exception as error:
        return {"error": f"{type(error).__name__}: {error}"}


def report_copy(config: dict) -> None:
    """Store the time of the last successful copy, which the copy container wrote to
    RESULT_FILE, in Elasticsearch: the lifecycle job reports when it is too old."""
    if not RESULT_FILE.exists():
        print("The copy did not succeed: nothing to report")
        return
    result = json.loads(RESULT_FILE.read_text())
    document = {
        "lastSuccess": result["time"],
        "lineage": result["lineage"],
        "mode": result["mode"],
    }
    for attempt in range(1, 4):
        try:
            put_state(Elasticsearch(config, config["copy"]["user"]), "copy", document)
            print("Reported the successful copy")
            return
        except Exception as error:
            print(f"Attempt {attempt} to report the copy: {error}", file=sys.stderr)
            time.sleep(5)


def release(config: dict, view: dict) -> None:
    try:
        if view.get("mode") == "snapshot":
            status, _ = Kubernetes().request(
                "DELETE", f"{view['base']}/{view['volumeSnapshot']}"
            )
            print(f"Deleted the VolumeSnapshot {view['volumeSnapshot']}: {status}")
        elif view.get("mode") == "readonly":
            make_writable(config)
    except Exception as error:
        print(f"Cannot release the view: {error}", file=sys.stderr)


def lock_copy_volume() -> int | None:
    """One copy or stage job at a time on the copy volume, mounted read-only here: a lock on its
    root directory, held until this process ends. None when another job holds it."""
    descriptor = os.open(COPY_MOUNT, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    return descriptor


def write_view(view: dict) -> None:
    partial = VIEW_FILE.with_suffix(".part")
    partial.write_text(json.dumps(view))
    os.replace(partial, VIEW_FILE)


def main() -> int:
    signal.signal(signal.SIGTERM, on_sigterm)
    try:
        config = load_config()
    except Exception as error:
        write_view({"error": f"cannot read the settings: {error}"})
        raise
    if lock_copy_volume() is None:
        # Before the lease: this job must not touch the repository settings.
        message = "another copy or stage job uses the copy volume"
        if not VIEW_FILE.exists():
            write_view({"error": message})
        print(f"No view of the repository: {message}", file=sys.stderr)
        while not stopping:
            time.sleep(1)
        return 1
    if VIEW_FILE.exists():
        # This container restarted: the view is open already.
        view = json.loads(VIEW_FILE.read_text())
    else:
        try:
            view = open_view(config)
        except Stopped:
            make_writable(config)
            return 1
        write_view(view)
        if "error" in view:
            print(f"No view of the repository: {view['error']}", file=sys.stderr)
    while not stopping:
        time.sleep(1)
    report_copy(config)
    release(config, view)
    return 0


if __name__ == "__main__":
    sys.exit(main())
