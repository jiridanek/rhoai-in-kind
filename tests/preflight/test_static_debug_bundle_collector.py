"""Static preflight check S3: components/logs.py api-resources parsing and Secret exclusion.

The cluster-logs artifact must include shortname-less resources - notably every
admissionregistration.k8s.io kind (webhook configurations and Mutating/ValidatingAdmissionPolicies),
whose absence blocked the PR #138 diagnosis of Kyverno 1.20's enforcement path - while never
collecting Secret objects into this public repository's CI artifacts.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# Synthetic `kubectl api-resources --no-headers -o wide` output: rows WITH a shortname, rows
# WITHOUT one (blank cell collapsed by any whitespace split), and a Secret row that must be
# excluded from collection.
API_RESOURCES_WIDE = """
pods                           po          v1                                   true   Pod        [create delete get list patch update watch]
secrets                                    v1                                   true   Secret     [create delete get list patch update watch]
podtemplates                               v1                                   true   PodTemplate [create delete get list patch update watch]
deployments                    deploy      apps/v1                              true   Deployment [create delete get list patch update watch]
mutatingwebhookconfigurations              admissionregistration.k8s.io/v1      false  MutatingWebhookConfiguration [create get list patch update]
mutatingadmissionpolicies                  admissionregistration.k8s.io/v1alpha1 false MutatingAdmissionPolicy [create get list patch update]
"""


def _load_logs_module(repo_root: Path):
    path = repo_root / "components" / "logs.py"
    spec = importlib.util.spec_from_file_location("rhoai_debug_bundle_logs", path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.static
def test_discover_api_resources_parses_shortname_less_rows_and_excludes_secrets(
    repo_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3: the NAMESPACED-anchored parse must keep shortname-less rows without collecting Secrets.

    Downstream consumers: the PR #138 cluster-logs artifact could not show whether Kyverno 1.20
    enforces MutatingPolicies through its own webhook or a generated native
    MutatingAdmissionPolicy, because the shifted-column parse silently dropped every
    shortname-less resource - all admissionregistration.k8s.io kinds included. Fixing the
    alignment also re-admits `secrets` (no shortname either), which must stay excluded: CI
    artifacts of this public repository must never contain credential material.
    """
    logs = _load_logs_module(repo_root)

    def fake_run_kubectl(command_args: list[str], **kwargs) -> str:
        assert command_args[0] == "api-resources", command_args
        return API_RESOURCES_WIDE

    monkeypatch.setattr(logs, "run_kubectl_command", fake_run_kubectl)
    cluster_scoped, namespaced = logs.discover_api_resources()

    scope_by_name = {}
    for resource in cluster_scoped:
        scope_by_name[resource.kind] = ("cluster", resource.api_version)
    for resource in namespaced:
        scope_by_name[resource.kind] = ("namespaced", resource.api_version)

    # Rows with a shortname keep parsing exactly as before.
    assert scope_by_name["pods"] == ("namespaced", "v1")
    assert scope_by_name["deployments"] == ("namespaced", "apps/v1")
    # Shortname-less rows (previously dropped wholesale) now parse with the right API version
    # and scope - this is what makes the admissionregistration state collectible.
    assert scope_by_name["podtemplates"] == ("namespaced", "v1")
    assert scope_by_name["mutatingwebhookconfigurations"] == ("cluster", "admissionregistration.k8s.io/v1")
    assert scope_by_name["mutatingadmissionpolicies"] == ("cluster", "admissionregistration.k8s.io/v1alpha1")
    # Secret payloads must never land in the public CI artifact.
    assert "secrets" not in scope_by_name
