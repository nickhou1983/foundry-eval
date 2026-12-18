#!/usr/bin/env bash
set -euo pipefail

# Idempotent Ubuntu 24.04 LTS bootstrap for the standalone Foundry Dual-Track Evaluation Server.
# Expects environment variables (passed via /tmp/foundry-eval-bootstrap.env mode 0600):
#   VM_PUBLIC_IP, VM_FQDN, SERVER_BEARER_TOKEN,
#   AZURE_AI_PROJECT_ENDPOINT, EVAL_MODEL, APPINSIGHTS_RESOURCE_ID,
#   APPLICATIONINSIGHTS_CONNECTION_STRING, MAIN_EVAL_ID, CHILD_EVAL_ID,
#   MAIN_AGENT_NAME, CHILD_AGENT_NAME, GIT_REPO_URL, GIT_BRANCH

BOOTSTRAP_ENV="${1:-/tmp/foundry-eval-bootstrap.env}"
if [[ ! -f "${BOOTSTRAP_ENV}" ]]; then
  echo "Missing bootstrap env file: ${BOOTSTRAP_ENV}" >&2
  exit 1
fi
# shellcheck disable=SC1090
source "${BOOTSTRAP_ENV}"
rm -f "${BOOTSTRAP_ENV}"

OTELCOL_VERSION="0.166.0"
INSTALL_ROOT="/opt/foundry-eval"
ETC_DIR="/etc/foundry-eval"
VAR_DIR="/var/lib/foundry-eval"
STATE_DIR="${VAR_DIR}/state"

echo "[1/7] Installing OS prerequisites and verifying NTP time synchronization..."
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip git curl openssl ca-certificates >/dev/null
sudo timedatectl set-ntp true || true

echo "[2/7] Creating system user and isolated directories..."
if ! id -u foundryeval >/dev/null 2>&1; then
  sudo useradd --system --home-dir "${VAR_DIR}" --shell /usr/sbin/nologin foundryeval
fi
sudo install -d -m 0755 "${INSTALL_ROOT}" "${INSTALL_ROOT}/bin"
sudo install -d -o root -g foundryeval -m 0750 "${ETC_DIR}"
sudo install -d -o foundryeval -g foundryeval -m 0700 "${VAR_DIR}" "${STATE_DIR}" "${VAR_DIR}/collector-storage"

echo "[3/7] Installing pinned OpenTelemetry Collector Contrib v${OTELCOL_VERSION} (linux_amd64)..."
if [[ ! -x "${INSTALL_ROOT}/bin/otelcol-contrib" ]] || ! "${INSTALL_ROOT}/bin/otelcol-contrib" --version | grep -q "${OTELCOL_VERSION}"; then
  TMP_OTEL="$(mktemp -d)"
  ARCHIVE="otelcol-contrib_${OTELCOL_VERSION}_linux_amd64.tar.gz"
  BASE_URL="https://github.com/open-telemetry/opentelemetry-collector-releases/releases/download/v${OTELCOL_VERSION}"
  curl -fsSL "${BASE_URL}/${ARCHIVE}" -o "${TMP_OTEL}/${ARCHIVE}"
  EXPECTED_SHA="$(curl -fsSL "${BASE_URL}/${ARCHIVE}.sha256" | awk '{print $1}')"
  echo "${EXPECTED_SHA}  ${TMP_OTEL}/${ARCHIVE}" | sha256sum -c -
  tar -xzf "${TMP_OTEL}/${ARCHIVE}" -C "${TMP_OTEL}" otelcol-contrib
  sudo install -m 0755 "${TMP_OTEL}/otelcol-contrib" "${INSTALL_ROOT}/bin/otelcol-contrib"
  rm -rf "${TMP_OTEL}"
fi

echo "[4/7] Syncing repository checkout and Python virtual environment..."
if [[ ! -d "${INSTALL_ROOT}/repo/.git" ]]; then
  sudo git clone --branch "${GIT_BRANCH:-main}" "${GIT_REPO_URL}" "${INSTALL_ROOT}/repo"
else
  sudo git -C "${INSTALL_ROOT}/repo" fetch origin
  sudo git -C "${INSTALL_ROOT}/repo" checkout "${GIT_BRANCH:-main}"
  sudo git -C "${INSTALL_ROOT}/repo" pull --ff-only origin "${GIT_BRANCH:-main}" || true
fi
if [[ -f /tmp/foundry-eval-repo-overlay.tar.gz ]]; then
  sudo tar -xzf /tmp/foundry-eval-repo-overlay.tar.gz -C "${INSTALL_ROOT}/repo"
  rm -f /tmp/foundry-eval-repo-overlay.tar.gz
fi
sudo chown -R root:foundryeval "${INSTALL_ROOT}/repo"
sudo chmod -R g+rX "${INSTALL_ROOT}/repo"

if [[ ! -x "${INSTALL_ROOT}/venv/bin/python" ]]; then
  sudo python3 -m venv "${INSTALL_ROOT}/venv"
fi
sudo "${INSTALL_ROOT}/venv/bin/pip" install --quiet --upgrade pip
sudo "${INSTALL_ROOT}/venv/bin/pip" install --quiet \
  "azure-ai-projects>=2.0.0b4" \
  "azure-identity>=1.19.0" \
  "azure-monitor-query>=1.4.0" \
  "openai>=1.68.0"

echo "[5/7] Generating RFC 5280 v3 TLS certificates (Gateway HTTPS + Loopback Collector mTLS)..."
TMP_PKI="$(mktemp -d)"
chmod 0700 "${TMP_PKI}"

if [[ ! -f "${ETC_DIR}/gateway-ca.pem" ]]; then
  cat > "${TMP_PKI}/ca.cnf" <<'EOF'
[req]
distinguished_name = dn
x509_extensions = v3_ca
prompt = no
[dn]
CN = Foundry Eval Gateway Root CA
[v3_ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
EOF
  openssl req -x509 -newkey rsa:3072 -nodes -days 825 \
    -config "${TMP_PKI}/ca.cnf" \
    -keyout "${TMP_PKI}/gateway-ca-key.pem" \
    -out "${TMP_PKI}/gateway-ca.pem" 2>/dev/null
  sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/gateway-ca.pem" "${ETC_DIR}/gateway-ca.pem"
  sudo install -o root -g root -m 0600 "${TMP_PKI}/gateway-ca-key.pem" "${ETC_DIR}/gateway-ca-key.pem"
fi

cat > "${TMP_PKI}/gateway-ext.cnf" <<EOF
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:${VM_FQDN},IP:${VM_PUBLIC_IP},IP:127.0.0.1,DNS:localhost
EOF
openssl req -newkey rsa:2048 -nodes \
  -subj "/CN=${VM_FQDN}" \
  -keyout "${TMP_PKI}/gateway-key.pem" \
  -out "${TMP_PKI}/gateway.csr" 2>/dev/null
sudo openssl x509 -req -days 397 \
  -in "${TMP_PKI}/gateway.csr" \
  -CA "${ETC_DIR}/gateway-ca.pem" \
  -CAkey "${ETC_DIR}/gateway-ca-key.pem" \
  -CAcreateserial \
  -extfile "${TMP_PKI}/gateway-ext.cnf" \
  -out "${TMP_PKI}/gateway-cert.pem" 2>/dev/null
sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/gateway-cert.pem" "${ETC_DIR}/gateway-cert.pem"
sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/gateway-key.pem" "${ETC_DIR}/gateway-key.pem"

if [[ ! -f "${ETC_DIR}/collector-ca.pem" ]]; then
  cat > "${TMP_PKI}/col-ca.cnf" <<'EOF'
[req]
distinguished_name = dn
x509_extensions = v3_ca
prompt = no
[dn]
CN = Foundry Eval Internal Collector CA
[v3_ca]
basicConstraints = critical,CA:TRUE,pathlen:0
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
EOF
  openssl req -x509 -newkey rsa:3072 -nodes -days 825 \
    -config "${TMP_PKI}/col-ca.cnf" \
    -keyout "${TMP_PKI}/collector-ca-key.pem" \
    -out "${TMP_PKI}/collector-ca.pem" 2>/dev/null

  cat > "${TMP_PKI}/col-srv-ext.cnf" <<'EOF'
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1,DNS:localhost
EOF
  openssl req -newkey rsa:2048 -nodes -subj "/CN=127.0.0.1" \
    -keyout "${TMP_PKI}/collector-server-key.pem" -out "${TMP_PKI}/col-srv.csr" 2>/dev/null
  openssl x509 -req -days 397 -in "${TMP_PKI}/col-srv.csr" \
    -CA "${TMP_PKI}/collector-ca.pem" -CAkey "${TMP_PKI}/collector-ca-key.pem" -CAcreateserial \
    -extfile "${TMP_PKI}/col-srv-ext.cnf" -out "${TMP_PKI}/collector-server-cert.pem" 2>/dev/null

  cat > "${TMP_PKI}/col-cli-ext.cnf" <<'EOF'
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = clientAuth
EOF
  openssl req -newkey rsa:2048 -nodes -subj "/CN=foundry-eval-worker" \
    -keyout "${TMP_PKI}/collector-client-key.pem" -out "${TMP_PKI}/col-cli.csr" 2>/dev/null
  openssl x509 -req -days 397 -in "${TMP_PKI}/col-cli.csr" \
    -CA "${TMP_PKI}/collector-ca.pem" -CAkey "${TMP_PKI}/collector-ca-key.pem" -CAcreateserial \
    -extfile "${TMP_PKI}/col-cli-ext.cnf" -out "${TMP_PKI}/collector-client-cert.pem" 2>/dev/null

  sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/collector-ca.pem" "${ETC_DIR}/collector-ca.pem"
  sudo install -o root -g root -m 0600 "${TMP_PKI}/collector-ca-key.pem" "${ETC_DIR}/collector-ca-key.pem"
  sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/collector-server-cert.pem" "${ETC_DIR}/collector-server-cert.pem"
  sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/collector-server-key.pem" "${ETC_DIR}/collector-server-key.pem"
  sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/collector-client-cert.pem" "${ETC_DIR}/collector-client-cert.pem"
  sudo install -o root -g foundryeval -m 0640 "${TMP_PKI}/collector-client-key.pem" "${ETC_DIR}/collector-client-key.pem"
fi
rm -rf "${TMP_PKI}"

echo "[6/7] Writing environment secrets and authorized dual-track configuration..."
TMP_SEC="$(mktemp -d)"
chmod 0700 "${TMP_SEC}"
printf '%s\n' "${SERVER_BEARER_TOKEN}" > "${TMP_SEC}/server.token"
cat > "${TMP_SEC}/server.env" <<EOF
AZURE_AI_PROJECT_ENDPOINT=${AZURE_AI_PROJECT_ENDPOINT}
APPLICATIONINSIGHTS_CONNECTION_STRING=${APPLICATIONINSIGHTS_CONNECTION_STRING}
FOUNDRY_EVAL_STATE=${STATE_DIR}
PYTHONUNBUFFERED=1
EOF
sudo install -o root -g foundryeval -m 0640 "${TMP_SEC}/server.token" "${ETC_DIR}/server.token"
sudo install -o root -g foundryeval -m 0640 "${TMP_SEC}/server.env" "${ETC_DIR}/server.env"
rm -rf "${TMP_SEC}"

sudo -u foundryeval \
  AZURE_AI_PROJECT_ENDPOINT="${AZURE_AI_PROJECT_ENDPOINT}" \
  EVAL_MODEL="${EVAL_MODEL}" \
  APPINSIGHTS_RESOURCE_ID="${APPINSIGHTS_RESOURCE_ID}" \
  MAIN_EVAL_ID="${MAIN_EVAL_ID}" \
  CHILD_EVAL_ID="${CHILD_EVAL_ID}" \
  MAIN_AGENT_NAME="${MAIN_AGENT_NAME:-spec-planner}" \
  CHILD_AGENT_NAME="${CHILD_AGENT_NAME:-code-implementer}" \
  STATE_DIR="${STATE_DIR}" \
  REPO_DIR="${INSTALL_ROOT}/repo" \
  ETC_DIR="${ETC_DIR}" \
  "${INSTALL_ROOT}/venv/bin/python" - <<'PY'
import os
from pathlib import Path
import sys

repo_dir = Path(os.environ["REPO_DIR"])
sys.path.insert(0, str(repo_dir))

from scripts.auto_evaluate import authorized, digest, save
from scripts.trace_content import read_policy

state = Path(os.environ["STATE_DIR"])
main_agent = os.environ["MAIN_AGENT_NAME"]
child_agent = os.environ["CHILD_AGENT_NAME"]
main_policy_path = repo_dir / f".github/agents/{main_agent}.agent.md"
child_policy_path = repo_dir / f".github/agents/{child_agent}.agent.md"
main_pol = read_policy(main_policy_path)
child_pol = read_policy(child_policy_path)

config = {
    "endpoint": os.environ["AZURE_AI_PROJECT_ENDPOINT"],
    "model": os.environ["EVAL_MODEL"],
    "application_insights_resource_id": os.environ["APPINSIGHTS_RESOURCE_ID"],
    "main_eval_id": os.environ["MAIN_EVAL_ID"],
    "child_eval_id": os.environ["CHILD_EVAL_ID"],
    "main_agent_name": main_agent,
    "child_agent_name": child_agent,
    "policy_file": str(main_policy_path.resolve()),
    "policy_sha256": main_pol.sha256,
    "child_policy_file": str(child_policy_path.resolve()),
    "child_policy_sha256": child_pol.sha256,
    "sessions": [],
    "allow_authenticated_sessions": True,
    "allow_content": True,
    "allow_upload_content": True,
    "allow_evaluate": True,
    "evaluation_mode": "jsonl_dual_track",
    "upload_transport": "collector",
    "collector": {
        "endpoint": "https://127.0.0.1:14318",
        "ca_file": str(Path(os.environ["ETC_DIR"]) / "collector-ca.pem"),
        "client_cert": str(Path(os.environ["ETC_DIR"]) / "collector-client-cert.pem"),
        "client_key": str(Path(os.environ["ETC_DIR"]) / "collector-client-key.pem"),
    },
}
config["version"] = digest(config)
authorized(config)
save(state / "config.json", config)
print("Server config.json written and authorized.")
PY

echo "[7/7] Installing systemd units, waiting for Managed Identity RBAC propagation, and starting services..."
sudo install -m 0644 "${INSTALL_ROOT}/repo/deployment/azure/foundry-eval-collector.service" /etc/systemd/system/foundry-eval-collector.service
sudo install -m 0644 "${INSTALL_ROOT}/repo/deployment/azure/foundry-eval-worker.service" /etc/systemd/system/foundry-eval-worker.service
sudo systemctl daemon-reload

# Azure RBAC role assignments can take 15-90s to propagate to IMDS tokens after creation.
for attempt in $(seq 1 18); do
  if sudo -u foundryeval bash -c 'cd /opt/foundry-eval/repo && set -a && source /etc/foundry-eval/server.env && set +a && /opt/foundry-eval/venv/bin/python -m scripts.collector --state /var/lib/foundry-eval/state --binary /opt/foundry-eval/bin/otelcol-contrib --cert /etc/foundry-eval/collector-server-cert.pem --key /etc/foundry-eval/collector-server-key.pem --storage-dir /var/lib/foundry-eval/collector-storage --validate' >/dev/null 2>&1; then
    echo "Managed Identity & Collector validation succeeded on attempt ${attempt}."
    break
  fi
  echo "Waiting for Azure RBAC propagation (attempt ${attempt}/18)..."
  sleep 10
done

sudo systemctl enable foundry-eval-collector.service foundry-eval-worker.service >/dev/null
sudo systemctl restart foundry-eval-collector.service
sleep 2
sudo systemctl restart foundry-eval-worker.service
sleep 2

sudo systemctl is-active --quiet foundry-eval-collector.service
sudo systemctl is-active --quiet foundry-eval-worker.service

sudo -u foundryeval bash -c 'cd /opt/foundry-eval/repo && set -a && source /etc/foundry-eval/server.env && set +a && /opt/foundry-eval/venv/bin/python -m scripts.auto_evaluate --state /var/lib/foundry-eval/state doctor --ca /etc/foundry-eval/gateway-ca.pem --port 4318 --token-file /etc/foundry-eval/server.token'
echo "Bootstrap completed successfully."
