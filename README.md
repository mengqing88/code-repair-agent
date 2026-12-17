# 代码修复 Agent

在固定的代码副本中复现缺陷、生成补丁并运行回归测试。用户可通过 Web 工作台提交源码、跟踪任务和审阅补丁，也可使用 CLI。

后端使用 Python、FastAPI、LangGraph 和 SQLite，前端使用 Vue 3、TypeScript 和 Vite。模型读取受限的代码和修复经验，补丁应用与测试由工作流在任务副本中执行。

## 安装与启动

需要 Git、Python 3.11 或更新版本、uv、Node.js 24 和 Docker Desktop。默认用 Docker 执行待修复代码，需要 Linux 容器引擎。Windows 启动脚本会检查并启动 Docker Desktop，确保切换到 Linux 容器后再启动工作台。

在仓库根目录执行：

```powershell
uv sync --frozen --python 3.11
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
docker build -t code-repair-sandbox:py311 deploy/docker/runner
```

在仓库根目录创建本地 `.env`，填写兼容 OpenAI API 的服务信息：

```dotenv
CHAT_BASE_URL=https://your-provider.example/v1
CHAT_API_KEY=your-api-key
MODEL=your-model-name
CHAT_API_STYLE=chat_completions
```

使用 Responses 接口时将 `CHAT_API_STYLE` 设为 `responses`。模型参数、结构化输出及超时配置见 [模型配置示例](deploy/model.env.example)。

对需要长时间生成补丁或审查结果的模型，可在环境变量中设置 `CHAT_LONG_REQUEST_TIMEOUT_SECONDS=420`。当调用方明确请求至少 8192 个输出 Token，且阶段输出上限允许时，客户端才使用这项配置。取值为 1–600 秒，未设置时沿用普通超时。长请求的总重试窗口取普通超时两倍与长请求超时中的较大值。任务与阶段剩余时间仍会限制实际等待，长请求可能用完整个重试窗口。超时且用量不明时继续预留预算。

### 减少重复输入与模型调用费用

大仓库会先根据缺陷描述和依赖图检索源码，在候选片段中先去重，再用最大边际相关性（MMR）兼顾相关性和差异。初始上下文最多选取 6 个片段、合计 16,000 字符。索引有读取上限，检索遗漏时仍可用工具搜索、按行读取。补丁生成只加载匹配当前契约、失败原因和修复阶段的内置指引。仓库里的技能文件不能自动改变工作流或取得工具权限。

以下选项默认关闭，在进程环境或本地 `.env` 中配置，已有任务沿用冻结配置。

- `REPAIR_SOURCE_EMBEDDINGS=true` 允许将脱敏后的查询、路径及最多 24 个候选的部分源码交给已配置的 Embedding 服务重排。只应在允许将源码交给该服务时启用，可能产生额外用量。关闭时源码片段检索仅在本地计算，不影响历史经验检索。
- `REPAIR_FAST_MODEL` 指定同一服务上的轻量模型，只用于简单的分项审查与测试设计。可以单独设置 `REPAIR_FAST_PRICE_PER_1K_TOKENS`（人民币元，输入输出统一费率）。两边均无计价时允许按角色分流，配置计价后要求两边费率完整，且轻量费率低于主模型的输入和输出单价。主模型价格不会套用到轻量模型。长提示词、扩大截断额度、轻量模型校验表现或延迟不佳时使用主模型。
- `CHAT_PROMPT_CACHE_KEY_ENABLED=true` 在任务内给兼容接口发送 `prompt_cache_key`。启用前确认服务和 SDK 接受该字段。供应商决定是否缓存，只有实际用量回执可用于判定命中。客户端不会用历史回答替代新请求。

Windows 上完成上述安装和前端构建后，双击根目录的 `Start-Workbench.cmd` 即可启动 Docker Desktop（如果尚未运行）、等待 Linux Engine 就绪、启动服务并打开工作台。Docker 最多等待 120 秒，未就绪时工作台不会启动。服务已经运行时直接打开页面。服务运行期间保留启动窗口，按 `Ctrl+C` 停止服务。也可用以下命令启动服务。

```powershell
uv run --frozen --no-sync python -m uvicorn code_repair.repair_api:app --host 127.0.0.1 --port 8000
```

打开 [工作台](http://127.0.0.1:8000)，注册并登录。接口定义见 [Swagger UI](http://127.0.0.1:8000/docs)。`/api/health` 检查进程是否在线，`/api/ready` 检查数据库、调度器和执行后端是否可用。

macOS 或 Linux 将上述 `npm.cmd` 换成 `npm`。仅处理可信的本地代码时，可以设置 `REPAIR_EXECUTION_MODE=host` 使用宿主运行时。宿主模式没有 Docker 的操作系统隔离。

## 提交任务

1. 选择文件、文件夹、ZIP 或固定 commit 的本地 Git 仓库，也可粘贴代码。
2. 填写问题、触发条件和预期行为。可提供固定的复现命令和测试范围。
3. 查看复现、补丁 diff 和测试证据。任务到达待审核状态后，可接受或拒绝候选。通过测试的候选须经实际审核后才能进入成功经验库。任务历史区可删除已停止且没有待核对操作的任务，运行中的任务需先停止并完成结果核对。

## 个人记忆、项目记忆与修复策略

在工作台“我的记忆”中维护偏好和编码规范。任务和新对话可以填写同一个项目名（最多 64 字，区分大小写，支持中英文、数字、点、下划线和短横线）。留空只使用通用记忆。每个范围最多 20 条有效记忆，项目内同主题的记忆优先。到期的条目仍可查看和删除，不再进入新的检索。对话提出的新增、更新、遗忘建议都需要你确认。

创建任务时，工作台冻结最多 6 条相关记忆和 2 条已批准策略。记忆只提供参考，不授予工具权限。编辑或删除后，已有任务、已生成的摘要和历史记录不会随之改写。模型会收到筛选出的内容，请勿保存敏感信息。

默认安装可用本地关键词检索。要使用 Mem0，请在安装时执行 `uv sync --frozen --extra memory`，并保留你已使用的其他可选依赖组。Mem0 对已授权内容建立临时本机 Qdrant 索引，关闭自动推断。默认向量由本地词项散列生成，不调用在线模型。需要神经网络语义向量时，同时安装 `--extra rerank`，将环境变量 `REPAIR_MEMORY_ENCODER` 指向已有的本地 Sentence Transformers 编码模型目录。启动前设置 `REPAIR_MEMORY_BACKEND=lexical` 可仅使用关键词，默认 `auto` 在组件不可用时回退到关键词，`mem0` 要求组件可用。

在“修复策略”中提交同项目、同语言和同契约的 3–8 个已接受任务 ID。系统核对原补丁、审核和验证证据，离线回放节点记录，提取共同检查项并用最新一条历史任务核对。只有匹配通过的策略才可批准。审核时再次核对来源，后续可以停用。回放不执行旧源码，也不能证明策略提高了修复成功率。

### 修复经验的去重与失败反馈

工作台新建任务默认使用 `REPAIR_MMR_MODE=on_failure`。首次检索保留原排序。如果已找到历史经验、验证发现实际错误且仍可重试，系统会在恢复工作区后，用失败摘要和可用的反例重新检索。检索仍受原有范围和版本约束。若配置了外部向量服务，更新后的查询也会发送给该服务，可能增加请求和等待时间。

最大边际相关性（MMR）会在已筛选的候选中逐条选择经验，兼顾当前问题的相关性和与已选经验的差异。反馈模式还会降低上一轮用过的经验权重，按剩余预算限制历史文本长度。通过审核的经验与拒绝记录始终分开检索。检索结果只供参考，补丁仍须经过验证与人工审核。

如需切换，请在启动前设置 `REPAIR_MMR_MODE` 并新建任务。可选 `baseline` 维持原排序，`standard` 从首轮使用固定权重，`adaptive` 按任务和用途调整权重，`feedback` 从首轮启用上下文预算和自适应排序，并在失败后重新检索。已创建的任务沿用原配置。

## 外部事件异步入口

GitHub PR 的外部事件可投递到 `POST /api/integrations/github/webhook`。入口接收已经转换成项目 `TaskInput` 的事件投影，暂不从原始 PR JSON 自动猜测代码路径、测试命令或补丁范围。请求必须使用 `REPAIR_WEBHOOK_SECRET` 生成 `X-Hub-Signature-256: sha256=...`，并带 `X-GitHub-Delivery` 与 `X-GitHub-Event: pull_request`。只处理 `opened`、`reopened` 和 `synchronize`，其他事件返回 `event_filtered`。

设置 `REPAIR_WEBHOOK_USER_ID` 将任务归属到指定账号。相同的 GitHub delivery ID 和内容只创建一次任务，换内容重用同一 ID 会返回冲突。入口返回任务状态、SSE 流和错误证据地址；任务由现有持久队列异步执行。失败不会删除任务，错误会继续写入任务的 `errors.jsonl`，Trace 会保存事件来源和负载哈希。外部调用方应使用已认证的任务查询或流式接口读取结果。

新任务默认总时限为 18,000 秒（5 小时）。API 的 `runtime_seconds` 和 CLI 的 `--runtime-seconds` 可设置为 1–18,000 秒；已有任务保留创建时的预算。

补丁代理使用白名单中的只读工具获取证据。外部 MCP 写工具需要逐项审批，补丁应用与测试由固定流程执行。工作流按状态规则推进，模型可以在补丁生成阶段判断是否还需取证。任务 Trace 提供 `event_type` 和 `event_schema_version`，用于区分路由、调用、验证和恢复事件。

工具按 `inspect`、`edit`、`execute`、`external` 分类。Trace 会记录 `allow`、`ask`、`deny` 裁决。应用补丁前校验涉及文件的基线指纹。相同 worker 中，候选和测试输入一致且报告可核验时，可复用最近一次已完成的验证结果。

CLI 参数可通过以下命令查看：

```powershell
uv run --frozen --no-sync code-repair --help
```

配置与日常操作见 [部署指南](deploy/README.md)、[工作台说明](frontend/README.md) 和 [经验导入说明](history_cases/README.md)。

## 联合验证与反例复测

在工作台选择“联合验证”，填写每个入口的仓库相对路径和导出函数。CLI 可用 `--verification contract.json`，创建任务 API 可将同一对象作为 `verification` 字段提交。留空沿用单任务流程。主项目仍需要可复现的错误报告和固定测试，非 Python 主项目还要提供项目要求的复现与测试命令。

若业务函数接受列表，且已确认某种元素不会改变结果，可通过 CLI 或 API 在验证契约中加入 `neutral_insertions`。例如，首个目标模块的 `total(scale, items)` 应忽略金额为零的条目，可增加以下字段。

```json
{
  "neutral_insertions": [
    {"target_index": 0, "function": "total", "args": [2, [3, 5]], "argument_index": 1, "item": 0}
  ]
}
```

两个索引都从 0 开始。目标沿用 `targets` 中模块的路径、语言和调用方式。每项检查比较原始输入和在列表开头、中间、末尾插入元素后的返回值，重复输入只执行一次。最多配置 8 项。请使用可重复执行且结果确定的函数。仅在业务约定明确时启用，验证通过只说明这些输入满足该关系，仍需完成审查与独立验证。

例如，服务端和客户端必须对“耗时不超过上限”给出一致判断。下面的配置要求三个函数对同一组输入返回布尔值。

```json
{
  "rule": "less_equal",
  "targets": [
    {"language": "python", "path": "limits.py", "function": "within"},
    {"language": "typescript", "path": "client.ts", "function": "within"},
    {"language": "javascript", "path": "api.js", "function": "request", "via_http": true}
  ],
  "service": {"language": "python", "path": "server.py", "function": "start"},
  "simplify": true
}
```

- `within(elapsed, timeout)` 返回 `elapsed <= timeout`。模块入口可用 Python 同步函数或 Node.js 可直接加载的 JS、TS 导出函数。TS 需兼容 Node 原生类型擦除。依赖需预装，入口不要向标准输出打印日志。
- HTTP 联调时，`start(address)` 接收回环地址与随机端口请求，返回 Python `HTTPServer` 实例。客户端 `request(baseUrl, elapsed, timeout)` 负责真实请求并返回业务判断。没有 HTTP 入口时请省略 `service`。
- `integer_range` 检查单个整数是否落在 `lower` 到 `upper` 的闭区间。`item_discount` 和 `order_discount` 接收整数分数组，分别按逐件和整单计算 10% 优惠，四舍五入到分。`ask_discount` 会先用两件各 5 分的商品询问取整规则。
- 初次使用 Docker 时先构建基础镜像与联合镜像，在启动后端前设置运行镜像。如果已按语言配置镜像，需为主语言指定联合镜像。

```powershell
docker build -t code-repair-sandbox:py311 deploy/docker/runner
docker build -t code-repair-sandbox:joint -f deploy/docker/runner/Dockerfile.joint deploy/docker/runner
$env:REPAIR_DOCKER_IMAGE = "code-repair-sandbox:joint"
```

每版补丁先通过固定测试和独立审查，再复测已确认的反例，并使用新的开发样例检查所有入口。失败后保留可复测的输入，回到基线重新修复。候选精简会额外消耗尝试次数和审查预算，可用 `simplify: false` 关闭。缺少运行条件时，在任务页核对部分结果，恢复原环境后点击“复验同一补丁”。只有通过验证的当前版本可交由人工接受。

### 契约选择和决策回放

运行 `uv run python -m code_repair.joint_discovery <仓库路径>` 可查看静态依赖、可选入口及带文件和行号的契约建议。分析不会运行仓库代码。树解析只检查部分文件和内容，动态导入、重名函数与动态 URL 可能遗漏。工作台也会从报告和粘贴代码中提示可能的规则。建议不自动生效，请核对需求后在“联合验证”中选择契约并填写入口。

除原有规则外，还可以确认以下约定。每个目标都要满足相同的契约。

| 规则 | 输入与判定 |
| --- | --- |
| `sort_ascending` | 整数数组升序，保留重复项 |
| `unique_stable` | 整数数组去重，保留首次出现顺序 |
| `json_roundtrip` | JSON 值经完整往返函数后，结构、值和类型保持一致 |
| `idempotent_int` | 整数函数满足 f(f(x)) = f(x)，且返回整数 |
| `monotone_int` | 整数函数对抽取的 x ≤ y 满足 f(x) ≤ f(y)，且返回整数 |
| `reject_negative` | 对负整数抛出 Python ValueError 或 JS/TS RangeError，非负整数不抛出异常 |

独立抽检同时检查输入是否能区分预设的契约错误版本。如果无法区分，系统会尝试补充输入，仍有遗漏时保留部分验证状态。分数只描述这些预设错误的识别情况。单一性质可能不足以描述完整功能，例如常量函数也可以满足幂等性，请保留固定测试。

在审核页展开“决策回放”，按轮查看策略、候选差异、依赖线索和变异测试结果。复杂任务允许模型一次提出多个候选，系统在独立副本上对照契约初筛，通过者中优先考虑变更行数较少的候选，再执行正式验证。若没有候选通过初筛，主候选仍需经过原验证流程。初筛不构成验收。失败经验和历史采用结果只影响排序，不能跳过固定测试或代替人工决定。

以下设置在创建新工作台任务时冻结，可在启动前通过本机环境变量配置。

| 配置 | 行为 |
| --- | --- |
| `REPAIR_CANDIDATES` | 单次候选上限 1、2 或 3，默认 2，最多同时初筛 2 个。设为 1 关闭竞争。模型可能只给出一个补丁。 |
| `REPAIR_TEST_DESIGN` | 默认 `model` 沿用原规则的独立设计模型。`local` 使用确定性程序，`auto` 在预算偏低或明确的临时限流时可改用本地设计。六种新性质始终由程序生成输入。执行验证仍不可省略。 |
| `REPAIR_FAST_MODEL` | 可选的同一服务上的模型名，用于独立测试设计与分项审查。默认不切换。已设置主模型单价时保持使用主模型，避免套用错误价格。使用前请确认服务权限和费率。 |

## 检查仓库与核对用量

在本地运行 `python -m code_repair.joint_discovery <仓库目录>`，可以查看 Python、JavaScript 和 TypeScript 候选函数、导入信息、测试文件与构建清单。扫描只读文件，不会安装依赖或运行项目。结果只供选择，仍需确认可修改路径、入口、业务规则和测试命令。扫描上限为 1,500 个文件，每个源码文件最多 200 KB。请单独核对动态导出、服务依赖与容器环境。

在上面的联合验证配置中，可按需添加两个字段。

- `"compile_typescript": true` 会用 TypeScript 5.9.3 编译选中的 TS 入口及其依赖，编译产物留在临时副本。运行时仍要求 Node 可直接加载入口。编译使用 ES2022 和 NodeNext，项目自身的构建流程可通过固定测试命令另行配置。
- `"node_tests": ["tests/limits.test.mjs"]` 会在独立副本运行指定的 Node 测试，最多 8 个文件。支持以 `.test.js`、`.test.mjs`、`.test.cjs` 或 `.test.ts` 结尾的仓库内路径。预装运行依赖，重新构建联合镜像后再创建任务。

审核页展示各轮反例的来源、实际值、预期值和基线表现。缺运行条件时，查看未完成的检查并在原环境恢复后复验。旧版回执可供查看，需使用当前版本重新验收才能交付。

模型回复可用但用量异常时，系统保留候选并继续可执行的本地测试。用量面板分开展示已观测与额外预留的 Token。出现用量缺失或总量不符时，下一次调用必须有足够的未占用额度。缺少单价时无法推算实际费用。若独立审查额度不足，任务会暂停，追加预算后复验同一候选。只有通过全部要求的检查，任务所有者才能接受补丁。

同一服务和模型的请求共享限流等待时间。遇到临时 HTTP 429，系统遵守服务端的 `Retry-After`，连续限流会延长等待，成功后逐步缩短。每次调用最多重试两次。剩余时间不足时停止发送，账号额度已耗尽时请检查服务商账户。

审核页将只有明确拒绝信息的 429 标为 `rejected`，释放该次请求的本地预留。超时、响应不明确或 429 中带有用量或输出时，仍保守预留。预留用于控制后续调用，实际费用以服务商账单为准。

### 在模型中断后继续审查

提案的单次输出上限随文件数和输入长度调整。已确认因长度截断的文本提案最多扩大一次输出额度，仍受任务预算、阶段策略和上下文窗口约束。程序会在计算补丁哈希前检查完整差异块末尾是否缺少换行，补齐后仍按原有范围和 Git 规则校验。

审查涉及至少三个修改文件、证据较长或整份审查回复被截断时，系统会分别检查边界输入、行为兼容性和补丁风险。拆分会增加请求次数。固定测试通过后若审查遇到临时服务故障，工作台会保留候选。服务恢复后点击“复验同一补丁”。系统从基线重新应用候选、运行固定测试并核对审查依据，只复用仍然匹配的审查项。缺少审查结论时无法接受补丁。

没有更长的服务端等待提示时，连续限流的基础等待依次为 2、12、45、90、120 秒，另加随机等待。成功后间隔逐步缩短。等待计入运行时间，阶段剩余时间不足时会暂停或停止调用。
