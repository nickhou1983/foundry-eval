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
`OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT` 改为 `SPAN_ONLY`，并设置
`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`。
工具定义有独立的 legacy opt-in，仅设置 `SPAN_ONLY` 不会启用该字段。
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
工具决策可来自根消息或本次调用子树内 `chat` 输出中的 `tool_call`，
通过 `gen_ai.tool.call.id` 与 `execute_tool` 的名称、参数、结果交叉核对。
工具结果可由实际捕获的执行 span 补齐；聊天输入中的历史调用不作为新决策，
嵌套 Agent 的工具证据不能借给父调用。工具定义必须来自调用根的真实采集，
并覆盖实际使用的工具；仅有执行数量或本地工具说明仍不能通过。
派生证据报告记录来源 span ID，不修改原生 trace、调用 ID 或根消息。
Copilot 的 `{content: string}` 及 `{content: string, contents: array, structuredContent: object}`
执行结果封装可提取 Agent 可见文本；已有聊天消息明确保留同一个结构化值时不解封，
其他结构化结果不猜测转换，不一致的可见结果仍拒绝评分。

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
- 每个输入内容属性及本地保留属性最多 1 MiB（策略文件本身上限 8 KiB），
  数组最多 512 项。格式错误或超限会失败，绝不静默截断。
  转发至观测管道（Collector / Application Insights）时，网关单向生成每个字符串属性
  不超过 8192 UTF-8 字节的合法 JSON 观测副本（标记 `eval.observability.compacted=true`），
  防止 Application Insights `customDimensions` 硬截断破坏 JSON，同时保持本地评估证据完整无损。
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

## 6. CLI 交互式：结束 Hook 与异步自动评估

`scripts/auto_evaluate.py` 提供外部触发的自动评估，覆盖
`unit-test-generator` 作为主 Agent 的每轮结束，以及作为子 Agent 的每次正常完成。
**新建自动评估配置默认启用内容采集、内容上传和收费评估；启动 worker 后可能产生费用。**
没有配置时 Hook 仍直接退出，不采集、不上传、不调用 Azure。
Agent 的职责和禁止调用 Azure 的约束不变，认证和评估由独立 worker 执行。
首版面向 macOS/Linux，不额外执行测试、修改代码或部署资源。

```text
agentStop / subagentStop
  -> 本地 SQLite 事件队列（Hook 不联网、不等待评分）
  -> worker 等待原生 trace 和完整证据
     主 Agent：原生 trace 上传 -> 确认摄入 -> Foundry trace evaluation
     子 Agent：隔离该调用的真实证据 -> Foundry precomputed dataset evaluation
  -> 每次调用独立保存结果或明确错误，不阻塞下一轮
```

仓库级 Hook 在 `.github/hooks/agent-eval.json`。只保留经批准会话的事件元数据，
丢弃 Hook 提供的提示、回答、错误正文和 transcript 路径，不读取 transcript 文件。
关联依据是 CLI 提供的 `COPILOT_TRACEPARENT` 及实际 span 祖先链；
**不假定 session ID、conversation ID、子 Agent ID 与 OTel ID 相等**。
无上下文、错误归属或不完整证据会显示 `unscorable`，不会挑选“最近的 trace”。
主轮次和子调用独立去重，同一父 trace 中的并行子调用按原生 span ID 区分。

### A. 一次性明确授权

先完成第 3 节的可选依赖和登录、第 5 节的 HTTPS 证书及主评估组配置。
现有 `results/trace-evaluation-config.json` 必须包含项目、Agent 名、评估组、
judge deployment 和已连接 Application Insights 的资源 ID。
评估模型、内容上传和日志存储都可能产生费用。

配置限定到**明确的 CLI 会话 UUID**，不会自动批准其他会话：

```bash
source .venv/bin/activate
set -a; source .env; set +a
SESSION_ID="$(uuidgen | tr '[:upper:]' '[:lower:]')"

python -m scripts.auto_evaluate configure \
  --session-id "$SESSION_ID"

# 仅首次需要创建子调用的数据集评估组；这条命令会写入 Azure，但不运行 Agent。
python -m scripts.auto_evaluate configure-child --allow-write
```

已有 worker 时必须先停止它；存在未完成、失败或待对账任务时先处理这些任务，
以免配置版本变化使已冻结的授权快照失效。子评估配置不会自动重放旧任务。

`configure` 本身只写本地配置，不联网；内容采集、内容上传和收费评估均默认为开启，
无需再传 `--allow-content --allow-upload-content --allow-evaluate`（旧写法仍兼容）。
可用 `--no-allow-upload-content` 关闭上传；关闭采集时应同时指定
`--no-allow-content --no-allow-upload-content`，不允许关闭采集却允许上传内容。
可用 `--no-allow-evaluate` 显式关闭收费评估。收费评估或任一内容开关关闭时，
当前 worker 会拒绝启动整个自动评估链路，不提供单独的本地采集模式。
这些开关不是脱敏功能或组织审批的替代。
已有子评估组可在首次 `configure` 时用 `--child-eval-id <eval-id>` 指定；
提交前会验证远端 schema、指标、字段映射和 judge deployment。

新默认值不会自动更改已有配置，也不会改变第 5 节手动脚本的显式授权要求。
配置不会覆盖现有文件。更换策略、项目或批准范围时使用新的状态目录并重新授权，
例如先在两个终端均设置 `FOUNDRY_EVAL_STATE="$PWD/results/auto-eval-next"`。
状态目录内配置、SQLite 数据库、过滤后的内容和调用产物收紧为本地用户权限；
不要提交、分享或把整个目录挂载给不可信程序。配置中不保存密钥。

### B. 双终端交互使用

终端一准备上述 worker 环境，然后以前台进程启动：

```bash
python -m scripts.auto_evaluate worker \
  --cert captures/otel-cert.pem --key captures/otel-key.pem
```

终端二使用**配置时同一个** `SESSION_ID`（从终端一复制其值），先检查接收端，
再用第 5 节的 OTel 配置启动交互式 CLI，而不是 `-p`：

```bash
python3 -m scripts.auto_evaluate doctor --ca captures/otel-ca.pem

env -u COPILOT_OTEL_FILE_EXPORTER_PATH \
  COPILOT_OTEL_ENABLED=true \
  COPILOT_OTEL_EXPORTER_TYPE=otlp-http \
  OTEL_EXPORTER_OTLP_ENDPOINT=https://127.0.0.1:4318 \
  OTEL_EXPORTER_OTLP_PROTOCOL=http/json \
  OTEL_EXPORTER_OTLP_CERTIFICATE="$PWD/captures/otel-ca.pem" \
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT=SPAN_ONLY \
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true \
  copilot --session-id "$SESSION_ID" --agent unit-test-generator
```

在 CLI 中用 `/env` 核对 Hook 已加载。仓库信任、组织策略或禁用 Hook 的设置可能
阻止触发；`doctor` 检查本地配置、策略、Hook 文件与 HTTPS 可达性，**不能证明**
运行时已触发 Hook、成功导出内容或云端评分可用。需在获准的无敏感任务上验证。
有工具调用时还要求实际捕获工具定义；`SPAN_ONLY` 本身不足以开启工具定义。
若出现 `tool_definitions_missing`，检查上述 legacy opt-in、CLI 的逐类采集设置
及组织策略，并在明确批准后配置。不要从本地工具说明补造缺失定义；
已有的逐类内容设置可能覆盖环境变量。
评估子 Agent 时，可不传 `--agent`，在同一个获准会话中要求主 Agent 调用
`unit-test-generator`。不会自动增加工具权限。

操作者只应将这个接收端配置给获准的 CLI 进程；它仅绑定回环地址，但不是经过身份认证的
多用户采集服务，不能把它开放或共用于不可信本地进程。内容模式仍可能保存源码或凭据，
allowlist 不是通用脱敏。结束后分别退出 CLI 和停止 worker，不会安装系统守护进程。

### C. 结果与故障恢复

```bash
python -m scripts.auto_evaluate status
python -m scripts.auto_evaluate retry <task-id>
python -m scripts.auto_evaluate reconcile <task-id>
```

每次调用在 `results/auto-eval/tasks/<task-id>/` 保存独立快照、证据报告、上传记录、
评估 run ID 和原始分页结果。`status` 显示任务、最近生命周期标记和采集拒绝诊断。
`completed` 表示评分任务完成；`verdict=passed/not_passed` 才是明确的指标判定，
无法证明云结果属于该调用时标记 `unscorable`，不把父 trace 汇总分冒充子调用或主调用分。
主、子路径的证据范围不同，不混为一个总分。

worker 使用单实例文件锁，SQLite 支持 Hook 并发入队。安全的结果/摄入读取错误有界退避重试；
失败后可用 `retry` 继续安全阶段，每项任务最多三个失败尝试。已有 run ID 只查询结果。
云端写入响应丢失、部分上传或 worker 在写入阶段退出时进入 `needs_reconciliation`，
不会自动重复上传或创建收费评估。`reconcile` 仅查询并确认已存储 span 或唯一命名的 run；
无法确认时保持待处理，不把“未查到”当作可以重试写入的证明。
首次创建子评估组的响应丢失时，先人工核对远端，再用
`configure-child --allow-write --adopt-id <confirmed-eval-id>` 验证并采用该记录，不重复创建。
创建后会读取并核对远端 schema、指标和模型；若核对阶段失败，
已返回的组 ID 保存在 `child_candidate_id`，确认后同样用 `--adopt-id` 恢复。
校验兼容服务返回的 `schema.item`（SDK 中也可能显示为 `schema_`），
不会把 SDK 默认的空 `item_schema` 当成已验证的配置。

限制必须明确：

- Hook 结束早于 OTel flush 是正常情况；worker 等待证据，超时记录无法评估。
  原生 trace 摄入查询仍受既有 24 小时窗口限制，过期或已清理的数据不能恢复。
- 子调用只提交自身实际捕获的策略、任务、回答和工具消息。不会用本地策略补造证据，
  不上传整个父 trace 代替子调用。主路径保留真实父子结构，结果归属必须可核对。
- 既有每属性 8 KiB、每 trace 2000 spans 等限制保持不变，超限不静默裁剪。
  Hook 原始输入上限 10 MiB；接收拒绝和错误需要检查 `status` 与 CLI 的 Hook 警告。
- worker 退出期间 Hook 仍可登记事件，但未成功导出的 trace 无法重建。异常退出可能只有
  start/end/error 生命周期标记而没有可评分的结束事件；这些标记不代表评估通过。
- “每次”指可观察的目标结束事件均有任务和明确状态，不承诺 Hook 被禁用、进程被强杀、
  采集丢失或磁盘故障时无条件不丢失。元数据完整也不证明运行时未遗漏行为。

自动化新增路径已通过离线队列、子进程 Hook、本地 HTTPS 和 mock 云端测试；
**真实 CLI 的结束 Hook 上下文映射与子调用云端消息契约仍需获准的集成验收**。
第 5 节的历史单次 trace Pass 不属于该自动化的验收结果。

## 7. 本机独立标准 Collector

可将上传职责交给独立的 **OpenTelemetry Collector Contrib 0.166.0**，
保留现有 Python 内容过滤、调用完整性校验与评估调度。这是渐进接入，
不是将 Python 模块作为 Go Collector Processor 加载：

```text
Copilot --OTLP/HTTPS--> Python 内容网关/worker :4318
  -> 策略过滤、结束事件关联、完整性校验
  -> 已批准的主调用 trace --OTLP/HTTPS + mTLS--> 标准 Collector :14318
     -> memory_limiter / resource / batch
     -> Azure Monitor Exporter + Entra -> Application Insights
  -> worker 确认云端摄入 -> Foundry 评分
```

子调用仍走隔离证据数据集评估。CLI 的 OTLP 端点仍是 **4318**，不能改为
14318 绕过内容校验。Collector 只绑定回环地址并要求专用客户端证书；
健康端点为 `http://127.0.0.1:13133`。这不是多租户采集服务。

### 安装与首次切换

以下安装命令适用于 macOS ARM64；其他平台需选择同版本对应的官方资产，
并核对官方 SHA-256。二进制和运行状态均在被 Git 忽略的 `results/`：

```bash
umask 077
mkdir -p results/otel-collector/bin results/otel-collector/download
curl -fL -o results/otel-collector/download/otelcol-contrib_0.166.0_darwin_arm64.tar.gz \
  https://github.com/open-telemetry/opentelemetry-collector-releases/releases/download/v0.166.0/otelcol-contrib_0.166.0_darwin_arm64.tar.gz
echo 'b7d9e47c0a09572eebc314ddebcea8773608bd3910d06164c57eb46bbc09adad  results/otel-collector/download/otelcol-contrib_0.166.0_darwin_arm64.tar.gz' \
  | shasum -a 256 -c -
tar -xzf results/otel-collector/download/otelcol-contrib_0.166.0_darwin_arm64.tar.gz \
  -C results/otel-collector/bin otelcol-contrib
```

先按第 5 节准备本地 CA 和服务端证书，再签发专用 `clientAuth` 证书。
只在文件不存在时执行，不覆盖已有密钥：

```bash
openssl req -new -newkey rsa:2048 -nodes \
  -keyout captures/collector-client-key.pem -out captures/collector-client.csr \
  -subj '/CN=Foundry evaluation worker'
openssl x509 -req -in captures/collector-client.csr \
  -CA captures/otel-ca.pem -CAkey captures/otel-ca-key.pem -CAcreateserial \
  -out captures/collector-client-cert.pem -days 7 -extfile /dev/stdin <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
EOF
```

停止旧 worker 后，使用与第 6 节相同的状态目录切换。命令要求不存在未完成、
失败待恢复或待对账的任务；保存原配置备份，不重放历史 trace、不覆盖已授权会话：

```bash
source .venv/bin/activate
set -a; source .env; set +a
python -m scripts.auto_evaluate configure-collector \
  --ca captures/otel-ca.pem \
  --client-cert captures/collector-client-cert.pem \
  --client-key captures/collector-client-key.pem
```

### 独立运行

终端一运行标准 Collector：

```bash
python -m scripts.collector --validate
python -m scripts.collector
```

启动器校验二进制版本和配置，检查目标 Application Insights 与项目的连接，
运行时读取该组件的 connection string，只传入进程环境，不写配置或日志。
Collector 使用 `azure_auth` 默认凭据链及 Azure Monitor scope，适用于本机开发；
需要本机 Azure 登录和摄入权限。云端部署应改用 Managed Identity，不应直接照搬此开发身份配置。
`DisableLocalAuth` 保持开启。不要抓取、分享包含凭据的完整进程环境。

终端二运行原 worker；每个终端均需先激活虚拟环境并加载 `.env`：

```bash
python -m scripts.auto_evaluate worker \
  --cert captures/otel-cert.pem --key captures/otel-key.pem
python -m scripts.auto_evaluate doctor --ca captures/otel-ca.pem
```

`worker` 是前台进程，`doctor` 请在另一个终端执行。它使用空 OTLP 请求检查
两段本地 HTTPS 链路，不上传真实 span，也不证明 Azure 已摄入。Copilot 启动方式
沿用第 6 节，仍需显式启用运行时 OTel。

Collector 配置位于 `deployment/otel/collector.yaml`，开启持久化发送队列，
但 Azure Monitor Exporter 仍有异步发送路径，队列接收不能视为云端入库证明。
`upload.json` 的 `transport=collector`、`collector_accepted=true` 仅表示 Collector
已接收；worker 仍按原生 trace/span ID 验证云端摄入后才提交评分。
部分接收或响应丢失进入待对账，不由 worker 自动重传；不得同时运行 SDK 上传和
Collector 上传同一 trace。Exporter 及认证扩展属于 beta，升级需重新验收。
内容门槛未放宽：原先不可评分的调用不会因部署 Collector 自动变得可评分。

### 观测与评估双轨分离（方案 A：`jsonl_dual_track`，推荐）

当 Copilot CLI 执行真实多步工具调用时，原生门户 Trace 评估存在三重平台限制：
① 顶层 `invoke_agent` 仅记录首尾消息，服务端去重抑制 `chat` 子 span 后导致
`execute_tool` 无法配对且 `gen_ai.tool.definitions` 只出现在 `chat` 子 span 上；
② 门户预览转换器暂未兼容 `parts[{type, content}]` 结构；
③ Application Insights `customDimensions` 的 8 KiB 单字段硬上限会截断长代码补丁与工具定义。

执行一次性切换命令即可升级至 `jsonl_dual_track` 双轨分离模式（会备份原配置、归结已超时的旧等待任务，并在 Foundry 创建包含 9 项内置单轮智能体评估器的零费用元数据评估组 `unit-test-generator-main-agentic-suite`）：

```bash
source .venv/bin/activate
set -a; source .env; set +a
python -m scripts.auto_evaluate configure-dual-track --allow-write
# 若已有旧版单评估器双轨配置，可执行以下命令平滑升级主/子评估组至 9 项评估套件：
python -m scripts.auto_evaluate configure-evaluators --allow-write
```

双轨评估套件默认启用 9 个零改造内置评估器：`task_adherence`、`task_completion`、`intent_resolution`、`tool_use_quality`、`tool_call_accuracy`、`tool_selection`、`tool_input_accuracy`、`tool_call_success` 与 `tool_output_utilization`；全部适用指标均通过时 `verdict=passed`。

双轨模式下 CLI 统一上报本地网关 `:4318`（含 `service.namespace=nickhou1983.foundry-eval`）：
- **观测轨**：worker 将超 8 KiB 属性压缩为合法 JSON 观测副本后通过 mTLS 转发至标准 Collector `:14318`，保留完整调用瀑布图与 `gen_ai.agent.id=unit-test-generator` 身份映射；
- **评估轨**：worker 在本地跨 `invoke_agent + chat + execute_tool` 无损缝合完整对话、工具参数/结果与 `chat` 工具定义，对主调用与子调用统一使用预计算 `jsonl` 提交各自自定义 Schema 评估组（无需等待慢速日志索引，也不受 8 KiB 截断影响）。

切换后可直接运行 `./results/otel-collector/start-copilot-dual-track.sh` 启动获准会话的交互式 CLI。

#### 双 Agent 研发调度评估场景（`spec-planner` × `code-implementer`）

仓库内置一套权限正交隔离的双 Agent 研发调度场景，用于在同一条端到端 OTel Trace 中同时评估**主 Agent 的契约拆解、委派调度与产物复核质量**，以及**子 Agent 的受控代码实现与离线自测质量**：

- **主调度 Agent（`.github/agents/spec-planner.agent.md`）**：仅开放 `["read", "search", "agent"]` 工具。只读勘察上下文并制定接口/边界/异常契约，通过 `agent` 工具调用 `code-implementer`，收到返回后亲自只读复核实际代码与测试断言，输出 `PASS` / `BLOCK` 验收报告。
- **子执行 Agent（`.github/agents/code-implementer.agent.md`）**：开放 `["read", "search", "edit", "execute"]` 工具。严格使用专用编辑工具修改指定源码与 `tests/test_*.py`，通过 `execute` 运行离线 `unittest` 并如实回传结果。

停止运行中的 worker 后执行以下命令，即可在 Foundry 注册 `spec-planner` 与 `code-implementer` 两个 External Agent 观测身份、创建各自独立的 9 项评估套件（`spec-planner-main-agentic-suite` 与 `code-implementer-child-agentic-suite`），并切换当前自动评估目标：

```bash
source .venv/bin/activate
set -a; source .env; set +a
python -m scripts.auto_evaluate configure-multi-agent --allow-write
```

切换后：
1. 本地网关 `:4318` 在同一条父子嵌套 Trace 中按各自已批准的 `.agent.md` 策略分别保留 `spec-planner` 与 `code-implementer` 的系统指令片段，绝不混用或放行未审查提示词；
2. Collector 的 `transform/custom_agent_identity` 对 `unit-test-generator`、`spec-planner`、`code-implementer` 的 `invoke_agent` span 自动写入同名稳定 `gen_ai.agent.id`；
3. 子 Agent 完成时由 `subagentStop` 触发 `code-implementer` 独立子树样本的 9 项评估，主 Agent 结束时由 `agentStop` 上传整棵父子观测 Trace 并触发 `spec-planner` 调度验收样本的 9 项评估。
4. `./results/otel-collector/start-copilot-dual-track.sh` 会自动读取 `config.json` 中的 `main_agent_name`（即 `spec-planner`）启动交互会话。

### 临时直连 Collector：只上传 trace，暂停自动评估

排查内容网关时，可以正常停止 Python worker，保留独立 Collector。
必须退出旧 CLI，并在仓库根目录用新的环境重新启动；不要修改 `.env`、
清空任务队列或重新运行 `configure`。直连端口是 `14318`，不是网关的 `4318`。

```bash
source .venv/bin/activate
env -u COPILOT_OTEL_FILE_EXPORTER_PATH \
  -u OTEL_EXPORTER_OTLP_TRACES_ENDPOINT \
  -u OTEL_EXPORTER_OTLP_TRACES_PROTOCOL \
  -u OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE \
  -u OTEL_EXPORTER_OTLP_TRACES_CLIENT_CERTIFICATE \
  -u OTEL_EXPORTER_OTLP_TRACES_CLIENT_KEY \
  COPILOT_OTEL_ENABLED=true \
  COPILOT_OTEL_EXPORTER_TYPE=otlp-http \
  COPILOT_OTEL_SOURCE_NAME=github.copilot \
  OTEL_RESOURCE_ATTRIBUTES=service.namespace=nickhou1983.foundry-eval \
  OTEL_EXPORTER_OTLP_ENDPOINT=https://127.0.0.1:14318 \
  OTEL_EXPORTER_OTLP_PROTOCOL=http/json \
  OTEL_EXPORTER_OTLP_CERTIFICATE="$PWD/captures/otel-ca.pem" \
  OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE="$PWD/captures/collector-client-cert.pem" \
  OTEL_EXPORTER_OTLP_CLIENT_KEY="$PWD/captures/collector-client-key.pem" \
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT=SPAN_ONLY \
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true \
  copilot --session-id "$SESSION_ID" --agent unit-test-generator
```

使用原已授权的 `SESSION_ID`。标准 Collector 仍要求 mTLS；不能只改 endpoint，
也不要禁用证书校验。此模式的原始消息、工具定义及工具结果不经过 Python 过滤，
只应用于已获准上传的无敏感任务。Collector 当前仅配置 traces pipeline。
Hook 仍可能向本地队列写事件，但没有 Python span 入库和自动评分；
`auto_evaluate status` 不能作为直连成功标准，需在 Application Insights 中核对
本次调用的原生 trace ID。不要导入或重放这批 trace 来补跑评分。

#### 稳定 Agent 身份

Collector 的 `transform/custom_agent_identity` 仅为以下调用补齐缺失或空的
`gen_ai.agent.id`：resource 的 `service.namespace=nickhou1983.foundry-eval`、
scope 为 `github.copilot`，且 span 的 `gen_ai.operation.name=invoke_agent`、
`gen_ai.agent.name=unit-test-generator`。匹配时写入稳定 ID
`unit-test-generator`，与 Foundry external Agent 的 `otel_agent_id` 一致，
并写入 `eval.agent.id.source=collector-mapping-v1` 标明映射来源。

这是受控的遥测身份映射，不是 CLI 原生 ID 或密码学身份证明；不覆盖已有非空 ID，
不更改 trace/span ID、父子关系或消息内容，也不把其它 Agent、chat 或工具 span
标记为此 Agent。同名目标 Agent 作为子调用运行时，只对它自身的调用 span 应用映射。
如需跨仓库使用不同身份，应先独立确认 namespace 与 Foundry 注册，不应全局补 ID。

在此机器上，`results/otel-collector/start-copilot-direct.sh` 会设置对应 namespace
与 scope，保留其它 resource 标签，发现冲突的 namespace 时明确拒绝启动。
手动执行上面的环境命令时，如已有其它 `OTEL_RESOURCE_ATTRIBUTES` 标签，
将它们保留在同一个逗号分隔值中。不要把 Agent ID 设置成每次变化的 session/trace ID。

修改 YAML 后需正常重启 Collector，修改 namespace 后需退出并重启 CLI；
历史 trace 不会被回写。新调用入库后，核对调用 span 的稳定 ID 与来源字段，
再运行门户评估。ID 关联成功不等于其它内容契约或评分结果已经通过。

恢复时退出直连 CLI，按上述方式重新启动 worker，并用第 6 节的 `4318`
环境重新启动 CLI。不要同时向两条路径发送同一批 trace。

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

## Azure 独立双轨评估服务器部署

若不希望在每台开发机维护 `.venv`、`otelcol-contrib` 二进制与 `az login` 会话，可将 **Python OTLP/Hook 网关 + 评估 Worker + `otelcol-contrib` `v0.166.0` + SQLite 队列** 独立部署到 Azure 云端（通过 System-Assigned Managed Identity 免密对接 Application Insights 与 Microsoft Foundry）。仓库同时提供两套基础设施方案：

### 方案一：Azure Container Apps（SFI 无公网 IP / 无共享密钥合规推荐）

适用于启用了订阅级 SFI 策略（禁止裸公网 IP `Microsoft.Network/publicIPAddresses`、禁用存储账户 Shared Key）的企业订阅，内置微软托管公共 CA HTTPS 证书，客户端无需信任自签名证书：

```bash
./deployment/azure-aca/deploy.sh
./results/azure-aca/client/start-copilot-remote.sh --agent spec-planner
python3 -m scripts.auto_evaluate status --remote-client
```

若客户端具有固定出口 IP，可通过 `ALLOWED_CIDR="x.x.x.x/32" ./deployment/azure-aca/deploy.sh` 叠加 ACA 入口 IP 白名单；在 Global Secure Access 等多出口动态轮换的企业云代理网络下，默认采用 TLS 1.2+ 与 256-bit Bearer Token（`hmac.compare_digest` 常数时间校验）鉴权。详见 [`deployment/azure-aca/README.md`](deployment/azure-aca/README.md)。

### 方案二：Azure Ubuntu 24.04 VM（独立虚机方案）

适用于允许独立 VNet + Static Public IP 的常规订阅：

```bash
./deployment/azure/deploy.sh
./results/azure-vm/client/start-copilot-remote.sh --agent spec-planner
```

完整架构、NSG + TLS + Bearer Token 鉴权、客户端零依赖接入与 `.agent.md` 策略热同步说明见 [`deployment/azure/README.md`](deployment/azure/README.md)。