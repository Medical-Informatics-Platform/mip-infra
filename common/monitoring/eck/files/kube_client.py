"""Small Kubernetes API client for the jobs of the chart, with the ServiceAccount token of the
pod. Standard library only."""

import json
import ssl
import urllib.error
import urllib.request
from pathlib import Path

ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
URL = "https://kubernetes.default.svc"


class KubernetesError(Exception):
    """The API cannot be reached: network, TLS or a broken answer."""


class Kubernetes:
    def __init__(self, account_dir: Path = ACCOUNT_DIR, url: str = URL):
        self.url = url
        self.token = (account_dir / "token").read_text().strip()
        self.namespace = (account_dir / "namespace").read_text().strip()
        self.context = ssl.create_default_context(cafile=str(account_dir / "ca.crt"))
        # Chain and host name are checked. Python 3.13 also checks RFC 5280 details
        # (VERIFY_X509_STRICT) that some cluster CAs do not meet.
        self.context.verify_flags &= ~ssl.VERIFY_X509_STRICT

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        content_type: str = "application/json",
    ) -> tuple[int, dict]:
        """The status and the JSON answer. An HTTP error is a status, not an exception."""
        request = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers={
                "Content-Type": content_type,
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
            raise KubernetesError(
                f"the Kubernetes API cannot be reached: {error}"
            ) from None
