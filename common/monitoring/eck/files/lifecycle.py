"""Write the snapshot repository and the lifecycle policies, then check that backups work.

Runs as the CronJob <release>-lifecycle (templates/lifecycle-cronjob.yaml), every hour. The
settings come from config.json in the ConfigMap <release>-lifecycle, rendered from the chart
values.

1. The snapshot repository, the snapshot policy and the ILM policies are written when they
   are missing or differ from config.json. The order matters: the snapshot policy needs the
   repository, and the ILM policies name the snapshot policy.
2. The copy job (snapshot_view.py) keeps the repository read-only during a copy, under a
   lease in the repository settings. After the lease ends, the repository is made writable.
3. Health checks, also of the copy job: the time of its last success is in the index
   eck-lifecycle-state. Every problem is printed and fails the job. With Teams configured, the
   problems are sent there: when they change, once a day while they last, and once when they
   are resolved. The last message sent is in the index eck-lifecycle-state.
"""

import json
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

from es_client import (
    LEASE_HOLDER,
    LEASE_UNTIL,
    Elasticsearch,
    ElasticsearchError,
    get_state,
    load_config,
    put_state,
    read_lease,
    same,
)

NOTIFY_DIR = Path("/etc/notify")
STATE_ID = "notify"
REMINDER_HOURS = 24
# A lease longer than this, or than the lease of the copy job if that is longer, is not from a
# copy job.
MAX_LEASE_HOURS = 48
# Fields that Elasticsearch adds itself: to the delete action of an ILM policy, and to a
# repository that holds a snapshot.
ILM_DEFAULTS = frozenset({"delete_searchable_snapshot"})
REPOSITORY_DEFAULTS = frozenset({"uuid", LEASE_UNTIL, LEASE_HOLDER})
ATTEMPTS = 4
RETRY_SECONDS = 30
# The CronJob deadline is 600 s: stop retrying in time to report.
BUDGET_SECONDS = 300

# A problem has a stable key, so a message is sent again only when the set of keys changes.
Problems = dict[str, str]


def ensure_repository(es: Elasticsearch, config: dict, problems: Problems) -> None:
    name = config["repository"]["name"]
    desired = config["repository"]["body"]
    answer = es.request("GET", f"_snapshot/{name}")
    current = answer.get(name) if answer else None
    if current is not None:
        lease = read_lease(current.get("settings", {}))
        now = datetime.now(UTC)
        if lease.readonly:
            if lease.until is None:
                problems["repository-read-only"] = (
                    f"the repository {name} is read-only, and not by the copy job"
                )
                return
            lease_minutes = config["copy"]["leaseMinutes"]
            if lease.until > now + timedelta(
                minutes=max(MAX_LEASE_HOURS * 60, lease_minutes)
            ):
                # Longer than any copy job can run: not set by one. Snapshots would stop.
                problems["repository-lease"] = (
                    f"the repository {name} was read-only until {lease.until},"
                    " longer than any copy can run: made writable"
                )
            elif lease.until > now + timedelta(minutes=lease_minutes):
                # Longer than the deadline now, but a copy started with a longer deadline can
                # still run: leave it until the lease is over.
                problems["repository-lease"] = (
                    f"the repository {name} is read-only until {lease.until},"
                    " longer than the copy deadline"
                )
                return
            elif lease.until > now:
                print(
                    f"OK: the repository {name} is read-only for the copy Job"
                    f" {lease.holder} until {lease.until}"
                )
                return
            else:
                print(
                    f"The copy Job {lease.holder} left the repository {name} read-only"
                    f" until {lease.until}: undo it"
                )
        elif same(current, desired, REPOSITORY_DEFAULTS):
            print(f"OK: the repository {name} is up to date")
            return
    try:
        es.request("PUT", f"_snapshot/{name}", desired)
    except ElasticsearchError as error:
        # 409: a snapshot, deletion or restore uses the repository. Try at the next run.
        if error.status != 409:
            raise
        problems["repository-in-use"] = f"cannot write the repository {name}: {error}"
        return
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


def check_health(es: Elasticsearch, config: dict) -> Problems:
    health = config["health"]
    problems: Problems = {}
    now_ms = time.time() * 1000

    policy = config["snapshotPolicy"]["name"]
    info = es.request("GET", f"_slm/policy/{policy}")[policy]
    success = info.get("last_success", {}).get("time")
    failure = info.get("last_failure")
    if failure and failure["time"] > (success or 0):
        details = failure.get("details", "")[:300]
        problems["snapshot-failed"] = (
            f"the last snapshot of the policy {policy} failed: {details}"
        )
    # Without any success, count from when the policy was written.
    hours = (now_ms - (success or info["modified_date_millis"])) / 3_600_000
    if hours > health["maxSnapshotAgeHours"]:
        problems["snapshot-age"] = (
            f"no successful snapshot of the policy {policy} for {hours:.0f} hours"
        )

    if config["copy"].get("enabled"):
        # The sidecar of the copy job writes the time of the last successful copy.
        copied = get_state(es, "copy").get("lastSuccess")
        hours = (now_ms / 1000 - (copied or info["modified_date_millis"] / 1000)) / 3600
        if hours > health["maxCopyAgeHours"]:
            problems["copy-age"] = (
                f"no successful copy of the repository for {hours:.0f} hours"
                if copied
                else f"no successful copy of the repository in the {hours:.0f} hours"
                " since the snapshot policy was written"
            )

    indicators = es.request("GET", "_health_report?verbose=false")["indicators"]
    for name in health["indicators"]:
        indicator = indicators.get(name)
        if indicator and indicator["status"] != "green":
            problems[f"indicator:{name}"] = (
                f"health indicator {name} is {indicator['status']}:"
                f" {indicator.get('symptom', '')}"
            )

    for node in es.request("GET", "_cat/allocation?format=json&bytes=b"):
        percent = node.get("disk.percent")
        if percent is not None and int(percent) > health["maxDiskPercent"]:
            problems[f"disk:{node['node']}"] = (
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
            problems[f"ilm-error:{index}"] = (
                f"ILM error on {index} in step {state.get('failed_step')}: {reason}"
            )
        elif state.get("action") == "wait_for_snapshot":
            hours = (now_ms - state.get("action_time_millis", now_ms)) / 3_600_000
            if hours > health["maxWaitForSnapshotHours"]:
                problems[f"ilm-wait:{index}"] = (
                    f"{index} has waited {hours:.0f} hours for a snapshot"
                )
    return problems


def run(es: Elasticsearch, config: dict) -> Problems:
    problems: Problems = {}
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
    return problems | check_health(es, config)


def load_state(es: Elasticsearch) -> dict:
    return get_state(es, STATE_ID)


def save_state(es: Elasticsearch, state: dict) -> None:
    put_state(es, STATE_ID, state)


def post_to_teams(url: str, text: str) -> None:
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
    request = urllib.request.Request(
        url,
        data=json.dumps({"type": "message", "attachments": [attachment]}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30):
        pass


def notify(es: Elasticsearch, config: dict, problems: Problems) -> None:
    """Send to Teams, with the webhook of the alert notifier, when the problems changed, once
    a day while they last, and once when they are resolved."""
    if not (config.get("notify") or {}).get("teams"):
        return
    path = NOTIFY_DIR / "teams-webhook"
    url = path.read_text().strip() if path.is_file() else ""
    if not url:
        print("No Teams webhook in the Secret of the alert notifier: nothing sent")
        return
    now = time.time()
    try:
        state = load_state(es)
    except Exception as error:
        # Without the last message, send only every unreadHours. The chart sets 6 for the
        # hourly default schedule and 1, every run, for any other schedule.
        print(f"Cannot read the last message sent: {error}", file=sys.stderr)
        hours = config["notify"].get("unreadHours", 1)
        if datetime.now(UTC).hour % hours:
            print(f"Teams: sent only at hours divisible by {hours} (UTC)")
            return
        state = None
    keys = sorted(problems)
    if state is not None and keys == state.get("problems", []):
        if not keys:
            return
        if now - state.get("sentAt", 0) < REMINDER_HOURS * 3600:
            print("Teams: these problems were sent already")
            return
        header = "still"
    elif state is not None and not keys:
        header = "resolved"
    elif not keys:
        return
    else:
        header = "new"
    source = config["source"]
    if header == "resolved":
        text = f"Elasticsearch backups ({source}): all problems are resolved."
    else:
        lines = "\n".join(f"- {problems[key]}" for key in keys)
        prefix = "still " if header == "still" else ""
        text = f"Elasticsearch backups ({source}), {prefix}{len(keys)} problem(s):\n{lines}"
    try:
        post_to_teams(url, text)
    except (urllib.error.URLError, OSError) as error:
        # The state is not saved: the next run sends again.
        print(f"Cannot send to Teams: {error}", file=sys.stderr)
        return
    print("Sent to Teams")
    try:
        save_state(es, {"problems": keys, "sentAt": now})
    except Exception as error:
        print(f"Cannot save the last message sent: {error}", file=sys.stderr)


def check(es: Elasticsearch, config: dict) -> Problems:
    started = time.monotonic()
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return run(es, config)
        except (ElasticsearchError, urllib.error.URLError, OSError) as error:
            # 401: a new file-realm user reaches the Elasticsearch nodes within a minute or two.
            temporary = not isinstance(error, ElasticsearchError) or error.status in (
                401,
                502,
                503,
            )
            late = time.monotonic() - started + RETRY_SECONDS > BUDGET_SECONDS
            if not temporary or attempt == ATTEMPTS or late:
                return {"elasticsearch": f"cannot check Elasticsearch: {error}"}
            print(
                f"Attempt {attempt}: {error}; again in {RETRY_SECONDS} s",
                file=sys.stderr,
            )
            time.sleep(RETRY_SECONDS)
        except Exception as error:
            return {"lifecycle-job": f"the job failed: {type(error).__name__}: {error}"}
    return {}


def main() -> int:
    # As PID 1 the container gets no default SIGTERM handling.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    config = load_config()
    es = Elasticsearch(config)
    problems = check(es, config)
    for key in sorted(problems):
        print(f"PROBLEM: {problems[key]}", file=sys.stderr)
    try:
        notify(es, config, problems)
    except Exception as error:
        print(f"Cannot send the problems: {error}", file=sys.stderr)
    if problems:
        return 1
    print("Health: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
