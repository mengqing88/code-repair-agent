# 部署指南

先按 [根 README](../README.md) 安装依赖、配置模型并构建前端。一个数据目录只运行一个 API 进程，默认数据目录为 `work/web/`，可通过 `REPAIR_DATA_DIR` 配置。

## 执行环境

```powershell
docker build -t code-repair-sandbox:py311 deploy/docker/runner
uv run --frozen --no-sync python -m uvicorn code_repair.repair_api:app --host 127.0.0.1 --port 8000
```

默认任务后端为 Docker。面向不可信用户时设置 `REPAIR_DEPLOYMENT_MODE=untrusted` 和 `REPAIR_EXECUTION_MODE=docker`，使用上传或粘贴入口。镜像、挂载与权限见 [Docker runner](docker/runner/README.md)。

Windows 安装 Docker Desktop 后，可双击仓库根目录的 `Start-Workbench.cmd`。启动器会确保 Docker 使用 Linux Engine，并等待最多 120 秒；Engine 未就绪时不会启动 API。

## 可选服务

- **模型**　[模型接口与超时](model.env.example) 和 [上下文参数](context.env.example) 可按实际提供方调整。
- **Qdrant 与重排**　在仓库根目录运行 `docker compose -f deploy/compose.rag.yml up -d` 启动本地 Qdrant。按 [RAG 配置示例](rag.env.example) 配置 Embedding 和可选的 Cross-Encoder。重排权重和 ONNX 文件须另行准备。
- **MCP**　[连接模板](../.mcp.example.json) 展示服务和工具白名单。将实际配置保存为本地 `.mcp.json`，通过环境变量引用密钥。启用前核对服务的实际权限和 Schema。按需参考 [用户身份模板](mcp.identity.example.json)。

使用 `/api/health` 和 `/api/ready` 检查存活与就绪。恢复或重新启动后台任务前，保留任务数据目录及其执行清单。
