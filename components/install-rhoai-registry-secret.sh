#!/usr/bin/env bash
# Install REDHAT_REGISTRY_PULL_SECRET as a kubernetes.io/dockerconfigjson
# Secret and attach it to the default ServiceAccount in each namespace.
set -euo pipefail

: "${REDHAT_REGISTRY_PULL_SECRET:?set REDHAT_REGISTRY_PULL_SECRET to a dockerconfigjson document}"

namespaces=("$@")
if [[ ${#namespaces[@]} -eq 0 ]]; then
    namespaces=(redhat-ods-applications rhods-notebooks)
fi

secret_file="$(mktemp)"
trap 'rm -f "$secret_file"' EXIT
chmod 600 "$secret_file"
printf '%s' "$REDHAT_REGISTRY_PULL_SECRET" > "$secret_file"

for namespace in "${namespaces[@]}"; do
    kubectl get namespace "$namespace" > /dev/null 2>&1 || kubectl create namespace "$namespace"
    kubectl --namespace "$namespace" create secret generic rhoai-registry-pull-secret --type=kubernetes.io/dockerconfigjson --from-file=.dockerconfigjson="$secret_file" --dry-run=client --output=yaml | kubectl apply --filename=-
    kubectl --namespace "$namespace" patch serviceaccount default --type=merge --patch='{"imagePullSecrets":[{"name":"rhoai-registry-pull-secret"}]}'
done
