"""Static preflight check S3: components/logs.py pure core - api-resources parsing, Secret exclusion, artifact paths.

The cluster-logs artifact must include shortname-less resources - notably every
admissionregistration.k8s.io kind (webhook configurations and Mutating/ValidatingAdmissionPolicies),
whose absence blocked the PR #138 diagnosis of Kyverno 1.20's enforcement path - while never
collecting Secret objects into this public repository's CI artifacts, and while naming every
dump after the already-plural `kubectl api-resources` NAME column (issue #144: podss.yaml).

components/logs.py splits this into a functional core and an imperative shell: the core
(ApiResource, parse_api_resources, artifact_relpath) is pure data and pure functions - no
subprocesses, no filesystem I/O - so these tests import it directly and exercise it as plain
value-in/value-out units, with no importlib loading tricks and no kubectl fakes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from components.logs import ApiResource, artifact_relpath, parse_api_resources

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


@pytest.mark.static
def test_parse_api_resources_keeps_shortname_less_rows_and_excludes_secrets() -> None:
    """S3: the NAMESPACED-anchored parse must keep shortname-less rows without collecting Secrets.

    Downstream consumers: the PR #138 cluster-logs artifact could not show whether Kyverno 1.20
    enforces MutatingPolicies through its own webhook or a generated native
    MutatingAdmissionPolicy, because the shifted-column parse silently dropped every
    shortname-less resource - all admissionregistration.k8s.io kinds included. Fixing the
    alignment also re-admits `secrets` (no shortname either), which must stay excluded: CI
    artifacts of this public repository must never contain credential material.
    """
    resources = parse_api_resources(API_RESOURCES_WIDE)

    assert resources == [
        ApiResource(name="pods", api_group="core", namespaced=True),
        ApiResource(name="podtemplates", api_group="core", namespaced=True),
        ApiResource(name="deployments", api_group="apps", namespaced=True),
        ApiResource(
            name="mutatingwebhookconfigurations", api_group="admissionregistration.k8s.io", namespaced=False),
        ApiResource(name="mutatingadmissionpolicies", api_group="admissionregistration.k8s.io", namespaced=False),
    ]
    # The Secret row must never re-enter the parsed output: CI artifacts of this public
    # repository must never contain credential material.
    assert all(resource.name != "secrets" for resource in resources)


@pytest.mark.static
def test_artifact_relpath_names_dumps_after_the_plural_resource_name() -> None:
    """S3: dump paths must name every artifact after the already-plural resource NAME.

    The namespaced branch used to append an extra "s" to the resource kind, doubling the plural
    of the `kubectl api-resources` NAME column (pods -> podss.yaml, deployments ->
    deploymentss.yaml) while the cluster-scoped branch named files correctly (issue #144,
    observed in the PR #138 cluster-logs artifact). Both branches must produce
    namespaces/<namespace>/<api_group>/<name>.yaml and cluster-scoped-resources/<api_group>/<name>.yaml
    so the artifacts stay navigable by resource name.
    """
    pods = ApiResource(name="pods", api_group="core", namespaced=True)
    deployments = ApiResource(name="deployments", api_group="apps", namespaced=True)
    webhook_configurations = ApiResource(
        name="mutatingwebhookconfigurations", api_group="admissionregistration.k8s.io", namespaced=False)

    # Namespaced dumps: namespaces/<namespace>/<api_group>/<name>.yaml, never a doubled plural.
    assert artifact_relpath(pods, namespace="redhat-ods-applications") == Path(
        "namespaces/redhat-ods-applications/core/pods.yaml")
    assert artifact_relpath(deployments, namespace="redhat-ods-applications") == Path(
        "namespaces/redhat-ods-applications/apps/deployments.yaml")

    # Cluster-scoped dumps keep the identical naming scheme under cluster-scoped-resources/;
    # a namespace argument is meaningless for them and is ignored.
    cluster_scoped_dump = Path(
        "cluster-scoped-resources/admissionregistration.k8s.io/mutatingwebhookconfigurations.yaml")
    assert artifact_relpath(webhook_configurations) == cluster_scoped_dump
    assert artifact_relpath(webhook_configurations, namespace="redhat-ods-applications") == cluster_scoped_dump


@pytest.mark.static
def test_artifact_relpath_requires_a_namespace_for_namespaced_resources() -> None:
    """S3: a namespaced resource has no defined artifact location without a namespace.

    collect_kubernetes_resources always knows the namespace when it builds namespaced paths, so
    a missing namespace can only be a caller bug - refuse loudly instead of silently emitting a
    broken relative path that would corrupt the bundle layout.
    """
    pods = ApiResource(name="pods", api_group="core", namespaced=True)

    with pytest.raises(ValueError, match="namespace"):
        artifact_relpath(pods)
