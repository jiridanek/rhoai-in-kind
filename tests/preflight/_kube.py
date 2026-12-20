"""Persistent HTTP Kubernetes API client for the preflight suite.

Built directly on a long-lived `httpx2.Client` (two of them, in fact) so preflight checks
do not pay `kubectl` subprocess startup cost on every request, and so we can hold a
ServiceAccount-token-authenticated connection that is NOT shadowed by Kind's
`system:masters` admin client certificate.

Kubeconfig resolution is deliberately paranoid: the requested context must be named
explicitly, must start with `kind-`, and must point at a loopback server, unless the
caller opts in via `allow_non_kind=True`. Developer workstation kubeconfigs routinely
contain dozens of live production OpenShift contexts (see
https://github.com/jiridanek/rhoai-in-kind/issues/62) and we must never talk to them by
accident - not even through a `current-context` fallback.
"""

from __future__ import annotations

import base64
import os
import ssl
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx2
import yaml

ISSUE_62_URL = "https://github.com/jiridanek/rhoai-in-kind/issues/62"
LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


class ContextSafetyError(RuntimeError):
    """Raised when a kubeconfig context would point preflight checks at a non-Kind cluster.

    See https://github.com/jiridanek/rhoai-in-kind/issues/62: developer workstation
    kubeconfigs contain live production OpenShift contexts that we must never touch.
    """


@dataclass(frozen=True)
class KubeConfigResolved:
    """Everything needed to build authenticated HTTP clients for one kubeconfig context."""

    context_name: str
    server_url: str
    ca_pem: bytes | None
    client_cert_pem: bytes | None
    client_key_pem: bytes | None
    bearer_token: str | None
    insecure_skip_tls_verify: bool = False


def _kubeconfig_candidate_paths(kubeconfig_path: str | None) -> list[str]:
    if kubeconfig_path:
        return [kubeconfig_path]
    env_kubeconfig = os.environ.get("KUBECONFIG")
    if env_kubeconfig:
        # KUBECONFIG may list several files separated by os.pathsep; kubectl merges them
        # first-wins, and so do we (per-section below).
        return [path for path in env_kubeconfig.split(os.pathsep) if path]
    return [str(Path.home() / ".kube" / "config")]


def _absolutize_paths(section: Mapping[str, Any], base_dir: Path, keys: tuple[str, ...]) -> dict[str, Any]:
    """Rewrite relative kubeconfig file-path fields to absolute against `base_dir`."""
    absolutized = dict(section)
    for key in keys:
        value = section.get(key)
        if value and not Path(value).expanduser().is_absolute():
            absolutized[key] = str(base_dir / value)
    return absolutized


def _merge_kubeconfig_files(kubeconfig_path: str | None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Merge kubeconfig files like kubectl: per-section dicts keyed by name, first entry wins."""
    contexts: dict[str, Any] = {}
    clusters: dict[str, Any] = {}
    users: dict[str, Any] = {}
    found_any = False
    for candidate in _kubeconfig_candidate_paths(kubeconfig_path):
        path = Path(candidate).expanduser()
        if not path.is_file():
            continue
        found_any = True
        base_dir = path.absolute().parent
        config = yaml.safe_load(path.read_text()) or {}
        for entry in config.get("contexts") or []:
            name = entry.get("name")
            if name and name not in contexts:
                contexts[name] = entry.get("context") or {}
        for entry in config.get("clusters") or []:
            name = entry.get("name")
            if name and name not in clusters:
                clusters[name] = _absolutize_paths(entry.get("cluster") or {}, base_dir, ("certificate-authority",))
        for entry in config.get("users") or []:
            name = entry.get("name")
            if name and name not in users:
                users[name] = _absolutize_paths(
                    entry.get("user") or {}, base_dir, ("client-certificate", "client-key", "tokenFile")
                )
    if not found_any:
        searched = ", ".join(_kubeconfig_candidate_paths(kubeconfig_path))
        raise FileNotFoundError("No kubeconfig file found; searched: " + searched)
    return contexts, clusters, users


def _read_data_or_file(section: Mapping[str, Any], data_key: str, file_key: str) -> bytes | None:
    """Read a `*-data` (base64) kubeconfig field, falling back to the file-path field."""
    if data_key in section:
        return base64.b64decode(section[data_key])
    file_path = section.get(file_key)
    if file_path:
        return Path(file_path).expanduser().read_bytes()
    return None


def resolve_kubeconfig(
    kubeconfig_path: str | None = None,
    context_name: str = "kind-kind",
    *,
    allow_non_kind: bool = False,
) -> KubeConfigResolved:
    """Resolve one kubeconfig context into connection material.

    The context is looked up EXPLICITLY by name; a missing context never falls back to
    `current-context` (issue #62: workstation kubeconfigs may have a production cluster
    as the current context). Unless `allow_non_kind=True`, the context must be named
    `kind-*` and point at a loopback server.
    """
    contexts, clusters, users = _merge_kubeconfig_files(kubeconfig_path)

    context = contexts.get(context_name)
    if context is None:
        raise ContextSafetyError(
            "Kubeconfig context "
            + repr(context_name)
            + " was not found, and falling back to current-context is forbidden: a developer "
            + "workstation kubeconfig's current-context may point at a live production cluster. "
            + "See " + ISSUE_62_URL
        )

    cluster_name = context.get("cluster")
    cluster = clusters.get(cluster_name)
    if cluster is None:
        raise ContextSafetyError(
            "Kubeconfig context " + repr(context_name) + " references missing cluster " + repr(cluster_name)
        )
    server_url = cluster.get("server")
    if not server_url:
        raise ContextSafetyError("Kubeconfig cluster " + repr(cluster_name) + " has no server URL")

    if not allow_non_kind:
        if not context_name.startswith("kind-") or urlparse(server_url).hostname not in LOOPBACK_HOSTNAMES:
            raise ContextSafetyError(
                "Kubeconfig context "
                + repr(context_name)
                + " resolves to "
                + server_url
                + " which is not a safe local Kind cluster (context name must start with 'kind-' and the "
                + "server URL must point at a loopback hostname). Refusing to run preflight checks against "
                + "it. See " + ISSUE_62_URL
            )

    ca_pem = _read_data_or_file(cluster, "certificate-authority-data", "certificate-authority")

    user_section: Mapping[str, Any] = {}
    user_name = context.get("user")
    if user_name is not None:
        user_section = users.get(user_name) or {}
    client_cert_pem = _read_data_or_file(user_section, "client-certificate-data", "client-certificate")
    client_key_pem = _read_data_or_file(user_section, "client-key-data", "client-key")

    bearer_token = user_section.get("token")
    if bearer_token is None:
        token_file = user_section.get("tokenFile")
        if token_file:
            bearer_token = Path(token_file).expanduser().read_text().strip()

    return KubeConfigResolved(
        context_name=context_name,
        server_url=server_url,
        ca_pem=ca_pem,
        client_cert_pem=client_cert_pem,
        client_key_pem=client_key_pem,
        bearer_token=bearer_token,
        insecure_skip_tls_verify=bool(cluster.get("insecure-skip-tls-verify")),
    )


def _load_cert_chain_from_pems(ssl_ctx: ssl.SSLContext, client_cert_pem: bytes, client_key_pem: bytes) -> None:
    """Load a PEM client certificate/key pair into `ssl_ctx` via short-lived 0o600 temp files.

    OpenSSL (`SSL_CTX_use_certificate_chain_file` et al.) only reads cert/key material
    from files, so we spill the PEMs to temp files with 0o600 permissions and unlink them
    immediately after `load_cert_chain()` - OpenSSL reads the files into memory during
    the call, so nothing on disk outlives it.
    """
    cert_fd, cert_path = tempfile.mkstemp(prefix="preflight-client-cert-", suffix=".pem")
    key_fd, key_path = tempfile.mkstemp(prefix="preflight-client-key-", suffix=".pem")
    try:
        for fd, path, data in ((cert_fd, cert_path, client_cert_pem), (key_fd, key_path, client_key_pem)):
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        ssl_ctx.load_cert_chain(cert_path, key_path)
    finally:
        for path in (cert_path, key_path):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


def _build_ssl_context(
    ca_pem: bytes | None,
    client_cert_pem: bytes | None,
    client_key_pem: bytes | None,
    *,
    insecure_skip_tls_verify: bool = False,
) -> ssl.SSLContext:
    """Build a TLS client context: custom CA if given, else system trust, else the insecure opt-out."""
    if ca_pem:
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ssl_ctx.load_verify_locations(cadata=ca_pem.decode("ascii"))
    elif insecure_skip_tls_verify:
        # WHY: `oc login --insecure-skip-tls-verify` dev clusters, reachable here only through
        # --allow-non-kind-context, opt out in the kubeconfig itself; honor that explicit choice.
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
    else:
        ssl_ctx = ssl.create_default_context()
    if client_cert_pem is not None and client_key_pem is not None:
        _load_cert_chain_from_pems(ssl_ctx, client_cert_pem, client_key_pem)
    return ssl_ctx


class KubeClient:
    """Persistent HTTP Kubernetes API client for one kubeconfig context.

    Two `httpx2.Client` instances share the connection pool configuration but differ in
    authentication, on purpose:

    * `admin_http` authenticates with the kubeconfig user's client certificate (Kind's
      `system:masters` admin cert) when present, or a default `Authorization: Bearer`
      header when the context is token-based. Use it for privileged setup/teardown.
    * `bearer_http` loads ONLY the cluster CA into its SSLContext - NO client
      certificate - so that `Authorization: Bearer <sa_token>` requests are
      authenticated by kube-apiserver as that ServiceAccount. If this client also
      presented Kind's `system:masters` client certificate, the apiserver would
      authenticate the request as the admin and silently shadow the very ServiceAccount
      identity under test.
    """

    server_url: str
    context_name: str
    ca_pem: bytes | None
    admin_http: httpx2.Client
    bearer_http: httpx2.Client

    def __init__(self, resolved: KubeConfigResolved, *, timeout: float = 30.0) -> None:
        self.server_url = resolved.server_url
        self.context_name = resolved.context_name
        self.ca_pem = resolved.ca_pem
        request_timeout = httpx2.Timeout(timeout)
        admin_headers: dict[str, str] = {}
        if resolved.bearer_token is not None and resolved.client_cert_pem is None:
            admin_headers["Authorization"] = "Bearer " + resolved.bearer_token
        self.admin_http = httpx2.Client(
            base_url=resolved.server_url,
            verify=_build_ssl_context(
                resolved.ca_pem,
                resolved.client_cert_pem,
                resolved.client_key_pem,
                insecure_skip_tls_verify=resolved.insecure_skip_tls_verify,
            ),
            headers=admin_headers,
            timeout=request_timeout,
        )
        self.bearer_http = httpx2.Client(
            base_url=resolved.server_url,
            verify=_build_ssl_context(
                resolved.ca_pem, None, None, insecure_skip_tls_verify=resolved.insecure_skip_tls_verify
            ),
            timeout=request_timeout,
        )

    def close(self) -> None:
        self.admin_http.close()
        self.bearer_http.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | str | None = None,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        token: str | None = None,
        impersonate_user: str | None = None,
        impersonate_groups: Sequence[str] = (),
    ) -> httpx2.Response:
        """Issue one request; token-based requests go through the client-cert-less client.

        Impersonation headers are sent as repeated `Impersonate-Group` headers (plus one
        `Impersonate-User` header) via an `httpx2.Headers` built from raw tuples, since a
        plain dict cannot carry repeated header names.
        """
        header_items: list[tuple[str, str]] = []
        if impersonate_user is not None:
            header_items.append(("Impersonate-User", impersonate_user))
        for group in impersonate_groups:
            header_items.append(("Impersonate-Group", group))
        if headers:
            header_items.extend(headers.items())
        if token is not None:
            header_items.append(("Authorization", "Bearer " + token))
            client = self.bearer_http
        else:
            client = self.admin_http
        request_headers = httpx2.Headers(header_items) if header_items else None
        return client.request(method, path, json=json, content=content, headers=request_headers, params=params)

    @staticmethod
    def _expected_status(expected_status: int | Sequence[int]) -> tuple[int, ...]:
        if isinstance(expected_status, int):
            return (expected_status,)
        return tuple(expected_status)

    @staticmethod
    def _check_status(response: httpx2.Response, expected: tuple[int, ...], what: str) -> httpx2.Response:
        if response.status_code not in expected:
            raise RuntimeError(
                what + ": unexpected HTTP status " + str(response.status_code)
                + " (expected " + ", ".join(str(code) for code in expected) + "): "
                + response.text[:2000]
            )
        return response

    def get_json(self, path: str, *, expected_status: int | Sequence[int] = 200, **kwargs: Any) -> dict[str, Any]:
        expected = self._expected_status(expected_status)
        response = self.request("GET", path, **kwargs)
        self._check_status(response, expected, "GET " + path)
        return response.json()

    def post_json(
        self, path: str, body: dict[str, Any], *, expected_status: int | Sequence[int] = (200, 201), **kwargs: Any
    ) -> dict[str, Any]:
        expected = self._expected_status(expected_status)
        response = self.request("POST", path, json=body, **kwargs)
        self._check_status(response, expected, "POST " + path)
        return response.json()

    def patch_json(
        self,
        path: str,
        body: Any,
        *,
        content_type: str = "application/merge-patch+json",
        expected_status: int | Sequence[int] = 200,
        **kwargs: Any,
    ) -> dict[str, Any]:
        expected = self._expected_status(expected_status)
        merged_headers: dict[str, str] = dict(kwargs.pop("headers", None) or {})
        merged_headers["Content-Type"] = content_type
        response = self.request("PATCH", path, json=body, headers=merged_headers, **kwargs)
        self._check_status(response, expected, "PATCH " + path)
        return response.json()

    def delete(
        self, path: str, *, expected_status: int | Sequence[int] = (200, 202, 404), **kwargs: Any
    ) -> httpx2.Response:
        expected = self._expected_status(expected_status)
        response = self.request("DELETE", path, **kwargs)
        return self._check_status(response, expected, "DELETE " + path)

    def apply_manifest(
        self, api_path: str, manifest: dict[str, Any], *, dry_run: bool = False, field_manager: str = "preflight"
    ) -> dict[str, Any]:
        """Server-side apply (`application/apply-patch+json`) of one manifest."""
        params: dict[str, str] = {"fieldManager": field_manager, "force": "true"}
        if dry_run:
            params["dryRun"] = "All"
        response = self.request(
            "PATCH", api_path, json=manifest, headers={"Content-Type": "application/apply-patch+json"}, params=params
        )
        self._check_status(response, (200, 201), "APPLY " + api_path)
        return response.json()

    def create_sa_token(self, namespace: str, service_account: str, *, expiration_seconds: int = 3600) -> str:
        """Request a short-lived ServiceAccount token via the TokenRequest API."""
        path = "/api/v1/namespaces/" + namespace + "/serviceaccounts/" + service_account + "/token"
        body: dict[str, Any] = {
            "apiVersion": "authentication.k8s.io/v1",
            "kind": "TokenRequest",
            "spec": {"expirationSeconds": expiration_seconds},
        }
        response = self.request("POST", path, json=body)
        self._check_status(response, (200, 201), "create token for ServiceAccount " + namespace + "/" + service_account)
        token: str = response.json()["status"]["token"]
        return token

    def wait_until[T](
        self,
        description: str,
        predicate: Callable[[], T | None | Literal[False]],
        *,
        timeout: float = 30.0,
        interval: float = 0.5,
    ) -> T:
        """Poll `predicate` until it returns a non-None, non-False value, or time out.

        A `False` return value means "condition not met yet" (distinct from falsy-but-
        valid results like 0 or "", which are returned immediately).
        """
        deadline = time.monotonic() + timeout
        while True:
            result = predicate()
            if result is not None and result is not False:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    "Timed out after " + str(timeout) + "s waiting for: " + description
                )
            time.sleep(interval)
