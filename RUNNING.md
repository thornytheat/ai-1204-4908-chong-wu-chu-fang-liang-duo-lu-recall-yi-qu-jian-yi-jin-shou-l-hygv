# 本地运行

当前执行环境不提供 Docker，且镜像已预置常用 Python 依赖。直接执行一次环境准备即可（无需自行探测系统 Python 或重复装包）：

```sh
bash scripts/solo-dev.sh
```

之后的 Python 命令统一使用仓库内的虚拟环境：

```sh
.venv/bin/python -m pytest -q
```

启动服务时沿用 README 里的业务入口，把 `docker compose exec -T app` 去掉；不要先尝试 Docker。
