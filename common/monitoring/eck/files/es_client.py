"""Small Elasticsearch client for the lifecycle and snapshot copy jobs. Standard library only.

The settings come from config.json in the ConfigMap <release>-lifecycle. The password of the
lifecycle user and the CA of the HTTP certificate are mounted as files.

The read-only lease of the copy job is here too, as both jobs read it: the copy job sets it,
and the lifecycle job ends one that the copy job left behind.
"""

import base64
import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

CONFIG_FILE = Path("/etc/lifecycle/config.json")
PASSWORD_FILE = Path("/etc/es-user/password")
CA_FILE = Path("/etc/es-ca/ca.crt")
TIMEOUT_SECONDS = 30

# Indices of the small state documents of the jobs, one per writer: the last Teams message of
# the lifecycle job (lifecycle.py), and the last successful copy, written by the sidecar of the
# copy job (snapshot_view.py). Neither user can write the index of the other.
STATE_INDEX = "eck-lifecycle-state"
COPY_STATE_INDEX = "eck-snapshot-copy-state"

# Repository settings of the lease: until when the copy job may keep the repository
# read-only, and which Job holds it (its uid).
LEASE_UNTIL = "eck_copy_lease_until"
LEASE_HOLDER = "eck_copy_lease_holder"


def load_config() -> dict:
    return json.loads(CONFIG_FILE.read_text())


def tls_context(cafile: Path, strict: bool = True) -> ssl.SSLContext:
    """Checks the chain and the host name. strict=False drops only the extra RFC 5280 checks
    of Python 3.13 (VERIFY_X509_STRICT), which some cluster CAs do not pass."""
    context = ssl.create_default_context(cafile=str(cafile))
    if not strict:
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


class ElasticsearchError(Exception):
    def __init__(self, method: str, path: str, status: int, answer: str):
        super().__init__(f"{method} /{path} answered {status}: {answer[:500]}")
        self.status = status
        self.answer = answer


class Elasticsearch:
    def __init__(self, config: dict, user: str | None = None):
        """user: the user whose password is mounted; config["user"] if not given."""
        self.url = config["url"]
        password = PASSWORD_FILE.read_text().strip()
        credentials = f"{user or config['user']}:{password}".encode()
        self.auth = "Basic " + base64.b64encode(credentials).decode()
        self.context = tls_context(CA_FILE)

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        timeout: float = TIMEOUT_SECONDS,
    ) -> dict | list | None:
        """Send a request. Returns the JSON answer, or None for 404 on a GET."""
        request = urllib.request.Request(
            f"{self.url}/{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={"Content-Type": "application/json", "Authorization": self.auth},
        )
        try:
            with urllib.request.urlopen(
                request, context=self.context, timeout=timeout
            ) as answer:
                text = answer.read().decode()
        except urllib.error.HTTPError as error:
            if method == "GET" and error.code == 404:
                return None
            raise ElasticsearchError(
                method, path, error.code, error.read().decode(errors="replace")
            ) from None
        return json.loads(text) if text else {}


def get_state(es: Elasticsearch, name: str, index: str = STATE_INDEX) -> dict:
    """A state document, {} if there is none yet."""
    answer = es.request("GET", f"{index}/_doc/{name}")
    return (answer or {}).get("_source", {})


def put_state(
    es: Elasticsearch,
    name: str,
    document: dict,
    index: str = STATE_INDEX,
    timeout: float = TIMEOUT_SECONDS,
) -> None:
    if es.request("GET", index, timeout=timeout) is None:
        settings = {"index": {"number_of_shards": 1, "auto_expand_replicas": "0-1"}}
        try:
            es.request("PUT", index, {"settings": settings}, timeout=timeout)
        except ElasticsearchError as error:
            # Created meanwhile by another run.
            if error.status != 400 or "already_exists" not in error.answer:
                raise
    es.request("PUT", f"{index}/_doc/{name}", document, timeout=timeout)


@dataclass(frozen=True)
class Lease:
    readonly: bool
    holder: str | None
    until: datetime | None


def read_lease(settings: dict) -> Lease:
    """The lease in repository settings. An unreadable end time counts as none."""
    try:
        until = datetime.fromisoformat(settings[LEASE_UNTIL])
    except (KeyError, TypeError, ValueError):
        until = None
    if until is not None and until.tzinfo is None:
        until = None
    return Lease(settings.get("readonly") == "true", settings.get(LEASE_HOLDER), until)


def with_lease(settings: dict, holder: str, until: datetime) -> dict:
    return {
        **settings,
        "readonly": True,
        LEASE_UNTIL: until.isoformat(timespec="seconds"),
        LEASE_HOLDER: holder,
    }


def without_lease(settings: dict) -> dict:
    return {
        key: value
        for key, value in settings.items()
        if key not in ("readonly", LEASE_UNTIL, LEASE_HOLDER)
    }


def normalize(value):
    """Elasticsearch answers repository settings as strings: compare in that form."""
    if isinstance(value, dict):
        return {key: normalize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize(item) for item in value]
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def same(actual, desired, defaults: frozenset[str] = frozenset()) -> bool:
    """True when actual equals desired. A field that only actual has counts only when its name
    is in defaults: fields that Elasticsearch adds itself. Any other extra field, such as an
    added ILM phase or action, is a difference."""
    actual, desired = normalize(actual), normalize(desired)
    if isinstance(desired, dict):
        return (
            isinstance(actual, dict)
            and set(actual) - set(desired) <= defaults
            and all(
                key in actual and same(actual[key], value, defaults)
                for key, value in desired.items()
            )
        )
    return actual == desired
