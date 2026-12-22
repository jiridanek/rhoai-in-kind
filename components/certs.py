#!/usr/bin/env python3
import json
import pathlib
import textwrap
import os
import platform
import subprocess
import sys
import time


def self_signed_issuer():
    # This would create a new CA for each certificate, I don't want that
    # language=YAML
    request = textwrap.dedent(
        '''
        apiVersion: cert-manager.io/v1
        kind: Issuer
        metadata:
          name: self-signed-issuer
          namespace: cert-manager
        spec:
          selfSigned: { }
        '''
    )
    pathlib.Path("self-signed-issuer.yaml").write_text(request)
    sh("kubectl apply -f self-signed-issuer.yaml")

def ca_issuer():
    """
    Verify:
    ❯ openssl s_client -showcerts -connect minio-console.apps.127.0.0.1.sslip.io:443 </dev/null | sed -n '/-----BEGIN/,/-----END/p' > server.crt
    ❯ openssl verify -CAfile /Users/jdanek/IdeaProjects/rhoai-in-kind/ca.crt server.crt
    """
    sh("kubectl delete configmap odh-trusted-ca-bundle --namespace=cert-manager --ignore-not-found")
    sh("kubectl delete secret my-cluster-ca-secret --namespace=cert-manager --ignore-not-found")
    sh("kubectl delete issuer my-cluster-ca-issuer --namespace=cert-manager --ignore-not-found")
    sh("kubectl delete certificate sslip-io-certificate --namespace=cert-manager --ignore-not-found")
    sh("kubectl delete secret sslip-tls-secret --namespace=cert-manager --ignore-not-found")

    # language=YAML
    request = textwrap.dedent(
        '''
        apiVersion: cert-manager.io/v1
        kind: Issuer
        metadata:
          name: my-cluster-ca-issuer
          namespace: cert-manager
        spec:
          ca:
            secretName: my-cluster-ca-secret
        '''
    )
    pathlib.Path("my-cluster-ca-issuer.yaml").write_text(request)
    # The apply below goes through the cert-manager admission webhook; before the webhook is
    # actually serving, the API server rejects it with e.g.:
    # Error from server (InternalError): error when creating "my-cluster-ca-issuer.yaml": Internal error occurred: failed calling webhook "webhook.cert-manager.io": failed to call webhook: Post "https://cert-manager-webhook.cert-manager.svc:443/validate?timeout=30s": dial tcp 10.96.78.75:443: connect: connection refused
    # This used to paper over that with a blind 30s apply-retry loop
    # (timeout 30s bash -c 'while ! kubectl apply ...'); wait for the webhook's observable
    # status instead (issue #142), then apply once so a genuine failure surfaces immediately.
    wait_for_cert_manager_webhook()
    sh("kubectl apply -f my-cluster-ca-issuer.yaml")

    # todo: remove dns name from cacert?
    # Issue #94: macOS /usr/bin/openssl (LibreSSL) omits BasicConstraints (CA:TRUE), keyUsage,
    # and subjectKeyIdentifier from `req -x509` unless explicitly configured, which makes
    # cert-manager's CA Issuer reject my-cluster-ca-secret with "signing certificate is not a CA".
    # Even on Linux, where OpenSSL 3+/4+ adds BasicConstraints and SKI by default (though not
    # keyUsage), omitting keyUsage (keyCertSign) makes Python 3.13+ ssl.create_default_context() -
    # which enables VERIFY_X509_STRICT - reject certificates signed by ca.crt with
    # "CA cert does not include key usage extension". Hence the explicit basicConstraints,
    # keyUsage, and subjectKeyIdentifier -addext flags below.
    sh(
        "openssl req -x509 -new -nodes -keyout ca.key -sha256 -days 3650 -out ca.crt"
        + " -subj '/CN=My Cluster CA'"
        + " -addext 'basicConstraints = critical, CA:TRUE'"
        + " -addext 'keyUsage = critical, keyCertSign, cRLSign'"
        + " -addext 'subjectKeyIdentifier = hash'"
        + " -addext 'subjectAltName = DNS:*.apps.127.0.0.1.sslip.io'"
    )
    sh("kubectl create secret tls my-cluster-ca-secret --cert=ca.crt --key=ca.key --namespace=cert-manager --dry-run=client -o yaml | kubectl apply -f -")

    # combined-ca-bundle.crt is what actually gets trusted by workloads (via SSL_CERT_FILE, see
    # policy.yaml's openshift-like-volume-mounts): odh-ca-bundle.crt alone signs *.apps.127.0.0.1.sslip.io
    # (MinIO, DSPA, etc.) but isn't enough on its own - a workbench pod doing `pip install` or `git clone`
    # against the real internet needs the normal system CA bundle too, so we concatenate both.
    system_ca_bundle_path = find_ca_bundle_path()
    with open("combined-ca-bundle.crt", "wb") as combined:
        combined.write(pathlib.Path(system_ca_bundle_path).read_bytes())
        combined.write(b"\n")
        combined.write(pathlib.Path("ca.crt").read_bytes())

    # --server-side (not the default client-side apply): the combined bundle plus the two original
    # keys is well over 256KB, and client-side apply's kubectl.kubernetes.io/last-applied-configuration
    # annotation has a hard 262144-byte cap ("metadata.annotations: Too long"), which client-side apply
    # hit as soon as combined-ca-bundle.crt (a near-duplicate of ca-bundle.crt) was added.
    sh(f"kubectl create configmap odh-trusted-ca-bundle --namespace=cert-manager "
       f"--from-file=odh-ca-bundle.crt=ca.crt --from-file=ca-bundle.crt={system_ca_bundle_path} "
       f"--from-file=combined-ca-bundle.crt=combined-ca-bundle.crt --dry-run=client -o yaml "
       f"| kubectl apply --server-side --force-conflicts -f -")

    ## Option 2: Use trust-manager (The Recommended Method) 🚀

    # language=YAML
    request = textwrap.dedent(
        '''
        apiVersion: cert-manager.io/v1
        kind: Certificate
        metadata:
          name: sslip-io-certificate
          namespace: cert-manager
        spec:
          privateKey:
            # message: 'Existing private key is not up to date for spec: [spec.privateKey.algorithm]'
            #algorithm: ECDSA
            #size: 256
            #encoding: PKCS8
            rotationPolicy: Never
          secretName: sslip-tls-secret # The secret where the cert/key will be stored
          commonName: "*.apps.127.0.0.1.sslip.io"
          dnsNames:
            - "*.apps.127.0.0.1.sslip.io"
          issuerRef:
            name: my-cluster-ca-issuer
            kind: Issuer
        '''
    )
    pathlib.Path("sslip-certificate.yaml").write_text(request)
    sh("kubectl apply -f sslip-certificate.yaml")
    # Status-driven wait on the Certificate's Ready=True condition that fails fast with the
    # actual condition reason/status; kubectl wait here only ever reports a generic
    # "timed out waiting for the condition" (issue #142).
    wait_for_certificate_ready("sslip-io-certificate")

    # One-command CI triage at the end of the certs step: since cert-manager v1.22, -o wide
    # shows the EXPIRATION (.status.notAfter) column (cert-manager/cert-manager#9080), so the
    # CI log shows certificate expirations right after the cert steps (issue #142).
    sh("kubectl get certificate -A -o wide")

def main():
    ca_issuer()

def sh(cmd: str, check=True, stdout: bool = False, stderr: bool = False) -> str | None:
    print(f"$ {cmd}")
    p = subprocess.run(
        f"set -Eeuo pipefail; {cmd}",
        shell=True,
        executable="/bin/bash",
        stdout=subprocess.PIPE if stdout else None,
        stderr=subprocess.PIPE if stderr else None
    )
    sys.stdout.flush()
    if check:
        p.check_returncode()
    if stdout:
        return p.stdout.decode('utf-8')
    return None


def wait_for_cert_manager_webhook(timeout_seconds: float = 30) -> None:
    """Waits until the cert-manager admission webhook can serve a kubectl apply.

    Every cert-manager.io apply in ca_issuer() (Issuer, Certificate) goes through the
    webhook.cert-manager.io admission webhook (ValidatingWebhookConfiguration
    cert-manager-webhook, failurePolicy: Fail): the API server dials
    cert-manager-webhook.cert-manager.svc:443 and verifies the webhook's dynamically
    generated serving cert against the CA bundle that cert-manager's cainjector injects
    into the webhook configuration (annotation cert-manager.io/inject-ca-from-secret:
    cert-manager/cert-manager-webhook-ca). Both prerequisites are observable status, so
    poll them instead of blind-retrying the apply (issue #142):

    - Service endpoints without a ready address -> "dial tcp ...: connect: connection refused"
    - empty webhooks[0].clientConfig.caBundle -> "x509: certificate signed by unknown authority"

    On timeout, fail fast with the actually observed webhook state.
    """
    print(f"Waiting for the cert-manager admission webhook to be serving (timeout {timeout_seconds:.0f}s)...")
    deadline = time.monotonic() + timeout_seconds
    endpoints_ready = False
    ca_bundle_injected = False
    while time.monotonic() < deadline:
        endpoints = _get_json("kubectl get endpoints cert-manager-webhook -n cert-manager -o json")
        endpoints_ready = any(subset.get("addresses") for subset in (endpoints or {}).get("subsets") or [])
        webhook_configuration = _get_json("kubectl get validatingwebhookconfiguration cert-manager-webhook -o json")
        webhooks = (webhook_configuration or {}).get("webhooks") or []
        ca_bundle_injected = bool(webhooks and webhooks[0].get("clientConfig", {}).get("caBundle"))
        if endpoints_ready and ca_bundle_injected:
            print("cert-manager admission webhook is serving: endpoints ready and CA bundle injected.")
            return
        time.sleep(1)
    # Fail fast with the status the API server would see right now (issue #142), not a generic error.
    sh("kubectl get endpoints cert-manager-webhook -n cert-manager -o wide", check=False)
    sh("kubectl -n cert-manager get pods -l app.kubernetes.io/component=webhook -o wide", check=False)
    raise TimeoutError(
        f"cert-manager admission webhook not serving within {timeout_seconds:.0f}s:"
        + f" endpoints ready={endpoints_ready}, CA bundle injected={ca_bundle_injected}"
        + " (Service cert-manager/cert-manager-webhook, ValidatingWebhookConfiguration cert-manager-webhook)"
    )


def wait_for_certificate_ready(name: str, namespace: str = "cert-manager", timeout_seconds: float = 20) -> None:
    """Waits for the Certificate's Ready=True condition instead of a blind timer.

    On success prints status.notAfter - the same data kubectl get certificate -o wide renders
    as the EXPIRATION column since cert-manager v1.22 (cert-manager/cert-manager#9080). On
    timeout, fails fast printing the actual Ready condition status/reason and the -o wide
    triage table instead of kubectl wait's generic "timed out waiting for the condition"
    (issue #142): a Certificate that never becomes Ready is an Issuer/CA problem, and the
    condition says which.
    """
    print(f"Waiting for Certificate {namespace}/{name} to be Ready (timeout {timeout_seconds:.0f}s)...")
    deadline = time.monotonic() + timeout_seconds
    conditions = None
    while time.monotonic() < deadline:
        certificate = _get_json(f"kubectl get certificate {name} -n {namespace} -o json")
        status = (certificate or {}).get("status") or {}
        conditions = status.get("conditions")
        ready = next((c for c in conditions or [] if c.get("type") == "Ready"), None)
        if ready and ready.get("status") == "True":
            print(f"Certificate {namespace}/{name} is Ready=True (notAfter: {status.get('notAfter')}).")
            return
        time.sleep(1)
    # Fail fast with the actual condition status/reason (issue #142).
    sh(f"kubectl get certificate {name} -n {namespace} -o wide", check=False)
    raise TimeoutError(
        f"Certificate {namespace}/{name} not Ready within {timeout_seconds:.0f}s;"
        + f" conditions: {json.dumps(conditions)}"
    )


def _get_json(cmd: str) -> dict | None:
    """Runs a read-only kubectl get -o json poll, returning None while the object is not
    readable yet (absent, or its API still settling)."""
    output = sh(cmd, check=False, stdout=True, stderr=True)
    if not output:
        return None
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def find_ca_bundle_path() -> str | None:
    """
    Finds the path to the system CA bundle, portable across Linux and macOS.
    """
    system = platform.system()

    # --- For Linux ---
    if system == "Linux":
        # A list of common, prioritized paths for Linux distributions
        linux_paths = [
            "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch
            "/etc/pki/tls/certs/ca-bundle.crt",  # Red Hat, Fedora, CentOS
        ]
        for path in linux_paths:
            if os.path.isfile(path):
                return path

    # --- For macOS ---
    elif system == "Darwin":
        # Try system keychain first
        system_bundle = pathlib.Path("macos-native-ca-bundle.pem").resolve().absolute().as_posix()
        sh(
            "security find-certificate -a -p "
            "/System/Library/Keychains/SystemRootCertificates.keychain "
            "> macos-native-ca-bundle.pem"
        )
        if os.path.isfile(system_bundle):
            return system_bundle

        # Fallback to Homebrew OpenSSL if available
        try:
            result = subprocess.run(
                ["brew", "--prefix", "openssl"],
                capture_output=True,
                text=True,
                check=True
            )
            brew_path = os.path.join(result.stdout.strip(), "etc/openssl/cert.pem")
            if os.path.isfile(brew_path):
                return brew_path
        except subprocess.CalledProcessError:
            pass
    # If no path was found, return None
    return None


if __name__ == '__main__':
    main()
