"""Write the snapshot repository and the lifecycle policies, then check that backups work.

Runs as the CronJob <release>-lifecycle (templates/lifecycle-cronjob.yaml). The settings come
from config.json in the ConfigMap <release>-lifecycle, rendered from the chart values.

1. The snapshot repository, the snapshot policy and the ILM policies are written when they
   are missing or differ from config.json. The order matters: the snapshot policy needs the
   repository, and the ILM policies name the snapshot policy.
2. The snapshot copy job (snapshot_view.py) can leave the repository read-only if it is killed.
   Its lease is in the repository settings: after the lease ends, the repository is made
   writable again.
3. Health checks. Every problem is printed, sent to Teams or Webex when configured, and the job
   fails, so Argo CD shows the CronJob as Degraded.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from es_client import Elasticsearch, ElasticsearchError, load_config, same

NOTIFY_DIR = Path("/etc/notify")
# Fields that Elasticsearch adds itself: to the delete action of an ILM policy, and to a
# repository that holds a snapshot.
ILM_DEFAULTS = frozenset({"delete_searchable_snapshot"})
REPOSITORY_DEFAULTS = frozenset({"uuid"})
ATTEMPTS = 4
RETRY_SECONDS = 30


def ensure_repository(es: Elasticsearch, config: dict, problems: list[str]) -> None:
    name = config["repository"]["name"]
    desired = config["repository"]["body"]
    lease_setting = config["leaseSetting"]
    answer = es.request("GET", f"_snapshot/{name}")
    current = answer.get(name) if answer else None
    if current is not None:
        settings = current.get("settings", {})
        if settings.get("readonly") == "true":
            lease = settings.get(lease_setting)
            if lease is None:
                problems.append(
                    f"the repository {name} is read-only, and not for the copy job"
                )
                return
            now = datetime.now(UTC)
            until = datetime.fromisoformat(lease)
            if until > now + timedelta(minutes=config["copy"]["leaseMinutes"]):
                # Longer than a copy job can run: not set by it. Snapshots would stop.
                problems.append(
                    f"the repository {name} was read-only until {lease}, longer than a copy"
                )
            elif until > now:
                print(
                    f"OK: the repository {name} is read-only for the copy job until {lease}"
                )
                return
            else:
                print(
                    f"The copy job left the repository {name} read-only until {lease}: undo it"
                )
        elif same(current, desired, REPOSITORY_DEFAULTS | {lease_setting}):
            print(f"OK: the repository {name} is up to date")
            return
    es.request("PUT", f"_snapshot/{name}", desired)
    print(f"OK: PUT /_snapshot/{name}")


def ensure_policy(
    es: Elasticsearch,
    path: str,
    name: str,
    desired: dict,
    defaults: frozenset[str] = frozenset(),
) -> None:
    """SLM answers the policy under "policy"; ILM too, and its body is {"policy": {...}}.
    defaults: fields that Elasticsearch adds to the policy itself."""
    answer = es.request("GET", f"{path}/{name}")
    current = answer.get(name, {}).get("policy") if answer else None
    if current is not None and same(current, desired.get("policy", desired), defaults):
        print(f"OK: /{path}/{name} is up to date")
        return
    es.request("PUT", f"{path}/{name}", desired)
    print(f"OK: PUT /{path}/{name}")


def check_health(es: Elasticsearch, config: dict) -> list[str]:
    health = config["health"]
    problems = []
    now_ms = time.time() * 1000

    policy = config["snapshotPolicy"]["name"]
    info = es.request("GET", f"_slm/policy/{policy}")[policy]
    success = info.get("last_success", {}).get("time")
    failure = info.get("last_failure")
    if failure and failure["time"] > (success or 0):
        details = failure.get("details", "")[:300]
        problems.append(
            f"the last snapshot of the policy {policy} failed: {details}"
        )
    # Without any success, count from when the policy was written.
    hours = (now_ms - (success or info["modified_date_millis"])) / 3_600_000
    if hours > health["maxSnapshotAgeHours"]:
        problems.append(
            f"no successful snapshot of the policy {policy} for {hours:.0f} hours"
        )

    indicators = es.request("GET", "_health_report?verbose=false")["indicators"]
    for name in health["indicators"]:
        indicator = indicators.get(name)
        if indicator and indicator["status"] != "green":
            problems.append(
                f"health indicator {name} is {indicator['status']}: {indicator.get('symptom', '')}"
            )

    for node in es.request("GET", "_cat/allocation?format=json&bytes=b"):
        percent = node.get("disk.percent")
        if percent is not None and int(percent) > health["maxDiskPercent"]:
            problems.append(
                f"node {node['node']} uses {percent}% of its disk"
                f" (limit {health['maxDiskPercent']}%)"
            )

    indices = ",".join(health["indices"])
    explain = es.request(
        "GET", f"{indices}/_ilm/explain?only_managed=true&expand_wildcards=all"
    )
    for index, state in sorted(explain["indices"].items()):
        if state.get("step") == "ERROR":
            info = state.get("step_info", {})
            reason = info.get("reason") or info.get("type", "")
            problems.append(
                f"ILM error on {index} in step {state.get('failed_step')}: {reason}"
            )
        elif state.get("action") == "wait_for_snapshot":
            hours = (now_ms - state.get("action_time_millis", now_ms)) / 3_600_000
            if hours > health["maxWaitForSnapshotHours"]:
                problems.append(f"{index} has waited {hours:.0f} hours for a snapshot")
    return problems


def post(url: str, body: dict, headers: dict | None = None) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with urllib.request.urlopen(request, timeout=30):
        pass


def secret(name: str) -> str:
    path = NOTIFY_DIR / name
    return path.read_text().strip() if path.exists() else ""


def notify(config: dict, problems: list[str]) -> None:
    """Send the problems to Teams and Webex, with the credentials of the alert notifier."""
    settings = config.get("notify") or {}
    text = f"Elasticsearch backups ({config['source']}):\n" + "\n".join(
        f"- {problem}" for problem in problems
    )
    if settings.get("teams") and (url := secret("teams-webhook")):
        card = {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard",
            "version": "1.4",
            "body": [{"type": "TextBlock", "text": text, "wrap": True}],
        }
        attachment = {
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": card,
        }
        try:
            post(url, {"type": "message", "attachments": [attachment]})
            print("Sent the problems to Teams")
        except (urllib.error.URLError, OSError) as error:
            print(f"Cannot send to Teams: {error}", file=sys.stderr)
    if settings.get("webex") and (token := secret("webex-token")):
        target = (
            {"roomId": room}
            if (room := secret("webex-room"))
            else {"toPersonEmail": settings.get("webexPersonEmail", "")}
        )
        try:
            post(
                "https://webexapis.com/v1/messages",
                {**target, "markdown": text},
                {"Authorization": f"Bearer {token}"},
            )
            print("Sent the problems to Webex")
        except (urllib.error.URLError, OSError) as error:
            print(f"Cannot send to Webex: {error}", file=sys.stderr)


def run(es: Elasticsearch, config: dict) -> list[str]:
    problems = []
    ensure_repository(es, config, problems)
    ensure_policy(
        es,
        "_slm/policy",
        config["snapshotPolicy"]["name"],
        config["snapshotPolicy"]["body"],
    )
    for name in config["ilmPolicies"]["names"]:
        ensure_policy(
            es, "_ilm/policy", name, config["ilmPolicies"]["body"], ILM_DEFAULTS
        )
    return problems + check_health(es, config)


def main() -> int:
    config = load_config()
    es = Elasticsearch(config)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            problems = run(es, config)
            break
        except (ElasticsearchError, urllib.error.URLError, OSError) as error:
            # 401: a new file-realm user reaches the Elasticsearch nodes within a minute or two.
            temporary = not isinstance(error, ElasticsearchError) or error.status in (
                401,
                502,
                503,
            )
            if not temporary or attempt == ATTEMPTS:
                problems = [f"cannot check Elasticsearch: {error}"]
                break
            print(
                f"Attempt {attempt}: {error}; again in {RETRY_SECONDS} s",
                file=sys.stderr,
            )
            time.sleep(RETRY_SECONDS)
    if problems:
        for problem in problems:
            print(f"PROBLEM: {problem}", file=sys.stderr)
        notify(config, problems)
        return 1
    print("Health: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
