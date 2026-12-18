#!/usr/bin/env bash
set -euo pipefail

# Pull the latest .github/agents/*.agent.md policies on the Azure VM and hot-refresh SHA-256 digests
# without restarting foundry-eval-worker.service.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
INFO_FILE="${REPO_ROOT}/results/azure-vm/deployment-info.json"
BRANCH="${1:-main}"

if [[ -d /opt/foundry-eval/repo && -d /var/lib/foundry-eval/state ]]; then
  sudo git -C /opt/foundry-eval/repo fetch origin "${BRANCH}"
  sudo git -C /opt/foundry-eval/repo checkout "${BRANCH}"
  sudo git -C /opt/foundry-eval/repo pull --ff-only origin "${BRANCH}"
  sudo -u foundryeval bash -c 'cd /opt/foundry-eval/repo && set -a && source /etc/foundry-eval/server.env && set +a && /opt/foundry-eval/venv/bin/python -m scripts.auto_evaluate --state /var/lib/foundry-eval/state refresh-policies'
  exit 0
fi

if [[ ! -f "${INFO_FILE}" ]]; then
  echo "Missing ${INFO_FILE}; deploy the VM first or run directly on the server." >&2
  exit 1
fi

eval "$(python3 - "${INFO_FILE}" <<'PY'
import json, shlex, sys
info = json.load(open(sys.argv[1], encoding="utf-8"))
print("VM_IP=" + shlex.quote(info["public_ip"]))
print("ADMIN_USER=" + shlex.quote(info["admin_user"]))
print("SSH_KEY=" + shlex.quote(info["ssh_key"]))
PY
)"

ssh -i "${SSH_KEY}" -o StrictHostKeyChecking=accept-new "${ADMIN_USER}@${VM_IP}" \
  "sudo git -C /opt/foundry-eval/repo fetch origin '${BRANCH}' && sudo git -C /opt/foundry-eval/repo checkout '${BRANCH}' && sudo git -C /opt/foundry-eval/repo pull --ff-only origin '${BRANCH}' && sudo -u foundryeval bash -c 'cd /opt/foundry-eval/repo && set -a && source /etc/foundry-eval/server.env && set +a && /opt/foundry-eval/venv/bin/python -m scripts.auto_evaluate --state /var/lib/foundry-eval/state refresh-policies'"
