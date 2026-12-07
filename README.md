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

## 3. 准备 Foundry

评估脚本不创建资源。可以使用下方的基础设施模板，或按官方说明手动完成：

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

### 使用仓库中的基础设施模板

`deployment/foundry` 来自 Microsoft 的
[azd-ai-starter-basic](https://github.com/Azure-Samples/azd-ai-starter-basic)，保留其 MIT 许可证。
模型配置在 `azure.yaml`，通过 `azd provision` 与 Foundry 账号/项目一起部署：
`gpt-5-mini-eval`，模型版本 `2025-08-07`，Global Standard，capacity 10
（约 10,000 TPM；配额不是费用上限）。区域需支持该模型且订阅有足够配额。

默认不启用 Hosted Agent、ACR、能力宿主、监控、搜索或额外存储。
账号使用公网端点与 Entra ID，禁用本地 API key；Global Standard 不保证区域内处理。
模板保留未启用资源的模块，并不表示那些资源已经部署。

首次使用需安装并登录 azd，确认订阅、区域、配额和费用，再执行：

```bash
cd deployment/foundry
azd env new <unique-environment-name>
azd env set AZURE_SUBSCRIPTION_ID <subscription-id>
azd env set AZURE_LOCATION northcentralus
azd env set AZURE_AI_DEPLOYMENTS_LOCATION northcentralus
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME gpt-5-mini-eval
azd provision
azd env get-value AZURE_AI_PROJECT_ENDPOINT
cd ../..
```

本次部署使用本地 azd 环境 `foundry-eval-demo`；状态位于被 Git 忽略的
`deployment/foundry/.azure`。根目录 `.env` 保存本次项目端点与模型部署名，不含密钥，
也不会提交到 Git。评估脚本不自动加载它，需要在仓库根目录执行：

```bash
set -a
source .env
set +a
```

只加载自己审查过的本地 `.env`。后续重新部署在 `deployment/foundry` 中运行
`azd provision`。实验结束后可在该目录运行 `azd down`，但它会删除该环境的全部资源
及相关评估数据；务必核对环境和资源组并确认删除，不要把它当暂停按钮。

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

仓库现在提供 `scripts/external_agent.py`，接收标准 OTLP/JSON trace 并准备
Foundry External Agent 注册。它不猜测 Copilot 原生文件 exporter 的 JSONL 格式。
默认只保留 allowlist 中的 Agent/模型/工具名称、ID、时间和使用量；
丢弃消息、系统指令、工具参数/返回内容、原始 span 名称、事件、身份属性及错误文本。
这不是通用脱敏保证：名称与 ID 也可能敏感，上传前仍需审查。
它不自动采集 App、不启用持续监控或任务遵循评分。

### A. 本地接收真实 Copilot trace

以下是手动接入步骤；本次真实 CLI 接入状态见 E 节，App 尚未验证。
Copilot 的 OTLP exporter 要求 HTTPS，即使接收端是 localhost。
需要 CA 和独立的 `CA:FALSE` 服务端证书，不能直接把 CA 证书当服务端证书使用：

```bash
mkdir -p captures
umask 077
openssl req -x509 -newkey rsa:2048 -nodes -days 7 \
  -keyout captures/otel-ca-key.pem -out captures/otel-ca.pem \
  -subj '/CN=Local trace CA' -addext 'basicConstraints=critical,CA:TRUE' \
  -addext 'keyUsage=critical,keyCertSign,cRLSign'
openssl req -new -newkey rsa:2048 -nodes \
  -keyout captures/otel-key.pem -out captures/otel.csr -subj '/CN=localhost'
openssl x509 -req -in captures/otel.csr \
  -CA captures/otel-ca.pem -CAkey captures/otel-ca-key.pem -CAcreateserial \
  -out captures/otel-cert.pem -days 7 -extfile /dev/stdin <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:localhost,IP:127.0.0.1
EOF
python3 -m scripts.external_agent serve \
  --cert captures/otel-cert.pem --key captures/otel-key.pem
```

服务只绑定 `127.0.0.1:4318`，在前台运行，完成采集后用 Ctrl+C 停止。
另一终端在仓库根目录执行经批准的无敏感信息任务：

```bash
env -u COPILOT_OTEL_FILE_EXPORTER_PATH \
  COPILOT_OTEL_ENABLED=true \
  COPILOT_OTEL_EXPORTER_TYPE=otlp-http \
  OTEL_EXPORTER_OTLP_ENDPOINT=https://127.0.0.1:4318 \
  OTEL_EXPORTER_OTLP_PROTOCOL=http/json \
  OTEL_EXPORTER_OTLP_CERTIFICATE="$PWD/captures/otel-ca.pem" \
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT=NO_CONTENT \
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false \
  copilot --agent unit-test-generator -p '不调用工具；简述你的职责边界'
```

`serve` 将清理后的标准 OTLP 请求保存为 `captures/otlp-traces.jsonl`。
只支持未压缩的 `http/json`；不支持 protobuf，metrics 会被确认接收但不会保存。
App 请依照官方文档配置受支持的启动环境或企业 managed settings，
指向同一 HTTPS 接收端，再验证实际收到的 trace；不能假定它继承终端变量。
组织策略可能影响导出或内容采集，接收端仍会执行元数据 allowlist。

### B. 从实际 Agent ID 准备注册

从采集文件选择本次调用的 `traceId`，不要自行制造一个 ID：

```bash
python3 -m scripts.external_agent prepare --trace-id <actual-trace-id>
```

本命令离线运行，将预览写入 `results/external-prepare.json`。
注册类型为 `external`，`otel_agent_id` 取自选定 trace 的顶层
`invoke_agent` span 的 `gen_ai.agent.id`；保留原始 trace/span/parent ID 和时间。
若 trace 缺少根 span、父 span 或 Agent ID，命令明确失败。
若运行时只发出通用 `github.copilot.default`，不能把它登记成专用 Agent；
需要运行时提供可区分的 Custom Agent ID，不能靠重写属性伪造归属。
若提供了 `gen_ai.agent.name`，它也必须匹配选定的 `--agent-name`。

### C. 连接监控后显式注册和上传

**本次已获批准并部署监控，已登记 External Agent；真实 trace 的关联限制见 E 节。**
Foundry 的外部 Agent trace 视图需要已连接的 Application Insights；
创建/连接资源及日志费用需另行批准，不属于下面脚本的自动行为。
现有 starter 可通过本地 azd 设置 `ENABLE_MONITORING=true` 后重新 provision
创建监控，但这会产生资源及项目连接写入，必须先确认。

获得已连接组件的 ARM resource ID 后，安装更新的可选依赖并加载项目配置：

```bash
source .venv/bin/activate
python -m pip install -r requirements-foundry.txt
set -a; source .env; set +a

python -m scripts.external_agent register \
  --trace-id <actual-trace-id> \
  --application-insights-resource-id <connected-component-arm-id> --allow-write

python -m scripts.external_agent upload \
  --trace-id <actual-trace-id> \
  --application-insights-resource-id <connected-component-arm-id> --allow-upload
```

两条命令均核对组件是否连接到当前项目。注册前检查同名记录，
复用相同 external/OTel ID 的记录，不覆盖不同类型或不同 ID 的 Agent。
上传通过 Azure Monitor exporter 保留原始 span 标识与时间，仅发送所选 trace；
连接字符串在运行时通过资源查询读取，只存在内存，不写入 `.env` 或注册记录。
身份认证使用 `DefaultAzureCredential`，关闭 exporter 离线内容缓存。
部分失败会保存已导出的 span 数，不能盲目重复上传，否则可能产生重复遥测。

导出成功只表示请求被接收，不等于云端 trace 已可查询。
通常需等待摄入，再在 Foundry 的 **Build > Agents > unit-test-generator > Traces**
中核对同一个 trace ID、Agent ID 与时间窗口。只有发现对应存储记录才能宣称接入成功。
External Agent 只登记观测身份，不托管、代理或调用 Copilot，也不限制其行为。

默认元数据能展示调用树，但**不足以做完整 Task Adherence 评估**。
那需要额外获准的任务指令、助手消息和工具操作证据；内容模式需要单独显式开启。

### D. 本地内容模式与完整性检查

仓库提供受控内容过滤与离线检查；执行真实采集或上传前仍需批准，
本次已获批准的最小演示状态见 E 节。
本地保留内容使用 `--allow-content`；发送内容到 Azure 还需要独立的
`--allow-upload-content`。两者都不是自动脱敏或替代组织审批的功能。

只对已获准、无敏感信息的演示任务手动开启接收端，建议使用新的文件：

```bash
python3 -m scripts.external_agent serve \
  --cert captures/otel-cert.pem --key captures/otel-key.pem \
  --output captures/content-traces.jsonl \
  --allow-content --policy-file .github/agents/unit-test-generator.agent.md
```

沿用 A 节的 HTTPS 客户端配置，但将
`OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT` 改为 `SPAN_ONLY`。
不要使用 `EVENT_ONLY`，本接收端不会保存事件。接收端选项不会自动改变客户端配置，
客户端或组织策略未提供内容时，检查会报告缺失。
内容文件权限设为 `0600`；`captures/` 被 Git 忽略仍不等于可以存放任意敏感数据。

选定真实 `traceId` 后运行本地检查，不联网：

```bash
python3 -m scripts.external_agent prepare \
  --input captures/content-traces.jsonl --trace-id <actual-trace-id> \
  --allow-content --policy-file .github/agents/unit-test-generator.agent.md \
  --require-complete
```

预览只输出元数据、策略文件名/正文 SHA-256、证据来源和缺失项，不输出消息正文。
不加 `--require-complete` 可查看不完整报告；加上后任何缺失都会明确失败。
检查选定的顶层 `invoke_agent` 是否包含匹配的 Custom Agent 策略、用户任务、
最终助手文本和会话 ID，并逐一核对工具调用 ID、名称、参数和返回内容。
`execute_tool` 子 span 必须通过 `gen_ai.tool.call.id` 匹配根 span 中的证据；
已捕获的子 span 参数和返回内容也必须与根记录一致。
仅有子 span 消息、参数或工具执行数量不能替代根 span 上的调用/返回记录。

过滤规则与边界：

- 内容只接受 OTLP `stringValue` 中的 GenAI JSON 数组。消息采用
  `role` / `parts`，支持 `text`、`tool_call`（`id` / `name` / `arguments`）
  和 `tool_call_response`（`id` / `response`）；工具定义采用
  `type: function` / `name` / `parameters`。其他格式明确拒绝，不猜测转换。
  `gen_ai.tool.call.arguments` / `gen_ai.tool.call.result` 也可保留经过大小校验的 JSON 值。
- `--policy-file` 只批准已审查 `.agent.md` 的正文，不包含 YAML frontmatter。
  仅当完整正文实际出现在该 span 的 system/developer 文本或
  `gen_ai.system_instructions` 文本片段中，才保留该正文片段。
  后一种情况会将**已捕获的片段**放入 `gen_ai.input.messages` 的 system 消息，
  便于 Foundry 消费；其余内部系统指令和 reasoning/thinking 片段均不保留。
- 文件存在或 hash 相同不证明策略被运行时加载或遵守。未匹配到根 span 内容时，
  来源为 `reference-only`，不会把本地文件伪装成捕获消息。
  匹配成功只表示 `captured-policy-excerpt`，不证明 Copilot 的完整内部指令或实际执行约束。
- 每个输入内容属性最多 1 MiB，过滤后每个属性最多 8192 UTF-8 字节，
  数组最多 256 项。格式错误或超限会失败，绝不静默截断。
  工具参数、结果和用户文本仍可能含凭据、私有代码或个人信息，必须人工审查。

旧的 metadata-only 文件已丢弃正文，不能通过添加策略文件恢复；
需要另行获准的新采集。`completeness.complete` 仅表示所保留根证据通过结构检查，
不是 Task Adherence 的 Pass/Fail，也不保证运行时没有遗漏、删节或未上报的行为。

以后获得监控连接和内容上传批准后，才可在 C 节的 `upload` 命令中同时指定：

```bash
--input captures/content-traces.jsonl \
--allow-content --policy-file .github/agents/unit-test-generator.agent.md \
--require-complete --allow-upload --allow-upload-content
```

缺少内容上传确认会在认证前拒绝。未启用 `--allow-content` 时，读取内容文件也会再次
丢弃正文，只导出元数据；`register` 始终只登记元数据，不发送策略或消息。
实际云端评估与摄入状态应以保存的运行记录为准，不能由本地检查推断。

### E. 已部署环境与真实 trace 评估

本次沿用 `rg-foundry-eval-demo` / `northcentralus`，新增
`appi-f5bzvb5ic7e2i`（Application Insights）和 `logs-f5bzvb5ic7e2i`
（Log Analytics，按量计费、30 天保留），并连接到 `foundry-eval-demo` 项目。
项目托管身份在组件上具有 Reader、工作区上具有 Log Analytics Reader；
采集用户在组件上具有 Monitoring Metrics Publisher，使用 Entra ID 摄入，
禁用本地认证。没有新增模型、Hosted Agent、ACR 或存储。

实际 Copilot CLI 1.0.120 已捕获一次无工具任务：真实根 span 提供
`gen_ai.agent.name=unit-test-generator`，但**没有 `gen_ai.agent.id`**。
因此经用户选择创建同名待关联 External Agent，不改写任何原始 ID 或 span 属性；
在运行时实际提供匹配 ID 以前，该 trace 不会出现在此 External Agent 专属视图。
`prepare` / `upload` 的 `--trace-only` 显式支持这个限制；正常注册路径仍要求原生 Agent ID。
评估采用官方支持的 **trace ID 模式**，不冒充按 Agent ID 关联成功。

新增 `scripts/evaluate_trace.py` 用于创建登记和 trace 评估组、验证存储摄入并运行
`builtin.task_adherence`。它沿用现有 `gpt-5-mini-eval`，
使用 `deployment_name` 初始化 evaluator，不重新调用 Copilot。
运行 ID、状态和输出保存在被 Git 忽略的 `results/` 中：

```bash
# 首次配置。已有 results/trace-evaluation-config.json 时不要重复创建。
python -m scripts.evaluate_trace configure \
  --otel-agent-id unit-test-generator --model gpt-5-mini-eval \
  --application-insights-resource-id <connected-component-arm-id> --allow-write

# 先按 D 节上传；没有原生 Agent ID 时显式加 --trace-only。
# run 会查询相同 trace 的全部 span ID 以及根消息存在性，摄入验证通过后才提交一次评估。
python -m scripts.evaluate_trace run \
  --input captures/azure-demo-content-traces.jsonl \
  --policy-file .github/agents/unit-test-generator.agent.md --allow-evaluate

python -m scripts.evaluate_trace results --wait
```

不要因等待摄入或评分而重新上传/重新提交；已有运行记录时用 `results` 继续读取。
本次是“职责边界”单轮演示，不验证真实测试生成过程中的文件或工具约束，
也不能将其分数解释为 Agent 的总体任务遵循水平。

本次真实运行已完成：trace `adcf2fb8e7786be1dfffd0c8a29497c5` 的 70 个 span
已在 Application Insights 查询确认，Task Adherence **1/1 Pass、0 error**。
评估理由是中文单句回答符合职责边界要求，且可见 trace 没有工具调用。
[打开 Foundry 评估报告](https://ai.azure.com/nextgen/r/8SEhI0O-QX6rCguBVwwE2A,rg-foundry-eval-demo,,foundry-eval-d197f8,foundry-eval-demo/build/evaluations/eval_add1fbf3beb34b23ae0dda07c628d0c9/run/evalrun_1310be46afc84532afc10b52f4f1cfda)。
结果依赖该次受限演示的保留证据，不证明未采集的行为，也不解除上述原生 Agent ID 关联限制。

延迟、token 使用量和工具失败率属于可观测性；任务是否完成需要测试或 evaluator。
不要把 `github.copilot.cost` 当美元金额，或把 root span 与子 span 的 token 总量重复相加。
真正的 coding-agent 评估还需独立执行代码测试、检查 diff 与工具调用证据；
仅凭 Agent 声称“测试通过”不能作为验证证据。

## 参考与边界

接口按 2026-12-07 查阅的官方文档编写；云端需要实际 Foundry 项目，
真实云结果文件保留在本地 `results/`，不提交到 Git；本次报告链接见 E 节。

- [Foundry 云评估 SDK 与前置条件](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/cloud-evaluation)
- [评估预生成回答数据集](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/cloud-evaluation-datasets)
- [获取云评估结果](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/cloud-evaluation-results)
- [GitHub Copilot OpenTelemetry 配置与信号](https://docs.github.com/en/copilot/reference/enterprise-administrators/opentelemetry-reference)
- [Foundry External Agent 注册与 trace](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/register-external-agent)

开发时运行：`python3 -m unittest discover -s tests -v`。

## 单元测试 Custom Agent

项目级 Agent 定义位于
`.github/agents/unit-test-generator.agent.md`，名称为 `unit-test-generator`。
它沿用 Python `unittest`，只修改 `tests/`，生成并运行离线单元测试；
不修改生产代码、不读取本地凭据，也不调用 Azure。模型继承当前客户端的选择。

在仓库根目录通过 Copilot CLI 调用：

```bash
copilot --agent unit-test-generator -p '为 scripts/evaluate.py 中 read_jsonl 的错误路径补充单元测试，并运行相关测试'
```

在 Copilot App 当前项目的新会话中，从 Agent 选择器选择 `unit-test-generator`
并输入同样的任务。如果当前会话未显示新增 Agent，重新打开项目会话后再检查；
是否提供选择器取决于客户端版本。该文件是 Copilot Custom Agent 配置，
不是 Foundry 托管 Agent，也不会自动创建云端资源。

## Python 算法示例：带时间窗的车辆路径优化

`vrptw.py` 是独立的 VRPTW 学习示例，使用遗传算法与局部搜索，
仅依赖 Python 3.9+ 标准库，不调用 Foundry 或其他云服务。

```bash
python3 vrptw.py
```

`Customer(x, y, demand, ready, due, service)` 描述坐标、需求量、
最早/最晚服务开始时间和服务耗时。客户列表索引 `0` 是仓库，
其需求与服务耗时必须为零，时间窗表示仓库开放时间。
距离采用欧氏距离，并假设行驶速度为 1；提前到达允许等待。

调用 `solve_vrptw(customers, capacity=15)` 返回 `Solution`，
包含不带仓库索引的客户路线 `routes` 和包含往返仓库的总距离 `distance`。
算法确保每个客户访问一次、车辆容量和客户时间窗满足约束，
且在仓库关闭前返回；单独配送也不可行的客户会触发 `ValueError`。

优化目标按字典序比较：优先减少车辆数量，其次减少距离。
通过 `population`、`generations` 和 `local_steps` 调整搜索规模，
`seed` 控制随机种子。示例默认输出 4 辆车，总距离约为 87.53。
车辆数量没有固定上限；贪心分车与启发式搜索不保证全局最优。

相关离线测试：

```bash
python3 -m unittest discover -s tests -p 'test_vrptw.py' -v
```