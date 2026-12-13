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
