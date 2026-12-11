"""Small Elasticsearch client for the lifecycle and snapshot copy jobs. Standard library only.

The settings come from config.json in the ConfigMap <release>-lifecycle. The password of the
lifecycle user and the CA of the HTTP certificate are mounted as files.
"""

import base64
import json
import ssl
import urllib.error
import urllib.request
from pathlib import Path

CONFIG_FILE = Path("/etc/lifecycle/config.json")
PASSWORD_FILE = Path("/etc/es-user/password")
CA_FILE = Path("/etc/es-ca/ca.crt")


def load_config() -> dict:
    return json.loads(CONFIG_FILE.read_text())


class ElasticsearchError(Exception):
    def __init__(self, method: str, path: str, status: int, answer: str):
        super().__init__(f"{method} /{path} answered {status}: {answer[:500]}")
        self.status = status
        self.answer = answer


class Elasticsearch:
    def __init__(self, config: dict):
        self.url = config["url"]
        password = PASSWORD_FILE.read_text().strip()
        credentials = f"{config['user']}:{password}".encode()
        self.auth = "Basic " + base64.b64encode(credentials).decode()
        self.context = ssl.create_default_context(cafile=str(CA_FILE))

    def request(self, method: str, path: str, body: dict | None = None) -> dict | None:
        """Send a request. Returns the JSON answer, or None for 404 on a GET."""
        request = urllib.request.Request(
            f"{self.url}/{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={"Content-Type": "application/json", "Authorization": self.auth},
        )
        try:
            with urllib.request.urlopen(
                request, context=self.context, timeout=120
            ) as answer:
                text = answer.read().decode()
        except urllib.error.HTTPError as error:
            if method == "GET" and error.code == 404:
                return None
            raise ElasticsearchError(
                method, path, error.code, error.read().decode(errors="replace")
            ) from None
        return json.loads(text) if text else {}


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
