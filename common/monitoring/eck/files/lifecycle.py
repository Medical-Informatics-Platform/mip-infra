"""Write the snapshot repository, the snapshot policy and the ILM policies to Elasticsearch.

Runs as the CronJob <release>-lifecycle (templates/lifecycle-cronjob.yaml). The settings come
from config.json in the ConfigMap <release>-lifecycle, rendered from the chart values.

Every request is a PUT of the whole object, so a run also repairs a policy changed by hand.
The order matters: the snapshot policy needs the repository, and the ILM policies name the
snapshot policy.
"""

import base64
import json
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

CONFIG_FILE = Path("/etc/lifecycle/config.json")
PASSWORD_FILE = Path("/etc/es-user/password")
CA_FILE = Path("/etc/es-ca/ca.crt")


def put(url: str, auth: str, context: ssl.SSLContext, body: dict) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        method="PUT",
        headers={"Content-Type": "application/json", "Authorization": auth},
    )
    with urllib.request.urlopen(request, context=context, timeout=120):
        pass


def main() -> int:
    config = json.loads(CONFIG_FILE.read_text())
    password = PASSWORD_FILE.read_text().strip()
    auth = "Basic " + base64.b64encode(f"elastic:{password}".encode()).decode()
    context = ssl.create_default_context(cafile=str(CA_FILE))

    requests = [
        (f"_snapshot/{config['repository']['name']}", config["repository"]["body"]),
        (f"_slm/policy/{config['snapshotPolicy']['name']}", config["snapshotPolicy"]["body"]),
    ]
    for name in config["ilmPolicies"]["names"]:
        requests.append((f"_ilm/policy/{name}", config["ilmPolicies"]["body"]))

    for path, body in requests:
        try:
            put(f"{config['url']}/{path}", auth, context, body)
        except urllib.error.HTTPError as error:
            answer = error.read().decode(errors="replace")[:500]
            print(f"FAIL: PUT /{path} answered {error.code}: {answer}", file=sys.stderr)
            return 1
        except urllib.error.URLError as error:
            print(f"FAIL: PUT /{path}: {error.reason}", file=sys.stderr)
            return 1
        print(f"OK: PUT /{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
