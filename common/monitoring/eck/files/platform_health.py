"""Check that the nodes and the federations of the platform are up, and send changes to Teams.

Runs as the CronJob <release>-platform-health (templates/platform-health.yaml), every few
minutes. It reads the Kubernetes API only, with the ClusterRole of
base/mip-infrastructure/rbac/eck-platform-health-rbac.yaml. Elasticsearch is not needed, so it
also alerts when Elasticsearch is down.

Problems:
- node:<name>: a node of the cluster is not Ready.
- federation:<namespace>: no endpoint of the controller Service of a federation (a namespace
  with the label federationLabel) is ready. The readiness probe of the controller is
  /healthcheck, which fails when the controller cannot reach its workers, local or remote.
- remote:<cluster>: a remote cluster that joined Submariner (an Endpoint object of another
  cluster) has no connected tunnel at the active gateway: the remote node of a hybrid
  federation is down, or cannot be reached. Skipped where Submariner is not installed.
- elasticsearch: the health that ECK reports for the Elasticsearch resource is red or unknown.
  The lifecycle job keeps its Teams state in Elasticsearch, so it cannot report this itself.

A problem is reported when it has lasted graceMinutes. The state, when each problem was first
seen and which problems were sent to Teams, is in the ConfigMap <release>-platform-health-state.
With Teams configured, a message goes out when the set of reported problems changes, once a day
while it lasts, and once when it is resolved (teams.py). The job fails while problems are
reported.
"""

import json
import signal
import sys
import time
import urllib.error
import urllib.parse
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


def main() -> int:
    # As PID 1 the container gets no default SIGTERM handling.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    settings = json.loads(CONFIG_FILE.read_text())
    config = settings["platformHealth"]
    now = time.time()
    try:
        kube = Kubernetes()
        state = load_state(kube, config)
        problems = (
            check_nodes(kube)
            | check_federations(kube, config)
            | check_remote_clusters(kube, config)
            | check_elasticsearch(kube, config)
        )
    except (CheckError, KubernetesError, OSError, ValueError, KeyError) as error:
        # Without the API nothing can be checked or remembered: report only, every run.
        print(f"PROBLEM: the platform health job failed: {error}", file=sys.stderr)
        return 1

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
    new_state = {
        "firstSeen": first_seen,
        "sent": state.get("sent", []),
        "sentAt": state.get("sentAt", 0),
    }
    header = teams.decide(state.get("sent", []), state.get("sentAt", 0), keys, now)
    url = teams.webhook() if config.get("teams") else ""
    if header and url:
        title = f"Platform health ({config['source']})"
        try:
            teams.post(url, teams.text(title, header, reported))
            print("Sent to Teams")
            new_state.update(sent=keys, sentAt=now)
        except (urllib.error.URLError, OSError) as error:
            # The state keeps the last message sent: the next run sends again.
            print(f"Cannot send to Teams: {error}", file=sys.stderr)
    try:
        save_state(kube, config, new_state)
    except (CheckError, KubernetesError) as error:
        print(f"PROBLEM: {error}", file=sys.stderr)
        return 1
    if reported:
        return 1
    print("Platform health: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
