# 代码修复工作台

工作台使用 Vue 3、TypeScript 和 Vite，通过 FastAPI 请求修复工作流。

## 启动

按 [根 README](../README.md) 安装后端并配置模型。在仓库根目录构建前端：

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
```

启动 API 后打开 [工作台](http://127.0.0.1:8000)。API 直接提供 `frontend/dist/`。开发时可在另一终端运行 `npm.cmd --prefix frontend run dev`，打开 [Vite 开发服务](http://127.0.0.1:5173)。该服务将 `/api` 请求转发给本地 API 的 8000 端口。macOS 或 Linux 使用 `npm`。

## 使用

- 注册或登录后提交源码和缺陷报告。支持选择本地文件、文件夹或 ZIP，以及服务端可访问的本地 Git 仓库。ZIP 上限 100 MB，导入最多 1,000 个文件、共 500 MB，单文件上限 20 MB。
- 任务状态和 Trace 通过 SSE 推送。断线后可以续读，页面 URL 中的 `?task=<id>` 用于刷新后重新打开任务。
- 候选通过验证后可查看 diff、复现输出和测试结果。接受或拒绝时，服务端会核对任务归属和候选哈希。
- 任务历史区可删除已停止且不存在待核对操作的任务。服务端核对账号归属、worker 状态和未完成操作，并在删除中断后于下次启动时恢复清理。已完成的第三方操作不会因删除任务而撤销。
- 任务错误可通过 `GET /api/tasks/{id}/errors` 查询。用界面显示的错误编号关联诊断和 Trace。
