# Kubernetes ↔ OpenShift version matrix

Which Kubernetes minor version ships inside each OpenShift release. Used when
picking a kind `node_image` for this repo's local/CI cluster, so that
behavior differences between kind and "real" OpenShift CI stay predictable.

| OpenShift version | Kubernetes version | Notes |
|---|---|---|
| 4.12 (EUS) | 1.25 | |
| 4.13 | 1.26 | |
| 4.14 (EUS) | 1.27 | |
| 4.15 | 1.28 | |
| 4.16 (EUS) | 1.29 | |
| 4.17 | 1.30 | |
| 4.18 (EUS) | 1.31 | |
| 4.19 | 1.32 | |
| 4.20 (EUS) | 1.33 | |
| 4.21 | 1.34 | last OpenShift release on the pre-v1.35 kubelet event-message format |
| 4.22 | 1.35.x | matches this repo's pinned `kindest/node:v1.35.8` (see below); confirmed via real CI job telemetry (`test-pytest-cnv-4.22-*` etc. on actual 4.22.8/4.22.9 clusters running Kubernetes v1.35.6), not just public release notes |
| 5.0 (in active nightly development) | 1.36.x | confirmed via `sd-srep-releases` Slack channel `ClusterImageSet` churn |

## Why this matters here

Kubernetes **v1.35.0** (released 2025-12-17) changed kubelet's `Created`/
`Started` container-lifecycle event messages from `"Created container: <name>"`
/ `"Started container <name>"` to a bare `"Container created"` /
`"Container started"` — the container name is dropped from the message
entirely (it only survives in `event.involvedObject.fieldPath`).

odh-dashboard's Workbench-status "Progress" tab identifies the oauth-proxy
container by string-matching `event.message` for `oauth-proxy`, which can
never match the new message format — so the corresponding progress steps get
stuck `Pending` forever. The fix (odh-dashboard PR #10391: parse
`involvedObject.fieldPath`) only exists on the odh-dashboard v3 stream and its
downstream `rhoai-3.7+` branches; it is absent from everything this repo can
deploy while it must keep testing RHOAI 2.25 (`rhoai-2.25`, and the community
v2.x tail: `v2.38.0`, `v2.38.1-odh`, `v2.38.2-odh`, `stable-2.x`).

That is why this repo's kind `node_image` is pinned to `v1.35.8`
(`.github/actions/kind-cluster/action.yaml`): instead of holding the node
image below 1.35 forever (issue #98's original mitigation),
`components/02-kyverno/container-event-policy.yaml` mutates the two bare
kubelet messages back to the pre-1.35 format at admission time, keeping the
deployed RHOAI 2.25 dashboard untouched. Full investigation: issues #98 and
#140.

**Before bumping `node_image` past v1.34.x** without that policy in place,
confirm the target Kubernetes version is still below 1.35 — the static
preflight suite enforces the pairing
(`tests/preflight/test_static_certs_and_consistency.py`, S4).
