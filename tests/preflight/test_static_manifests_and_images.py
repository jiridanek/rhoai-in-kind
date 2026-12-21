"""Static preflight checks S2 and S5: fully rendered manifests and registry image existence.

S2 renders every kustomize overlay and every ArgoCD Application exactly the way deploy.py
and ArgoCD would (remote bases included), then asserts the rendered contracts that the
downstream test suites depend on:
- `odh-dashboard`/Cypress (testWorkbenchImages.cy.ts, testWorkbenchControlSuite.cy.ts),
- `ods-ci` (culler.robot, suite setup),
- `odh-notebook-controller` (components/09-kf-notebooks oauth-proxy args),
- DSPO (dspo-parameters ConfigMap, components/03-kf-pipelines.yaml).

S5 collects every container image referenced by those rendered manifests plus the
workflow/composite-action node/istio images and verifies each exists in its OCI registry
with a linux/amd64 entry, without downloading a single layer byte.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

import httpx2
import pytest
import yaml


KUSTOMIZE_OVERLAY_DIRS = [
    "components/crds",
    "components/01-argocd",
    "components/02-kyverno",
    "components/05-ca-operator",
    "components/08-workbenches",
    "components/09-kf-notebooks",
    "components/api-extension",
    "components/oauth-server",
]
ARGOCD_APPLICATION_MANIFESTS = {
    "components/03-kf-pipelines.yaml": "kf-pipelines",
    "components/04-odh-dashboard.yaml": "odh-dashboard",
}
PLAIN_YAML_MANIFESTS = [
    "components/06-gateway.yaml",
    "components/07-dsc-dsci.yaml",
    "components/10-minio/deploy.yaml",
    "components/11-coredns.yaml",
]
# WHY: named PROXY_IMAGE_REF (not OAUTH_*) because CodeQL
# py/clear-text-logging-sensitive-data taints identifiers matching OAUTH
PROXY_IMAGE_REF = "quay.io/jdanek/origin-oauth-proxy:stable-2.x"
PLACEHOLDER_MARKERS = ("dummy", "_placeholder", ":tag")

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


def _kubectl_kustomize(repo_root: Path, target: Path) -> list[dict]:
    env = {**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"}
    result = subprocess.run(
        ["kubectl", "kustomize", str(target)],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=600,
    )
    assert result.returncode == 0, "kubectl kustomize " + str(target) + " failed:\n" + result.stderr[-2000:]
    return _yaml_docs(result.stdout)


def _kustomize_image_override(entry: str) -> dict:
    """Converts an ArgoCD `old=new` image override into a kustomize images: entry.

    Kustomize requires {name, newName, newTag} or {name, newName, digest} dicts; ArgoCD stores
    the same thing as `registry/repo[:tag][@digest]=registry/repo[:tag][@digest]` strings.
    """
    old, new = entry.split("=", 1)
    name = old.split("@", 1)[0].rsplit(":", 1)[0]
    if "@" in new:
        new_name, digest = new.rsplit("@", 1)
        return {"name": name, "newName": new_name, "digest": digest}
    if ":" in new.rsplit("/", 1)[-1]:
        new_name, new_tag = new.rsplit(":", 1)
        return {"name": name, "newName": new_name, "newTag": new_tag}
    return {"name": name, "newName": new}


def _render_argocd_application(repo_root: Path, application: dict, tmp_dir: Path) -> list[dict]:
    """Renders an ArgoCD Application like ArgoCD itself would: one remote kustomize base.

    Synthesizes a kustomization.yaml with the remote repo//path?ref resource plus the
    Application's patches/images/replicas, so what deploy.py actually deploys through ArgoCD
    is exactly what these static checks inspect.
    """
    source = application["spec"]["source"]
    kustomize = source.get("kustomize") or {}
    repo_url = source["repoURL"].removesuffix(".git")
    resource = (
        repo_url + "//" + source["path"] + "?ref=" + source["targetRevision"]
        + "&timeout=90s&depth=1&submodules=false"
    )
    kustomization: dict[str, Any] = {
        "apiVersion": "kustomize.config.k8s.io/v1beta1",
        "kind": "Kustomization",
        "resources": [resource],
    }
    if kustomize.get("patches"):
        kustomization["patches"] = kustomize["patches"]
    if kustomize.get("images"):
        kustomization["images"] = [_kustomize_image_override(entry) for entry in kustomize["images"]]
    if kustomize.get("replicas"):
        kustomization["replicas"] = kustomize["replicas"]
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / "kustomization.yaml").write_text(yaml.safe_dump(kustomization, sort_keys=False))
    return _kubectl_kustomize(repo_root, tmp_dir)


@pytest.fixture(scope="module")
def rendered_manifests(repo_root: Path, tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[dict]]:
    """Every manifest deploy.py applies, rendered once for the whole module (slow: network)."""
    rendered: dict[str, list[dict]] = {}
    for relative in KUSTOMIZE_OVERLAY_DIRS:
        rendered[relative] = _kubectl_kustomize(repo_root, repo_root / relative)
    for relative, name in ARGOCD_APPLICATION_MANIFESTS.items():
        docs = _yaml_docs((repo_root / relative).read_text(encoding="utf-8"))
        application = next(doc for doc in docs if doc.get("kind") == "Application")
        rendered[relative] = _render_argocd_application(repo_root, application, tmp_path_factory.mktemp(name))
    for relative in PLAIN_YAML_MANIFESTS:
        rendered[relative] = _yaml_docs((repo_root / relative).read_text(encoding="utf-8"))
    return rendered


def _deployment(docs: list[dict], name: str) -> dict:
    return next(
        doc
        for doc in docs
        if doc.get("kind") == "Deployment" and doc.get("metadata", {}).get("name") == name
    )


def _pod_spec(deployment: dict) -> dict:
    return deployment["spec"]["template"]["spec"]

@pytest.mark.static
def test_all_kustomizations_and_argocd_apps_render_without_placeholders(
    rendered_manifests: dict[str, list[dict]],
) -> None:
    """S2: no rendered manifest may still contain unreplaced image placeholders.

    Downstream consumers: odh-dashboard/Cypress spawns workbenches from the 08-workbenches
    ImageStreams (testWorkbenchImages.cy.ts breaks on an unspawnable image, issues #52,
    #111); DSPO reads its images from the dspo-parameters ConfigMap and crash-loops on any
    placeholder value; ods-ci workbench tests then fail far from the root cause (#125:
    the rhoai-2.25 params.env shipped `dummy` values until the configMapGenerator merge).
    """
    hits: list[tuple] = []
    for source, docs in rendered_manifests.items():
        for doc in docs:
            kind = doc.get("kind")
            name = str(doc.get("metadata", {}).get("name", ""))
            if kind == "ImageStream":
                for tag in doc.get("spec", {}).get("tags", []):
                    from_name = str(tag.get("from", {}).get("name", ""))
                    if any(marker in from_name.lower() for marker in PLACEHOLDER_MARKERS):
                        hits.append((source, name, from_name))
            if kind in ("Deployment", "StatefulSet"):
                spec = _pod_spec(doc)
                for container in spec.get("containers", []) + spec.get("initContainers", []):
                    values = [str(container.get("image", ""))] + [str(arg) for arg in container.get("args", [])]
                    for value in values:
                        if value and any(marker in value.lower() for marker in PLACEHOLDER_MARKERS):
                            hits.append((source, name, value))
            if kind == "ConfigMap" and "dspo-parameters" in name:
                for key, value in doc.get("data", {}).items():
                    if isinstance(value, str) and any(marker in value.lower() for marker in PLACEHOLDER_MARKERS):
                        hits.append((source, name, key, value))
    assert not hits, f"unreplaced placeholder images in rendered manifests: {hits}"

@pytest.mark.static
def test_workbench_imagestreams_satisfy_dashboard_and_controller_contracts(
    rendered_manifests: dict[str, list[dict]],
) -> None:
    """S2: workbench ImageStreams must satisfy the dashboard image-picker contract.

    Downstream consumers: odh-dashboard's frontend/src/concepts/notebooks/utils.ts filters
    ImageStreams on the opendatahub.io/notebook-image label and testWorkbenchImages.cy.ts
    asserts the spawner offers s2i-minimal-notebook, s2i-generic-data-science-notebook, and
    code-server-notebook (issues #52, #111); the odh-notebook-controller resolves the same
    tags when it builds notebook pod specs. The current (-n) tag of each pinned workbench
    must resolve to a real registry.redhat.io/rhoai/* image - the upstream rhoai-2.25
    params-latest.env leaves them as `dummy` until the local configMapGenerator merge, and
    older (n-2) tags keep their upstream quay.io/modh digest pins (#125).
    """
    workbenches = rendered_manifests["components/08-workbenches"]
    imagestreams = {
        doc["metadata"]["name"]: doc
        for doc in workbenches
        if doc.get("kind") == "ImageStream"
    }
    for name, doc in imagestreams.items():
        if "notebook" in name:
            label = doc.get("metadata", {}).get("labels", {}).get("opendatahub.io/notebook-image")
            assert label == "true", (
                f"ImageStream {name} must carry opendatahub.io/notebook-image=true;"
                + " odh-dashboard utils.ts filters the spawner image list on exactly this label",
            )
    for name in ("s2i-minimal-notebook", "s2i-generic-data-science-notebook", "code-server-notebook"):
        assert name in imagestreams, f"workbench ImageStream {name} is missing from the render"
        tags = imagestreams[name].get("spec", {}).get("tags", [])
        assert tags, f"workbench ImageStream {name} rendered without tags"
        current_names = [str(tag.get("from", {}).get("name", "")) for tag in tags]
        assert any(
            from_name.startswith("registry.redhat.io/rhoai/") and from_name.endswith(":v2.25")
            for from_name in current_names
        ), (
            f"ImageStream {name} has no current tag pinned to registry.redhat.io/rhoai/*:v2.25;"
            + f" rendered tag sources: {current_names}",
        )

@pytest.mark.static
def test_custom_oauth_proxy_preserved_across_dashboard_notebooks_and_dspo(
    rendered_manifests: dict[str, list[dict]],
) -> None:
    """S2: every component must keep the custom origin-oauth-proxy, not the stock one.

    Downstream consumers: components/origin-oauth-proxy/Dockerfile:18 bakes custom flags
    (-login-url/-redeem-url/-cookie-samesite none) into the ENTRYPOINT that ods-ci and
    odh-dashboard/Cypress login flows depend on; the stock ose-oauth-proxy image lacks them.
    The odh-notebook-controller (components/09-kf-notebooks) passes --oauth-proxy-image into
    every notebook pod it spawns, and DSPO's dspo-parameters ConfigMap feeds IMAGES_OAUTHPROXY
    into the persistence agent sidecar (commit eb84723; zero :latest pins per #125).
    """
    dashboard = rendered_manifests["components/04-odh-dashboard.yaml"]
    dashboard_deployment = _deployment(dashboard, "rhods-dashboard")
    oauth_proxy_container = next(
        container
        for container in _pod_spec(dashboard_deployment)["containers"]
        if container["name"] == "oauth-proxy"
    )
    assert oauth_proxy_container["image"] == PROXY_IMAGE_REF, (
        f"rhods-dashboard oauth-proxy container is {oauth_proxy_container['image']}, not the custom"
        + f" {PROXY_IMAGE_REF} built from components/origin-oauth-proxy/Dockerfile",
    )

    kf_notebooks = rendered_manifests["components/09-kf-notebooks"]
    manager = _deployment(kf_notebooks, "odh-notebook-controller-manager")
    manager_args = [str(arg) for arg in _pod_spec(manager)["containers"][0].get("args", [])]
    assert "--oauth-proxy-image" in manager_args, "odh-notebook-controller-manager must pass --oauth-proxy-image"
    assert PROXY_IMAGE_REF in manager_args, (
        f"odh-notebook-controller-manager must pass {PROXY_IMAGE_REF} as --oauth-proxy-image",
    )

    pipelines = rendered_manifests["components/03-kf-pipelines.yaml"]
    dspo_parameters = next(
        doc
        for doc in pipelines
        if doc.get("kind") == "ConfigMap" and doc["metadata"]["name"].endswith("dspo-parameters")
    )
    assert dspo_parameters["data"]["IMAGES_OAUTHPROXY"] == PROXY_IMAGE_REF, (
        "dspo-parameters IMAGES_OAUTHPROXY must stay the custom origin-oauth-proxy (eb84723)",
    )
    latest_pins = [
        key for key, value in dspo_parameters["data"].items()
        if key.startswith("IMAGES_") and str(value).endswith(":latest")
    ]
    assert not latest_pins, f"dspo-parameters still pins :latest for {latest_pins} (issue #125)"

@pytest.mark.static
def test_dashboard_clusterrole_includes_spawn_core_rbac(
    rendered_manifests: dict[str, list[dict]],
) -> None:
    """S2: the rhods-dashboard ClusterRole must keep the spawn-time core RBAC.

    Downstream consumers: the rhoai-2.25 productized dashboard (commit 2ca02ba, #125) dropped
    the core-resources rule that the community build had, so POST /api/notebooks failed with
    403/400 and odh-dashboard/Cypress testWorkbenchControlSuite.cy.ts could not spawn any
    notebook: the backend needs persistentvolumeclaims create+get
    (readNamespacedPersistentVolumeClaim) plus configmaps/secrets create+get+update
    (verifyEnvVars), mirroring rhods-operator notebooksRBACRules().
    """
    dashboard = rendered_manifests["components/04-odh-dashboard.yaml"]
    clusterrole = next(
        doc
        for doc in dashboard
        if doc.get("kind") == "ClusterRole" and doc["metadata"]["name"] == "rhods-dashboard"
    )
    rules = clusterrole.get("rules", [])

    def grants(api_group: str, resource: str, verbs: set[str]) -> bool:
        for rule in rules:
            if api_group in rule.get("apiGroups", []) and resource in rule.get("resources", []):
                if verbs <= set(rule.get("verbs", [])):
                    return True
        return False

    assert grants("", "persistentvolumeclaims", {"create", "get"}), (
        "rhods-dashboard ClusterRole must grant persistentvolumeclaims create+get;"
        + " without it every POST /api/notebooks returns 403 (commit 2ca02ba, #125)",
    )
    assert grants("", "configmaps", {"create", "get", "update"}), (
        "rhods-dashboard ClusterRole must grant configmaps create+get+update for spawn env vars",
    )
    assert grants("", "secrets", {"create", "get", "update"}), (
        "rhods-dashboard ClusterRole must grant secrets create+get+update for spawn env vars",
    )


@pytest.mark.static
def test_kf_notebook_controller_pod_label_for_ods_ci(
    rendered_manifests: dict[str, list[dict]],
) -> None:
    """S2: the notebook controller pod must carry the label ods-ci's culler waits on.

    Downstream consumers: ods-ci's culler.robot runs
    `oc get pod -l component.opendatahub.io/name=kf-notebook-controller` in
    redhat-ods-applications; without the label patch in components/09-kf-notebooks the
    selector matches nothing and every idle-notebook culling assertion fails.
    """
    kf_notebooks = rendered_manifests["components/09-kf-notebooks"]
    deployment = _deployment(kf_notebooks, "notebook-controller-deployment")
    labels = deployment["spec"]["template"]["metadata"].get("labels", {})
    assert labels.get("component.opendatahub.io/name") == "kf-notebook-controller", (
        f"notebook-controller-deployment pod labels are {labels}; ods-ci culler.robot selects"
        + " component.opendatahub.io/name=kf-notebook-controller",
    )


@pytest.mark.static
def test_kyverno_controllers_render_crd_watcher_with_rbac(
    rendered_manifests: dict[str, list[dict]],
) -> None:
    """S2: both Kyverno controllers must render --crdWatcher=true and its list/watch RBAC.

    Downstream consumers: generate-httproute-for-pipeline and generate-tlsroute-for-notebook map
    their trigger GVKs through the background controller's RESTMapper, which only refreshes on
    the 15m --resyncPeriod poll unless the CRD-watcher informer invalidates its discovery cache
    (kyverno/kyverno#17482). Gateway API's HTTPRoute/TLSRoute CRDs install at "Install Istio"
    in deploy.py, after the controller's first discovery snapshot, and without the watcher every
    generate run failed with "no matches for kind" (issue #96 - the reason deploy.py used to
    restart the whole deployment; the restart was dropped in #139). The admission controller
    needs the same for DataSciencePipelinesApplication, created by DSPO's ArgoCD sync partway
    through deploy.py. install.yaml bakes --crdWatcher=false and grants only `get` on
    customresourcedefinitions in both core ClusterRoles, so the appended --crdWatcher=true must
    stay LAST in the args (Go flag last-wins) and a Kyverno bump that reorders ClusterRole
    rules[] would silently misapply the list/watch patch onto another rule.
    """
    kyverno = rendered_manifests["components/02-kyverno"]
    for name in ("kyverno-admission-controller", "kyverno-background-controller"):
        args = [str(arg) for arg in _pod_spec(_deployment(kyverno, name))["containers"][0].get("args", [])]
        watcher_args = [arg for arg in args if arg.startswith("--crdWatcher=")]
        assert watcher_args and watcher_args[-1] == "--crdWatcher=true", (
            f"{name} must render --crdWatcher=true as its last --crdWatcher arg so it wins over"
            + f" the --crdWatcher=false baked into install.yaml; args: {args}",
        )
    for name in ("kyverno:admission-controller:core", "kyverno:background-controller:core"):
        clusterrole = next(
            doc
            for doc in kyverno
            if doc.get("kind") == "ClusterRole" and doc.get("metadata", {}).get("name") == name
        )
        crd_rules = [
            rule
            for rule in clusterrole.get("rules", [])
            if "apiextensions.k8s.io" in rule.get("apiGroups", [])
            and "customresourcedefinitions" in rule.get("resources", [])
        ]
        assert any({"list", "watch"} <= set(rule.get("verbs", [])) for rule in crd_rules), (
            f"ClusterRole {name} must grant list+watch on customresourcedefinitions for the"
            + " CRD-watcher informer; customresourcedefinitions rules:"
            + f" {[rule.get('verbs') for rule in crd_rules]}",
        )


# -------------------------------------------------------------------------------------- S5 ---

IMAGE_REF_RE = re.compile(
    r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+(?::\d+)?/[a-zA-Z0-9][a-zA-Z0-9._/-]*"
    + r"(?::[a-zA-Z0-9][a-zA-Z0-9._-]*)?(?:@sha256:[0-9a-f]{64})?",
)
BEARER_REALM_RE = re.compile(r'Bearer realm="([^"]+)",service="([^"]+)"')
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


def _parse_image_ref(ref: str) -> tuple[str, str, str]:
    """Splits an image reference into (registry_host, repository, reference).

    docker.io is rewritten to registry-1.docker.io and bare single-segment repositories get
    the library/ prefix, exactly like any OCI client library does.
    """
    base, digest = ref.rsplit("@", 1) if "@" in ref else (ref, None)
    host, _, repository = base.partition("/")
    if "." not in host and ":" not in host and host != "localhost":
        repository = base
        host = "docker.io"
    if host == "docker.io":
        host = "registry-1.docker.io"
    reference = "latest"
    if ":" in repository:
        repository, reference = repository.rsplit(":", 1)
    if "/" not in repository:
        repository = "library/" + repository
    if digest:
        reference = digest
    return host, repository, reference


def _registry_auth(pull_secret_data: dict | None, host: str) -> httpx2.BasicAuth | None:
    """Basic auth for a registry from the pull secret, or None. NEVER log these credentials."""
    if not pull_secret_data:
        return None
    auths = pull_secret_data.get("auths", {})
    entry = auths.get(host) or auths.get("https://" + host)
    if not isinstance(entry, dict) or not entry.get("auth"):
        return None
    username, _, password = base64.b64decode(entry["auth"]).decode().partition(":")
    return httpx2.BasicAuth(username, password)


async def _fetch_token(
    client: httpx2.AsyncClient,
    match: re.Match,
    pull_secret_data: dict | None,
    host: str,
    repository: str,
) -> str:
    realm_url = match.group(1)
    parsed = urllib.parse.urlparse(realm_url)
    # WHY: never send registry BasicAuth over cleartext HTTP even on a malformed challenge
    assert parsed.scheme == "https", f"{host}: token realm {realm_url} is not https"
    response = await client.get(
        realm_url,
        params={"service": match.group(2), "scope": "repository:" + repository + ":pull"},
        auth=_registry_auth(pull_secret_data, host),
    )
    assert response.status_code == 200, f"token endpoint for {host} returned {response.status_code}"
    payload = response.json()
    token = payload.get("token") or payload.get("access_token")
    assert token, f"token endpoint for {host} returned no token"
    return token

async def _assert_images_exist(images: list[str], pull_secret_data: dict | None) -> None:
    """Fetches each manifest (a few KB of JSON, zero layer bytes) and asserts linux/amd64.

    Anonymous tokens are exchanged per (registry, repository) following the
    Www-Authenticate: Bearer header; registry credentials from the pull secret are attached
    only to the token exchange, never logged. Single-manifest images without a multi-arch
    index are checked through their config blob.
    """
    semaphore = asyncio.Semaphore(10)
    tokens: dict[tuple[str, str], str] = {}

    async with httpx2.AsyncClient(timeout=30.0, follow_redirects=True) as client:

        async def check(image: str) -> None:
            host, repository, reference = _parse_image_ref(image)

            async def _get(url: str, headers: dict[str, str] | None = None) -> httpx2.Response:
                token = tokens.get((host, repository))
                if token is not None:
                    headers = {**(headers or {}), "Authorization": "Bearer " + token}
                async with semaphore:
                    response = await client.get(url, headers=headers)
                    if response.status_code == 401:
                        match = BEARER_REALM_RE.search(response.headers.get("www-authenticate", ""))
                        assert match, f"{image}: {host} returned 401 without a Bearer realm"
                        token = await _fetch_token(client, match, pull_secret_data, host, repository)
                        tokens[(host, repository)] = token
                        response = await client.get(
                            url, headers={**(headers or {}), "Authorization": "Bearer " + token}
                        )
                    return response

            url = "https://" + host + "/v2/" + repository + "/manifests/" + reference
            response = await _get(url, {"Accept": MANIFEST_ACCEPT})
            assert response.status_code == 200, (
                f"{image}: registry {host} returned {response.status_code}"
                + f" for {repository}:{reference}"
            )
            manifest = response.json()
            if isinstance(manifest, dict) and isinstance(manifest.get("manifests"), list):
                platforms = {
                    (entry.get("platform", {}).get("os"), entry.get("platform", {}).get("architecture"))
                    for entry in manifest["manifests"]
                }
                assert ("linux", "amd64") in platforms, (
                    f"{image}: multi-arch index has no linux/amd64 entry;"
                    + f" platforms: {sorted(map(str, platforms))}"
                )
            elif (
                isinstance(manifest, dict)
                and isinstance(manifest.get("config"), dict)
                and manifest["config"].get("digest")
            ):
                config_digest = str(manifest["config"]["digest"])
                config_url = "https://" + host + "/v2/" + repository + "/blobs/" + config_digest
                blob_response = await _get(config_url)
                assert blob_response.status_code == 200, (
                    f"{image}: registry {host} returned {blob_response.status_code}"
                    + f" for config blob {config_digest}"
                )
                cfg = blob_response.json()
                # WHY: single-platform pushes from Apple Silicon lack a manifests index and only
                # record architecture in the ~3KB config blob
                assert (cfg.get("os"), cfg.get("architecture")) == ("linux", "amd64"), (
                    f"{image}: image config is {cfg.get('os')}/{cfg.get('architecture')}, not linux/amd64"
                )

        await asyncio.gather(*(check(image) for image in images))


def _collect_rendered_image_refs(rendered: dict[str, list[dict]]) -> set[str]:
    refs: set[str] = set()
    for docs in rendered.values():
        for doc in docs:
            kind = doc.get("kind")
            name = str(doc.get("metadata", {}).get("name", ""))
            if kind == "ImageStream":
                for tag in doc.get("spec", {}).get("tags", []):
                    from_name = tag.get("from", {}).get("name")
                    if from_name:
                        refs.add(str(from_name))
            if kind in ("Deployment", "StatefulSet"):
                spec = _pod_spec(doc)
                for container in spec.get("containers", []) + spec.get("initContainers", []):
                    image = container.get("image")
                    if image and not str(image).startswith("$("):
                        refs.add(str(image))
                    for arg in container.get("args", []):
                        for match in IMAGE_REF_RE.findall(str(arg)):
                            last_segment = match.rsplit("/", 1)[-1]
                            if ":" in last_segment or "@" in match:
                                refs.add(match)
            if kind == "ConfigMap" and "dspo-parameters" in name:
                for key, value in doc.get("data", {}).items():
                    if key.startswith("IMAGES_"):
                        refs.add(str(value))
    return refs


def _collect_workflow_image_refs(repo_root: Path) -> set[str]:
    """kindest/node and istio/pilot refs from workflows and the composite actions they call."""
    refs: set[str] = set()
    for path in [
        *sorted((repo_root / ".github/workflows").glob("*.yaml")),
        *sorted((repo_root / ".github/actions").glob("*/action.y*ml")),
    ]:
        for doc in _yaml_docs(path.read_text(encoding="utf-8")):
            for text in _iter_strings(doc):
                for match in IMAGE_REF_RE.findall(text):
                    if "/kindest/node" in match or "/istio/pilot" in match:
                        refs.add(match)
    return refs

@pytest.mark.static
def test_referenced_container_images_exist_in_registries_for_amd64(
    rendered_manifests: dict[str, list[dict]],
    repo_root: Path,
    pull_secret_data: dict | None,
) -> None:
    """S5: every referenced container image must exist in its registry for linux/amd64.

    Downstream consumers: ods-ci and odh-dashboard/Cypress spawn workbenches from the
    08-workbenches ImageStreams, DSPO starts its operator/api-server/persistence-agent pods
    from dspo-parameters, the odh-notebook-controller injects the oauth-proxy sidecar, and
    the workflows boot the kind node and istiod - a single missing or arm64-only image
    wastes a full CI run hours later (issues #55, #109, #124, #125). This check fetches
    only the manifest JSON (a few KB, zero layer bytes) per image and asserts a linux/amd64
    entry exists in multi-arch indexes, catching Apple-Silicon-only pushes (#124).
    """
    refs = _collect_rendered_image_refs(rendered_manifests)
    refs |= _collect_workflow_image_refs(repo_root)
    refs.add(PROXY_IMAGE_REF)
    assert refs, "no container images collected from rendered manifests - collector is broken"

    redhat_creds = bool(
        pull_secret_data and pull_secret_data.get("auths", {}).get("registry.redhat.io")
    )
    to_check: list[str] = []
    skipped: list[str] = []
    for ref in sorted(refs):
        host = _parse_image_ref(ref)[0]
        if host == "registry.redhat.io" and not redhat_creds:
            skipped.append(ref)
        else:
            to_check.append(ref)

    if skipped:
        print(
            "no registry.redhat.io credentials in the pull secret; skipping",
            len(skipped),
            "Red Hat registry images:",
            ", ".join(skipped),
        )
    assert os.environ.get("CI_REQUIRE_REDHAT_PULL_SECRET") != "1" or not skipped, (
        "CI_REQUIRE_REDHAT_PULL_SECRET=1 but no registry.redhat.io credentials are available;"
        + " the suite cannot verify the Red Hat images it is required to"
    )

    asyncio.run(_assert_images_exist(to_check, pull_secret_data))
