#!/usr/bin/env bash
# ==============================================================================
# Script: install-sealed-secrets.sh
# Purpose: Idempotently install/upgrade Bitnami Sealed Secrets controller
# Chart: sealed-secrets/sealed-secrets:2.17.2 | AppVersion: 0.29.0
# Pinned per docs/versions.md
# ==============================================================================
set -euo pipefail

NAMESPACE="kube-system"
CHART_VERSION="2.17.2"
APP_VERSION="0.29.0"
DEPLOYMENT_NAME="sealed-secrets-controller"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
VALUES_FILE="${REPO_ROOT}/platform/sealed-secrets/values.yaml"

export KUBECONFIG="${KUBECONFIG:-${HOME}/.kube/pr-preview.yaml}"

echo "==> [Sealed Secrets Bootstrap] Using KUBECONFIG=${KUBECONFIG}"

# 1. Pre-flight checks
command -v kubectl >/dev/null 2>&1 || { echo "ERROR: kubectl is required." >&2; exit 1; }
command -v helm >/dev/null 2>&1 || { echo "ERROR: helm is required." >&2; exit 1; }

if ! kubectl cluster-info >/dev/null 2>&1; then
  echo "ERROR: Cannot connect to Kubernetes cluster using ${KUBECONFIG}." >&2
  exit 1
fi

# 2. Add Helm repository
echo "==> Adding Sealed Secrets Helm repository..."
helm repo add sealed-secrets https://bitnami-labs.github.io/sealed-secrets --force-update >/dev/null

# 3. Install / Upgrade Helm chart
echo "==> Installing / Upgrading Sealed Secrets (chart v${CHART_VERSION}, app ${APP_VERSION})..."
helm upgrade --install sealed-secrets sealed-secrets/sealed-secrets \
  --version "${CHART_VERSION}" \
  --namespace "${NAMESPACE}" \
  --values "${VALUES_FILE}"

# 4. Wait for controller rollout
echo "==> Waiting for controller deployment '${DEPLOYMENT_NAME}' to become ready..."
kubectl rollout status "deployment/${DEPLOYMENT_NAME}" -n "${NAMESPACE}" --timeout=180s

# 5. Offline DR key backup instruction
echo
echo "==> [Sealed Secrets Bootstrap] Installation completed successfully!"
echo "==> IMPORTANT: Back up the master sealing key offline (NEVER commit it to Git):"
echo "    mkdir -p ~/.config/pr-preview/dr-secrets && chmod 700 ~/.config/pr-preview/dr-secrets"
echo "    kubectl get secret -n ${NAMESPACE} -l sealedsecrets.bitnami.com/sealed-secrets-key -o yaml \\"
echo "      > ~/.config/pr-preview/dr-secrets/sealed-secrets-master.key.yaml"
echo "    chmod 600 ~/.config/pr-preview/dr-secrets/sealed-secrets-master.key.yaml"
echo
echo "    Store an encrypted copy in your password manager or offline vault for disaster recovery."
