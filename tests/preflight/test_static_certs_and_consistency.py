"""Static preflight checks S1 and S4: generated CA certificates and cross-file consistency.

S1 calls components/certs.py write_ca_keypair() - the function ca_issuer() installs as the
cluster CA - and proves the resulting CA satisfies the strict-chain validators of every
downstream TLS consumer:
- `odh-dashboard`/Cypress and `ods-ci` reach rhods-dashboard and oauth-server through the
  sslip.io gateway routes (components/06-gateway.yaml),
- DSPO -> MinIO traffic (components/03-kf-pipelines.yaml + components/10-minio/deploy.yaml)
  validates the *.apps.127.0.0.1.sslip.io leaf chain inside the kind cluster.

S4 pins the cross-file invariants that historically drifted between deploy.py, the GitHub
workflows and their local composite actions, the kind cluster config, and the
ods-ci/Cypress/oauth-server user inventories.
"""

from __future__ import annotations

import ast
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from components.certs import write_ca_keypair
from components.config import TEST_USERS

def _read(repo_root: Path, relative: str) -> str:
    return (repo_root / relative).read_text(encoding="utf-8")


def _yaml_docs(text: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(text) if isinstance(doc, dict)]


def _iter_strings(node: object):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _iter_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_strings(value)


def _workflows(repo_root: Path) -> dict[str, dict]:
    return {
        path.name: doc
        for path in sorted((repo_root / ".github/workflows").glob("*.yaml"))
        for doc in _yaml_docs(_read(repo_root, ".github/workflows/" + path.name))
        if "jobs" in doc
    }


def _github_actions(repo_root: Path) -> dict[str, dict]:
    """Local composite actions under .github/actions/, keyed by action directory name."""
    return {
        path.parent.name: doc
        for path in sorted((repo_root / ".github/actions").glob("*/action.y*ml"))
        for doc in _yaml_docs(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict)
    }


def _workflow_triggers(workflow: dict) -> dict:
    # PyYAML parses the bare `on:` key as boolean True (YAML 1.1), so read both spellings.
    return workflow.get("on") or workflow.get(True) or {}


def _argocd_application(repo_root: Path, relative: str, name: str) -> dict:
    docs = _yaml_docs(_read(repo_root, relative))
    return next(doc for doc in docs if doc.get("kind") == "Application" and doc["metadata"]["name"] == name)


def _issue_leaf(ca_certificate: x509.Certificate, ca_private_key, tmp_path: Path) -> tuple[Path, Path]:
    """Issues a minimal *.apps.127.0.0.1.sslip.io leaf signed by the generated CA."""
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "minio.apps.127.0.0.1.sslip.io")]))
        .issuer_name(ca_certificate.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("*.apps.127.0.0.1.sslip.io")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_private_key.public_key()), critical=False)
        .sign(ca_private_key, hashes.SHA256())
    )
    leaf_crt = tmp_path / "leaf.crt"
    leaf_pem = tmp_path / "leaf.key"
    leaf_crt.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    leaf_pem.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return leaf_crt, leaf_pem

def _verify_leaf_via_strict_tls(ca_crt: Path, leaf_crt: Path, leaf_pem: Path) -> None:
    """Runs a full in-memory TLS handshake with ssl.create_default_context(cafile=ca_crt).

    Python 3.13+ enables VERIFY_X509_STRICT in create_default_context(), so a CA without
    BasicConstraints CA:TRUE (or a leaf without SKI/AKI) is rejected right here, the same
    way Go 1.24+ crypto/x509 rejects it inside DSPO or the oauth-proxy container.
    """
    client_raw, server_raw = socket.socketpair()
    client_ctx = ssl.create_default_context(cafile=str(ca_crt))
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(leaf_crt), keyfile=str(leaf_pem))
    errors: dict[str, BaseException] = {}

    def _handshake(role: str, connect) -> None:
        try:
            connect()
        except BaseException as exc:  # noqa: BLE001 - any failure must fail the test
            errors[role] = exc

    threads = [
        threading.Thread(
            target=_handshake,
            args=(
                "client",
                lambda: client_ctx.wrap_socket(client_raw, server_hostname="minio.apps.127.0.0.1.sslip.io"),
            ),
        ),
        threading.Thread(
            target=_handshake,
            args=("server", lambda: server_ctx.wrap_socket(server_raw, server_side=True)),
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, "strict TLS handshake against the certs.py CA failed: " + repr(errors)


@pytest.mark.static
def test_ca_issuer_creates_strictly_valid_ca_certificate(tmp_path: Path) -> None:
    """S1: the certs.py CA must carry BasicConstraints CA:TRUE and sign a strict TLS leaf.

    Downstream consumers: DSPO (components/03-kf-pipelines.yaml) trusts this CA to reach
    MinIO (components/10-minio/deploy.yaml) over in-cluster TLS, and odh-dashboard/Cypress
    (testWorkbenchControlSuite.cy.ts) plus ods-ci (LoginPage.robot) reach rhods-dashboard
    through the sslip.io TLSRoute in components/06-gateway.yaml. Issue #94: macOS LibreSSL
    omits BasicConstraints from `openssl req -x509` unless configured, which broke the
    DSPO -> MinIO TLS chain in issue #89: Go 1.24+ crypto/x509 and Python 3.13+ ssl
    VERIFY_X509_STRICT reject CAs without CA:TRUE. certs.py therefore passes the explicit
    -addext flags to openssl inside write_ca_keypair(), so this test runs that exact
    command and examines the certificate it generates - instead of AST-scraping the
    command string out of the module.
    """
    ca_key = tmp_path / "ca.key"
    ca_crt = tmp_path / "ca.crt"
    write_ca_keypair(ca_key, ca_crt)

    ca_certificate = x509.load_pem_x509_certificate(ca_crt.read_bytes())
    basic_constraints = ca_certificate.extensions.get_extension_for_class(x509.BasicConstraints)
    assert basic_constraints.value.ca is True, (
        "the CA issued by certs.py ca_issuer() must have BasicConstraints CA:TRUE;"
        + " Go 1.24+ crypto/x509 and Python 3.13+ ssl VERIFY_X509_STRICT reject CAs without it"
        + " (issues #94, #89)"
    )

    ca_private_key = serialization.load_pem_private_key(ca_key.read_bytes(), password=None)
    leaf_crt, leaf_pem = _issue_leaf(ca_certificate, ca_private_key, tmp_path)
    _verify_leaf_via_strict_tls(ca_crt, leaf_crt, leaf_pem)

# -------------------------------------------------------------------------------------- S4 ---


@pytest.mark.static
def test_istio_version_matches_across_deploy_and_workflows(repo_root: Path) -> None:
    """S4: `docker.io/istio/pilot` pre-pull tags must equal ISTIO_VERSION in deploy.py.

    Downstream consumers: components/deploy.py runs `istioctl install` with ISTIO_VERSION,
    which pulls docker.io/istio/pilot:<ISTIO_VERSION>; the workflows and the composite
    actions they call pre-pull the same tag into the kind node so the install does not eat
    the istiod rollout budget. ods-ci and odh-dashboard/Cypress reach every
    *.127.0.0.1.sslip.io URL through that istiod (components/06-gateway.yaml), so a
    drifted pre-pull (commit eb84723) silently becomes a no-op and the gateway readiness
    wait fails.
    """
    istio_version = re.search(r'ISTIO_VERSION\s*=\s*"([^"]+)"', _read(repo_root, "components/deploy.py"))
    assert istio_version, "components/deploy.py must define ISTIO_VERSION"
    pilot_refs = sorted(
        {
            match
            for doc in (*_workflows(repo_root).values(), *_github_actions(repo_root).values())
            for text in _iter_strings(doc)
            for match in re.findall(r"docker\.io/istio/pilot:([\w.\-]+)", text)
        }
    )
    assert pilot_refs, "workflows and composite actions must pre-pull docker.io/istio/pilot for istiod"
    assert set(pilot_refs) == {istio_version.group(1)}, (
        f"workflows and composite actions pre-pull istio/pilot {pilot_refs} but deploy.py"
        + f" installs {istio_version.group(1)}; a drifted pre-pull is a silent no-op and the"
        + " real pull eats the rollout budget",
    )


@pytest.mark.static
def test_kind_node_image_consistent_and_pre_k8s_1_35(repo_root: Path) -> None:
    """S4: one kindest/node digest everywhere, pinned at the RHOAI 2.25 ceiling (k8s 1.34).

    Downstream consumers: odh-dashboard/Cypress waits for the kubelet event message
    "Created container: oauth-proxy" in testWorkbenchControlSuite.cy.ts and
    testWorkbenchStatus.cy.ts; Kubernetes 1.35 renamed it to "Container created", breaking
    those waits (issue #98). The pre-pull steps in the rhoai-in-kind workflows (now the
    pre-pull-kind-image composite action) must `docker pull` the exact image the
    kind-cluster composite action passes to helm/kind-action as node_image, otherwise the
    pre-pull is silently a no-op.

    The pin is not just an event-format workaround: RHOAI 2.25 supports OpenShift
    4.16-4.21 = Kubernetes 1.29-1.34, so OpenShift 4.21 / Kubernetes 1.34 is the
    ceiling this repo will ever test on while RHOAI 2.25 is the deployed product
    (issue #140). Kubernetes 1.35 maps to OpenShift 4.22, outside the support
    envelope, and the odh-dashboard event parsing that 1.35's bare kubelet messages
    break is only fixed on the rhoai-3.x streams
    (opendatahub-io/odh-dashboard#10391) - never in the 2.25 line.
    """
    node_refs = sorted(
        {
            match
            for doc in (*_workflows(repo_root).values(), *_github_actions(repo_root).values())
            for text in _iter_strings(doc)
            for match in re.findall(r"kindest/node:v[\d.]+(?:@sha256:[0-9a-f]+)?", text)
        }
    )
    assert node_refs, "workflows and composite actions must pin kindest/node with a digest"
    for ref in node_refs:
        assert re.search(r"@sha256:[0-9a-f]{64}$", ref), (
            f"kindest/node reference {ref} must pin a sha256 digest;"
            + " a floating tag lets the pre-pull and the kind node_image input drift apart"
        )
    assert len(node_refs) == 1, (
        f"kindest/node references drifted across workflows and composite actions: {node_refs}"
        + "; the pre-pull and the helm/kind-action node_image input must be the same digest",
    )
    versions = {re.search(r"v(\d+)\.(\d+)", ref).groups() for ref in node_refs}
    assert all((int(major), int(minor)) == (1, 34) for major, minor in versions), (
        f"kindest/node {node_refs} must stay on Kubernetes 1.34.x: OpenShift 4.21 /"
        + " k8s 1.34 is the ceiling RHOAI 2.25 supports (4.16-4.21 = k8s 1.29-1.34),"
        + " and k8s >= 1.35 maps to OpenShift 4.22, outside the support envelope;"
        + " its bare 'Container created' kubelet events also break odh-dashboard 2.25's"
        + " workbench Progress matching, with no fix ever coming to the 2.25 line"
        + " (issues #98, #140; see docs/kubernetes-openshift-version-matrix.md)"
    )


@pytest.mark.static
def test_kind_port_mappings_match_istio_gateway_service(repo_root: Path) -> None:
    """S4: kind extraPortMappings must bind loopback and hit the gateway-istio NodePorts.

    Downstream consumers: ods-ci, odh-dashboard/Cypress, and the ArgoCD login all talk to
    *.127.0.0.1.sslip.io hostnames that CoreDNS (components/11-coredns.yaml) resolves to
    the gateway-istio NodePort Service (components/06-gateway.yaml). GitHub-hosted runners
    run an outbound proxy on 127.0.0.2:443, so a wildcard bind fails with "address already
    in use" (actions/runner-images#15496).
    """
    kind_doc = _yaml_docs(_read(repo_root, "components/00-kind-cluster.yaml"))[0]
    mappings = kind_doc["nodes"][0]["extraPortMappings"]
    for mapping in mappings:
        assert mapping["listenAddress"] == "127.0.0.1", (
            f"extraPortMappings entry {mapping} must bind 127.0.0.1 explicitly:"
            + " GitHub runner images listen on 127.0.0.2:443 (actions/runner-images#15496)",
        )

    gateway_docs = _yaml_docs(_read(repo_root, "components/06-gateway.yaml"))
    gateway_service = next(
        doc
        for doc in gateway_docs
        if doc.get("kind") == "Service" and doc["metadata"]["name"] == "gateway-istio"
    )
    node_ports = {port["port"]: port["nodePort"] for port in gateway_service["spec"]["ports"]}
    assert {15021, 80, 443}.issubset(node_ports), "gateway-istio must expose ports 15021/80/443"
    assert {80, 443}.issubset({mapping["hostPort"] for mapping in mappings}), (
        "kind extraPortMappings must forward host ports 80 and 443;"
        + " the runner host reaches the *.127.0.0.1.sslip.io gateway routes through them"
    )
    for mapping in mappings:
        host_port = mapping["hostPort"]
        if host_port in node_ports:
            assert mapping["containerPort"] == node_ports[host_port], (
                f"hostPort {host_port} forwards to containerPort {mapping['containerPort']}"
                + f" but gateway-istio exposes NodePort {node_ports[host_port]} for port {host_port}",
            )

@pytest.mark.static
def test_kind_cluster_mounts_pull_secret(repo_root: Path) -> None:
    """S4: the kind node must mount the Red Hat registry pull secret for the kubelet.

    Downstream consumers: every registry.redhat.io/rhoai/* workload image (odh-dashboard,
    DSPO, the workbench ImageStreams in components/08-workbenches) is pulled by the kind
    kubelet through this exact mount path (issues #124, #125); ods-ci and
    odh-dashboard/Cypress spawn workbenches whose images all come from registry.redhat.io.
    """
    kind_doc = _yaml_docs(_read(repo_root, "components/00-kind-cluster.yaml"))[0]
    mounts = kind_doc["nodes"][0]["extraMounts"]
    pull_secret_mounts = [
        mount for mount in mounts if mount["containerPath"] == "/var/lib/kubelet/config.json"
    ]
    assert len(pull_secret_mounts) == 1, f"exactly one kubelet config.json mount expected, got {mounts}"
    mount = pull_secret_mounts[0]
    assert mount["hostPath"] == "secrets/rhoai-pull-secret.json", (
        "kind must mount secrets/rhoai-pull-secret.json as /var/lib/kubelet/config.json"
        + " (issues #124, #125)",
    )
    assert mount["readOnly"] is True, "the kubelet pull-secret mount must be readOnly"

    gitignore_lines = [line.strip() for line in _read(repo_root, ".gitignore").splitlines()]
    assert "secrets/" in gitignore_lines, ".gitignore must ignore secrets/ (the pull secret is a credential)"


def _test_variables_usernames(test_variables: dict) -> set[str]:
    usernames: set[str] = set()

    def _walk(node: object) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("USERNAME"), str):
                usernames.add(node["USERNAME"])
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for value in node:
                _walk(value)

    _walk(test_variables)
    return usernames


@pytest.mark.static
def test_users_and_idps_consistent_across_test_suites(repo_root: Path) -> None:
    """S4: every ods-ci/Cypress test user must exist as an oauth-server ServiceAccount.

    Downstream consumers: ods-ci (components/ods-ci/test-variables.yml, LoginPage.robot)
    logs in as the TEST_USER* / OCP_ADMIN_USER / SERVICE_ACCOUNT users; odh-dashboard/
    Cypress (loginDialog.ts) additionally logs in as adminuser, contributor-username, and
    htpasswd-cluster-admin-user; components/oauth-server/oauth-server.go exchanges the
    login form for a ServiceAccount token of exactly these users (handleToken -> CreateToken).
    deploy.py's "Create users" step creates its ServiceAccounts from
    components.config.TEST_USERS - the single source of truth this test imports - so
    this check compares the test suites' users against that tuple. How deploy.py
    consumes the tuple is its own business; policing it from here would couple the
    test to deploy.py's implementation.
    """
    test_variables = yaml.safe_load(_read(repo_root, "components/ods-ci/test-variables.yml"))
    expected = _test_variables_usernames(test_variables)
    expected |= {"adminuser", "contributor-username", "htpasswd-cluster-admin-user"}

    created_users = list(TEST_USERS)
    assert created_users, "components/config.py must keep a non-empty TEST_USERS"
    missing = expected - set(created_users)
    assert not missing, (
        f"deploy.py creates ServiceAccounts {created_users} but the test suites also log in as"
        + f" {sorted(missing)}; every ods-ci/Cypress user must have an oauth-server ServiceAccount",
    )

    oauth_server_go = _read(repo_root, "components/oauth-server/oauth-server.go")
    for idp_link in ('name="ldap-provider-qe"', 'name="adm-auth"', 'name="contributor-auth"'):
        assert idp_link in oauth_server_go, (
            f"oauth-server login HTML must expose the {idp_link} IDP link; ods-ci LoginPage.robot"
            + " and odh-dashboard/Cypress loginDialog.ts click exactly these",
        )
    for selector in ('id="inputUsername"', 'id="inputPassword"', 'class="pf-c-login"'):
        assert selector in oauth_server_go, (
            f"oauth-server login HTML must expose {selector}; ods-ci LoginPage.robot and"
            + " odh-dashboard/Cypress loginDialog.ts address exactly these elements",
        )

@pytest.mark.static
def test_dashboard_product_name_matches_deployed_image(repo_root: Path) -> None:
    """S4: ods-ci must expect the productized dashboard's baked-in product name.

    Downstream consumers: ods-ci release-2.25 Suite Setup reads ODH_DASHBOARD_PROJECT_NAME
    from components/ods-ci/test-variables.yml and compares it against document.title and
    the logo alt text of the deployed dashboard. components/04-odh-dashboard.yaml deploys
    the productized registry.redhat.io/rhoai/odh-dashboard-rhel9 image, which bakes
    ODH_PRODUCT_NAME="Red Hat OpenShift AI" at build time (Dockerfile.konflux,
    htmlWebpackPlugin). Commit e488d23 / issue #125: expecting the community
    "Open Data Hub" default made the ods-ci suite-setup title check fail on every run.
    The image pin itself is read from the Application's declarative kustomize images:
    override here and asserted on the rendered Deployment by the net_preflight suite
    (tests/preflight/test_static_manifests_and_images.py), so this check no longer
    re-derives it by inspecting the raw JSON6902 patch array.
    """
    application = _argocd_application(repo_root, "components/04-odh-dashboard.yaml", "odh-dashboard")
    kustomize = application["spec"]["source"]["kustomize"]
    assert kustomize.get("images"), "odh-dashboard Application must define kustomize image overrides"
    dashboard_overrides = [
        entry
        for entry in kustomize["images"]
        if isinstance(entry, str) and "=" in entry and "odh-dashboard" in entry.split("=", 1)[0]
    ]
    assert dashboard_overrides, (
        "the odh-dashboard Application must override the community quay.io/opendatahub/"
        + "odh-dashboard image; the community build's 'Open Data Hub' branding breaks ods-ci's"
        + " suite setup (issue #125)"
    )
    deployed_names = {entry.split("=", 1)[1] for entry in dashboard_overrides}
    assert any("odh-dashboard-rhel9" in value for value in deployed_names), (
        f"deployed dashboard images {sorted(deployed_names)} are not the productized odh-dashboard-rhel9"
    )

    test_variables = yaml.safe_load(_read(repo_root, "components/ods-ci/test-variables.yml"))
    assert test_variables["ODH_DASHBOARD_PROJECT_NAME"] == "Red Hat OpenShift AI", (
        "ods-ci must expect ODH_DASHBOARD_PROJECT_NAME='Red Hat OpenShift AI' while the"
        + " productized odh-dashboard-rhel9 image is deployed (commit e488d23, issue #125)",
    )


@pytest.mark.static
def test_workflows_avoid_duplicate_pr_push_runs(repo_root: Path) -> None:
    """S4: workflows with both pull_request and push triggers must only push on main.

    Downstream consumers: every CI suite (ods-ci, odh-dashboard/Cypress, opendatahub-tests
    shiftleft) runs a full kind deployment; a same-repo branch PR firing both the
    pull_request and the push workflow doubles the expensive cluster runs for zero signal
    (issue #46).
    """
    for name, workflow in _workflows(repo_root).items():
        triggers = _workflow_triggers(workflow)
        if "pull_request" in triggers and "push" in triggers:
            assert triggers["push"].get("branches") == ["main"], (
                f"{name} defines both pull_request and push; push.branches must be exactly"
                + " ['main'] or every same-repo branch PR triggers the suite twice (issue #46)",
            )


@pytest.mark.static
def test_argocd_repo_secrets_cover_all_applications(repo_root: Path) -> None:
    """S4: every ArgoCD Application repo needs a shallow-clone repository Secret.

    Downstream consumers: components/03-kf-pipelines.yaml and components/04-odh-dashboard.yaml
    sync DSPO and the dashboard into the kind cluster for ods-ci and odh-dashboard/Cypress.
    Commit eb84723 added depth: "1" repository Secrets in components/01-argocd/repo-secrets.yaml
    after full clones of odh-dashboard timed out under constrained CI networks.
    """
    repo_secrets = {
        doc["stringData"]["url"]: doc
        for doc in _yaml_docs(_read(repo_root, "components/01-argocd/repo-secrets.yaml"))
        if doc.get("metadata", {}).get("labels", {}).get("argocd.argoproj.io/secret-type") == "repository"
    }
    assert repo_secrets, "repo-secrets.yaml must define repository Secrets"

    application_repo_urls = []
    for relative, name in (
        ("components/03-kf-pipelines.yaml", "kf-pipelines"),
        ("components/04-odh-dashboard.yaml", "odh-dashboard"),
    ):
        application = _argocd_application(repo_root, relative, name)
        application_repo_urls.append(application["spec"]["source"]["repoURL"])

    for repo_url in application_repo_urls:
        assert repo_url in repo_secrets, (
            f"ArgoCD Application source {repo_url} has no repository Secret in"
            + " components/01-argocd/repo-secrets.yaml (commit eb84723)",
        )
        assert repo_secrets[repo_url]["stringData"].get("depth") == "1", (
            f"repository Secret for {repo_url} must set depth: \"1\" for shallow clones"
            + " (commit eb84723 - full odh-dashboard clones timed out in CI)",
        )


@pytest.mark.static
def test_argocd_applications_scope_refreshes_with_manifest_generate_paths(repo_root: Path) -> None:
    """S4: the shallow-clone Applications must scope refreshes with manifest-generate-paths.

    Downstream consumers: kf-pipelines and odh-dashboard pin exact rhoai-2.25 tags cloned
    with depth: 1 (components/01-argocd/repo-secrets.yaml, commit eb84723). ArgoCD 3.6.7
    honors the argocd.argoproj.io/manifest-generate-paths annotation on those shallow
    clones (https://github.com/argoproj/argo-cd/pull/30565), so the paths must cover every
    directory the kustomize overlays read; a set that misses part of the closure would skip
    re-rendering on changes the build actually consumes (issue #141).
    """
    for relative, name, expected_paths in (
        # config/overlays/rhoai renders config/base + config/argo, which reference
        # config/crd, config/rbac, config/manager, config/prometheus and config/configmaps.
        ("components/03-kf-pipelines.yaml", "kf-pipelines", "/config"),
        # manifests/rhoai/onprem renders manifests/rhoai/shared, manifests/common,
        # manifests/modular-architecture and manifests/core-bases.
        ("components/04-odh-dashboard.yaml", "odh-dashboard", "/manifests"),
    ):
        application = _argocd_application(repo_root, relative, name)
        annotations = application["metadata"].get("annotations") or {}
        generate_paths = annotations.get("argocd.argoproj.io/manifest-generate-paths")
        assert generate_paths == expected_paths, (
            f"{name} must set argocd.argoproj.io/manifest-generate-paths to '{expected_paths}',"
            + " the kustomize closure of its source path (honored on depth: 1 shallow clones"
            + " since ArgoCD 3.6.7, issue #141)"
        )
        source_path = application["spec"]["source"]["path"]
        assert source_path.startswith(expected_paths.removeprefix("/") + "/"), (
            f"{name} source path '{source_path}' lies outside the '{expected_paths}'"
            + " manifest-generate-paths tree: paths that miss the source make ArgoCD skip"
            + " re-renders the kustomize build depends on (issue #141)"
        )


# ----------------------------------------------------------------------------- CI pipeline ---


@pytest.mark.static
def test_e2e_workflows_are_gated_behind_ci_pipeline(repo_root: Path) -> None:
    """S4: the external E2E workflows must only ever be started through ci.yaml.

    Downstream consumers: odh-tests, Cypress, and ods-ci each deploy a full kind cluster,
    22+ runners per run across their matrices; a pull_request/push/schedule trigger on any
    of them would let a broken PR bypass ci.yaml's static checks and the 3-level cluster
    gate entirely (issue #46). They may only be started via workflow_call from ci.yaml or
    a manual workflow_dispatch.
    """
    workflows = _workflows(repo_root)
    assert not (repo_root / ".github/workflows/preflight.yaml").exists(), (
        "preflight.yaml is replaced by ci.yaml, which owns the pull_request/push/schedule"
        + " triggers and gates every external E2E suite behind static and cluster-gate"
    )
    assert "preflight.yaml" not in workflows, "preflight.yaml must be gone - ci.yaml is the only entry point"
    assert "ci.yaml" in workflows, "the top-level ci.yaml orchestrator workflow must exist"

    for name in (
        "rhoai-in-kind-with-ods-ci.yaml",
        "rhoai-in-kind-with-cypress.yaml",
        "rhoai-in-kind-with-odh-tests-shiftleft.yaml",
    ):
        assert name in workflows, f"{name} must stay in .github/workflows/"
        triggers = _workflow_triggers(workflows[name])
        assert set(triggers) == {"workflow_call", "workflow_dispatch"}, (
            f"{name} must trigger only on workflow_call and workflow_dispatch; a pull_request,"
            + " push or schedule trigger would bypass ci.yaml's static checks and cluster-gate"
            + " and spawn 22+ runners straight from a broken PR (issue #46)"
        )
        for event in ("workflow_call", "workflow_dispatch"):
            inputs = triggers[event].get("inputs") or {}
            for input_name in ("test_repo", "test_ref", "test_case_filter"):
                assert input_name in inputs, (
                    f"{name} {event}.inputs must expose {input_name}; ci.yaml's reusable calls"
                    + " and manual dispatches both select what to run through it"
                )

    ci = workflows["ci.yaml"]
    assert ci["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}", (
        "ci.yaml concurrency.cancel-in-progress must cancel only pull_request runs; scheduled"
        + " and manually dispatched runs must never collide with (or cancel) a push to main"
    )

    jobs = ci["jobs"]
    for job_id in ("static", "cluster-gate", "odh-tests", "cypress", "ods-ci", "ci-summary"):
        assert job_id in jobs, f"ci.yaml must define the {job_id} job"

    cluster_gate_steps = jobs["cluster-gate"]["steps"]
    step_index_by_id = {step.get("id"): index for index, step in enumerate(cluster_gate_steps)}
    gate_eval_index = next(
        index
        for index, step in enumerate(cluster_gate_steps)
        if step.get("name") == "Evaluate 3-level cluster gate"
    )
    for step_id in ("level1", "level2", "level3-fast", "level3-dspa"):
        assert step_id in step_index_by_id, f"cluster-gate must run the {step_id} pytest level"
        assert cluster_gate_steps[step_index_by_id[step_id]].get("continue-on-error") is True, (
            f"cluster-gate's {step_id} step must set continue-on-error: true; all levels always"
            + " run so one failing level cannot hide the state of the others"
        )
        assert step_index_by_id[step_id] < gate_eval_index, (
            f"cluster-gate's {step_id} step must run before the gate outcome is evaluated"
        )

    for job_id in ("odh-tests", "cypress", "ods-ci"):
        job = jobs[job_id]
        assert "cluster-gate" in job["needs"], f"ci.yaml's {job_id} job must depend on cluster-gate"
        assert job["permissions"] == {"contents": "read"}, (
            f"ci.yaml's {job_id} job must grant contents: read; the top-level permissions: {{}}"
            + " would otherwise cap this reusable workflow call at none"
        )
        if_expression = job["if"]
        assert "!cancelled()" in if_expression, f"{job_id} must guard its if with !cancelled()"
        assert "!inputs.skip_e2e" in if_expression, f"{job_id} must guard its if with !inputs.skip_e2e"
        assert "github.event.pull_request.head.repo.full_name == github.repository" in if_expression, (
            f"{job_id} must skip fork PRs in its if expression (fork PRs get no secrets)"
        )
        gate_expression = (
            "(needs.static.result == 'success' && needs.cluster-gate.result == 'success')"
            + " || inputs.force_e2e || github.event_name == 'schedule'"
        )
        assert gate_expression in if_expression, (
            f"{job_id} must only run its E2E suite when static and cluster-gate succeeded,"
            + " or when force_e2e/schedule explicitly overrides the gate"
        )


def _run_matrix_resolver(script: str, github_output: Path, test_case_filter: str) -> subprocess.CompletedProcess:
    """Runs a resolve-matrix step body with GITHUB_OUTPUT pointing at a fresh temp file."""
    github_output.unlink(missing_ok=True)
    env = {**os.environ, "GITHUB_OUTPUT": str(github_output), "TEST_CASE_FILTER": test_case_filter}
    return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, check=False)


def _matrix_from_github_output(github_output: Path) -> dict:
    """Parses the single matrix=<json> line a resolve-matrix step appends to GITHUB_OUTPUT."""
    matrix_lines = [
        line for line in github_output.read_text(encoding="utf-8").splitlines() if line.startswith("matrix=")
    ]
    assert len(matrix_lines) == 1, f"expected exactly one matrix= line in {github_output}, got {matrix_lines}"
    return json.loads(matrix_lines[0][len("matrix="):])


@pytest.mark.static
def test_e2e_resolve_matrix_filtering(repo_root: Path, tmp_path: Path) -> None:
    """S4: the resolve-matrix steps must filter loudly and never emit a wrong matrix.

    Downstream consumers: ci.yaml's reusable calls and manual workflow_dispatches pass
    test_case_filter to the ods-ci and Cypress resolve-matrix jobs; a filter token matching
    zero entries must fail the job with a ::error:: annotation instead of silently expanding
    to an empty (or full) matrix, and a typo in one token of a comma-separated list must be
    caught too, not silently dropped.
    """
    workflows = _workflows(repo_root)
    ods_ci_script = workflows["rhoai-in-kind-with-ods-ci.yaml"]["jobs"]["resolve-matrix"]["steps"][0]["run"]
    cypress_script = workflows["rhoai-in-kind-with-cypress.yaml"]["jobs"]["resolve-matrix"]["steps"][0]["run"]
    github_output = tmp_path / "github-output.txt"

    proc = _run_matrix_resolver(ods_ci_script, github_output, "")
    assert proc.returncode == 0, f"empty ods-ci filter must select every entry: {proc.stderr}"
    assert len(_matrix_from_github_output(github_output)["include"]) == 16

    proc = _run_matrix_resolver(ods_ci_script, github_output, "elyra")
    assert proc.returncode == 0, f"ods-ci filter 'elyra' must succeed: {proc.stderr}"
    assert len(_matrix_from_github_output(github_output)["include"]) == 2

    proc = _run_matrix_resolver(ods_ci_script, github_output, "[sanity]")
    assert proc.returncode == 0, f"ods-ci filter '[sanity]' must succeed: {proc.stderr}"
    elyra_sanity = _matrix_from_github_output(github_output)["include"]
    assert len(elyra_sanity) == 1
    assert elyra_sanity[0]["artifact_suffix"] == "sanity"

    proc = _run_matrix_resolver(ods_ci_script, github_output, "minimal-vscode, nonexistent-spec")
    assert proc.returncode != 0, "an ods-ci filter token matching 0 entries must fail resolve-matrix"
    assert "::error::" in proc.stdout, "the failure must surface a ::error:: workflow annotation"

    proc = _run_matrix_resolver(cypress_script, github_output, "")
    assert proc.returncode == 0, f"empty cypress filter must select every spec: {proc.stderr}"
    cypress_matrix = _matrix_from_github_output(github_output)
    assert len(cypress_matrix["test_case"]) == 6
    assert cypress_matrix["workbench_branch"] == ["rhoai-2.25"]

    proc = _run_matrix_resolver(cypress_script, github_output, "Creation")
    assert proc.returncode == 0, f"cypress filter 'Creation' must succeed: {proc.stderr}"
    expected_spec = ["**/workbenches/testWorkbenchCreation.cy.ts"]
    assert _matrix_from_github_output(github_output)["test_case"] == expected_spec

    proc = _run_matrix_resolver(cypress_script, github_output, "nonexistent")
    assert proc.returncode != 0, "a cypress filter token matching 0 entries must fail resolve-matrix"
    assert "::error::" in proc.stdout, "the failure must surface a ::error:: workflow annotation"


def _pytest_mark_names(expressions: list[ast.expr]) -> set[str]:
    """Collects the pytest.mark.<name> names from decorators or pytestmark list elements."""
    marks: set[str] = set()
    for expression in expressions:
        node: ast.expr = expression.func if isinstance(expression, ast.Call) else expression
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "pytest"
            and node.value.attr == "mark"
        ):
            marks.add(node.attr)
    return marks


def _module_pytestmarks(tree: ast.Module) -> set[str]:
    """Marks from the final module-level `pytestmark = [...]` assignment.

    The test_cluster_level{1,2,3}_*.py files pin cluster + gate level once at module scope
    instead of decorating every test; only module-level assignments count here (walking the
    whole tree would wrongly pick up function-local variables named pytestmark). Pytest applies
    only the value of the LAST top-level assignment - an earlier assignment is dead - so this
    returns that final assignment's marks rather than a union across assignments.

    Unsupported forms (name references, BinOp like `[pytest.mark.cluster] + EXTRA`, or
    `pytestmark += ...`) are not silently discarded - they produce an assertion that
    names the offending file, because treating them as empty marks would let cluster
    tests bypass the gate-level check (a missing level would pass) or report a missing
    level that pytest actually applies.
    """
    marks: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if not any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets):
                continue
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            # `pytestmark: list = [...]` sets the same module attribute pytest reads
            if not (isinstance(node.target, ast.Name) and node.target.id == "pytestmark"):
                continue
            if node.value is None:
                continue
            value = node.value
        elif isinstance(node, ast.AugAssign):
            if not (isinstance(node.target, ast.Name) and node.target.id == "pytestmark"):
                continue
            assert False, (
                f"unsupported pytestmark form at line {node.lineno}: `pytestmark += ...`"
                + " - this test only handles `pytestmark = [...]` with literal"
                + " pytest.mark.<name> entries; add explicit handling or rewrite the module"
                + " to a plain assignment"
            )
        else:
            continue
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            elements: list[ast.expr] = list(value.elts)
        elif isinstance(value, ast.Attribute) and isinstance(value.value, ast.Attribute) \
                and isinstance(value.value.value, ast.Name) \
                and value.value.value.id == "pytest" and value.value.attr == "mark":
            # Direct single mark: `pytestmark = pytest.mark.cluster`
            elements = [value]
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) \
                and isinstance(value.func.value, ast.Attribute) \
                and isinstance(value.func.value.value, ast.Name) \
                and value.func.value.value.id == "pytest" and value.func.value.attr == "mark":
            elements = [value]
        else:
            assert False, (
                f"unsupported pytestmark assignment at line {node.lineno}:"
                + f" {ast.unparse(value)[:120]} - this test only handles literal"
                + " `pytest.mark.<name>` collections; a name or expression such as"
                + " `[pytest.mark.cluster] + EXTRA` would silently yield no marks and let"
                + " cluster tests bypass the gate-level check - resolve it or make the test"
                + " handle that form explicitly"
            )
        marks = _pytest_mark_names(elements)
    return marks


@pytest.mark.static
def test_every_cluster_test_belongs_to_one_gate_level(repo_root: Path) -> None:
    """S4: every cluster test (decorator or module pytestmark) must carry exactly one level.

    Downstream consumers: ci.yaml's cluster-gate job runs the cluster suite through the
    `-m level1`, `-m level2`, `-m "level3 and not dspa"` and `-m "level3 and dspa"` pytest
    selections; a cluster test without exactly one of level1/level2/level3 - whether it
    takes them from its own decorators or from a module-level
    `pytestmark = [pytest.mark.cluster, pytest.mark.levelN]` like the
    test_cluster_level{1,2,3}_*.py files - is selected by none of them and silently never
    runs, orphaning it outside cluster-gate. DSPA tests are pinned to level3 for the same
    reason.
    """
    cluster_files = sorted((repo_root / "tests").rglob("test_*.py"))
    assert cluster_files, "the test suite must keep its test_*.py files under tests/"
    checked = 0
    for path in cluster_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_marks = _module_pytestmarks(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test_"):
                continue
            marks = _pytest_mark_names(node.decorator_list) | module_marks
            if "cluster" not in marks:
                continue
            checked += 1
            gate_levels = marks & {"level1", "level2", "level3"}
            assert len(gate_levels) == 1, (
                f"{path.name}:{node.lineno} {node.name} is a cluster test but carries gate"
                + f" levels {sorted(gate_levels)}; it must carry exactly one of"
                + " level1/level2/level3 (own decorator or module pytestmark) or"
                + " cluster-gate's -m selections never run it"
            )
            if "dspa" in marks:
                assert "cluster" in marks and "level3" in marks, (
                    f"{path.name}:{node.lineno} {node.name} is @pytest.mark.dspa but is not"
                    + " cluster+level3; ci.yaml's \"-m 'level3 and dspa'\" selection"
                    + " would silently skip it"
                )
    assert checked, "no cluster tests found anywhere under tests/"


@pytest.mark.static
def test_kyverno_cli_version_matches_deployed_kyverno(repo_root: Path) -> None:
    """S4: ci.yaml's kyverno CLI download must match the deployed Kyverno version.

    Downstream consumers: ci.yaml's static job runs the offline `kyverno apply` validation
    of the components/02-kyverno policies against the exact manifests the kind cluster
    deploys; when the CLI drifts behind the deployed Kyverno (PR #138), the offline policy
    results silently stop matching what admission actually enforces.
    """
    ci_text = _read(repo_root, ".github/workflows/ci.yaml")
    kustomization_text = _read(repo_root, "components/02-kyverno/kustomization.yaml")

    cli_versions = re.findall(r"kyverno-cli_v([\w.\-]+)_linux", ci_text)
    assert cli_versions, "ci.yaml must download the kyverno CLI (kyverno-cli_v<ver>_linux_x86_64.tar.gz)"
    deployed_versions = re.findall(r"kyverno/releases/download/v([\w.\-]+)/install\.yaml", kustomization_text)
    assert deployed_versions, (
        "components/02-kyverno/kustomization.yaml must install Kyverno from"
        + " kyverno/releases/download/v<ver>/install.yaml"
    )
    assert len(set(cli_versions)) == 1 and len(set(deployed_versions)) == 1, (
        f"expected one kyverno CLI version and one deployed Kyverno version, got CLI {cli_versions}"
        + f" and deployed {deployed_versions}"
    )
    assert cli_versions[0] == deployed_versions[0], (
        f"ci.yaml downloads kyverno-cli_v{cli_versions[0]} but components/02-kyverno deploys"
        + f" v{deployed_versions[0]}; the offline `kyverno apply` checks drift behind the deployed"
        + " Kyverno version (PR #138)"
    )
