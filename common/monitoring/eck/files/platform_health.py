"""Check that the platform is up, and send changes to Teams.

Runs as the CronJob <release>-platform-health (templates/platform-health.yaml), every few
minutes. It reads only the Kubernetes API, with the RBAC of
base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml, so it also works when Elasticsearch
is down.

Problems, by key:
- node:<name>: a node of the cluster is not Ready.
- federation:<namespace>: in a namespace with the label federationLabel, no endpoint of the
  controller Service is ready. Its readiness probe, /healthcheck, fails when the controller
  cannot reach its workers, local or remote.
- remote:<cluster>: a remote cluster that joined Submariner has no connected tunnel at the
  active gateway.
- submariner: no Submariner gateway is active, so no remote cluster can be reached.
  Neither is checked where Submariner is not installed, or while no gateway runs and no
  cluster has joined.
- elasticsearch: ECK reports the health of the Elasticsearch resource as red or unknown.
- cronjob:<name>: the lifecycle or the copy CronJob has had no successful run for maxHours, or
  does not exist.
- export: the export pod of the off-site pull has run one hour longer than its window: a pull
  did not end.
- check:<name>: a check failed, for example because the RBAC does not cover a renamed object.

A problem is reported when it has lasted graceMinutes, and the job fails while there are any.
The ConfigMap <release>-platform-health-state holds when each problem was first seen and the
Teams messages (teams.py).
"""

import json
import signal
import sys
import time
import urllib.error
import urllib.parse
from datetime import datetime
from pathlib import Path

import teams
from kube_client import Kubernetes, KubernetesError

CONFIG_FILE = Path("/etc/lifecycle/config.json")

Problems = dict[str, str]


class CheckError(Exception):
    pass


def get(kube: Kubernetes, path: str, missing_ok: bool = False) -> dict | None:
    status, answer = kube.request("GET", path)
    if status == 404 and missing_ok:
        return None
    if status != 200:
        raise CheckError(
            f"GET {path} answered {status}: {answer.get('message', '')[:200]}"
        )
    return answer


def selector(label: str) -> str:
    return "labelSelector=" + urllib.parse.quote(label, safe="")


def check_nodes(kube: Kubernetes) -> Problems:
    problems = {}
    for node in get(kube, "/api/v1/nodes")["items"]:
        name = node["metadata"]["name"]
        conditions = node.get("status", {}).get("conditions", [])
        ready = next((c for c in conditions if c["type"] == "Ready"), None)
        if ready is None or ready["status"] != "True":
            reason = (
                ready.get("reason", ready["status"]) if ready else "no Ready condition"
            )
            problems[f"node:{name}"] = f"node {name} is not Ready ({reason})"
    return problems


def check_federations(kube: Kubernetes, config: dict) -> Problems:
    problems = {}
    service = config["controllerService"]
    namespaces = get(kube, f"/api/v1/namespaces?{selector(config['federationLabel'])}")
    for namespace in namespaces["items"]:
        name = namespace["metadata"]["name"]
        slices = get(
            kube,
            f"/apis/discovery.k8s.io/v1/namespaces/{name}/endpointslices"
            f"?{selector('kubernetes.io/service-name=' + service)}",
        )["items"]
        ready = any(
            (endpoint.get("conditions") or {}).get("ready")
            for item in slices
            for endpoint in item.get("endpoints") or []
        )
        if not slices:
            problems[f"federation:{name}"] = (
                f"federation {name} has no Service {service}"
            )
        elif not ready:
            problems[f"federation:{name}"] = (
                f"federation {name} is down: its controller is not ready, or cannot reach"
                " its workers"
            )
    return problems


def check_remote_clusters(kube: Kubernetes, config: dict) -> Problems:
    namespace = config["submarinerNamespace"]
    base = f"/apis/submariner.io/v1/namespaces/{namespace}"
    gateways = get(kube, f"{base}/gateways", missing_ok=True)
    endpoints = get(kube, f"{base}/endpoints", missing_ok=True)
    if gateways is None or endpoints is None:
        # Submariner is not installed.
        return {}
    if not gateways["items"] and not endpoints["items"]:
        # No gateway runs and no cluster has joined yet: there is nothing to reach. When
        # a gateway stops later, the Endpoints of the joined clusters stay and are reported.
        return {}
    active = [
        gateway
        for gateway in gateways["items"]
        if (gateway.get("status") or {}).get("haStatus") == "active"
    ]
    if not active:
        return {
            "submariner": "no active Submariner gateway: no remote cluster is reachable"
        }
    status = active[0]["status"]
    local = (status.get("localEndpoint") or {}).get("cluster_id")
    connected = {
        connection["endpoint"]["cluster_id"]
        for connection in status.get("connections") or []
        if connection.get("status") == "connected"
    }
    problems = {}
    for endpoint in endpoints["items"]:
        spec = endpoint.get("spec") or {}
        cluster = spec.get("cluster_id")
        if cluster and cluster != local and cluster not in connected:
            problems[f"remote:{cluster}"] = (
                f"remote cluster {cluster} ({spec.get('hostname', '')}) is down or cannot be"
                " reached: its tunnel is not connected"
            )
    return problems


def check_elasticsearch(kube: Kubernetes, config: dict) -> Problems:
    """The health that ECK reports for the Elasticsearch resource. Yellow means unassigned
    replicas, so only red and unknown count as down."""
    name = config["elasticsearch"]
    answer = get(
        kube,
        f"/apis/elasticsearch.k8s.elastic.co/v1/namespaces/{config['namespace']}"
        f"/elasticsearches/{name}",
        missing_ok=True,
    )
    if answer is None:
        return {"elasticsearch": f"Elasticsearch {name} does not exist"}
    status = answer.get("status") or {}
    health = status.get("health", "unknown")
    if health in ("green", "yellow"):
        return {}
    return {
        "elasticsearch": f"Elasticsearch {name} is {health}"
        f" (phase {status.get('phase', 'unknown')}): no logs or backups"
    }


def state_path(config: dict) -> str:
    return f"/api/v1/namespaces/{config['namespace']}/configmaps/{config['stateConfigMap']}"


def load_state(kube: Kubernetes, config: dict) -> dict:
    answer = get(kube, state_path(config))
    return json.loads((answer.get("data") or {}).get("state") or "{}")


def save_state(kube: Kubernetes, config: dict, state: dict) -> None:
    status, answer = kube.request(
        "PATCH",
        state_path(config),
        {"data": {"state": json.dumps(state, sort_keys=True)}},
        content_type="application/merge-patch+json",
    )
    if status != 200:
        raise CheckError(
            f"cannot save the state: {status} {answer.get('message', '')[:200]}"
        )


def check_cronjobs(kube: Kubernetes, config: dict) -> Problems:
    """The lifecycle and copy jobs, seen from outside Elasticsearch: a CronJob without a
    successful run for maxHours, since its last success or since it was created. Covers a job
    that fails, cannot reach Elasticsearch, or cannot start."""
    problems = {}
    now = time.time()
    for watch in config["cronJobs"]:
        name = watch["name"]
        job = get(
            kube,
            f"/apis/batch/v1/namespaces/{config['namespace']}/cronjobs/{name}",
            missing_ok=True,
        )
        if job is None:
            # The chart lists only the CronJobs it renders: a missing one is a broken sync.
            problems[f"cronjob:{name}"] = f"the CronJob {name} does not exist"
            continue
        success = (job.get("status") or {}).get("lastSuccessfulTime")
        since = datetime.fromisoformat(success or job["metadata"]["creationTimestamp"])
        hours = (now - since.timestamp()) / 3600
        if hours > watch["maxHours"]:
            problems[f"cronjob:{name}"] = (
                f"the CronJob {name} has not succeeded for {hours:.0f} hours"
                if success
                else f"the CronJob {name} has not succeeded in the {hours:.0f} hours since"
                " it was created"
            ) + ": see its Jobs and their logs"
    return problems


def check_export_pod(kube: Kubernetes, config: dict) -> Problems:
    """The export pod of the off-site pull, still running after its window: a pull did not
    end. The pod keeps the copy volume mounted, so a copy or stage job on another node cannot
    start."""
    watch = config.get("exportPod")
    if not watch:
        return {}
    pod = get(
        kube,
        f"/api/v1/namespaces/{config['namespace']}/pods/{watch['name']}",
        missing_ok=True,
    )
    if pod is None:
        return {}
    since = datetime.fromisoformat(pod["metadata"]["creationTimestamp"])
    minutes = (time.time() - since.timestamp()) / 60
    if minutes <= watch["maxMinutes"]:
        return {}
    return {
        "export": f"the pod {watch['name']} has run for {minutes / 60:.0f} hours, so a pull"
        f" did not end: scale the StatefulSet {watch['statefulSet']} to 0"
    }


CHECKS = {
    "nodes": lambda kube, config: check_nodes(kube),
    "federations": check_federations,
    "remote clusters": check_remote_clusters,
    "Elasticsearch": check_elasticsearch,
    "CronJobs": check_cronjobs,
    "export pod": check_export_pod,
}


def main() -> int:
    # As PID 1 the container gets no default SIGTERM handling.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    settings = json.loads(CONFIG_FILE.read_text())
    config = settings["platformHealth"]
    now = time.time()
    try:
        kube = Kubernetes()
        state = load_state(kube, config)
    except (CheckError, KubernetesError, OSError, ValueError, KeyError) as error:
        # Without the API, or without the state, nothing can be remembered: report only.
        print(f"PROBLEM: the platform health job failed: {error}", file=sys.stderr)
        return 1
    problems: Problems = {}
    for name, check in CHECKS.items():
        # One failing check, for example a name that the RBAC does not cover, does not hide
        # the results of the others.
        try:
            problems |= check(kube, config)
        except (CheckError, KubernetesError, KeyError, ValueError) as error:
            problems[f"check:{name}"] = f"the {name} check failed: {error}"

    first_seen = {key: state.get("firstSeen", {}).get(key, now) for key in problems}
    grace = config["graceMinutes"] * 60
    reported = {
        key: text for key, text in problems.items() if now - first_seen[key] >= grace
    }
    for key in sorted(problems):
        mark = "PROBLEM" if key in reported else "waiting"
        print(
            f"{mark}: {problems[key]}",
            file=sys.stderr if key in reported else sys.stdout,
        )

    keys = sorted(reported)
    base = {**state, "firstSeen": first_seen}
    header = teams.plan(state, keys, now)
    url = teams.webhook() if config.get("teams") else ""
    if not (header and url):
        # Nothing to send: keep the first-seen times. A pending message for these problems
        # was delivered before.
        try:
            save_state(kube, config, teams.settled(base) if header is None else base)
        except (CheckError, KubernetesError) as error:
            print(f"PROBLEM: {error}", file=sys.stderr)
            return 1
    else:
        # Saved as pending before sending, confirmed after; until then it is sent again at the
        # next runs (teams.plan).
        try:
            save_state(kube, config, teams.with_pending(base, keys, now))
        except (CheckError, KubernetesError) as error:
            print(f"PROBLEM: {error}; nothing sent", file=sys.stderr)
            return 1
        title = f"Platform health ({config['source']})"
        try:
            teams.post(url, teams.text(title, header, reported))
            print("Sent to Teams")
            try:
                save_state(kube, config, teams.with_sent(base, keys, now))
            except (CheckError, KubernetesError) as error:
                print(
                    f"Cannot confirm the message, sent again at the next run: {error}"
                )
        except (urllib.error.URLError, OSError) as error:
            print(
                f"Cannot send to Teams, sent at the next run: {error}", file=sys.stderr
            )
    if reported:
        return 1
    print("Platform health: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
