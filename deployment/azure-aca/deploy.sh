#!/usr/bin/env bash
set -euo pipefail

# End-to-end orchestrator to provision and configure the standalone Foundry Dual-Track
# Evaluation Server on Azure Container Apps (SFI-compliant, zero bare Public IP, keyless RBAC).

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LOCAL_CONFIG="${REPO_ROOT}/results/auto-eval/config.json"
OUT_DIR="${REPO_ROOT}/results/azure-aca"
CLIENT_DIR="${OUT_DIR}/client"

APP_NAME="${APP_NAME:-ca-foundry-eval}"
RESOURCE_GROUP="${RESOURCE_GROUP:-}"
LOCATION="${LOCATION:-}"
ALLOWED_CIDR="${ALLOWED_CIDR:-}"

if [[ ! -f "${LOCAL_CONFIG}" ]]; then
  echo "Missing ${LOCAL_CONFIG}. Configure Foundry suites locally first." >&2
  exit 1
fi

install -d -m 0700 "${OUT_DIR}" "${CLIENT_DIR}"

echo "[1/6] Resolving Azure subscription, resource group, and Foundry resources from config.json..."
eval "$(python3 - "${LOCAL_CONFIG}" <<'PY'
import json, re, shlex, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
appi_id = cfg["application_insights_resource_id"]
m = re.match(
    r"^/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/Microsoft\.Insights/components/([^/]+)$",
    appi_id, re.I,
)
if not m:
    raise SystemExit(f"Cannot parse resource group from {appi_id}")
sub_id, rg, appi_name = m.group(1), m.group(2), m.group(3)
ep = cfg["endpoint"]
m_acc = re.match(r"^https://([^.]+)\.services\.ai\.azure\.com/", ep, re.I)
if not m_acc:
    raise SystemExit(f"Cannot parse Foundry account name from {ep}")
pairs = {
    "CFG_SUBSCRIPTION_ID": sub_id,
    "CFG_RESOURCE_GROUP": rg,
    "CFG_APPINSIGHTS_NAME": appi_name,
    "CFG_APPINSIGHTS_ID": appi_id,
    "CFG_FOUNDRY_ACCOUNT": m_acc.group(1),
    "CFG_ENDPOINT": ep,
    "CFG_MODEL": cfg["model"],
    "CFG_MAIN_EVAL_ID": cfg["main_eval_id"],
    "CFG_CHILD_EVAL_ID": cfg["child_eval_id"],
    "CFG_MAIN_AGENT": cfg.get("main_agent_name", "spec-planner"),
    "CFG_CHILD_AGENT": cfg.get("child_agent_name", "code-implementer"),
}
for k, v in pairs.items():
    print(f"{k}={shlex.quote(str(v))}")
PY
)"

RESOURCE_GROUP="${RESOURCE_GROUP:-${CFG_RESOURCE_GROUP}}"
az account set --subscription "${CFG_SUBSCRIPTION_ID}"

if [[ -z "${LOCATION}" ]]; then
  LOCATION="$(az group show -n "${RESOURCE_GROUP}" --query location -o tsv)"
fi

WORKSPACE_ID="$(az resource show --ids "${CFG_APPINSIGHTS_ID}" --query "properties.WorkspaceResourceId" -o tsv)"
LOG_ANALYTICS_NAME="${WORKSPACE_ID##*/}"

EXPLICIT_CIDR="${ALLOWED_CIDR}"
if [[ -n "${EXPLICIT_CIDR}" ]]; then
  INITIAL_CIDRS_JSON="$(python3 -c 'import json,sys; print(json.dumps([c.strip() for c in sys.argv[1].split(",") if c.strip()]))' "${EXPLICIT_CIDR}")"
  CIDR_DISPLAY="${EXPLICIT_CIDR}"
else
  INITIAL_CIDRS_JSON="[]"
  CIDR_DISPLAY="token-authenticated HTTPS (cloud-swg / Global Secure Access safe)"
fi

TOKEN_FILE="${CLIENT_DIR}/remote-client.token"
if [[ ! -f "${TOKEN_FILE}" ]]; then
  umask 0077
  openssl rand -hex 32 > "${TOKEN_FILE}"
  chmod 0600 "${TOKEN_FILE}"
fi
SERVER_BEARER_TOKEN="$(tr -d '[:space:]' < "${TOKEN_FILE}")"
DASHBOARD_TOKEN_FILE="${DASHBOARD_TOKEN_FILE:-${CLIENT_DIR}/dashboard.token}"
DASHBOARD_HISTORY_FILE="${DASHBOARD_HISTORY_FILE:-${CLIENT_DIR}/dashboard-history.json}"
DASHBOARD_BEARER_TOKEN=""
if [[ -f "${DASHBOARD_TOKEN_FILE}" ]]; then
  DASHBOARD_BEARER_TOKEN="$(tr -d '\r\n' < "${DASHBOARD_TOKEN_FILE}")"
  if [[ ! "${DASHBOARD_BEARER_TOKEN}" =~ ^[[:xdigit:]]{64}$ || "${DASHBOARD_BEARER_TOKEN}" == "${SERVER_BEARER_TOKEN}" ]]; then
    echo "Expected a distinct 256-bit hex dashboard token in ${DASHBOARD_TOKEN_FILE}" >&2
    exit 1
  fi
fi
DASHBOARD_PARAM_FILE="$(mktemp "${TMPDIR:-/tmp}/foundry-eval-dashboard-params.XXXXXX")"
BUILD_CTX=""
cleanup_deploy() {
  rm -f -- "${DASHBOARD_PARAM_FILE}"
  if [[ -n "${BUILD_CTX}" ]]; then
    rm -rf -- "${BUILD_CTX}"
  fi
}
trap cleanup_deploy EXIT
DASHBOARD_BEARER_TOKEN="${DASHBOARD_BEARER_TOKEN}" python3 - "${DASHBOARD_HISTORY_FILE}" > "${DASHBOARD_PARAM_FILE}" <<'PY'
import json
import os
from pathlib import Path
import sys

history_path = Path(sys.argv[1])
history = json.dumps(json.loads(history_path.read_text()), separators=(",", ":")) if history_path.is_file() else ""
print(json.dumps({
    "dashboardBearerToken": {"value": os.environ["DASHBOARD_BEARER_TOKEN"]},
    "dashboardHistory": {"value": history},
}))
PY
unset DASHBOARD_BEARER_TOKEN

echo "Target Subscription : ${CFG_SUBSCRIPTION_ID}"
echo "Resource Group      : ${RESOURCE_GROUP} (${LOCATION})"
echo "Container App       : ${APP_NAME}"
echo "Allowed Client CIDR : ${CIDR_DISPLAY}"
echo "Foundry Account     : ${CFG_FOUNDRY_ACCOUNT} / AppInsights: ${CFG_APPINSIGHTS_NAME} / Logs: ${LOG_ANALYTICS_NAME}"

echo "[2/6] Deploying Stage 1 Foundation (ACR, Keyless Blob State, ACA Environment, System Identity & RBAC)..."
FOUNDATION_JSON="$(az deployment group create \
  --resource-group "${RESOURCE_GROUP}" \
  --name "foundry-eval-aca-foundation" \
  --template-file "${REPO_ROOT}/infra/azure-aca/main.bicep" \
  --parameters \
    deployStage="foundation" \
    appName="${APP_NAME}" \
    location="${LOCATION}" \
    foundryAccountName="${CFG_FOUNDRY_ACCOUNT}" \
    appInsightsName="${CFG_APPINSIGHTS_NAME}" \
    logAnalyticsWorkspaceName="${LOG_ANALYTICS_NAME}" \
  --query "properties.outputs" -o json)"

ACR_NAME="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["acrName"]["value"])' <<< "${FOUNDATION_JSON}")"
ACR_LOGIN_SERVER="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["acrLoginServer"]["value"])' <<< "${FOUNDATION_JSON}")"
PRINCIPAL_ID="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["principalId"]["value"])' <<< "${FOUNDATION_JSON}")"
STORAGE_ACCOUNT="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["storageAccountName"]["value"])' <<< "${FOUNDATION_JSON}")"

echo "ACR Registry        : ${ACR_LOGIN_SERVER}"
echo "State Storage       : ${STORAGE_ACCOUNT} (keyless Entra RBAC)"
echo "Managed Identity    : ${PRINCIPAL_ID}"

if [[ "${SKIP_BUILD:-0}" == "1" ]]; then
  FULL_IMAGE="${ACR_LOGIN_SERVER}/foundry-eval-server:latest"
  echo "[3/6] Reusing existing ACR image (${FULL_IMAGE})..."
else
  IMAGE_TAG="$(date -u +%Y%m%d%H%M%S)"
  FULL_IMAGE="${ACR_LOGIN_SERVER}/foundry-eval-server:${IMAGE_TAG}"

  echo "[3/6] Building container image remotely in Azure Container Registry (${FULL_IMAGE})..."
  BUILD_CTX="$(mktemp -d)"
  cp "${REPO_ROOT}/.dockerignore" "${BUILD_CTX}/.dockerignore"
  mkdir -p \
    "${BUILD_CTX}/scripts" \
    "${BUILD_CTX}/.github/agents" \
    "${BUILD_CTX}/.github/hooks" \
    "${BUILD_CTX}/deployment/otel" \
    "${BUILD_CTX}/deployment/azure-aca"
  cp -R "${REPO_ROOT}/scripts/." "${BUILD_CTX}/scripts/"
  cp -R "${REPO_ROOT}/.github/agents/." "${BUILD_CTX}/.github/agents/"
  cp -R "${REPO_ROOT}/.github/hooks/." "${BUILD_CTX}/.github/hooks/"
  cp -R "${REPO_ROOT}/deployment/otel/." "${BUILD_CTX}/deployment/otel/"
  cp -R "${REPO_ROOT}/deployment/azure-aca/." "${BUILD_CTX}/deployment/azure-aca/"
  find "${BUILD_CTX}" -name "__pycache__" -type d -prune -exec rm -rf {} +

  az acr build \
    --registry "${ACR_NAME}" \
    --resource-group "${RESOURCE_GROUP}" \
    --image "foundry-eval-server:${IMAGE_TAG}" \
    --image "foundry-eval-server:latest" \
    --file "${BUILD_CTX}/deployment/azure-aca/Dockerfile" \
    "${BUILD_CTX}"
fi

echo "[4/6] Deploying Stage 2 Container App Revision with HTTPS Ingress..."
APP_JSON="$(az deployment group create \
  --resource-group "${RESOURCE_GROUP}" \
  --name "foundry-eval-aca-app" \
  --template-file "${REPO_ROOT}/infra/azure-aca/main.bicep" \
  --parameters \
    deployStage="app" \
    appName="${APP_NAME}" \
    location="${LOCATION}" \
    allowedClientCidrs="${INITIAL_CIDRS_JSON}" \
    foundryAccountName="${CFG_FOUNDRY_ACCOUNT}" \
    appInsightsName="${CFG_APPINSIGHTS_NAME}" \
    logAnalyticsWorkspaceName="${LOG_ANALYTICS_NAME}" \
    containerImage="${FULL_IMAGE}" \
    projectEndpoint="${CFG_ENDPOINT}" \
    evalModel="${CFG_MODEL}" \
    mainEvalId="${CFG_MAIN_EVAL_ID}" \
    childEvalId="${CFG_CHILD_EVAL_ID}" \
    mainAgentName="${CFG_MAIN_AGENT}" \
    childAgentName="${CFG_CHILD_AGENT}" \
    serverBearerToken="${SERVER_BEARER_TOKEN}" \
  --parameters "@${DASHBOARD_PARAM_FILE}" \
  --query "properties.outputs" -o json)"
APP_FQDN="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["appFqdn"]["value"])' <<< "${APP_JSON}")"
REMOTE_URL="$(python3 -c 'import json,sys; print(json.loads(sys.stdin.read())["appUrl"]["value"])' <<< "${APP_JSON}")"

echo "Container App URL   : ${REMOTE_URL}"

echo "[5/6] Configuring zero-daemon local remote client & generating start-copilot-remote.sh..."
python3 -m scripts.auto_evaluate configure-remote-client \
  --remote-url "${REMOTE_URL}" \
  --token-file "${TOKEN_FILE}"

STATUS_JSON=""
for attempt in $(seq 1 18); do
  if STATUS_JSON="$(python3 -m scripts.auto_evaluate status --remote-client 2>/dev/null)"; then
    break
  fi
  if [[ "${attempt}" -eq 18 ]]; then
    echo "ERROR: Container App status endpoint did not become ready after 18 attempts" >&2
    exit 1
  fi
  echo "Waiting for Container App revision warmup (attempt ${attempt}/18)..."
  sleep 5
done

if [[ -n "${EXPLICIT_CIDR}" ]]; then
  ALLOWED_CIDR="${EXPLICIT_CIDR}"
  echo "Applying explicit client CIDR allowlist: ${ALLOWED_CIDR}..."
  EXISTING_RULES="$(az containerapp ingress access-restriction list -n "${APP_NAME}" -g "${RESOURCE_GROUP}" --query "[].name" -o tsv || true)"
  for rname in ${EXISTING_RULES}; do
    az containerapp ingress access-restriction remove -n "${APP_NAME}" -g "${RESOURCE_GROUP}" --rule-name "${rname}" >/dev/null
  done
  idx=0
  IFS=',' read -ra CIDR_ARR <<< "${ALLOWED_CIDR}"
  for cidr_item in "${CIDR_ARR[@]}"; do
    cidr_trimmed="$(echo "${cidr_item}" | tr -d '[:space:]')"
    [[ -z "${cidr_trimmed}" ]] && continue
    az containerapp ingress access-restriction set \
      -n "${APP_NAME}" \
      -g "${RESOURCE_GROUP}" \
      --rule-name "allow-client-${idx}" \
      --ip-address "${cidr_trimmed}" \
      --action Allow \
      --description "Authorized developer client CIDR" >/dev/null
    idx=$((idx + 1))
  done
else
  ALLOWED_CIDR="token-authenticated-https"
fi

cat > "${CLIENT_DIR}/start-copilot-remote.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="\$(cd "\$(dirname "\${BASH_SOURCE[0]}")/../../.." && pwd)"
TOKEN_FILE="${TOKEN_FILE}"
BEARER_TOKEN="\$(tr -d '[:space:]' < "\${TOKEN_FILE}")"

export FOUNDRY_EVAL_REMOTE_URL="${REMOTE_URL}"
export FOUNDRY_EVAL_TOKEN_FILE="\${TOKEN_FILE}"
export COPILOT_OTEL_ENABLED=true
export OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT="${REMOTE_URL}"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer \${BEARER_TOKEN}"
export COPILOT_OTEL_SERVICE_NAMESPACE=nickhou1983.foundry-eval

cd "\${REPO_ROOT}"
exec copilot "\$@"
EOF
chmod 0700 "${CLIENT_DIR}/start-copilot-remote.sh"

cat > "${OUT_DIR}/deployment-summary.json" <<EOF
{
  "subscription_id": "${CFG_SUBSCRIPTION_ID}",
  "resource_group": "${RESOURCE_GROUP}",
  "location": "${LOCATION}",
  "app_name": "${APP_NAME}",
  "app_fqdn": "${APP_FQDN}",
  "remote_url": "${REMOTE_URL}",
  "acr_login_server": "${ACR_LOGIN_SERVER}",
  "container_image": "${FULL_IMAGE}",
  "storage_account": "${STORAGE_ACCOUNT}",
  "principal_id": "${PRINCIPAL_ID}",
  "allowed_cidr": "${ALLOWED_CIDR}",
  "client_launcher": "${CLIENT_DIR}/start-copilot-remote.sh"
}
EOF
chmod 0600 "${OUT_DIR}/deployment-summary.json"

echo "[6/6] Running end-to-end remote client doctor check (${REMOTE_URL})..."
for attempt in $(seq 1 12); do
  if python3 -m scripts.auto_evaluate doctor --remote-client; then
    break
  fi
  if [[ "${attempt}" -eq 12 ]]; then
    echo "ERROR: Remote doctor failed after 12 attempts" >&2
    exit 1
  fi
  echo "Waiting for Container App revision & TLS ingress warmup (attempt ${attempt}/12)..."
  sleep 5
done

echo ""
echo "=================================================================="
echo "Azure Container Apps Dual-Track Evaluation Server Ready!"
echo "  HTTPS Endpoint : ${REMOTE_URL}"
echo "  IP Allowlist   : ${ALLOWED_CIDR}"
echo "  Start Copilot  : ${CLIENT_DIR}/start-copilot-remote.sh --agent spec-planner"
echo "  Remote Status  : python3 -m scripts.auto_evaluate status --remote-client"
echo "=================================================================="
