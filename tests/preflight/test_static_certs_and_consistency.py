"""Static preflight checks S1 and S4: generated CA certificates and cross-file consistency.

S1 executes the exact `openssl req -x509` command from components/certs.py ca_issuer() and proves
the resulting CA satisfies the strict-chain validators of every downstream TLS consumer:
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
import re
import shlex
import socket
import ssl
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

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


def _openssl_ca_command(certs_py: str) -> str:
    """Extracts the sh(<openssl req -x509 ...>) CA command from certs.py, folding `+` concats."""

    def _fold(node: ast.expr) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = _fold(node.left)
            right = _fold(node.right)
            if left is not None and right is not None:
                return left + right
        return None

    commands = []
    for node in ast.walk(ast.parse(certs_py)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "sh":
            if node.args:
                value = _fold(node.args[0])
                if value and "openssl req -x509" in value:
                    commands.append(value)
    assert commands, "the `openssl req -x509` CA command must stay in certs.py ca_issuer()"
    assert len(commands) == 1, f"expected one openssl req -x509 command in certs.py, got {len(commands)}"
    return commands[0]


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
def test_ca_issuer_command_creates_strictly_valid_ca_certificate(repo_root: Path, tmp_path: Path) -> None:
    """S1: the certs.py CA must carry BasicConstraints CA:TRUE and sign a strict TLS leaf.

    Downstream consumers: DSPO (components/03-kf-pipelines.yaml) trusts this CA to reach
    MinIO (components/10-minio/deploy.yaml) over in-cluster TLS, and odh-dashboard/Cypress
    (testWorkbenchControlSuite.cy.ts) plus ods-ci (LoginPage.robot) reach rhods-dashboard
    through the sslip.io TLSRoute in components/06-gateway.yaml. Issue #94: macOS LibreSSL
    omits BasicConstraints from `openssl req -x509` unless configured, which broke the
    DSPO -> MinIO TLS chain in issue #89: Go 1.24+ crypto/x509 and Python 3.13+ ssl
    VERIFY_X509_STRICT reject CAs without CA:TRUE.
    """
    certs_py = _read(repo_root, "components/certs.py")
    command = _openssl_ca_command(certs_py)

    ca_key = tmp_path / "ca.key"
    ca_crt = tmp_path / "ca.crt"
    args = shlex.split(command)
    args[args.index("-keyout") + 1] = str(ca_key)
    args[args.index("-out") + 1] = str(ca_crt)
    subprocess.run(args, check=True, cwd=tmp_path)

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
def test_kind_node_image_consistent_and_k8s_1_35_event_policy(repo_root: Path) -> None:
    """S4: one kindest/node digest everywhere, paired with the 1.35 event-format policy.

    Downstream consumers: odh-dashboard/Cypress waits for the kubelet event message
    "Created container: oauth-proxy" in testWorkbenchControlSuite.cy.ts and
    testWorkbenchStatus.cy.ts; Kubernetes 1.35 renamed it to the bare "Container created"
    and moved the container name into involvedObject.fieldPath, breaking those waits
    (issue #98). The pin may only track k8s >= 1.35 because
    components/02-kyverno/container-event-policy.yaml mutates those events back to the
    pre-1.35 message shape at admission time - a node image on Kubernetes >= 1.35 without
    that policy re-breaks the workbench Progress tab (and the policy would be dead code
    below 1.35, where kubelet never emits the bare messages). The pre-pull steps in the
    rhoai-in-kind workflows (now the pre-pull-kind-image composite action) must
    `docker pull` the exact image the kind-cluster composite action passes to
    helm/kind-action as node_image, otherwise the pre-pull is silently a no-op.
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
    policy_text = _read(repo_root, "components/02-kyverno/container-event-policy.yaml")
    policy_docs = [doc for doc in _yaml_docs(policy_text) if doc.get("kind") == "MutatingPolicy"]
    if any((int(major), int(minor)) >= (1, 35) for major, minor in versions):
        assert policy_docs, (
            f"kindest/node {node_refs} is Kubernetes >= 1.35; kubelet changed the"
            + ' "Created container:" event to the bare "Container created" in 1.35 and'
            + " breaks odh-dashboard Cypress workbench waits (issue #98) unless"
            + " components/02-kyverno/container-event-policy.yaml mutates the messages back"
            + " to the pre-1.35 format"
        )
        for doc in policy_docs:
            rules = doc["spec"]["matchConstraints"]["resourceRules"]
            assert any(
                rule.get("resources") == ["events"]
                and "CREATE" in rule.get("operations", [])
                and rule.get("apiGroups") == [""]
                for rule in rules
            ), (
                doc["metadata"]["name"] + " must match CREATE of core/v1 events:"
                + " kubelet POSTs container-lifecycle events through the legacy core/v1"
                + " Events API (cmd/kubelet/app/server.go makeEventRecorder), which is the"
                + " only place the bare v1.35 messages can be rewritten"
            )
        assert "'Container created'" in policy_text and "'Container started'" in policy_text, (
            "container-event-policy.yaml must handle both bare v1.35 kubelet messages"
            + " ('Container created' and 'Container started')"
        )
        # The policy can only fire if Kyverno actually admits Event requests: the stock
        # v1.20.0 install.yaml ConfigMap filters [Event,*,*] from admission AND excludes
        # the system:nodes group (kubelet's identity), so without the allow-event-admission
        # patch every Event AdmissionReview is dropped with "admission request filtered
        # because it appears in configmap resource filters" and the policy silently no-ops
        # (verified live on kind v1.35.8).
        allow_text = _read(repo_root, "components/02-kyverno/allow-event-admission.yaml")
        allow_docs = [doc for doc in _yaml_docs(allow_text) if doc.get("kind") == "ConfigMap"]
        assert allow_docs, (
            "components/02-kyverno/allow-event-admission.yaml must exist: Kyverno's stock"
            + " ConfigMap filters [Event,*,*] and excludes system:nodes, silently dropping"
            + " every Event admission request before container-event-policy.yaml can run"
        )
        allow_data = allow_docs[0]["data"]
        assert "excludeGroups" in allow_data and allow_data["excludeGroups"] is None, (
            "allow-event-admission.yaml must delete excludeGroups via an explicit null:"
            + " kubelet posts events as system:node:*, and system:nodes is excluded by"
            + " default, so kubelet events would be dropped even without the Event filter"
        )
        filters = allow_data.get("resourceFilters") or ""
        assert "[Event," not in filters, (
            "the patched resourceFilters must not filter Events, or container-event-policy.yaml"
            + " silently no-ops (admission requests are dropped before policy evaluation)"
        )
        for guard in ("[*/*,kube-system,*]", "[Node,*,*]", "[TokenReview,*,*]"):
            assert guard in filters, (
                f"the patched resourceFilters must keep the stock guard {guard}:"
                + " dropping the rest of kyverno's default filters would admit"
                + " self-referential and system noise into policy evaluation"
            )
        kustomization_text = _read(repo_root, "components/02-kyverno/kustomization.yaml")
        assert "allow-event-admission.yaml" in kustomization_text, (
            "components/02-kyverno/kustomization.yaml must apply allow-event-admission.yaml"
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


def _deploy_py_created_users(deploy_py: str) -> list[str]:
    start = deploy_py.index('gha_log_group("Create users")')
    bracket_open = deploy_py.index("[", start)
    bracket_close = deploy_py.index("]", bracket_open)
    return re.findall(r'"([^"]+)"', deploy_py[bracket_open:bracket_close])


@pytest.mark.static
def test_users_and_idps_consistent_across_test_suites(repo_root: Path) -> None:
    """S4: every ods-ci/Cypress test user must exist as an oauth-server ServiceAccount.

    Downstream consumers: ods-ci (components/ods-ci/test-variables.yml, LoginPage.robot)
    logs in as the TEST_USER* / OCP_ADMIN_USER / SERVICE_ACCOUNT users; odh-dashboard/
    Cypress (loginDialog.ts) additionally logs in as adminuser, contributor-username, and
    htpasswd-cluster-admin-user; components/oauth-server/oauth-server.go exchanges the
    login form for a ServiceAccount token of exactly these users (handleToken -> CreateToken).
    """
    test_variables = yaml.safe_load(_read(repo_root, "components/ods-ci/test-variables.yml"))
    expected = _test_variables_usernames(test_variables)
    expected |= {"adminuser", "contributor-username", "htpasswd-cluster-admin-user"}

    created_users = _deploy_py_created_users(_read(repo_root, "components/deploy.py"))
    assert created_users, 'deploy.py must keep its "Create users" ServiceAccount loop'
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
    """
    application = _argocd_application(repo_root, "components/04-odh-dashboard.yaml", "odh-dashboard")
    kustomize = application["spec"]["source"]["kustomize"]
    assert kustomize.get("patches"), "odh-dashboard Application must define kustomize patches"
    deployed_names = set()
    for patch in kustomize["patches"]:
        if patch.get("target", {}).get("name") != "rhoai-dashboard-params" or not patch.get("patch"):
            continue
        for op in yaml.safe_load(patch["patch"]):
            if op.get("path") == "/data/odh-dashboard-image":
                deployed_names.add(op["value"])
    assert deployed_names, "rhoai-dashboard-params must set odh-dashboard-image"
    assert any("odh-dashboard-rhel9" in value for value in deployed_names), (
        f"deployed dashboard images {deployed_names} are not the productized odh-dashboard-rhel9"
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
