#!/usr/bin/env bash
set -euo pipefail

# Deploy and bootstrap the standalone Azure VM Dual-Track Evaluation Server,
# and generate the zero-dependency local client bundle under results/azure-vm/client/.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT_DIR="${REPO_ROOT}/results/azure-vm"
CLIENT_DIR="${OUT_DIR}/client"
mkdir -p "${OUT_DIR}" "${CLIENT_DIR}"
chmod 0700 "${OUT_DIR}" "${CLIENT_DIR}"

RESOURCE_GROUP="${RESOURCE_GROUP:-rg-foundry-eval-demo}"
VM_NAME="${VM_NAME:-foundry-eval-vm}"
VM_SIZE="${VM_SIZE:-Standard_B2als_v2}"
ADMIN_USER="${ADMIN_USER:-azureuser}"
GIT_REPO_URL="${GIT_REPO_URL:-https://github.com/nickhou1983/foundry-eval.git}"
GIT_BRANCH="${GIT_BRANCH:-main}"

LOCAL_CONFIG="${REPO_ROOT}/results/auto-eval/config.json"
if [[ -f "${LOCAL_CONFIG}" ]]; then
  eval "$(python3 - "${LOCAL_CONFIG}" <<'PY'
import json, shlex, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
print("DEFAULT_ENDPOINT=" + shlex.quote(cfg["endpoint"]))
print("DEFAULT_MODEL=" + shlex.quote(cfg["model"]))
print("DEFAULT_APPINSIGHTS_ID=" + shlex.quote(cfg["application_insights_resource_id"]))
print("DEFAULT_MAIN_EVAL_ID=" + shlex.quote(cfg["main_eval_id"]))
print("DEFAULT_CHILD_EVAL_ID=" + shlex.quote(cfg["child_eval_id"]))
print("DEFAULT_MAIN_AGENT=" + shlex.quote(cfg.get("main_agent_name", "spec-planner")))
print("DEFAULT_CHILD_AGENT=" + shlex.quote(cfg.get("child_agent_name", "code-implementer")))
PY
)"
fi

AZURE_AI_PROJECT_ENDPOINT="${AZURE_AI_PROJECT_ENDPOINT:-${DEFAULT_ENDPOINT:?Set AZURE_AI_PROJECT_ENDPOINT}}"
EVAL_MODEL="${EVAL_MODEL:-${DEFAULT_MODEL:?Set EVAL_MODEL}}"
APPINSIGHTS_RESOURCE_ID="${APPINSIGHTS_RESOURCE_ID:-${DEFAULT_APPINSIGHTS_ID:?Set APPINSIGHTS_RESOURCE_ID}}"
MAIN_EVAL_ID="${MAIN_EVAL_ID:-${DEFAULT_MAIN_EVAL_ID:?Set MAIN_EVAL_ID}}"
CHILD_EVAL_ID="${CHILD_EVAL_ID:-${DEFAULT_CHILD_EVAL_ID:?Set CHILD_EVAL_ID}}"
MAIN_AGENT_NAME="${MAIN_AGENT_NAME:-${DEFAULT_MAIN_AGENT:-spec-planner}}"
CHILD_AGENT_NAME="${CHILD_AGENT_NAME:-${DEFAULT_CHILD_AGENT:-code-implementer}}"

FOUNDRY_ACCOUNT_NAME="${FOUNDRY_ACCOUNT_NAME:-$(echo "${AZURE_AI_PROJECT_ENDPOINT}" | sed -E 's#https://([^.]+)\..*#\1#')}"
APPINSIGHTS_NAME="${APPINSIGHTS_NAME:-${APPINSIGHTS_RESOURCE_ID##*/}}"
LOG_ANALYTICS_NAME="${LOG_ANALYTICS_NAME:-$(az monitor app-insights component show --ids "${APPINSIGHTS_RESOURCE_ID}" --query "workspaceResourceId" -o tsv | awk -F/ '{print $NF}')}"

CLIENT_IP="${CLIENT_IP:-$(curl -fsSL https://checkip.amazonaws.com | tr -d '[:space:]')}"
ALLOWED_CIDR="${ALLOWED_CIDR:-${CLIENT_IP}/32}"

SSH_KEY="${OUT_DIR}/id_ed25519"
if [[ ! -f "${SSH_KEY}" ]]; then
  ssh-keygen -t ed25519 -N "" -C "foundry-eval-vm" -f "${SSH_KEY}" >/dev/null
fi
chmod 0600 "${SSH_KEY}"
SSH_PUB_KEY="$(cat "${SSH_KEY}.pub")"

TOKEN_FILE="${CLIENT_DIR}/remote-client.token"
if [[ ! -f "${TOKEN_FILE}" ]]; then
  umask 0077
  openssl rand -hex 32 > "${TOKEN_FILE}"
fi
chmod 0600 "${TOKEN_FILE}"
SERVER_BEARER_TOKEN="$(tr -d '[:space:]' < "${TOKEN_FILE}")"

echo "[1/4] Deploying Bicep infrastructure to resource group ${RESOURCE_GROUP} (allowed CIDR: ${ALLOWED_CIDR})..."
PARAMS_JSON="${OUT_DIR}/bicep-params.json"
python3 - "${PARAMS_JSON}" "${VM_NAME}" "${VM_SIZE}" "${ADMIN_USER}" "${SSH_PUB_KEY}" "${ALLOWED_CIDR}" "${FOUNDRY_ACCOUNT_NAME}" "${APPINSIGHTS_NAME}" "${LOG_ANALYTICS_NAME}" <<'PY'
import json, sys
path, vm_name, vm_size, admin_user, ssh_pub, cidr, foundry_acct, appi_name, law_name = sys.argv[1:]
payload = {
    "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
    "contentVersion": "1.0.0.0",
    "parameters": {
        "vmName": {"value": vm_name},
        "vmSize": {"value": vm_size},
        "adminUsername": {"value": admin_user},
        "adminPublicKey": {"value": ssh_pub},
        "allowedClientCidrs": {"value": [cidr]},
        "foundryAccountName": {"value": foundry_acct},
        "appInsightsName": {"value": appi_name},
        "logAnalyticsWorkspaceName": {"value": law_name},
    },
}
with open(path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
PY
chmod 0600 "${PARAMS_JSON}"

DEPLOY_JSON="$(az deployment group create \
  --resource-group "${RESOURCE_GROUP}" \
  --name "foundry-eval-vm-deploy" \
  --template-file "${REPO_ROOT}/infra/azure-vm/main.bicep" \
  --parameters "@${PARAMS_JSON}" \
  --query "properties.outputs" -o json)"
rm -f "${PARAMS_JSON}"

eval "$(python3 - "${DEPLOY_JSON}" <<'PY'
import json, shlex, sys
out = json.loads(sys.argv[1])
print("VM_PUBLIC_IP=" + shlex.quote(out["publicIpAddress"]["value"]))
print("VM_FQDN=" + shlex.quote(out["fqdn"]["value"]))
print("VM_PRINCIPAL_ID=" + shlex.quote(out["principalId"]["value"]))
print("APPINSIGHTS_CONN_STR=" + shlex.quote(out["appInsightsConnectionString"]["value"]))
PY
)"

cat > "${OUT_DIR}/deployment-info.json" <<EOF
{
  "resource_group": "${RESOURCE_GROUP}",
  "vm_name": "${VM_NAME}",
  "vm_size": "${VM_SIZE}",
  "public_ip": "${VM_PUBLIC_IP}",
  "fqdn": "${VM_FQDN}",
  "principal_id": "${VM_PRINCIPAL_ID}",
  "allowed_cidr": "${ALLOWED_CIDR}",
  "admin_user": "${ADMIN_USER}",
  "ssh_key": "${SSH_KEY}"
}
EOF
chmod 0600 "${OUT_DIR}/deployment-info.json"

SSH_OPTS=(-i "${SSH_KEY}" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)
echo "[2/4] Waiting for SSH readiness on ${ADMIN_USER}@${VM_FQDN} (${VM_PUBLIC_IP})..."
for _ in $(seq 1 24); do
  if ssh "${SSH_OPTS[@]}" "${ADMIN_USER}@${VM_PUBLIC_IP}" "true" >/dev/null 2>&1; then
    break
  fi
  sleep 5
done

echo "[3/4] Uploading code overlay & running server bootstrap..."
OVERLAY_TAR="${OUT_DIR}/repo-overlay.tar.gz"
git -C "${REPO_ROOT}" ls-files --cached --others --exclude-standard -z | COPYFILE_DISABLE=1 tar --no-xattrs --null -czf "${OVERLAY_TAR}" -C "${REPO_ROOT}" --files-from=-

BOOTSTRAP_ENV_LOCAL="${OUT_DIR}/bootstrap.env"
umask 0077
cat > "${BOOTSTRAP_ENV_LOCAL}" <<EOF
VM_PUBLIC_IP=$(printf '%q' "${VM_PUBLIC_IP}")
VM_FQDN=$(printf '%q' "${VM_FQDN}")
SERVER_BEARER_TOKEN=$(printf '%q' "${SERVER_BEARER_TOKEN}")
AZURE_AI_PROJECT_ENDPOINT=$(printf '%q' "${AZURE_AI_PROJECT_ENDPOINT}")
EVAL_MODEL=$(printf '%q' "${EVAL_MODEL}")
APPINSIGHTS_RESOURCE_ID=$(printf '%q' "${APPINSIGHTS_RESOURCE_ID}")
APPLICATIONINSIGHTS_CONNECTION_STRING=$(printf '%q' "${APPINSIGHTS_CONN_STR}")
MAIN_EVAL_ID=$(printf '%q' "${MAIN_EVAL_ID}")
CHILD_EVAL_ID=$(printf '%q' "${CHILD_EVAL_ID}")
MAIN_AGENT_NAME=$(printf '%q' "${MAIN_AGENT_NAME}")
CHILD_AGENT_NAME=$(printf '%q' "${CHILD_AGENT_NAME}")
GIT_REPO_URL=$(printf '%q' "${GIT_REPO_URL}")
GIT_BRANCH=$(printf '%q' "${GIT_BRANCH}")
EOF

scp -q "${SSH_OPTS[@]}" \
  "${OVERLAY_TAR}" \
  "${BOOTSTRAP_ENV_LOCAL}" \
  "${REPO_ROOT}/deployment/azure/bootstrap_vm.sh" \
  "${ADMIN_USER}@${VM_PUBLIC_IP}:/tmp/"
rm -f "${OVERLAY_TAR}" "${BOOTSTRAP_ENV_LOCAL}"

ssh "${SSH_OPTS[@]}" "${ADMIN_USER}@${VM_PUBLIC_IP}" \
  "mv /tmp/repo-overlay.tar.gz /tmp/foundry-eval-repo-overlay.tar.gz && chmod 0600 /tmp/bootstrap.env && bash /tmp/bootstrap_vm.sh /tmp/bootstrap.env && rm -f /tmp/bootstrap_vm.sh"

echo "[4/4] Fetching Gateway CA certificate and configuring local remote client..."
CA_DEST="${CLIENT_DIR}/otel-ca.pem"
ssh "${SSH_OPTS[@]}" "${ADMIN_USER}@${VM_PUBLIC_IP}" "sudo cat /etc/foundry-eval/gateway-ca.pem" > "${CA_DEST}"
chmod 0600 "${CA_DEST}"

REMOTE_URL="https://${VM_FQDN}:4318"
python3 -m scripts.auto_evaluate configure-remote-client \
  --remote-url "${REMOTE_URL}" \
  --ca "${CA_DEST}" \
  --token-file "${TOKEN_FILE}"

cat > "${CLIENT_DIR}/start-copilot-remote.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="\$(cd "\$(dirname "\${BASH_SOURCE[0]}")/../../.." && pwd)"
SESSION_ID="\${COPILOT_EVAL_SESSION_ID:-\$(uuidgen | tr '[:upper:]' '[:lower:]')}"
BEARER_TOKEN="\$(tr -d '[:space:]' < "${TOKEN_FILE}")"

export COPILOT_OTEL_ENABLED=true
export OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true
export OTEL_EXPORTER_OTLP_PROTOCOL=http/json
export OTEL_EXPORTER_OTLP_ENDPOINT="${REMOTE_URL}"
export OTEL_EXPORTER_OTLP_CERTIFICATE="${CA_DEST}"
export NODE_EXTRA_CA_CERTS="${CA_DEST}"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer%20\${BEARER_TOKEN}"
export OTEL_SERVICE_NAME=copilot-cli
export OTEL_RESOURCE_ATTRIBUTES="service.namespace=nickhou1983.foundry-eval"
export FOUNDRY_EVAL_REMOTE_URL="${REMOTE_URL}"
export FOUNDRY_EVAL_CA_FILE="${CA_DEST}"
export FOUNDRY_EVAL_TOKEN_FILE="${TOKEN_FILE}"

cd "\${REPO_ROOT}"
echo "Connected to Azure evaluation server: ${REMOTE_URL} (session=\${SESSION_ID})"
exec copilot --session-id "\${SESSION_ID}" "\$@"
EOF
chmod 0700 "${CLIENT_DIR}/start-copilot-remote.sh"

python3 -m scripts.auto_evaluate doctor --remote-client
echo "Deployment complete! Launch Copilot CLI anytime via: ${CLIENT_DIR}/start-copilot-remote.sh"
