# Azure 独立双轨评估服务器部署指南

本目录与 `infra/azure-vm/main.bicep` 提供将 **Python OTLP 网关/评估 Worker** 与 **`otelcol-contrib` `v0.166.0`** 集中部署到单台 **Azure Ubuntu 24.04 LTS 虚拟机** 的完整方案。部署后，开发者本机**无需安装 `otelcol-contrib`、无需配置 `.venv`、无需执行 `az login`**，仅凭标准库 Python 与环境变量即可实现每次运行自动双轨评估。

## 架构要点

1. **客户端到服务端（公网安全边界）**：
   - NSG 仅允许白名单客户端公网 IP（`/32`）访问 `4318/tcp`（HTTPS OTLP + Hook 网关）与 `22/tcp`（运维 SSH）。
   - 网关强制 TLS 1.2+ 与高熵随机 **Bearer Token**（`hmac.compare_digest` 常数时间校验）：
     - Copilot CLI 通过 `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <token>"` 自动上报 `POST /v1/traces`；
     - 仓库级 `.github/hooks/agent-eval.json` 在开发机本地剥离 Prompt/Response/Transcript，仅将 `EVENT_FIELDS` 与 `COPILOT_TRACEPARENT` 通过 `POST /v1/hooks` 发送至服务端 SQLite 队列。
2. **服务端内部（本机回环与托管身份）**：
   - `foundry-eval-worker.service` 与 `foundry-eval-collector.service` 由 `systemd` 以低权限用户 `foundryeval` 托管。
   - 观测轨通过本机回环 `https://127.0.0.1:14318` mTLS 转发至 `otelcol-contrib`，Collector 使用 `azure_auth`（VM **System-Assigned Managed Identity**）免密写入 Application Insights。
   - 评估轨通过 `DefaultAzureCredential`（VM **System-Assigned Managed Identity**）免密向 Microsoft Foundry 提交 9 项内置评估器评分，并在全局单队列内统一做 35s 串行冷却与 429 自动退避重评。

## 一键部署步骤（管理员执行一次）

在已登录 `az login` 且具备现有 `rg-foundry-eval-demo` 访问权限的管理机执行：

```bash
chmod +x deployment/azure/deploy.sh deployment/azure/bootstrap_vm.sh deployment/azure/sync-policies.sh
./deployment/azure/deploy.sh
```

脚本将自动完成：
1. 部署 `infra/azure-vm/main.bicep`（创建 `Standard_B2als_v2` VM、VNet、Static IP/FQDN、NSG 白名单与 5 项最小权限 RBAC 角色分配）；
2. 初始化 Ubuntu 24.04 环境、校验安装 `otelcol-contrib` `v0.166.0`、签发 v3 TLS/mTLS 证书、启动并自检 `systemd` 双服务；
3. 在本地 `results/azure-vm/client/`（已被 `.gitignore` 保护）生成客户端接入包并写入 `results/auto-eval/remote-client.json`；
4. 自动运行 `python3 -m scripts.auto_evaluate doctor --remote-client` 验证 `/healthz` 与 Bearer Token 鉴权就绪。

## 开发者日常使用（本机零后台进程）

直接运行自动生成的包装脚本即可开启任意新会话并自动触发云端双轨评估：

```bash
./results/azure-vm/client/start-copilot-remote.sh --agent spec-planner
```

若团队新增协作者 IP，只需更新 NSG 的 `AllowClientHTTPS4318` 源地址列表并分发 `otel-ca.pem` 与 `remote-client.token`，在协作者机器上运行一次：

```bash
python3 -m scripts.auto_evaluate configure-remote-client \
  --remote-url "https://<vm-fqdn>:4318" \
  --ca /path/to/otel-ca.pem \
  --token-file /path/to/remote-client.token
python3 -m scripts.auto_evaluate doctor --remote-client
```

## 同步 `.agent.md` 策略更新（免重启热加载）

当 `.github/agents/*.agent.md` 推送更新至 GitHub 后，执行以下命令即可拉取最新策略并热刷新 SHA-256 签名，无需重启 Worker：

```bash
./deployment/azure/sync-policies.sh main
```

## 远端队列状态查看

```bash
SSH_KEY=results/azure-vm/id_ed25519
VM_IP=$(python3 -c 'import json; print(json.load(open("results/azure-vm/deployment-info.json"))["public_ip"])')
ssh -i "${SSH_KEY}" "azureuser@${VM_IP}" \
  "sudo -u foundryeval bash -c 'cd /opt/foundry-eval/repo && /opt/foundry-eval/venv/bin/python -m scripts.auto_evaluate --state /var/lib/foundry-eval/state status'"
```
