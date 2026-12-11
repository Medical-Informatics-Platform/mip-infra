"""Give the copy job a view of the snapshot repository that does not change during the copy.

Runs as the sidecar container `view` of the CronJob <release>-snapshot-copy. Elastic supports
two ways to back up a repository: copy an atomic filesystem snapshot of it, or stop all writes
to it during the copy. Modes (lifecycle.copy.mode):

- snapshot: a VolumeSnapshot of the repository volume. On CephFS it appears read-only under
  .snap in the mounted volume, and the copy reads it from there. Elasticsearch is not touched.
  Needs a VolumeSnapshotClass for CephFS and the Role in
  base/mip-infrastructure/rbac/eck-snapshot-copy-rbac.yaml.
- readonly: the repository is registered read-only during the copy, as Elastic recommends.
  Snapshots and deletions that start during the copy fail. The setting leaseSetting records
  until when: if this container is killed, the lifecycle job makes the repository writable
  again after that time.
- auto: snapshot when the cluster can take one, otherwise readonly.

The view is written to /run/copy/view.json, {"mode", "path"} or {"error"}. The copy container
starts after that file exists (startup probe). On SIGTERM, sent when the copy container has
ended or the job deadline has passed, the view is released.
"""

import json
import os
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from es_client import Elasticsearch, ElasticsearchError, load_config

VIEW_FILE = Path("/run/copy/view.json")
REPOSITORY_MOUNT = Path("/repository")
SNAP_DIR = REPOSITORY_MOUNT / ".snap"
ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
KUBERNETES = "https://kubernetes.default.svc"
STOP = threading.Event()


class Unavailable(Exception):
    """No CephFS snapshot can be taken: use readonly in mode auto."""


class Stopped(Exception):
    pass


def pause(seconds: float) -> None:
    if STOP.wait(seconds):
        raise Stopped()


class Kubernetes:
    def __init__(self):
        self.token = (ACCOUNT_DIR / "token").read_text().strip()
        self.namespace = (ACCOUNT_DIR / "namespace").read_text().strip()
        self.context = ssl.create_default_context(cafile=str(ACCOUNT_DIR / "ca.crt"))

    def request(
        self, method: str, path: str, body: dict | None = None
    ) -> tuple[int, dict]:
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
    for item in answer["items"]:
        # Left by a run that was killed.
        kube.request("DELETE", f"{base}/{item['metadata']['name']}")
        print(
            f"Deleted the VolumeSnapshot {item['metadata']['name']} of an earlier run"
        )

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
    status, answer = kube.request("POST", base, body)
    if status not in (200, 201):
        raise Unavailable(
            f"creating a VolumeSnapshot answered {status}: {answer['message']}"
        )
    try:
        deadline = time.time() + copy["snapshotTimeoutMinutes"] * 60
        while True:
            status, answer = kube.request("GET", f"{base}/{name}")
            state = answer.get("status") or {}
            if state.get("readyToUse"):
                break
            if state.get("error"):
                raise Unavailable(
                    f"VolumeSnapshot {name}: {state['error'].get('message')}"
                )
            if time.time() > deadline:
                raise Unavailable(
                    f"VolumeSnapshot {name} is not ready after the timeout"
                )
            pause(5)
        # The CephFS snapshot of the volume appears in .snap as _<name>_<inode>.
        deadline = time.time() + 60
        while not (new := set(os.listdir(SNAP_DIR)) - before):
            if time.time() > deadline:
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
        kube.request("DELETE", f"{base}/{name}")
        raise
    print(f"Copy from the VolumeSnapshot {name}, seen at {path}")
    return {"mode": "snapshot", "path": str(path), "volumeSnapshot": name, "base": base}


def make_read_only(config: dict) -> dict:
    es = Elasticsearch(config)
    name = config["repository"]["name"]
    lease_setting = config["leaseSetting"]
    copy = config["copy"]
    until = datetime.now(UTC) + timedelta(minutes=copy["leaseMinutes"])
    deadline = time.time() + copy["readOnlyTimeoutMinutes"] * 60
    while True:
        answer = es.request("GET", f"_snapshot/{name}")
        if not answer:
            raise RuntimeError(
                f"the repository {name} is not registered: run the lifecycle job"
            )
        current = answer[name]
        settings = dict(current["settings"])
        if settings.get("readonly") == "true":
            lease = settings.get(lease_setting)
            if lease is None:
                raise RuntimeError(
                    f"the repository {name} is read-only, not by the copy job"
                )
            if datetime.fromisoformat(lease) > datetime.now(UTC):
                raise RuntimeError(f"another copy holds the repository until {lease}")
        settings.update(
            {"readonly": True, lease_setting: until.isoformat(timespec="seconds")}
        )
        try:
            # verify=false: a read-only repository is not written to.
            es.request(
                "PUT",
                f"_snapshot/{name}?verify=false",
                {"type": current["type"], "settings": settings},
            )
            break
        except ElasticsearchError as error:
            # Elasticsearch refuses while a snapshot, deletion or restore uses the repository.
            if "currently used" not in error.answer or time.time() > deadline:
                raise
            print("A snapshot or deletion is running: waiting")
            pause(15)
    print(
        f"The repository {name} is read-only until the copy ends, at the latest {until}"
    )
    return {"mode": "readonly", "path": str(REPOSITORY_MOUNT / name)}


def make_writable(config: dict) -> None:
    name = config["repository"]["name"]
    for attempt in range(1, 6):
        try:
            es = Elasticsearch(config)
            current = es.request("GET", f"_snapshot/{name}")[name]
            settings = {
                key: value
                for key, value in current["settings"].items()
                if key not in ("readonly", config["leaseSetting"])
            }
            es.request(
                "PUT",
                f"_snapshot/{name}",
                {"type": current["type"], "settings": settings},
            )
            print(f"The repository {name} is writable again")
            return
        except (ElasticsearchError, urllib.error.URLError, OSError) as error:
            print(
                f"Attempt {attempt} to make {name} writable: {error}", file=sys.stderr
            )
            time.sleep(5)
    print(
        "The lifecycle job makes the repository writable when the lease ends",
        file=sys.stderr,
    )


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
                    f"No CephFS snapshot ({error}): the repository is read-only during the copy"
                )
        return make_read_only(config)
    except (ElasticsearchError, RuntimeError, urllib.error.URLError, OSError) as error:
        return {"error": str(error)}


def release(config: dict, view: dict) -> None:
    if view.get("mode") == "snapshot":
        status, answer = Kubernetes().request(
            "DELETE", f"{view['base']}/{view['volumeSnapshot']}"
        )
        print(f"Deleted the VolumeSnapshot {view['volumeSnapshot']}: {status}")
    elif view.get("mode") == "readonly":
        make_writable(config)


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    config = load_config()
    if VIEW_FILE.exists():
        # This container restarted: the view is open already.
        view = json.loads(VIEW_FILE.read_text())
    else:
        try:
            view = open_view(config)
        except Stopped:
            return 1
        partial = VIEW_FILE.with_suffix(".part")
        partial.write_text(json.dumps(view))
        os.replace(partial, VIEW_FILE)
        if "error" in view:
            print(f"No view of the repository: {view['error']}", file=sys.stderr)
    STOP.wait()
    release(config, view)
    return 0


if __name__ == "__main__":
    sys.exit(main())
