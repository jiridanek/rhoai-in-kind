"""Pytest fixtures and CLI options for the preflight suite.

The `kube` fixture resolves the Kind context through the paranoid
`resolve_kubeconfig` safety guard (issue #62) and holds a persistent
`KubeClient` for the whole session; `probe_project` provisions an ephemeral
namespace that is always deleted again, whatever the test outcome.
"""

from __future__ import annotations

import json
import os
import pathlib
import secrets
from collections.abc import Iterator
from typing import Any

import pytest

from tests.preflight._kube import KubeClient, resolve_kubeconfig


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("preflight", "rhoai-in-kind preflight checks")
    group.addoption(
        "--kube-context",
        action="store",
        default="kind-kind",
        help="Kubeconfig context to use for cluster preflight checks (default: %(default)s)",
    )
    group.addoption(
        "--kubeconfig",
        action="store",
        default=None,
        help="Path to a kubeconfig file (default: $KUBECONFIG or ~/.kube/config)",
    )
    group.addoption(
        "--allow-non-kind-context",
        action="store_true",
        default=False,
        help="Allow --kube-context to point at a non-Kind / non-loopback cluster (DANGEROUS)",
    )
    group.addoption(
        "--pull-secret",
        action="store",
        default="secrets/rhoai-pull-secret.json",
        help="Path to the Red Hat registry pull secret JSON (default: %(default)s)",
    )
    group.addoption(
        "--nginx-oauth-url",
        action="store",
        default="https://127.0.0.1:8443",
        help="Base URL of the local nginx OAuth facade (default: %(default)s)",
    )


@pytest.fixture(scope="session")
def repo_root() -> pathlib.Path:
    """Repository root, i.e. the directory containing pyproject.toml and components/."""
    root = pathlib.Path(__file__).resolve().parent.parent.parent
    assert (root / "pyproject.toml").is_file(), "repo_root does not contain pyproject.toml: " + str(root)
    assert (root / "components").is_dir(), "repo_root does not contain components/: " + str(root)
    return root


@pytest.fixture(scope="session")
def pull_secret_data(pytestconfig: pytest.Config, repo_root: pathlib.Path) -> dict[str, Any] | None:
    """Red Hat registry pull secret as a dict, or None when unavailable.

    Resolution order: the --pull-secret file, then the REDHAT_REGISTRY_PULL_SECRET
    environment variable. NEVER log or print the returned value anywhere - it is a
    credential.
    """
    pull_secret_arg: str = pytestconfig.getoption("--pull-secret")
    path = pathlib.Path(pull_secret_arg)
    if not path.is_absolute():
        path = repo_root / path
    if path.is_file():
        return json.loads(path.read_text())
    env_secret = os.environ.get("REDHAT_REGISTRY_PULL_SECRET", "").strip()
    if env_secret:
        return json.loads(env_secret)
    return None


@pytest.fixture(scope="session")
def nginx_oauth_url(pytestconfig: pytest.Config) -> str:
    nginx_url: str = pytestconfig.getoption("--nginx-oauth-url")
    return nginx_url


@pytest.fixture(scope="session")
def kube(pytestconfig: pytest.Config) -> Iterator[KubeClient]:
    kubeconfig: str | None = pytestconfig.getoption("--kubeconfig")
    context_name: str = pytestconfig.getoption("--kube-context")
    allow_non_kind: bool = pytestconfig.getoption("--allow-non-kind-context")
    resolved = resolve_kubeconfig(
        kubeconfig_path=kubeconfig,
        context_name=context_name,
        allow_non_kind=allow_non_kind,
    )
    client = KubeClient(resolved)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="session")
def probe_project(kube: KubeClient) -> Iterator[str]:
    """Ephemeral namespace for preflight probes, always deleted on teardown."""
    name = "preflight-probe-" + secrets.token_hex(3)
    kube.post_json(
        "/api/v1/namespaces",
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": name, "labels": {"opendatahub.io/dashboard": "true"}},
        },
    )
    try:
        yield name
    finally:
        kube.delete("/api/v1/namespaces/" + name)
