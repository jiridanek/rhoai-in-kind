"""Static unit tests for the `resolve_kubeconfig` safety guard (issue #62).

These run offline (`@pytest.mark.static`) against synthetic kubeconfigs written to
`tmp_path`: they must NEVER touch a real cluster, and the guard they verify is the only
thing standing between the preflight suite and a developer workstation kubeconfig full
of live OpenShift production contexts.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.preflight._kube import (
    ISSUE_62_URL,
    ContextSafetyError,
    KubeConfigResolved,
    resolve_kubeconfig,
)

CA_PEM = b"-----BEGIN CERTIFICATE-----\nnot-a-real-kind-ca\n-----END CERTIFICATE-----\n"
CERT_PEM = b"-----BEGIN CERTIFICATE-----\nnot-a-real-client-cert\n-----END CERTIFICATE-----\n"
KEY_PEM = b"-----BEGIN PRIVATE KEY-----\nnot-a-real-client-key\n-----END PRIVATE KEY-----\n"
TOKEN = "fake-kind-admin-token"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _write_kubeconfig(
    tmp_path: Path,
    *,
    context_name: str,
    server: str,
    current_context: str | None = None,
    user_extra: dict[str, Any] | None = None,
) -> str:
    user: dict[str, Any] = {
        "client-certificate-data": _b64(CERT_PEM),
        "client-key-data": _b64(KEY_PEM),
        "token": TOKEN,
    }
    user.update(user_extra or {})
    cluster: dict[str, Any] = {"server": server, "certificate-authority-data": _b64(CA_PEM)}
    config: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": context_name + "-cluster",
                "cluster": cluster,
            }
        ],
        "users": [{"name": context_name + "-user", "user": user}],
        "contexts": [
            {"name": context_name, "context": {"cluster": context_name + "-cluster", "user": context_name + "-user"}}
        ],
    }
    if current_context is not None:
        config["current-context"] = current_context
    path = tmp_path / "kubeconfig"
    path.write_text(yaml.safe_dump(config))
    return str(path)


def _write_kubeconfig_without_context(tmp_path: Path, *, present_context_name: str, current_context: str) -> str:
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": present_context_name + "-cluster",
                "cluster": {"server": "https://127.0.0.1:6443", "certificate-authority-data": _b64(CA_PEM)},
            }
        ],
        "users": [{"name": present_context_name + "-user", "user": {"token": TOKEN}}],
        "contexts": [
            {
                "name": present_context_name,
                "context": {"cluster": present_context_name + "-cluster", "user": present_context_name + "-user"},
            }
        ],
        "current-context": current_context,
    }
    path = tmp_path / "kubeconfig"
    path.write_text(yaml.safe_dump(config))
    return str(path)


@pytest.mark.static
def test_rejects_non_kind_context_name(tmp_path: Path) -> None:
    kubeconfig = _write_kubeconfig(tmp_path, context_name="production", server="https://127.0.0.1:6443")
    with pytest.raises(ContextSafetyError, match="production") as excinfo:
        resolve_kubeconfig(kubeconfig_path=kubeconfig, context_name="production")
    assert ISSUE_62_URL in str(excinfo.value)


@pytest.mark.static
def test_rejects_kind_context_pointing_at_remote_server(tmp_path: Path) -> None:
    kubeconfig = _write_kubeconfig(
        tmp_path, context_name="kind-kind", server="https://api.prod.openshift.com:6443"
    )
    with pytest.raises(ContextSafetyError, match="api.prod.openshift.com") as excinfo:
        resolve_kubeconfig(kubeconfig_path=kubeconfig, context_name="kind-kind")
    assert ISSUE_62_URL in str(excinfo.value)


@pytest.mark.static
def test_never_falls_back_to_current_context(tmp_path: Path) -> None:
    # current-context is a perfectly safe local Kind context, but the requested
    # "kind-kind" context does not exist: the guard must fail instead of silently
    # targeting whatever current-context happens to point at (issue #62).
    kubeconfig = _write_kubeconfig_without_context(
        tmp_path, present_context_name="kind-other", current_context="kind-other"
    )
    with pytest.raises(ContextSafetyError, match="kind-kind") as excinfo:
        resolve_kubeconfig(kubeconfig_path=kubeconfig, context_name="kind-kind")
    assert ISSUE_62_URL in str(excinfo.value)


@pytest.mark.static
def test_rejects_missing_kind_context_even_when_current_context_is_kind(tmp_path: Path) -> None:
    # current-context claims "kind-kind" but no such context exists: still no fallback.
    kubeconfig = _write_kubeconfig_without_context(
        tmp_path, present_context_name="kind-other", current_context="kind-kind"
    )
    with pytest.raises(ContextSafetyError):
        resolve_kubeconfig(kubeconfig_path=kubeconfig, context_name="kind-kind")


@pytest.mark.static
def test_allow_non_kind_override_accepts_remote_server(tmp_path: Path) -> None:
    kubeconfig = _write_kubeconfig(
        tmp_path, context_name="production", server="https://api.prod.openshift.com:6443"
    )
    resolved = resolve_kubeconfig(
        kubeconfig_path=kubeconfig, context_name="production", allow_non_kind=True
    )
    assert resolved.context_name == "production"
    assert resolved.server_url == "https://api.prod.openshift.com:6443"


@pytest.mark.static
def test_allow_non_kind_override_accepts_kind_context_on_remote_server(tmp_path: Path) -> None:
    kubeconfig = _write_kubeconfig(
        tmp_path, context_name="kind-kind", server="https://api.prod.openshift.com:6443"
    )
    resolved = resolve_kubeconfig(
        kubeconfig_path=kubeconfig, context_name="kind-kind", allow_non_kind=True
    )
    assert resolved.server_url == "https://api.prod.openshift.com:6443"


@pytest.mark.static
@pytest.mark.parametrize("server", ["https://127.0.0.1:6443", "https://127.0.0.1:16443"])
def test_accepts_kind_kind_on_loopback_servers(tmp_path: Path, server: str) -> None:
    kubeconfig = _write_kubeconfig(tmp_path, context_name="kind-kind", server=server)
    resolved = resolve_kubeconfig(kubeconfig_path=kubeconfig, context_name="kind-kind")
    assert isinstance(resolved, KubeConfigResolved)
    assert resolved.context_name == "kind-kind"
    assert resolved.server_url == server
    assert resolved.ca_pem == CA_PEM
    assert resolved.client_cert_pem == CERT_PEM
    assert resolved.client_key_pem == KEY_PEM
    assert resolved.bearer_token == TOKEN


@pytest.mark.static
@pytest.mark.parametrize("server", ["https://localhost:6443", "https://[::1]:6443"])
def test_accepts_other_loopback_hostnames(tmp_path: Path, server: str) -> None:
    kubeconfig = _write_kubeconfig(tmp_path, context_name="kind-kind", server=server)
    resolved = resolve_kubeconfig(kubeconfig_path=kubeconfig, context_name="kind-kind")
    assert resolved.server_url == server


@pytest.mark.static
def test_reads_file_path_based_kubeconfig_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # certificate-authority / client-certificate / client-key / tokenFile given as file
    # paths instead of base64 *-data fields must resolve to the same bytes; like kubectl,
    # relative paths resolve against the kubeconfig's own directory, never the process cwd.
    cfg_dir = tmp_path / "nested"
    cfg_dir.mkdir()
    (cfg_dir / "ca.crt").write_bytes(CA_PEM)
    (cfg_dir / "client.crt").write_bytes(CERT_PEM)
    (cfg_dir / "client.key").write_bytes(KEY_PEM)
    (cfg_dir / "token").write_text(TOKEN + "\n")
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": "kind-kind-cluster",
                "cluster": {"server": "https://127.0.0.1:6443", "certificate-authority": "ca.crt"},
            }
        ],
        "users": [
            {
                "name": "kind-kind-user",
                "user": {
                    "client-certificate": str(cfg_dir / "client.crt"),
                    "client-key": str(cfg_dir / "client.key"),
                    "tokenFile": "token",
                },
            }
        ],
        "contexts": [
            {"name": "kind-kind", "context": {"cluster": "kind-kind-cluster", "user": "kind-kind-user"}}
        ],
        "current-context": "definitely-not-the-requested-context",
    }
    kubeconfig = cfg_dir / "kubeconfig"
    kubeconfig.write_text(yaml.safe_dump(config))
    # The cwd is deliberately NOT the kubeconfig's directory: a cwd-based resolution would
    # look for tmp_path/ca.crt, which does not exist, and fail.
    monkeypatch.chdir(tmp_path)
    resolved = resolve_kubeconfig(kubeconfig_path=str(kubeconfig), context_name="kind-kind")
    assert resolved.ca_pem == CA_PEM
    assert resolved.client_cert_pem == CERT_PEM
    assert resolved.client_key_pem == KEY_PEM
    assert resolved.bearer_token == TOKEN


@pytest.mark.static
def test_merges_multiple_kubeconfig_files_first_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # KUBECONFIG may be a os.pathsep-separated list; like kubectl, entries merge
    # first-wins per name, and a name missing from the first file is supplied by a later
    # one. Contexts absent from every file still raise instead of falling back.
    first = yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [
                {
                    "name": "c1",
                    "cluster": {"server": "https://127.0.0.1:6443", "certificate-authority-data": _b64(CA_PEM)},
                }
            ],
            "users": [{"name": "u1", "user": {"token": TOKEN}}],
            "contexts": [{"name": "kind-first", "context": {"cluster": "c1", "user": "u1"}}],
        }
    )
    second = yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [
                {
                    "name": "c2",
                    "cluster": {"server": "https://127.0.0.1:16443", "certificate-authority-data": _b64(CA_PEM)},
                }
            ],
            "users": [{"name": "u2", "user": {"token": TOKEN}}],
            "contexts": [
                {"name": "kind-kind", "context": {"cluster": "c2", "user": "u2"}},
                {"name": "kind-first", "context": {"cluster": "c2", "user": "u2"}},
            ],
        }
    )
    first_path = tmp_path / "first.yaml"
    second_path = tmp_path / "second.yaml"
    first_path.write_text(first)
    second_path.write_text(second)
    monkeypatch.setenv("KUBECONFIG", str(first_path) + ":" + str(second_path))

    # kind-kind exists only in the second file: found there.
    resolved = resolve_kubeconfig(context_name="kind-kind")
    assert resolved.server_url == "https://127.0.0.1:16443"
    assert resolved.ca_pem == CA_PEM
    assert resolved.bearer_token == TOKEN
    # kind-first exists in both files: the FIRST file's definition wins.
    first_wins = resolve_kubeconfig(context_name="kind-first")
    assert first_wins.server_url == "https://127.0.0.1:6443"
