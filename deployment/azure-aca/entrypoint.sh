#!/usr/bin/env bash
set -euo pipefail

ETC_DIR="/etc/foundry-eval"
VAR_DIR="/var/lib/foundry-eval"
if [[ -d "${VAR_DIR}/volume" ]]; then
  STATE_DIR="${VAR_DIR}/volume/state"
  STORAGE_DIR="${VAR_DIR}/volume/collector-storage"
else
  STATE_DIR="${VAR_DIR}/state"
  STORAGE_DIR="${VAR_DIR}/collector-storage"
fi
REPO_DIR="/opt/foundry-eval/repo"
OTELCOL_BIN="/opt/foundry-eval/bin/otelcol-contrib"

install -d -m 0700 "${STATE_DIR}" "${STORAGE_DIR}"
chmod 0700 "${ETC_DIR}" "${VAR_DIR}" "${STATE_DIR}" "${STORAGE_DIR}"

if [[ -z "${FOUNDRY_EVAL_SERVER_TOKEN:-}" ]]; then
  echo "FATAL: FOUNDRY_EVAL_SERVER_TOKEN is required" >&2
  exit 1
fi

umask 0077
printf '%s\n' "${FOUNDRY_EVAL_SERVER_TOKEN}" > "${ETC_DIR}/server.token"
chmod 0600 "${ETC_DIR}/server.token"
unset FOUNDRY_EVAL_SERVER_TOKEN

# 1. Generate loopback mTLS PKI for Worker <-> OpenTelemetry Collector (127.0.0.1:14318)
TMP_PKI="$(mktemp -d)"
chmod 0700 "${TMP_PKI}"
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
  -keyout "${ETC_DIR}/collector-ca-key.pem" \
  -out "${ETC_DIR}/collector-ca.pem" 2>/dev/null

cat > "${TMP_PKI}/col-srv-ext.cnf" <<'EOF'
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:127.0.0.1,DNS:localhost
EOF
openssl req -newkey rsa:2048 -nodes -subj "/CN=127.0.0.1" \
  -keyout "${ETC_DIR}/collector-server-key.pem" -out "${TMP_PKI}/col-srv.csr" 2>/dev/null
openssl x509 -req -days 397 -in "${TMP_PKI}/col-srv.csr" \
  -CA "${ETC_DIR}/collector-ca.pem" -CAkey "${ETC_DIR}/collector-ca-key.pem" -CAcreateserial \
  -extfile "${TMP_PKI}/col-srv-ext.cnf" -out "${ETC_DIR}/collector-server-cert.pem" 2>/dev/null

cat > "${TMP_PKI}/col-cli-ext.cnf" <<'EOF'
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = clientAuth
EOF
openssl req -newkey rsa:2048 -nodes -subj "/CN=foundry-eval-worker" \
  -keyout "${ETC_DIR}/collector-client-key.pem" -out "${TMP_PKI}/col-cli.csr" 2>/dev/null
openssl x509 -req -days 397 -in "${TMP_PKI}/col-cli.csr" \
  -CA "${ETC_DIR}/collector-ca.pem" -CAkey "${ETC_DIR}/collector-ca-key.pem" -CAcreateserial \
  -extfile "${TMP_PKI}/col-cli-ext.cnf" -out "${ETC_DIR}/collector-client-cert.pem" 2>/dev/null
rm -rf "${TMP_PKI}"
chmod 0600 "${ETC_DIR}"/*.pem

# 2. Restore persisted SQLite queue & evaluation task artifacts from keyless Azure Blob Storage
python3 -m scripts.blob_state_sync restore --state "${STATE_DIR}"

# 3. Write signed authorized dual-track server configuration
STATE_DIR="${STATE_DIR}" REPO_DIR="${REPO_DIR}" ETC_DIR="${ETC_DIR}" python3 - <<'PY'
import os
from pathlib import Path
import sys

repo_dir = Path(os.environ["REPO_DIR"])
sys.path.insert(0, str(repo_dir))

from scripts.auto_evaluate import authorized, digest, save
from scripts.trace_content import read_policy

state = Path(os.environ["STATE_DIR"])
etc_dir = Path(os.environ["ETC_DIR"])
main_agent = os.environ.get("MAIN_AGENT_NAME", "spec-planner")
child_agent = os.environ.get("CHILD_AGENT_NAME", "code-implementer")
main_policy_path = repo_dir / f".github/agents/{main_agent}.agent.md"
child_policy_path = repo_dir / f".github/agents/{child_agent}.agent.md"
main_pol = read_policy(main_policy_path)
child_pol = read_policy(child_policy_path)

config = {
    "endpoint": os.environ["AZURE_AI_PROJECT_ENDPOINT"],
    "model": os.environ.get("EVAL_MODEL", "gpt-5-mini-eval"),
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
        "version": "0.166.0",
        "endpoint": "https://127.0.0.1:14318",
        "ca_file": str((etc_dir / "collector-ca.pem").resolve()),
        "client_cert": str((etc_dir / "collector-client-cert.pem").resolve()),
        "client_key": str((etc_dir / "collector-client-key.pem").resolve()),
    },
}
config["version"] = digest(config)
save(state / "config.json", config)
authorized(config)
print("aca-entrypoint: authorized dual-track config.json verified.", flush=True)
PY

# 4. Start loopback mTLS OpenTelemetry Collector Contrib v0.166.0
python3 -m scripts.collector \
  --state "${STATE_DIR}" \
  --binary "${OTELCOL_BIN}" \
  --cert "${ETC_DIR}/collector-server-cert.pem" \
  --key "${ETC_DIR}/collector-server-key.pem" \
  --storage-dir "${STORAGE_DIR}" &
COLLECTOR_PID=$!

for _ in $(seq 1 40); do
  if ! kill -0 "${COLLECTOR_PID}" 2>/dev/null; then
    echo "FATAL: OpenTelemetry Collector exited during startup" >&2
    wait "${COLLECTOR_PID}" || true
    exit 1
  fi
  if curl -fsS http://127.0.0.1:13133/ >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
curl -fsS http://127.0.0.1:13133/ >/dev/null

# 5. Start background keyless Blob state snapshot daemon
python3 -m scripts.blob_state_sync daemon --state "${STATE_DIR}" --interval 20 &
SYNC_PID=$!

# 6. Start Dual-Track Evaluation Gateway & Worker (behind ACA HTTPS Envoy ingress)
python3 -m scripts.auto_evaluate \
  --state "${STATE_DIR}" \
  worker \
  --behind-tls-proxy \
  --bind-host 0.0.0.0 \
  --port 4318 \
  --token-file "${ETC_DIR}/server.token" &
WORKER_PID=$!

shutdown_all() {
  echo "aca-entrypoint: shutting down worker, collector, and flushing final state snapshot..." >&2
  kill -TERM "${WORKER_PID}" 2>/dev/null || true
  wait "${WORKER_PID}" 2>/dev/null || true
  kill -TERM "${COLLECTOR_PID}" 2>/dev/null || true
  wait "${COLLECTOR_PID}" 2>/dev/null || true
  kill -TERM "${SYNC_PID}" 2>/dev/null || true
  wait "${SYNC_PID}" 2>/dev/null || true
}
trap 'shutdown_all; exit 0' SIGTERM SIGINT

wait -n "${COLLECTOR_PID}" "${WORKER_PID}"
EXIT_CODE=$?
echo "aca-entrypoint: primary service exited with code ${EXIT_CODE}; cleaning up..." >&2
shutdown_all
exit "${EXIT_CODE:-1}"
