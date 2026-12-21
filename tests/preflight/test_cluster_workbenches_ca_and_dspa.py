"""Live-cluster preflight checks for Workbenches, CA propagation, and DSPA (C4-C8).

These checks drive the deployed rhoai-in-kind Kind cluster end-to-end: Kyverno policy
readiness and the UPDATE-survival regression (#95), the CA/service-CA plumbing every
workload depends on (#89), in-pod DNS/TLS/QoS behaviour, MinIO S3 over verified TLS,
ImageStreams with populated status, the odh-notebook-controller mutating webhook and a
real zero-pull Notebook, and DSPO/DSPA reconciliation. Downstream consumers:

* ods-ci (Robot/Selenium): LoginPage.robot, culler.robot, workbench events tests
* opendatahub-tests (pytest): tests/workbenches/, conftest.py
* odh-dashboard (backend + Cypress): workbench spawner, testWorkbenchStatus.cy.ts:113,
  testWorkbenchControlSuite.cy.ts
* odh-notebook-controller: mutating webhook, oauth-proxy sidecar, Elyra ds-pipeline-config
* DSPO (data-science-pipelines-operator): DSPA reconciliation against MinIO
"""

from __future__ import annotations

import base64
import json
import secrets
import time
from typing import TYPE_CHECKING

import boto3
import httpx2
import pytest
from cryptography import x509

if TYPE_CHECKING:
    from ._kube import KubeClient

EXPECTED_MUTATING_POLICIES = (
    "openshift-like-volume-mounts",
    "propagate-ca-injection-label",
    "remove-cpu-memory-requests",
    "update-route-host-for-notebook",
    "update-route-host-for-pipeline",
    "mutate-imagestream-add-simplified-status",
    "force-dspa-pipelinestore-database",
)
EXPECTED_GENERATING_POLICIES = (
    "sync-ca-configmap",
    "openshift-like-sa-cm",
    "generate-tlsroute-for-notebook",
    "generate-backendtls-for-service",
    "generate-httproute-for-pipeline",
)

SERVICE_ACCOUNT_MOUNT_PATH = "/var/run/secrets/kubernetes.io/serviceaccount"
EXPECTED_SSL_CERT_FILE = SERVICE_ACCOUNT_MOUNT_PATH + "/combined-ca-bundle.crt"

# The api-extension image (FROM fedora) is already loaded into the kind node by
# components/deploy.py, so this probe pulls 0 bytes (imagePullPolicy: IfNotPresent).
# oauth-server.127.0.0.1.sslip.io rides the TLS Passthrough listener down to the pod's
# self-signed CN=localhost certificate (components/oauth-server/tls.go), so that one
# curl cannot be CA-verified - same reason ods-ci's Chrome uses
# --ignore-certificate-errors. The minio.apps curl below is the strictly verified half.
TLS_PROBE_COMMAND = (
    'test -s "$SSL_CERT_FILE"'
    + " && curl --fail --silent --show-error https://minio.apps.127.0.0.1.sslip.io/minio/health/live"
    + " && curl --insecure --fail --silent --show-error"
    + " https://oauth-server.127.0.0.1.sslip.io/auth >/dev/null"
)


def _fetch_or_none(kube: KubeClient, path: str) -> dict | None:
    """GET a document, returning None on 404 instead of raising."""
    document = kube.get_json(path, expected_status=(200, 404))
    if document.get("kind") == "Status":
        return None
    return document


def _config_map_value(kube: KubeClient, namespace: str, name: str, key: str) -> str | None:
    config_map = _fetch_or_none(kube, "/api/v1/namespaces/" + namespace + "/configmaps/" + name)
    if config_map is None:
        return None
    return (config_map.get("data") or {}).get(key) or None


@pytest.mark.cluster
@pytest.mark.level1
def test_kyverno_policies_ready_and_gateway_programmed(kube: KubeClient) -> None:
    """Every Kyverno policy must be ready and the Gateway Programmed.

    Downstream: all route/CA mutations this whole suite (and every ods-ci /
    odh-dashboard Cypress run) depends on are produced by these policies. History:
    the CEL-based MutatingPolicy/GeneratingPolicy types report readiness as a boolean
    at .status.conditionStatus.ready, NOT as a Ready entry in .status.conditions[] -
    deploy.py:348-355 had to switch to --for=jsonpath because --for=condition=Ready
    silently never matched. Issues #95/#96: applying these policies before their CRDs
    existed (or with a stale background-controller RESTMapper) left them failing
    forever, so readiness must be pinned explicitly.
    """
    for endpoint, expected_names in (
        ("/apis/policies.kyverno.io/v1/mutatingpolicies", EXPECTED_MUTATING_POLICIES),
        ("/apis/policies.kyverno.io/v1/generatingpolicies", EXPECTED_GENERATING_POLICIES),
    ):
        listing = kube.get_json(endpoint)
        by_name = {policy["metadata"]["name"]: policy for policy in listing["items"]}
        for policy_name in expected_names:
            assert policy_name in by_name, endpoint + " is missing policy " + policy_name
            ready = (by_name[policy_name].get("status") or {}).get("conditionStatus", {}).get("ready")
            assert ready is True, policy_name + " is not ready"
    gateway = kube.get_json("/apis/gateway.networking.k8s.io/v1/namespaces/istio-system/gateways/gateway")
    conditions = (gateway.get("status") or {}).get("conditions") or []
    programmed = [c for c in conditions if c.get("type") == "Programmed"]
    assert programmed and programmed[0]["status"] == "True"


@pytest.mark.cluster
@pytest.mark.level1
def test_namespace_ca_propagation_service_ca_and_update_survival(kube: KubeClient, probe_project: str) -> None:
    """CA propagation into a fresh project, plus the Namespace UPDATE survival regression.

    Downstream: odh-notebook-controller's CreateNotebookCertConfigMap reads the
    odh-trusted-ca-bundle / openshift-service-ca.crt ConfigMaps in the notebook's
    namespace; every workload pod gets SSL_CERT_FILE from openshift-like-volume-mounts
    (#89); the origin-service-ca-operator signs serving certs for annotated Services
    (the notebook oauth-proxy's <notebook>-tls secret depends on this). History: the
    Namespace mutation label is propagate-ca-injection-label (#90), and commit 2a87ea0
    fixed sync-ca-configmap's same CREATE-only regression as #95 where an UPDATE event
    made Kyverno delete the ConfigMap it had just generated.
    """
    namespace = probe_project
    namespace_path = "/api/v1/namespaces/" + namespace
    namespace_document = kube.get_json(namespace_path)
    labels = namespace_document["metadata"].get("labels") or {}
    assert labels.get("rhoai-in-kind.io/inject-openshift-ca") == "true", "#90 label propagation"

    bundle = kube.wait_until(
        "odh-trusted-ca-bundle combined-ca-bundle.crt in " + namespace,
        lambda: _config_map_value(kube, namespace, "odh-trusted-ca-bundle", "combined-ca-bundle.crt"),
        timeout=20.0,
    )
    assert "BEGIN CERTIFICATE" in bundle

    service_ca = kube.wait_until(
        "openshift-service-ca.crt service-ca.crt in " + namespace,
        lambda: _config_map_value(kube, namespace, "openshift-service-ca.crt", "service-ca.crt"),
        timeout=20.0,
    )
    assert "BEGIN CERTIFICATE" in service_ca

    kube.patch_json(
        namespace_path, {"metadata": {"annotations": {"preflight.rhoai-in-kind.io/touch": "1"}}}
    )
    time.sleep(2.5)
    kube.get_json("/api/v1/namespaces/" + namespace + "/configmaps/odh-trusted-ca-bundle")

    kube.post_json(
        "/api/v1/namespaces/" + namespace + "/services",
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": "preflight-ca-svc",
                "namespace": namespace,
                "annotations": {
                    "service.beta.openshift.io/serving-cert-secret-name": "preflight-serving-tls"
                },
            },
            "spec": {
                "ports": [{"name": "https", "port": 8443, "targetPort": 8443}],
                "selector": {"app": "preflight-ca-svc"},
            },
        },
    )

    def serving_secret_data() -> dict | None:
        secret = _fetch_or_none(kube, "/api/v1/namespaces/" + namespace + "/secrets/preflight-serving-tls")
        if secret is None:
            return None
        data = secret.get("data") or {}
        return data if data.get("tls.crt") and data.get("tls.key") else None

    secret_data = kube.wait_until(
        "Secret preflight-serving-tls signed by origin-service-ca-operator", serving_secret_data, timeout=25.0
    )
    serving_cert = x509.load_pem_x509_certificate(base64.b64decode(secret_data["tls.crt"]))
    service_ca_cert = x509.load_pem_x509_certificate(service_ca.encode("ascii"))
    serving_cert.verify_directly_issued_by(service_ca_cert)


@pytest.mark.cluster
@pytest.mark.level1
def test_in_pod_ssl_cert_file_coredns_and_besteffort_qos(kube: KubeClient, probe_project: str) -> None:
    """One zero-pull probe Pod proves DNS, TLS trust, SSL_CERT_FILE and QoS at once.

    Downstream: every ods-ci workbench and DSPO pod depends on this plumbing - the
    CoreDNS template CNAME for *.127.0.0.1.sslip.io (components/11-coredns.yaml), the
    Istio Gateway wildcard cert trusted via SSL_CERT_FILE (issues #89, #68), the single
    deduplicated serviceaccount volumeMount (issue #88: the old patchStrategicMerge
    created duplicate mounts and broke every notebook Pod), and the
    remove-cpu-memory-requests BestEffort QoS trick the small CI node needs.
    """
    namespace = probe_project
    pod_path = "/api/v1/namespaces/" + namespace + "/pods/preflight-tls-probe"
    kube.wait_until(
        "odh-trusted-ca-bundle in " + namespace,
        lambda: _config_map_value(kube, namespace, "odh-trusted-ca-bundle", "combined-ca-bundle.crt"),
        timeout=20.0,
    )
    created = kube.post_json(
        "/api/v1/namespaces/" + namespace + "/pods",
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "preflight-tls-probe", "namespace": namespace},
            "spec": {
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "preflight-tls-probe",
                        "image": "quay.io/jdanek/api-extension:stable-2.x",
                        "imagePullPolicy": "IfNotPresent",
                        "command": ["/bin/sh", "-c", TLS_PROBE_COMMAND],
                        "resources": {"requests": {"cpu": "250m", "memory": "256Mi"}},
                    }
                ],
            },
        },
    )
    try:
        container = created["spec"]["containers"][0]
        env = {entry["name"]: entry.get("value") for entry in container.get("env") or []}
        assert env.get("SSL_CERT_FILE") == EXPECTED_SSL_CERT_FILE, "#89 SSL_CERT_FILE injection"
        mounts = [m for m in container.get("volumeMounts") or [] if m["mountPath"] == SERVICE_ACCOUNT_MOUNT_PATH]
        assert len(mounts) == 1, "#88 serviceaccount volumeMount must stay deduplicated"
        requests = (container.get("resources") or {}).get("requests") or {}
        assert "cpu" not in requests, "remove-cpu-memory-requests must strip the CPU request"

        def probe_finished() -> str | None:
            current = kube.get_json(pod_path)
            phase = (current.get("status") or {}).get("phase")
            if phase == "Failed":
                log_response = kube.request("GET", pod_path + "/log")
                raise AssertionError("TLS probe pod failed. Pod log:\n" + log_response.text)
            return phase if phase == "Succeeded" else None

        kube.wait_until("Pod preflight-tls-probe to succeed", probe_finished, timeout=30.0)
        final_pod = kube.get_json(pod_path)
        assert (final_pod.get("status") or {}).get("qosClass") == "BestEffort"
    finally:
        kube.delete(pod_path)


@pytest.mark.cluster
@pytest.mark.level1
def test_minio_s3_tls_and_buckets(kube: KubeClient, tmp_path) -> None:
    """S3 against MinIO over CA-verified TLS, with the buckets ods-ci expects.

    Downstream: ods-ci's test-variables.yml points every S3 fixture (AWS endpoint,
    fraud-detection data connection) at https://minio.apps.127.0.0.1.sslip.io, and
    components/deploy.py create_buckets() provisions ods-ci-ds-pipelines plus ods-ci-s3
    with the AWS_ACCESS_KEY_ID root credentials. History: issue #89 - DSPO's
    reconciler failed TLS against MinIO until combined-ca-bundle.crt taught it to
    trust the *.apps gateway cert; verify=str(ca_path) keeps that pinned (NEVER
    verify=False here), and issue #109 covers the MinIO image churn.
    """
    config_map = kube.get_json("/api/v1/namespaces/cert-manager/configmaps/odh-trusted-ca-bundle")
    ca_path = tmp_path / "odh-ca-bundle.crt"
    ca_path.write_text(config_map["data"]["odh-ca-bundle.crt"])
    s3 = boto3.client(
        "s3",
        endpoint_url="https://minio.apps.127.0.0.1.sslip.io",
        aws_access_key_id="AWS_ACCESS_KEY_ID",
        aws_secret_access_key="AWS_SECRET_ACCESS_KEY",
        verify=str(ca_path),
    )
    bucket_names = [bucket["Name"] for bucket in s3.list_buckets()["Buckets"]]
    assert "ods-ci-ds-pipelines" in bucket_names
    assert "ods-ci-s3" in bucket_names
    key = "preflight/" + secrets.token_hex(8)
    payload = b"preflight s3 round trip"
    s3.put_object(Bucket="ods-ci-s3", Key=key, Body=payload)
    assert s3.get_object(Bucket="ods-ci-s3", Key=key)["Body"].read() == payload
    s3.delete_object(Bucket="ods-ci-s3", Key=key)


@pytest.mark.cluster
@pytest.mark.level2
def test_cluster_imagestreams_have_populated_status_and_labels(kube: KubeClient) -> None:
    """Workbench ImageStreams must carry a populated .status and notebook labels.

    Downstream: odh-dashboard's image selection reads status.tags[].items
    dockerImageReference (and odh-notebook-controller's webhook resolves container
    images from the same field, see the dry-run test below); opendatahub-tests and
    Cypress list images by the opendatahub.io/notebook-image label. History: there is
    no ImageStream controller on kind, so Kyverno's
    mutate-imagestream-add-simplified-status fabricates the status (issues #52, #111:
    a missing/malformed status crashes the Dashboard and ods-ci image selection).
    cuda-rstudio-rhel9 from red-hat-data-services/notebooks@rhoai-2.25 is a
    BuildConfig-backed ImageStream whose spec tag ("latest") has no `from`, so an
    empty dockerImageReference there is legitimate - only tags with a spec `from.name`
    (and the three streams the Dashboard spawns from) must resolve to a real image.
    """
    required_streams = ("s2i-minimal-notebook", "s2i-generic-data-science-notebook", "code-server-notebook")
    streams = kube.get_json(
        "/apis/image.openshift.io/v1/namespaces/redhat-ods-applications/imagestreams"
    )["items"]
    names = {stream["metadata"]["name"] for stream in streams}
    for required in required_streams:
        assert required in names
    for stream in streams:
        stream_name = stream["metadata"]["name"]
        spec_tags_by_name = {tag["name"]: tag for tag in (stream.get("spec") or {}).get("tags") or []}
        tags = (stream.get("status") or {}).get("tags") or []
        assert tags, stream_name + " has no status.tags"
        for tag in tags:
            items = tag.get("items") or []
            assert items, stream_name + " tag " + str(tag.get("tag")) + " has no items"
            spec_tag = spec_tags_by_name.get(tag.get("tag")) or {}
            spec_from_name = (spec_tag.get("from") or {}).get("name") or ""
            for item in items:
                assert isinstance(item["generation"], int), stream_name + " generation must be int (#52)"
                reference = item.get("dockerImageReference") or ""
                assert "dummy" not in reference, stream_name + " placeholder image reference"
                if stream_name in required_streams or spec_from_name:
                    assert reference, stream_name + " tag " + str(tag.get("tag")) + " unresolved image reference"
        if "notebook" in stream_name:
            labels = stream["metadata"].get("labels") or {}
            assert labels.get("opendatahub.io/notebook-image") == "true", stream_name


@pytest.mark.cluster
@pytest.mark.level3
def test_notebook_webhook_resolves_imagestream_on_server_dry_run(kube: KubeClient, probe_project: str) -> None:
    """The odh-notebook-controller webhook resolves ":tag" images and injects oauth-proxy.

    Downstream: odh-dashboard's frontend sends container.image ":2025.2" (an
    intentionally incomplete string, notebooks.ts) plus the last-image-selection
    annotation and relies on the mutating webhook (kubeflow fork notebook_webhook.go
    SetContainerImageFromRegistry) to fill in the real registry.redhat.io reference
    from the ImageStream status, and to add the oauth-proxy sidecar when
    notebooks.opendatahub.io/inject-oauth is true. History: issues #2 and #48 - the
    webhook resolving against our Kyverno-fabricated ImageStream status is what makes
    Dashboard-created workbenches start at all.
    """
    notebook_body = {
        "apiVersion": "kubeflow.org/v1",
        "kind": "Notebook",
        "metadata": {
            "name": "preflight-nb-dryrun",
            "annotations": {
                "notebooks.opendatahub.io/last-image-selection": "s2i-minimal-notebook:2025.2",
                "notebooks.opendatahub.io/inject-oauth": "true",
            },
        },
        "spec": {
            "template": {
                "spec": {
                    "containers": [{"name": "preflight-nb-dryrun", "image": ":2025.2"}]
                }
            }
        },
    }
    mutated = kube.post_json(
        "/apis/kubeflow.org/v1/namespaces/" + probe_project + "/notebooks",
        notebook_body,
        params={"dryRun": "All"},
    )
    containers = mutated["spec"]["template"]["spec"]["containers"]
    main = [container for container in containers if container["name"] == "preflight-nb-dryrun"]
    assert main, "main container lost by webhook"
    assert (
        main[0]["image"] == "registry.redhat.io/rhoai/odh-workbench-jupyter-minimal-cpu-py312-rhel9:v2.25"
    ), "webhook must resolve the ImageStream tag"
    assert any(container["name"] == "oauth-proxy" for container in containers), "oauth-proxy sidecar missing"


@pytest.mark.cluster
@pytest.mark.level3
def test_live_zero_pull_notebook_oauth_route_and_kubelet_events(kube: KubeClient, probe_project: str) -> None:
    """One live zero-pull Notebook: Route/TLSRoute, oauth-proxy login, kubelet events.

    Downstream: this is the exact shape odh-dashboard spawns and ods-ci/Cypress then
    drive - Route host mutation and TLSRoute generation by Kyverno
    (generate-tlsroute-for-notebook / update-route-host-for-notebook), the injected
    origin-oauth-proxy sidecar reached through Gateway TLS passthrough, and the kubelet
    "Created container" event that odh-dashboard's Cypress testWorkbenchStatus.cy.ts:113
    and testWorkbenchControlSuite.cy.ts parse in the workbench Events log. History:
    issue #95's UPDATE-teardown regression (fixed by listing UPDATE in the policies and
    restarting the background controller, #96) and issue #98's exact event-message
    format - the kind node is pinned to v1.34.11 precisely because v1.35 kubelet drops
    container names from these events.
    """
    namespace = probe_project
    expected_host = "preflight-nb-" + namespace + ".127.0.0.1.sslip.io"
    notebook_collection = "/apis/kubeflow.org/v1/namespaces/" + namespace + "/notebooks"
    notebook_path = notebook_collection + "/preflight-nb"
    route_path = "/apis/route.openshift.io/v1/namespaces/" + namespace + "/routes/preflight-nb"
    tlsroute_path = "/apis/gateway.networking.k8s.io/v1alpha2/namespaces/" + namespace + "/tlsroutes/preflight-nb"
    pod_path = "/api/v1/namespaces/" + namespace + "/pods/preflight-nb-0"
    kube.post_json(
        notebook_collection,
        {
            "apiVersion": "kubeflow.org/v1",
            "kind": "Notebook",
            "metadata": {
                "name": "preflight-nb",
                "annotations": {"notebooks.opendatahub.io/inject-oauth": "true"},
            },
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                # FROM scratch: needs a writable CWD for its self-signed cert.pem/key.pem
                                "name": "preflight-nb",
                                "image": "quay.io/jdanek/oauth-server:stable-2.x",
                                "imagePullPolicy": "IfNotPresent",
                                "workingDir": "/work",
                                "args": ["-address=0.0.0.0:8888"],
                                "ports": [{"name": "http", "containerPort": 8888, "protocol": "TCP"}],
                                "volumeMounts": [{"name": "work", "mountPath": "/work"}],
                            }
                        ],
                        "volumes": [{"name": "work", "emptyDir": {}}],
                    }
                }
            },
        },
    )
    try:

        def route_host_assigned() -> str | None:
            route = _fetch_or_none(kube, route_path)
            if route is None:
                return None
            return (route.get("spec") or {}).get("host") or None

        host = kube.wait_until("Route/preflight-nb host mutation", route_host_assigned, timeout=60.0)
        assert host == expected_host
        kube.wait_until("TLSRoute/preflight-nb generated", lambda: _fetch_or_none(kube, tlsroute_path), timeout=60.0)

        def pod_ready() -> dict | None:
            pod = _fetch_or_none(kube, pod_path)
            if pod is None:
                return None
            status = pod.get("status") or {}
            conditions = status.get("conditions") or []
            if not any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions):
                return None
            statuses = {c["name"]: c.get("ready") for c in status.get("containerStatuses") or []}
            if statuses.get("preflight-nb") and statuses.get("oauth-proxy"):
                return pod
            return None

        kube.wait_until("Pod preflight-nb-0 Ready with oauth-proxy sidecar", pod_ready, timeout=60.0)

        kube.patch_json(
            route_path, {"metadata": {"annotations": {"preflight.rhoai-in-kind.io/touch": "1"}}}
        )
        time.sleep(2.5)
        kube.get_json(tlsroute_path)

        events = kube.get_json(
            "/api/v1/namespaces/" + namespace + "/events",
            params={"fieldSelector": "involvedObject.name=preflight-nb-0"},
        )
        oauth_proxy_created = []
        for event in events["items"]:
            message = event.get("message") or ""
            if event.get("reason") == "Created" and (
                "Created container: oauth-proxy" in message or "Created container oauth-proxy" in message
            ):
                oauth_proxy_created.append(message)
        summary = "; ".join((e.get("reason") or "") + ": " + (e.get("message") or "") for e in events["items"])
        assert oauth_proxy_created, "#98 kubelet oauth-proxy Created event missing; events: " + summary

        notebook_url = "https://" + expected_host
        with httpx2.Client(verify=False, follow_redirects=False) as client:
            start = client.get(notebook_url + "/oauth/start")
            assert start.status_code == 302
            login_url = start.headers["location"]
            assert login_url.startswith("https://oauth-server.127.0.0.1.sslip.io/auth")
            login = client.post(login_url, data={"username": "ldap-user2", "password": "password"})
            assert login.status_code in (302, 307)
            callback_url = login.headers["location"]
            assert callback_url.startswith(notebook_url + "/oauth/callback"), callback_url
            callback = client.get(callback_url)
            assert callback.status_code in (200, 302, 307)
            userinfo = client.get(notebook_url + "/userinfo")
            assert userinfo.status_code == 200, "Gateway passthrough -> TLSRoute -> oauth-proxy -> :8888 broken"
    finally:
        kube.delete(notebook_path)


@pytest.mark.cluster
@pytest.mark.level3
def test_dspo_available_and_dspa_pipelinestore_mutated_on_dry_run(kube: KubeClient, probe_project: str) -> None:
    """DSPO must be Available and force-dspa-pipelinestore-database must mutate dry-runs.

    Downstream: opendatahub-tests' pipelines suites create DSPA CRs via the Dashboard
    ("Create pipeline server"), and Elyra pipeline submission from a workbench only
    works with the MariaDB-backed pipelineStore (RHOAIENG-32942). History: issue #70 -
    DSPO's pinned v2.15.1 community tag predates the upstream kubeflow/pipelines#12189
    fix, so Kyverno's force-dspa-pipelinestore-database MutatingPolicy rewrites
    spec.apiServer.pipelineStore from "kubernetes" to "database" at admission time;
    verifying it on a dry-run DSPA proves the webhook is armed without reconciling.
    """
    deployment = kube.get_json(
        "/apis/apps/v1/namespaces/redhat-ods-applications/deployments/"
        + "data-science-pipelines-operator-controller-manager"
    )
    conditions = (deployment.get("status") or {}).get("conditions") or []
    available = [c for c in conditions if c.get("type") == "Available" and c.get("status") == "True"]
    assert available, "DSPO controller-manager is not Available"

    dspa_body = {
        "apiVersion": "datasciencepipelinesapplications.opendatahub.io/v1alpha1",
        "kind": "DataSciencePipelinesApplication",
        "metadata": {"name": "preflight-dspa-dryrun"},
        "spec": {
            "apiServer": {"pipelineStore": "kubernetes"},
            "objectStorage": {
                "externalStorage": {
                    "host": "minio.apps.127.0.0.1.sslip.io",
                    "bucket": "ods-ci-ds-pipelines",
                    "scheme": "https",
                    "s3CredentialsSecret": {"secretName": "s3", "accessKey": "a", "secretKey": "b"},
                }
            },
        },
    }
    mutated = kube.post_json(
        "/apis/datasciencepipelinesapplications.opendatahub.io/v1alpha1/namespaces/"
        + probe_project
        + "/datasciencepipelinesapplications",
        dspa_body,
        params={"dryRun": "All"},
    )
    assert mutated["spec"]["apiServer"]["pipelineStore"] == "database", "#70 pipelineStore mutation missing"


@pytest.mark.cluster
@pytest.mark.level1
def test_pipeline_route_and_service_policies_survive_update(kube: KubeClient, probe_project: str) -> None:
    """A synthetic DSPA-owned Route+Service survives UPDATE without losing its generated resources.

    Downstream: DSPO re-applies its owned Routes/Services during normal reconciliation
    (UPDATE events); opendatahub-tests' Elyra suites submit pipelines through the
    generated HTTPRoute + DestinationRule. History: this is #95's root cause - with
    synchronize: true and only CREATE in matchConstraints, Kyverno's background
    controller deleted the freshly generated HTTPRoute/DestinationRule on the very
    next UPDATE, leaving the pipelines API server unroutable (kfp.Client() 404s).
    The Service/Route must be owned by a REAL DataSciencePipelinesApplication:
    kube-controller-manager's garbagecollector-controller actively prunes
    ownerReferences entries whose UID does not exist (via an UPDATE on the owning
    object), so a fake UID alongside a solid anchor ConfigMap still gets removed -
    and that very UPDATE makes Kyverno's synchronize: true see has-dspa-owner ==
    false and delete the generated HTTPRoute. The inert stub DSPA
    preflight-dspa-stub (deploy: False on every on-by-default subcomponent - mlmd
    and mlpipelineUI are off by default and spec.mlpipelineUI requires image when
    present - so DSPO deploys zero pods) keeps the ownerReferences entry solid and
    Kyverno's matchCondition
    (.exists(r, r.kind == 'DataSciencePipelinesApplication')) matching.
    """
    namespace = probe_project
    dspa_stub = kube.post_json(
        "/apis/datasciencepipelinesapplications.opendatahub.io/v1alpha1/namespaces/"
        + namespace
        + "/datasciencepipelinesapplications",
        {
            "apiVersion": "datasciencepipelinesapplications.opendatahub.io/v1alpha1",
            "kind": "DataSciencePipelinesApplication",
            "metadata": {"name": "preflight-dspa-stub", "namespace": namespace},
            "spec": {
                "apiServer": {"deploy": False},
                "database": {"mariaDB": {"deploy": False}},
                "persistenceAgent": {"deploy": False},
                "scheduledWorkflow": {"deploy": False},
                "workflowController": {"deploy": False},
                "objectStorage": {
                    "externalStorage": {
                        "host": "minio.apps.127.0.0.1.sslip.io",
                        "bucket": "ods-ci-ds-pipelines",
                        "scheme": "https",
                        "s3CredentialsSecret": {"secretName": "s3", "accessKey": "a", "secretKey": "b"},
                    }
                },
            },
        },
    )
    owner_references = [
        {
            "apiVersion": "datasciencepipelinesapplications.opendatahub.io/v1alpha1",
            "kind": "DataSciencePipelinesApplication",
            "name": "preflight-dspa-stub",
            "uid": dspa_stub["metadata"]["uid"],
        }
    ]
    service_path = "/api/v1/namespaces/" + namespace + "/services/preflight-dspa-svc"
    route_path = "/apis/route.openshift.io/v1/namespaces/" + namespace + "/routes/preflight-dspa-route"
    httproute_path = (
        "/apis/gateway.networking.k8s.io/v1/namespaces/" + namespace + "/httproutes/preflight-dspa-route"
    )
    destinationrule_path = (
        "/apis/networking.istio.io/v1beta1/namespaces/" + namespace + "/destinationrules/preflight-dspa-svc"
    )
    try:
        kube.post_json(
            "/api/v1/namespaces/" + namespace + "/services",
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {
                    "name": "preflight-dspa-svc",
                    "namespace": namespace,
                    "labels": {"app": "ds-pipeline-dspa"},
                    "ownerReferences": owner_references,
                },
                "spec": {
                    "ports": [{"name": "https", "port": 8443, "targetPort": 8443}],
                    "selector": {"app": "ds-pipeline-dspa"},
                },
            },
        )
        kube.post_json(
            "/apis/route.openshift.io/v1/namespaces/" + namespace + "/routes",
            {
                "apiVersion": "route.openshift.io/v1",
                "kind": "Route",
                "metadata": {
                    "name": "preflight-dspa-route",
                    "namespace": namespace,
                    "labels": {"app": "ds-pipeline-dspa"},
                    "ownerReferences": owner_references,
                },
                "spec": {
                    "to": {"kind": "Service", "name": "preflight-dspa-svc", "weight": 100},
                    "port": {"targetPort": 8443},
                    "tls": {"termination": "edge", "insecureEdgeTerminationPolicy": "Redirect"},
                },
            },
        )

        def route_host_assigned() -> str | None:
            route = _fetch_or_none(kube, route_path)
            if route is None:
                return None
            return (route.get("spec") or {}).get("host") or None

        host = kube.wait_until(
            "Route host mutation by update-route-host-for-pipeline", route_host_assigned, timeout=20.0
        )
        assert host == "ds-pipeline-dspa-" + namespace + ".apps.127.0.0.1.sslip.io"
        kube.wait_until("HTTPRoute generated by Kyverno", lambda: _fetch_or_none(kube, httproute_path), timeout=20.0)
        kube.wait_until(
            "DestinationRule generated by Kyverno", lambda: _fetch_or_none(kube, destinationrule_path), timeout=20.0
        )

        touch = {"metadata": {"annotations": {"preflight.rhoai-in-kind.io/touch": "1"}}}
        kube.patch_json(route_path, touch)
        kube.patch_json(service_path, touch)
        time.sleep(2.5)
        kube.get_json(httproute_path)
        kube.get_json(destinationrule_path)
    finally:
        kube.delete(route_path)
        kube.delete(service_path)
        kube.delete(
            "/apis/datasciencepipelinesapplications.opendatahub.io/v1alpha1/namespaces/"
            + namespace
            + "/datasciencepipelinesapplications/preflight-dspa-stub"
        )


@pytest.mark.cluster
@pytest.mark.level3
@pytest.mark.dspa
def test_full_dspa_reconciliation_and_elyra_secret(kube: KubeClient, probe_project: str) -> None:
    """Optional full DSPA reconciliation: APIServerReady, Elyra secret, healthz route.

    Downstream: opendatahub-tests' pipelines suites and ods-ci's Elyra tests need a
    fully reconciled DSPA whose /apis/v2beta1/healthz answers through the generated
    HTTPRoute, plus the odh-notebook-controller Elyra secret (ds-pipeline-config with
    odh_dsp.json) that workbenches mount for pipeline submission. History: issue #66 -
    the Elyra secret is only produced when the Dashboard CR status.url exists (see the
    DSC/DSCI test above) AND a Notebook is reconciled in the namespace
    (ReconcileElyraRuntimeConfigSecret is Notebook-triggered, gated by
    SET_PIPELINE_SECRET=true in the manager Deployment); issue #65 pinned the
    display_name to "Data Science Pipeline". The healthz request goes through the
    DSPO oauth-proxy (our origin-oauth-proxy ENTRYPOINT, with the login flow driven
    below) - its skip-auth-regex ships with literal quotes around
    (^/metrics|^/apis/v1beta1/healthz) in DSPO's deployment template, so healthz is
    only reachable with a session, never anonymously. A v1alpha1-created DSPA
    defaults spec.dspVersion to "v1", which RHOAI 2.25 DSPO rejects with
    reason UnsupportedVersion ("unsupported DSP version v1 detected") - the
    Dashboard creates datasciencepipelinesapplications.opendatahub.io/v1 with
    "dspVersion": "v2", so this test sets it explicitly and fails fast on that
    condition rather than burning the 240s timeout.
    """
    namespace = probe_project
    notebook_collection = "/apis/kubeflow.org/v1/namespaces/" + namespace + "/notebooks"
    notebook_path = notebook_collection + "/preflight-nb-elyra"
    dspa_collection = (
        "/apis/datasciencepipelinesapplications.opendatahub.io/v1alpha1/namespaces/"
        + namespace
        + "/datasciencepipelinesapplications"
    )
    dspa_path = dspa_collection + "/dspa"
    kube.post_json(
        "/api/v1/namespaces/" + namespace + "/secrets",
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "dspa-minio-creds", "namespace": namespace},
            "type": "Opaque",
            "stringData": {
                "AWS_ACCESS_KEY_ID": "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY": "AWS_SECRET_ACCESS_KEY",
            },
        },
    )
    kube.post_json(
        dspa_collection,
        {
            "apiVersion": "datasciencepipelinesapplications.opendatahub.io/v1alpha1",
            "kind": "DataSciencePipelinesApplication",
            "metadata": {"name": "dspa"},
            "spec": {
                "dspVersion": "v2",
                "apiServer": {"pipelineStore": "database"},
                "objectStorage": {
                    "externalStorage": {
                        "host": "minio.apps.127.0.0.1.sslip.io",
                        "bucket": "ods-ci-ds-pipelines",
                        "scheme": "https",
                        "secure": True,
                        "s3CredentialsSecret": {
                            "secretName": "dspa-minio-creds",
                            "accessKey": "AWS_ACCESS_KEY_ID",
                            "secretKey": "AWS_SECRET_ACCESS_KEY",
                        },
                    }
                },
            },
        },
    )
    try:

        def api_server_ready() -> dict | None:
            dspa = _fetch_or_none(kube, dspa_path)
            if dspa is None:
                return None
            conditions = (dspa.get("status") or {}).get("conditions") or []
            unsupported = [c for c in conditions if c.get("reason") == "UnsupportedVersion"]
            if unsupported:
                # Fail fast: RHOAI 2.25 DSPO rejects a v1alpha1-created DSPA whose
                # dspVersion defaulted to "v1" ("unsupported DSP version v1 detected");
                # never burn the 240s timeout on a condition that can only be fixed by
                # recreating the DSPA with spec.dspVersion == "v2" (as the Dashboard's
                # v1 create does).
                raise AssertionError(
                    "DSPA/dspa rejected by DSPO with UnsupportedVersion: "
                    + str([c.get("message") for c in unsupported])
                )
            if any(c.get("type") == "APIServerReady" and c.get("status") == "True" for c in conditions):
                return dspa
            return None

        kube.wait_until("DSPA/dspa APIServerReady", api_server_ready, timeout=240.0)

        # The Elyra secret is reconciled per Notebook (odh-notebook-controller), so a
        # Notebook CR must exist in the namespace; the zero-pull oauth-server image keeps
        # this from pulling anything.
        kube.post_json(
            notebook_collection,
            {
                "apiVersion": "kubeflow.org/v1",
                "kind": "Notebook",
                "metadata": {"name": "preflight-nb-elyra"},
                "spec": {
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "preflight-nb-elyra",
                                    "image": "quay.io/jdanek/oauth-server:stable-2.x",
                                    "imagePullPolicy": "IfNotPresent",
                                    "workingDir": "/work",
                                    "args": ["-address=0.0.0.0:8888"],
                                    "ports": [
                                        {"name": "http", "containerPort": 8888, "protocol": "TCP"}
                                    ],
                                    "volumeMounts": [{"name": "work", "mountPath": "/work"}],
                                }
                            ],
                            "volumes": [{"name": "work", "emptyDir": {}}],
                        }
                    }
                },
            },
        )

        def elyra_secret() -> dict | None:
            secret = _fetch_or_none(kube, "/api/v1/namespaces/" + namespace + "/secrets/ds-pipeline-config")
            if secret is None:
                return None
            return secret if (secret.get("data") or {}).get("odh_dsp.json") else None

        secret = kube.wait_until("Secret ds-pipeline-config (Elyra)", elyra_secret, timeout=240.0)
        odh_dsp = json.loads(base64.b64decode(secret["data"]["odh_dsp.json"]))
        assert odh_dsp["display_name"] == "Data Science Pipeline", "#65 Elyra display_name"

        pipeline_url = "https://ds-pipeline-dspa-" + namespace + ".apps.127.0.0.1.sslip.io"
        with httpx2.Client(verify=False, follow_redirects=False) as client:
            start = client.get(pipeline_url + "/oauth/start")
            assert start.status_code == 302
            login_url = start.headers["location"]
            assert login_url.startswith("https://oauth-server.127.0.0.1.sslip.io/auth")
            login = client.post(login_url, data={"username": "ldap-user2", "password": "password"})
            assert login.status_code in (302, 307)
            callback_url = login.headers["location"]
            assert callback_url.startswith(pipeline_url + "/oauth/callback"), callback_url
            callback = client.get(callback_url)
            assert callback.status_code in (200, 302, 307)
            health = client.get(pipeline_url + "/apis/v2beta1/healthz")
            assert health.status_code == 200, "generated HTTPRoute + DestinationRule must serve healthz"
    finally:
        kube.delete(notebook_path)
        kube.delete(dspa_path)
        kube.delete("/api/v1/namespaces/" + namespace + "/secrets/dspa-minio-creds")
