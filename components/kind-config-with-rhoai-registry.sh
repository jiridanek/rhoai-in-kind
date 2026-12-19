#!/usr/bin/env bash
# Render a Kind config with registry.redhat.io authentication injected from
# REDHAT_REGISTRY_PULL_SECRET (a dockerconfigjson document). The credential is
# written only to stdout, so callers can redirect it to a temporary file.
set -euo pipefail

base="${1:-components/00-kind-cluster.yaml}"
if [[ ! -f "$base" ]]; then
    echo "Kind config not found: $base" >&2
    exit 1
fi

cat "$base"

if [[ -z "${REDHAT_REGISTRY_PULL_SECRET:-}" ]]; then
    echo "warning: REDHAT_REGISTRY_PULL_SECRET is empty; registry.redhat.io pulls will be unauthenticated" >&2
    exit 0
fi

auth="$(jq -er '.auths["registry.redhat.io"].auth // empty' <<<"$REDHAT_REGISTRY_PULL_SECRET")"
if [[ -z "$auth" ]]; then
    echo "REDHAT_REGISTRY_PULL_SECRET has no registry.redhat.io auth entry" >&2
    exit 1
fi
if ! jq -e '.auths["registry.redhat.io"].auth | @base64d | contains(":")' > /dev/null <<<"$REDHAT_REGISTRY_PULL_SECRET"; then
    echo "registry.redhat.io auth is not base64(username:password)" >&2
    exit 1
fi

# Kind merges this patch into every node's containerd config. Node-level auth
# covers pods in all namespaces, including project namespaces created later by
# the tests, without having to copy imagePullSecrets into each one.
cat <<EOF

containerdConfigPatches:
  - |-
      [plugins."io.containerd.grpc.v1.cri".registry.configs."registry.redhat.io".auth]
        auth = "$auth"
EOF
