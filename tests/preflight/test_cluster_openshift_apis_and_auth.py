"""Live-cluster preflight checks for the fake OpenShift API surface and auth stack (C1, C2, C3).

Everything here runs against the deployed rhoai-in-kind Kind cluster and guards the
aggregated apiserver in components/api-extension, the fake oauth-server, the
odh-dashboard OAuth proxy, and the nginx :8443 "oc login" facade. The checks gate
these downstream consumers:

* ods-ci (Robot/Selenium): ods_ci/tests/Resources/Page/LoginPage.robot and
  ods_ci/tests/Resources/Page/ODH/ODHDashboard/ODHDataScienceProject/Projects.resource
* opendatahub-tests (pytest): tests/workbenches/utils.py, conftest.py
* odh-dashboard (backend + Cypress): backend/src/utils/userUtils.ts,
  backend/src/utils/groupsUtils.ts, backend/src/routes/api/namespaces/namespaceUtils.ts,
  frontend/src/__tests__/cypress (loginDialog, oc_commands/project.ts,
  testWorkbenchStatus.cy.ts)
* odh-notebook-controller and DSPO, which read the same fake OpenShift objects
  (ImageStreams, Dashboard CR, projectrequests) to reconcile workbenches and DSPA.
"""

from __future__ import annotations

import os
import secrets
import socket
import ssl
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest

if TYPE_CHECKING:
    from ._kube import KubeClient

TABLE_ACCEPT_HEADERS = {"Accept": "application/json;as=Table;g=meta.k8s.io;v=v1;includeObject=Object"}

DASHBOARD_URL = "https://rhods-dashboard.127.0.0.1.sslip.io"
OAUTH_SERVER_LOGIN_URL = "https://oauth-server.127.0.0.1.sslip.io/auth"

# ods-ci/the Dashboard only create Data Science Projects by labeling Namespaces; every
# infra namespace must stay out of the Dashboard's project list (issue #90).
PROTECTED_NAMESPACES = frozenset(
    {
        "redhat-ods-applications",
        "rhods-notebooks",
        "redhat-ods-operator",
        "kube-system",
        "kyverno",
        "istio-system",
        "argocd",
        "minio",
        "cert-manager",
    }
)

LOGIN_PAGE_NEEDLES = (
    "Log in with OpenShift",
    'name="ldap-provider-qe"',
    'name="adm-auth"',
    'name="contributor-auth"',
    'class="pf-c-login"',
    "Log in to your account",
    'id="inputUsername"',
    'id="inputPassword"',
    'type="submit"',
    'value="Login"',
)


def _cluster_ca_ssl_context(kube: KubeClient) -> ssl.SSLContext:
    """TLS client context trusting "My Cluster CA" (components/certs.py ca_issuer()).

    odh-ca-bundle.crt is the CA that signs the Istio Gateway's https-terminate wildcard
    certificate for *.apps.127.0.0.1.sslip.io (MinIO, the DSPA route, ...), i.e. exactly
    what combined-ca-bundle.crt (SSL_CERT_FILE) teaches workload pods to trust (#89).
    """
    config_map = kube.get_json("/api/v1/namespaces/cert-manager/configmaps/odh-trusted-ca-bundle")
    ca_pem = config_map["data"]["odh-ca-bundle.crt"]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=ca_pem)
    return context


def _condition_true(document: dict, condition_type: str) -> bool:
    conditions = document.get("status", {}).get("conditions") or []
    return any(c.get("type") == condition_type and c.get("status") == "True" for c in conditions)


@pytest.mark.cluster
@pytest.mark.level2
def test_openshift_apiservices_available(kube: KubeClient) -> None:
    """APIServices v1.user.openshift.io and v1.project.openshift.io must be Available.

    Downstream: odh-dashboard's @kubernetes/client-node discovery (userUtils.ts /
    groupsUtils.ts / namespaceUtils.ts all talk to these groups) and opendatahub-tests'
    workbenches/utils.py:19-21 fall back to user.openshift.io/v1/users/~ when
    SelfSubjectReview is unavailable. History: commit 87c52e4 registered the real
    OpenShift User type in components/api-extension; a missing Available condition here
    means every Dashboard login 503s, like the discovery race in issue #82.
    """
    for service_name in ("v1.user.openshift.io", "v1.project.openshift.io"):
        api_service = kube.get_json("/apis/apiregistration.k8s.io/v1/apiservices/" + service_name)
        assert _condition_true(api_service, "Available"), service_name + " is not Available"


@pytest.mark.cluster
@pytest.mark.level2
def test_users_tilde_returns_dynamic_identity_and_supports_table(kube: KubeClient) -> None:
    """/apis/user.openshift.io/v1/users/~ must reflect the requesting ServiceAccount.

    Downstream: odh-dashboard/backend/src/utils/userUtils.ts:58-90 resolves the logged-in
    user via users/~ with the forwarded access token, and opendatahub-tests/
    tests/workbenches/utils.py:19-21 does the same as its pre-4.15 fallback. History:
    commit 87c52e4 made the storage return the dynamic requesting identity (the
    user.openshift.io Get previously answered with a hardcoded kube-admin User), which
    must never regress or every consumer silently sees the wrong user.

    Also proves Table negotiation ("oc get user/group/project" rendering) via the
    Accept: application/json;as=Table header on users/~ and the group/project lists.
    """
    for username in ("admin-user", "ldap-user2"):
        token = kube.create_sa_token("oauth-server", username)
        user = kube.get_json("/apis/user.openshift.io/v1/users/~", token=token)
        assert user["kind"] == "User", username
        assert user["apiVersion"] == "user.openshift.io/v1", username
        assert user["metadata"]["name"] == username, "users/~ must echo the requesting identity"
        assert isinstance(user.get("identities"), list) and user["identities"], username
        assert isinstance(user.get("groups"), list) and user["groups"], username
        table = kube.request(
            "GET", "/apis/user.openshift.io/v1/users/~", token=token, headers=TABLE_ACCEPT_HEADERS
        )
        assert table.status_code == 200, username
        assert table.json()["kind"] == "Table", "oc get user rendering for " + username
    for path in ("/apis/user.openshift.io/v1/groups", "/apis/project.openshift.io/v1/projects"):
        table = kube.request("GET", path, headers=TABLE_ACCEPT_HEADERS)
        assert table.status_code == 200, path
        assert table.json()["kind"] == "Table", "oc get rendering for " + path


@pytest.mark.cluster
@pytest.mark.level2
def test_groups_endpoint_contract(kube: KubeClient) -> None:
    """Groups list/get contract for the Dashboard's admin-group resolution.

    Downstream: odh-dashboard/backend/src/utils/groupsUtils.ts:11-43 - getGroup() reads
    GET /apis/user.openshift.io/v1/groups/{adminGroup} and getAllGroupsByUser() lists
    GET /apis/user.openshift.io/v1/groups; a missing Group makes the Dashboard treat the
    admin group as non-existent (MissingGroupError). History: same api-extension
    registration work as commit 87c52e4; the dedicated-admins group is the group name
    the users/~ response always reports.
    """
    group_list = kube.get_json("/apis/user.openshift.io/v1/groups")
    assert group_list["kind"] == "GroupList"
    group = kube.get_json("/apis/user.openshift.io/v1/groups/dedicated-admins")
    assert group["kind"] == "Group"
    assert group["apiVersion"] == "user.openshift.io/v1"


@pytest.mark.cluster
@pytest.mark.level2
def test_projectrequests_and_projects_lifecycle_with_impersonation(kube: KubeClient) -> None:
    """Project creation via projectrequests, RBAC check, and Project deletion.

    Downstream: ods-ci Projects.resource:183 ("Create Data Science Project From CLI"
    uses oc new-project, which POSTs projectrequests) and the odh-dashboard Cypress
    oc_commands/project.ts helpers do the same; odh-dashboard/backend/src/routes/api/
    namespaces/namespaceUtils.ts:31-43 gates project UI actions on
    selfsubjectaccessreviews against project.openshift.io projects. History: the
    projectrequests/projects/project storages in components/api-extension
    (commit 87c52e4 era) translate Projects to Namespaces, so deleting the Project must
    delete the Namespace underneath.
    """
    project_name = "preflight-projreq-" + secrets.token_hex(3)
    created = kube.post_json(
        "/apis/project.openshift.io/v1/projectrequests",
        {"apiVersion": "project.openshift.io/v1", "kind": "ProjectRequest", "metadata": {"name": project_name}},
        impersonate_user="ldap-user2",
        impersonate_groups=("system:authenticated", "system:authenticated:oauth"),
    )
    try:
        assert created["kind"] == "Project"
        token = kube.create_sa_token("oauth-server", "ldap-user2")
        project = kube.get_json("/apis/project.openshift.io/v1/projects/" + project_name)
        assert project["kind"] == "Project"
        listing = kube.get_json("/apis/project.openshift.io/v1/projects")
        listed_names = [item["metadata"]["name"] for item in listing["items"]]
        assert project_name in listed_names
        review = kube.post_json(
            "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews",
            {
                "apiVersion": "authorization.k8s.io/v1",
                "kind": "SelfSubjectAccessReview",
                "spec": {
                    "resourceAttributes": {"group": "project.openshift.io", "resource": "projects", "verb": "list"}
                },
            },
            token=token,
        )
        assert review["status"]["allowed"] is True, "ldap-user2 must be able to list projects"
    finally:
        kube.delete("/apis/project.openshift.io/v1/projects/" + project_name)

    def namespace_gone() -> bool:
        response = kube.request("GET", "/api/v1/namespaces/" + project_name)
        return response.status_code == 404

    kube.wait_until("Namespace " + project_name + " removed by Project deletion", namespace_gone, timeout=60.0)


@pytest.mark.cluster
@pytest.mark.level1
def test_required_crds_established(kube: KubeClient) -> None:
    """Every fake and third-party CRD the deployment depends on must be Established.

    Downstream: odh-dashboard (imagestreams, routes), odh-notebook-controller
    (notebooks.kubeflow.org, routes), DSPO (datasciencepipelinesapplications), the
    Dashboard CR (dashboards.components.platform.opendatahub.io) and Cypress/ods-ci
    oc commands all assume these kinds exist. History: issue #82 - querying a CRD
    immediately after apply races discovery, and kubectl wait --for=condition=Established
    itself is buggy on .status.conditions: null; deploy.py:270 retries for
    imagestreams.image.openshift.io, this check pins the whole set.
    """
    required_crds = (
        "imagestreams.image.openshift.io",
        "routes.route.openshift.io",
        "oauthclients.oauth.openshift.io",
        "datascienceclusters.datasciencecluster.opendatahub.io",
        "dscinitializations.dscinitialization.opendatahub.io",
        "dashboards.components.platform.opendatahub.io",
        "clusterserviceversions.operators.coreos.com",
        "notebooks.kubeflow.org",
        "datasciencepipelinesapplications.datasciencepipelinesapplications.opendatahub.io",
        "gateways.gateway.networking.k8s.io",
        "httproutes.gateway.networking.k8s.io",
        "tlsroutes.gateway.networking.k8s.io",
    )
    for crd_name in required_crds:
        crd = kube.get_json("/apis/apiextensions.k8s.io/v1/customresourcedefinitions/" + crd_name)
        assert _condition_true(crd, "Established"), crd_name + " is not Established"


@pytest.mark.cluster
@pytest.mark.level3
def test_dsc_dsci_csv_and_dashboard_cr_status_populated(kube: KubeClient) -> None:
    """Fake platform CRs must carry a populated .status like a real rhods-operator would.

    Downstream: opendatahub-tests/conftest.py:306 reads the DSC to pick distribution
    ("OpenShift AI"); odh-notebook-controller's ReconcileElyraRuntimeConfigSecret reads
    the Dashboard CR's status.url to build the DSPA secret, and deploy.py:541 applies
    components/07-dsc-dsci.yaml --subresource=status for exactly that reason (issue
    #18: the Dashboard will not load without conditions on these CRs).
    """
    dsc = kube.get_json("/apis/datasciencecluster.opendatahub.io/v1/datascienceclusters/default-dsc")
    assert dsc["status"]["phase"] == "Ready"
    assert dsc["status"]["installedComponents"]["workbenches"] is True
    assert dsc["status"]["installedComponents"]["data-science-pipelines-operator"] is True
    assert dsc["status"]["components"]["workbenches"]["workbenchNamespace"] == "rhods-notebooks"
    dsci = kube.get_json("/apis/dscinitialization.opendatahub.io/v1/dscinitializations/default-dsci")
    assert dsci["status"]["phase"] == "Ready"
    dashboard = kube.get_json("/apis/components.platform.opendatahub.io/v1alpha1/dashboards/default-dashboard")
    assert dashboard["status"]["url"] == "rhods-dashboard.127.0.0.1.sslip.io"
    csvs = kube.get_json("/apis/operators.coreos.com/v1alpha1/namespaces/redhat-ods-operator/clusterserviceversions")
    succeeded = [csv for csv in csvs["items"] if (csv.get("status") or {}).get("phase") == "Succeeded"]
    assert succeeded, "no Succeeded CSV in redhat-ods-operator"


@pytest.mark.cluster
@pytest.mark.level3
def test_default_storageclass_and_spawn_rbac(kube: KubeClient) -> None:
    """Exactly one default StorageClass plus the Dashboard spawn-time RBAC prerequisites.

    Downstream: odh-dashboard's workbench spawner looks up the default StorageClass by
    the storageclass.kubernetes.io/is-default-class annotation (issue #77: a second
    default class or none at all breaks PVC spawning), and validateNotebookNamespace-
    RoleBinding needs ClusterRole system:image-puller + the rhods-notebooks-image-pullers
    RoleBinding (issue #6, deploy.py:288-317). History: commit 2ca02ba / #125 restored
    the rhods-dashboard ClusterRole rules (persistentvolumeclaims create/get,
    configmaps and secrets create/get/update) that RHOAI 2.25 productization dropped
    and which real clusters get from rhods-operator's notebooksRBACRules().
    """
    classes = kube.get_json("/apis/storage.k8s.io/v1/storageclasses")["items"]
    default_classes = [
        storage_class
        for storage_class in classes
        if (storage_class["metadata"].get("annotations") or {}).get("storageclass.kubernetes.io/is-default-class")
        == "true"
    ]
    assert len(default_classes) == 1, "expected exactly one default StorageClass"
    kube.get_json("/apis/rbac.authorization.k8s.io/v1/clusterroles/system:image-puller")
    kube.get_json("/apis/rbac.authorization.k8s.io/v1/clusterroles/cluster-monitoring-view")
    kube.get_json(
        "/apis/rbac.authorization.k8s.io/v1/namespaces/redhat-ods-applications/rolebindings/"
        + "rhods-notebooks-image-pullers"
    )
    rules = kube.get_json("/apis/rbac.authorization.k8s.io/v1/clusterroles/rhods-dashboard")["rules"]

    def core_verbs(resource: str) -> set[str]:
        collected: set[str] = set()
        for rule in rules:
            if "" in (rule.get("apiGroups") or []) and resource in (rule.get("resources") or []):
                collected.update(rule.get("verbs") or [])
        return collected

    assert {"create", "get"} <= core_verbs("persistentvolumeclaims")
    assert {"create", "get", "update"} <= core_verbs("configmaps")
    assert {"create", "get", "update"} <= core_verbs("secrets")


@pytest.mark.cluster
@pytest.mark.level1
def test_oauth_server_login_page_tls_and_dom_contract(kube: KubeClient) -> None:
    """The oauth-server login page must serve the exact DOM ods-ci and Cypress expect.

    Downstream: ods_ci/tests/Resources/Page/LoginPage.robot (Selenium needs the
    non-empty .pf-c-login div, inputUsername/inputPassword and the provider buttons)
    and the odh-dashboard Cypress loginDialog.ts (type="submit" value="Login").
    History: components/oauth-server/oauth-server.go's handleAuth builds this page;
    issues #68/#89 established the CA story verified below.

    TLS note: the *.apps wildcard certificate presented by the Istio Gateway's
    https-terminate listener is signed by "My Cluster CA", so it verifies strictly
    against odh-ca-bundle.crt. oauth-server.127.0.0.1.sslip.io itself rides the TLS
    Passthrough listener down to the pod's own self-signed CN=localhost certificate
    (components/oauth-server/tls.go) - the same page ods-ci's Chrome opens with
    --ignore-certificate-errors - so that one fetch cannot be CA-verified by design.
    """
    cluster_ca_context = _cluster_ca_ssl_context(kube)
    with httpx2.Client(verify=cluster_ca_context, follow_redirects=False) as strict_client:
        gateway_response = strict_client.get("https://minio.apps.127.0.0.1.sslip.io/minio/health/live")
        assert gateway_response.status_code == 200, "Gateway *.apps wildcard cert must verify against odh-ca-bundle"
    with httpx2.Client(verify=False, follow_redirects=False) as client:
        response = client.get(OAUTH_SERVER_LOGIN_URL)
        assert response.status_code == 200
        for needle in LOGIN_PAGE_NEEDLES:
            assert needle in response.text, "login page DOM is missing " + needle


@pytest.mark.cluster
@pytest.mark.level3
def test_dashboard_oauth_cookie_jar_and_bff_endpoints(kube: KubeClient) -> None:
    """Drive the real OAuth authorization-code flow against the Dashboard's oauth-proxy.

    Proves the custom origin-oauth-proxy from components/origin-oauth-proxy/Dockerfile:18
    is running (its -login-url points at oauth-server.127.0.0.1.sslip.io/auth, and
    -cookie-samesite none), not the stock ose-oauth-proxy. Downstream: ods-ci and the
    odh-dashboard Cypress suites log in through exactly this flow; the backend BFF
    endpoints (userUtils.ts:58-90, dsc.ts) answer 200 only with a valid session.
    History: commit e488d23 / #125 renamed the product to "Red Hat OpenShift AI" in the
    page title, and issue #90 keeps infra namespaces out of the Dashboard project list.
    """
    with httpx2.Client(verify=False, follow_redirects=False) as client:
        start = client.get(DASHBOARD_URL + "/oauth/start")
        assert start.status_code == 302
        login_url = start.headers["location"]
        assert login_url.startswith(OAUTH_SERVER_LOGIN_URL), "must redirect to the fake oauth-server"

        login = client.post(login_url, data={"username": "ldap-admin1", "password": "password"})
        assert login.status_code in (302, 307)
        callback_url = login.headers["location"]
        assert callback_url.startswith(DASHBOARD_URL + "/oauth/callback"), callback_url
        assert "code=" in callback_url

        callback = client.get(callback_url)
        assert callback.status_code == 302
        raw_cookies = [value for key, value in callback.headers.multi_items() if key.lower() == "set-cookie"]
        assert any(
            "_oauth_proxy=" in value and "samesite=none" in value.lower() for value in raw_cookies
        ), "oauth-proxy must set the _oauth_proxy cookie with SameSite=None"

        home = client.get(DASHBOARD_URL + "/")
        assert home.status_code == 200
        assert "Red Hat OpenShift AI" in home.text

        status = client.get(DASHBOARD_URL + "/api/status")
        assert status.status_code == 200
        assert status.json()["kube"]["userName"] == "ldap-admin1"
        config = client.get(DASHBOARD_URL + "/api/config")
        assert config.status_code == 200
        dsc_status = client.get(DASHBOARD_URL + "/api/dsc/status")
        assert dsc_status.status_code == 200

    namespaces = kube.get_json("/api/v1/namespaces", params={"labelSelector": "opendatahub.io/dashboard=true"})
    labeled = {item["metadata"]["name"] for item in namespaces["items"]}
    assert labeled.isdisjoint(PROTECTED_NAMESPACES), "infra namespaces must not be Dashboard projects (#90)"


@pytest.mark.cluster
@pytest.mark.level2
def test_nginx_8443_oc_login_discovery_and_pkce_flow(kube: KubeClient, nginx_oauth_url: str) -> None:
    """The nginx :8443 facade must satisfy "oc login --web"-style PKCE discovery.

    Downstream: ods-ci and opendatahub-tests both bootstrap with
    "oc login --insecure-skip-tls-verify -u <user> -p password 127.0.0.1:8443"
    (.github/workflows/rhoai-in-kind-with-ods-ci.yaml:505) against
    components/opendatahub-tests/nginx.conf, which serves a static
    /.well-known/oauth-authorization-server and proxies everything else to the Kind
    apiserver. History: the oauth-server's Basic/PKCE dance in
    components/oauth-server/oauth-server.go:109-121 mimics library-go's
    request_token.go, minting a real ServiceAccount token for one of the users
    deploy.py:519-530 provisions; the final leg then re-verifies the dynamic
    users/~ identity from commit 87c52e4 through the proxy chain.
    """
    parsed = urlparse(nginx_oauth_url)
    try:
        with socket.create_connection((parsed.hostname or "127.0.0.1", parsed.port or 443), timeout=2.0):
            pass
    except OSError:
        if "CI" not in os.environ:
            pytest.skip("nginx :8443 facade not started in local manual session")
        pytest.fail("nginx :8443 facade is not reachable, but CI starts it unconditionally", pytrace=False)

    with httpx2.Client(verify=False, follow_redirects=False) as client:
        discovery = client.get(nginx_oauth_url + "/.well-known/oauth-authorization-server")
        assert discovery.status_code == 200
        metadata = discovery.json()
        authorization_endpoint = metadata["authorization_endpoint"]
        token_endpoint = metadata["token_endpoint"]
        assert authorization_endpoint
        assert token_endpoint

        auth_query = (
            "?client_id=openshift-challenging-client&response_type=code&code_challenge=testchallenge"
            + "&code_challenge_method=S256&redirect_uri=http://127.0.0.1/callback&state=xyz"
        )
        unauthenticated = client.get(authorization_endpoint + auth_query)
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers["www-authenticate"].startswith("Basic")

        authenticated = client.get(
            authorization_endpoint + auth_query, auth=httpx2.BasicAuth("htpasswd-cluster-admin-user", "password")
        )
        assert authenticated.status_code == 302
        code = parse_qs(urlparse(authenticated.headers["location"]).query)["code"][0]

        token_response = client.post(token_endpoint, data={"code": code})
        assert token_response.status_code == 200
        access_token = token_response.json()["access_token"]

        whoami = client.get(
            nginx_oauth_url + "/apis/user.openshift.io/v1/users/~",
            headers={"Authorization": "Bearer " + access_token},
        )
        assert whoami.status_code == 200
        assert whoami.json()["metadata"]["name"] == "htpasswd-cluster-admin-user"
