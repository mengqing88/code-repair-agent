# Docker 代码执行镜像

启动 Docker Linux Engine 后，在仓库根目录执行：

```powershell
docker build -t code-repair-sandbox:py311 deploy/docker/runner
```

API 和 CLI 默认使用此镜像运行 Python 复现与 pytest。镜像提供 Python 3.11 和 pytest。目标项目需要额外依赖时，可由操作者预先构建兼容镜像，再设置 `REPAIR_DOCKER_IMAGE`。任务容器禁网，执行时依赖须已安装。

容器挂载任务自己的工作区和必要的只读测试材料，并使用只读根文件系统、关闭 Linux capabilities 及限制资源。Windows 绑定挂载使用容器 UID 0，Linux 使用宿主 UID/GID。Git checkpoint 和补丁应用在宿主的任务副本中执行。

仅对可信本地代码可设置 `REPAIR_EXECUTION_MODE=host`。检查运行环境时，可在启动 API 后查看 `/api/ready` 中的 Docker 状态。
