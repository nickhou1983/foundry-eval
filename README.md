# Copilot Agent × Microsoft Foundry 评估实验

用同一组任务学习如何评估 **GitHub Copilot CLI / App 中的 Agent 输出**：
先离线理解数据集与评分，再把经过审查的回答提交给 Microsoft Foundry。

**本仓库不是把 Copilot 部署到 Foundry，也不使用 PR 的 Agent assessment。**
Foundry 在这里是评估平台，Copilot 是被评估的外部系统。

## 1. 十分钟离线实验

需要 Python 3.10+，不需要 Azure、登录或第三方依赖：

```bash
python3 scripts/evaluate.py offline
```

打开 `results/offline.json`，查看每条回答的 `passed`、`reason` 和客户端汇总。
预期 CLI 为 2/3、App 为 1/3。**这些回答全部是人为编写的演示数据，
故意包含错误；它们不能证明 CLI 比 App 更好。**

| 文件 | 用途 |
| --- | --- |
| `data/cases.jsonl` | 3 个固定任务、参考答案与期望行为 |
| `data/demo-responses.jsonl` | CLI/App 各 3 条合成回答 |
| `scripts/evaluate.py` | 离线检查、云请求预览、提交和结果获取 |

离线检查只判断回答是否为独立 JSON 且严格匹配期望对象：
键顺序和数字 `6` / `6.0` 不影响结果，额外字段、Markdown 包裹、错误类型会失败。
这不是 LLM judge，不评估工具轨迹、代码修改、推理过程或真实任务完成度。
加入负例能帮助理解“回答正确”与“输出格式合规”的区别。

## 2. 在 CLI 和 App 中采集真实回答

逐条把 `data/cases.jsonl` 的 `query` 原样发给两个客户端。
CLI 可使用 `copilot -p '任务文本'`；App 在新会话中粘贴同一任务。
这些任务只需阅读提示中的代码或事实，不需要自动授予工具执行权限。

手动新建 `captures/responses.jsonl`，将每次的**最终回答**完整写入 `response`
字符串（用合法 JSON 转义换行和引号），设置 `synthetic: false`：

```json
{"case_id":"even-sum","client":"cli","response":"{\"result\":6}","synthetic":false}
{"case_id":"even-sum","client":"app","response":"{\"result\":6}","synthetic":false}
```

```bash
python3 scripts/evaluate.py offline --responses captures/responses.jsonl \
  --output results/real-offline.json
```

可以先录一个任务，但每个 `(case_id, client)` 在一个文件中只能出现一次。
跨客户端比较时使用相同任务集合；报告的 `paired_cases` 列出双方都有的任务。
不要比较不同任务集合的汇总通过率。

固定模型、Agent instructions、权限、仓库提交和上下文；每个任务使用新会话。
在本地实验记录中保存 CLI/App 版本及模型，重复实验使用不同回答文件和结果路径。
不要把客户端差异与模型、配置或随机性差异混淆；3 个任务仅用于入门，不用于排名。

## 3. 准备 Foundry（已有订阅、尚无项目）

本仓库**不自动创建资源**。按官方说明完成：

1. [创建 Foundry 项目](https://learn.microsoft.com/en-us/azure/foundry/how-to/create-projects)，选择支持评估的区域。
2. 部署支持 chat completion 的评估模型；记录**部署名称**，不是模型系列名。
3. 按[云评估前置条件](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/cloud-evaluation)配置身份与权限。
   当前文档使用 Foundry User（部分界面仍显示 Azure AI User）；还需查看
   [评估权限说明](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/evaluation-permissions)。

模型部署和评估可能产生 Azure 费用。选择合适的区域与数据驻留设置，不要上传
密钥、私有源码、内部提示、个人信息或未经批准的会话内容。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-foundry.txt
az login
export AZURE_AI_PROJECT_ENDPOINT='https://<account>.services.ai.azure.com/api/projects/<project>'
export AZURE_AI_MODEL_DEPLOYMENT_NAME='<judge-deployment-name>'
```

脚本使用 `DefaultAzureCredential`，本地可使用 Azure CLI 登录身份；不需要在代码中存储 API key。
只在需要云端评估时安装这组依赖。项目端点、部署名称以实际资源为准。

## 4. 从本地数据到 Foundry 评分

先在本地生成请求预览，不联网、不需要 SDK。尚无模型部署时可用占位名称：

```bash
python3 scripts/evaluate.py prepare --model judge-placeholder
```

打开 `results/prepare.json`。真实回答可通过 `--responses captures/responses.jsonl` 指定。
确认内容允许发送到 Azure，再用真实部署名称提交：

```bash
python scripts/evaluate.py submit --allow-upload
python scripts/evaluate.py results
```

上述默认命令提交**合成演示回答**；真实实验在 `submit` 时加
`--responses captures/responses.jsonl`。`--allow-upload` 是显式上传确认，
不是脱敏功能；脚本不会读取其他会话或自动导出 App 数据。

提交后 `results/submit.json` 保存项目端点、evaluation ID 和 run ID。
`results` 获取一次状态；尚未完成返回退出码 2，稍后重复此命令，
**不要重复 submit**。完成后在 `results/foundry-results.json` 保存全部分页结果，
控制台输出服务返回的 `report_url`。失败或取消会明确报错并保存状态。
提交中断时先检查保存的 ID 和门户状态；缺失 run ID 的记录不能用于结果查询。

这里采用 Foundry **precomputed-response dataset evaluation**：
不会再次调用 Copilot，也不需要 Foundry Agent name。
请求通过 `file_content` 的 `item` 包装传入数据，并用 `{{item.query}}` /
`{{item.response}}` 映射给 `builtin.coherence` 和 `builtin.relevance`。

**这两项云端指标评估连贯性和相关性，不等于代码正确性或任务成功。**
`ground_truth` 和 `expected_behavior` 保留为后续自定义 rubric 的数据，
首版内置指标没有消费它们。比较离线失败样本与云端理由：
“说得通但答案错”的回答可能仍获得较高质量评分。
云端结果保留 evaluator 原始分数、阈值和理由，不把不同量表混成一个总分。

## 5. 进阶：遥测不是评估

当前 GitHub 官方文档描述了 CLI 与 App 共享运行时的 OpenTelemetry 支持，
包括 `invoke_agent`、`chat` 和 `execute_tool` span。但具体能力取决于安装版本、
启动环境和组织策略，**不能假定 App 自动继承终端环境变量**。

CLI 可先对无敏感信息的教学任务启用本地文件导出：

```bash
mkdir -p captures
COPILOT_OTEL_FILE_EXPORTER_PATH="$PWD/captures/cli-otel.jsonl" \
OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT=SPAN_ONLY \
copilot -p '只回复 hello'
```

`SPAN_ONLY` 会启用内容采集，可能记录提示、源码及工具输入输出。
仅在批准的教学环境中使用；先检查文件是否实际生成且含目标 invocation。
App 请依照官方文档配置受支持的启动环境或企业 managed settings，再验证遥测，
不能仅因设置了变量就宣称接入成功。

首版**不解析原始 OTel 文件、不自动采集 App、不配置 Collector 或持续监控**。
导出 JSONL 不能直接作为本仓库回答数据集或 Foundry 评分输入。
下一阶段需明确 span 格式、顶层/子 Agent 关系、多轮边界、最终回答选择和脱敏规则，
再做转换并关联 `trace_id` / `span_id`。

延迟、token 使用量和工具失败率属于可观测性；任务是否完成需要测试或 evaluator。
不要把 `github.copilot.cost` 当美元金额，或把 root span 与子 span 的 token 总量重复相加。
真正的 coding-agent 评估还需独立执行代码测试、检查 diff 与工具调用证据；
仅凭 Agent 声称“测试通过”不能作为验证证据。

## 参考与边界

接口按 2026-12-07 查阅的官方文档编写；云端需要实际 Foundry 项目，
本仓库不附带真实云运行结果。

- [Foundry 云评估 SDK 与前置条件](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/cloud-evaluation)
- [评估预生成回答数据集](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/cloud-evaluation-datasets)
- [获取云评估结果](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/cloud-evaluation-results)
- [GitHub Copilot OpenTelemetry 配置与信号](https://docs.github.com/en/copilot/reference/enterprise-administrators/opentelemetry-reference)

开发时运行：`python3 -m unittest discover -s tests -v`。