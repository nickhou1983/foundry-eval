# Azure Container Apps 双轨自动评估服务器部署指南（SFI 合规方案）

本目录与 `infra/azure-aca/main.bicep` 提供符合企业 **SFI（Secure Future Initiative）** 订阅策略的云端独立双轨评估服务部署方案：
- **零裸公网 IP 资源**：不创建 `Microsoft.Network/publicIPAddresses` 或开放 `22/tcp`，通过 Azure Container Apps 托管 HTTPS 边缘网关（`443/tcp`，TLS 1.2+，公共信任 CA 证书）对外提供 OTLP 与 Hook 接收；
- **零 Azure 共享密钥**：ACR 镜像拉取、Application Insights OTel 摄入与 Microsoft Foundry 9 指标评估全部通过容器 **System-Assigned Managed Identity** RBAC 免密完成；
- **客户端零后台守护进程**：开发机无需安装 `otelcol-contrib`、无需运行本地 Worker、无需信任自签名证书，仅凭仓库标准库脚本与 256-bit Bearer Token 自动完成端到端双轨上报与评分。

## 架构数据流

```text
开发机 Copilot CLI
  ├─ OTLP Spans (HTTPS + Bearer Token) ──► POST https://<aca-fqdn>/v1/traces
  └─ .github/hooks/agent-eval.json      ──► POST https://<aca-fqdn>/v1/hooks
                                                  │
                      Azure Container App (ca-foundry-eval, 单副本串行队列)
                        ├─ Python 网关鉴权、.agent.md SHA-256 策略校验与 SQLite 入队
                        ├─ 观测轨：本机回环 mTLS (:14318) ─► otelcol-contrib v0.166.0
                        │          └─ Managed Identity ─► Application Insights
                        └─ 评估轨：父子 Span 无损拼接 ─► Managed Identity ─► Microsoft Foundry
                                   ├─ 主轨：spec-planner-main-agentic-suite (9 项内置评估器)
                                   └─ 子轨：code-implementer-child-agentic-suite (9 项内置评估器)
```

## 一键部署步骤

确认本机已执行 `az login` 且 `results/auto-eval/config.json` 已指向目标订阅下的 Foundry 项目与评估组后运行：

```bash
chmod +x deployment/azure-aca/deploy.sh deployment/azure-aca/entrypoint.sh
./deployment/azure-aca/deploy.sh
```

- 若后续仅调整运行参数而无需重新打包镜像，可加 `SKIP_BUILD=1 ./deployment/azure-aca/deploy.sh` 快速复用最新 ACR 镜像。
- 若团队出口为固定静态公网 IP，可通过 `ALLOWED_CIDR="x.x.x.x/32" ./deployment/azure-aca/deploy.sh` 额外开启 ACA 边缘 IP 白名单；在 Microsoft Global Secure Access 等按连接跨网段动态轮换出口 IP 的企业网络下，保持默认配置即可通过 TLS 1.2+ 与 256-bit Bearer Token 安全通行。

## 开发者日常使用与状态查询

1. 启动接入云端自动评估的交互式 Copilot CLI：
   ```bash
   ./results/azure-aca/client/start-copilot-remote.sh --agent spec-planner
   ```
2. 健康检查与远端评估队列实时状态查询：
   ```bash
   python3 -m scripts.auto_evaluate doctor --remote-client
   python3 -m scripts.auto_evaluate status --remote-client
   ```
   `status --remote-client` 返回每条任务的 `route`（`main` / `child`）、`status`、`eval_id`、`run_id`（`evalrun_...`）与 `verdict`。

## 只读评估看板

在 ACA 的 HTTPS 地址后加 `/dashboard`，输入独立的看板令牌。不要使用上报令牌；看板令牌不能调用 Hook、OTLP 或原有状态 API。看板令牌不会保存在浏览器存储中。

- 通过率 = 通过 ÷（通过 + 未通过）。轨道筛选影响统计；结果筛选只影响任务列表。
- 「未通过」是评估器给出的质量判定；「不可评分」「执行失败」「待核对」单独统计。近期失败指标最多分析同轨最近 12 条未通过任务，跳过超过 1 MiB 或无法归属的结果，并显示实际分析条数。点击任务查看 Worker 原因，以及匹配到该任务的主指标、子指标、评分、阈值和评估器理由（详情文件上限 8 MiB）。
- 页面从现有 Worker 的 SQLite 索引和 `tasks/<id>/results.json` 读取，不重新发起评估，不返回原始 Trace、提示词或模型回复。评估器理由本身可能引用样本，请只将看板令牌提供给获准查看这些数据的人。

首次部署时，可生成独立令牌再运行上面的部署脚本；未提供令牌时默认不启用看板。已有线上 Worker 应更新镜像和看板配置，**不要为了增加看板重跑基础设施阶段**。

```bash
mkdir -p results/azure-aca/client
(umask 077; set -C; openssl rand -hex 32 > results/azure-aca/client/dashboard.token)
```

完整部署脚本读取该文件（可用 `DASHBOARD_TOKEN_FILE` 指定其他路径）；Bicep 的 `dashboardBearerToken` 是安全参数，对应 ACA `dashboard-bearer-token` Secret 和 `FOUNDRY_EVAL_DASHBOARD_TOKEN` 环境变量。

如果提供经过验证的历史报告索引（默认 `results/azure-aca/client/dashboard-history.json`，或通过 `DASHBOARD_HISTORY_FILE` 指定），看板会单独显示这些已完成的 Foundry 报告，不并入当前 Worker 统计。索引只包含 `route`、`run_id`、`outcome` 和 Unix 时间戳 `updated`，不应包含原始评估内容。打开历史详情时使用 ACA 托管身份只读查询原有 Foundry 评估组。不应用这个索引替代 Worker 的 Blob 备份。
