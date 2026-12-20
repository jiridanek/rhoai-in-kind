"""Static preflight check S3: components/logs.py api-resources parsing, Secret exclusion, artifact filenames.

The cluster-logs artifact must include shortname-less resources - notably every
admissionregistration.k8s.io kind (webhook configurations and Mutating/ValidatingAdmissionPolicies),
whose absence blocked the PR #138 diagnosis of Kyverno 1.20's enforcement path - while never
collecting Secret objects into this public repository's CI artifacts, and while naming every
dump after the already-plural `kubectl api-resources` NAME column (issue #144: podss.yaml).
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


# Synthetic kubectl `get` payloads for collect_kubernetes_resources(). An empty payload (no
# MutatingAdmissionPolicies in the cluster) must write no artifact at all.
NAMESPACE_DEFINITION_YAML = "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: redhat-ods-applications\n"
NAMESPACED_DUMP_BY_KIND = {
    "pods": "apiVersion: v1\nkind: PodList\nitems: []\n",
    "podtemplates": "apiVersion: v1\nkind: PodTemplateList\nitems: []\n",
    "deployments": "apiVersion: apps/v1\nkind: DeploymentList\nitems: []\n",
}
CLUSTER_DUMP_BY_KIND = {
    "mutatingwebhookconfigurations": "apiVersion: admissionregistration.k8s.io/v1\n",
    "mutatingadmissionpolicies": "",
}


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


@pytest.mark.static
def test_collect_kubernetes_resources_namespaced_dumps_use_plural_name_filenames(
    repo_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3: dump filenames must equal the already-plural resource name in both scope branches.

    The namespaced branch used to append an extra "s" to the resource kind, doubling the plural
    of the `kubectl api-resources` NAME column (pods -> podss.yaml, deployments ->
    deploymentss.yaml) while the cluster-scoped branch named files correctly (issue #144,
    observed in the PR #138 cluster-logs artifact). Both branches must name every dump exactly
    after the resource name so the artifacts stay navigable by resource name.
    """
    logs = _load_logs_module(repo_root)

    def fake_run_kubectl(command_args: list[str], **kwargs) -> str:
        if command_args[0] == "api-resources":
            return API_RESOURCES_WIDE
        if command_args[:2] == ["get", "namespaces"]:
            return "redhat-ods-applications"
        if command_args[:2] == ["get", "namespace"]:
            return NAMESPACE_DEFINITION_YAML
        kind = command_args[1]
        dumps = NAMESPACED_DUMP_BY_KIND if "-n" in command_args else CLUSTER_DUMP_BY_KIND
        if kind not in dumps:
            raise ValueError(f"unexpected kubectl invocation: {command_args}")
        return dumps[kind]

    monkeypatch.setattr(logs, "run_kubectl_command", fake_run_kubectl)

    bundle_dir = tmp_path / "ci-debug-bundle"
    logs.collect_kubernetes_resources(output_dir=bundle_dir)

    ns_dir = bundle_dir / "namespaces" / "redhat-ods-applications"
    assert (ns_dir / "redhat-ods-applications.yaml").read_text() == NAMESPACE_DEFINITION_YAML
    # Namespaced dumps are named after the already-plural resource name, never with an extra "s".
    assert (ns_dir / "core" / "pods.yaml").read_text() == NAMESPACED_DUMP_BY_KIND["pods"]
    assert (ns_dir / "core" / "podtemplates.yaml").is_file()
    assert (ns_dir / "apps" / "deployments.yaml").is_file()
    assert not (ns_dir / "core" / "podss.yaml").exists()
    assert not (ns_dir / "apps" / "deploymentss.yaml").exists()
    # The cluster-scoped branch keeps the identical naming scheme.
    cluster_dir = bundle_dir / "cluster-scoped-resources" / "admissionregistration.k8s.io"
    assert (cluster_dir / "mutatingwebhookconfigurations.yaml").is_file()
    assert not (cluster_dir / "mutatingadmissionpolicies.yaml").exists()
