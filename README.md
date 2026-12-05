> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# pet_rx_recall · 宠物处方粮多路召回与疫区检疫禁售联动

基于 Python 3.11 纯标准库（零第三方依赖、SQLite WAL 持久化、CLI + `ThreadingHTTPServer` HTTP API）构建的宠物处方粮检索与合规履约联动后端。系统以宠主病症检索需求、兽药批文台账与疫区检疫限运清单为输入，输出校准后的合规处方粮多路召回清单、无批文/疫区停售拦截单以及守恒对账台账。

## 架构与模块清单

```text
src/pet_rx_recall/
├── core/vet_store_db.py          # SQLite WAL 存储、策略加载、SHA-256 指纹与原子 JSON 导出
├── symptom_channel_recall/       # M1: 病症 BM25 + 营养语义 + 复购协同三路召回与空命中安全评测
├── diet_score_calibrator/        # M2: 分位数/RRF 融合 + IPS 纠偏 + 温度缩放与 OOD 拒识 + 稳定 LogSumExp (/44/50)
├── vet_permit_checker/           # M3: 兽药批文半开生效窗重叠检测与显式优先级规则裁决 (/25)
├── quarantine_region_gate/       # M4: 疫区限运清单版本管理、区域层级 DAG 环检测与缓存失效键
├── warehouse_lot_guard/          # M5: 仓批近效期拦截、疫区版本联动与最大余额法配额守恒分配
├── pet_offer_assembler/          # M6: 合规处方粮清单组装与上游版本哈希驱动的缓存自动失效重算
├── vet_recall_audit/             # M7: 候选守恒（召回 = 放行 + 拦截）台账落盘与原子 JSON 导出
├── cli.py                        # 命令行入口（demo / degraded / permit / recall / audit）
└── api.py                        # 标准库 ThreadingHTTPServer 与纯 dispatch 路由器
```


## 快速运行（零第三方依赖）

### 1. 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与退化边界回归

```bash
# 正常多路召回、疫区版本切换缓存失效与对账演示
PYTHONPATH=src python3 -m pet_rx_recall.cli demo

# 异宠 OOD 拒识、500x 量纲畸变、±350 极端 Logits、空命中与尾差守恒回归
PYTHONPATH=src python3 -m pet_rx_recall.cli degraded

# 单 SKU 兽药批文裁决
PYTHONPATH=src python3 -m pet_rx_recall.cli permit --sku RX-CAN-RENAL-OLD --species canine

# 单次病症处方粮合规召回
PYTHONPATH=src python3 -m pet_rx_recall.cli recall --species canine --symptoms polydipsia,polyuria,renal --quantity 10

# 生成对账台账并原子导出 JSON
PYTHONPATH=src python3 -m pet_rx_recall.cli audit --query-id Q-CAN-RENAL-101 --export-path ./exports/audit_report.json
```

### 3. 启动 HTTP 服务或 Docker Compose

```bash
# 本地直接启动
PYTHONPATH=src PET_RX_PORT=8000 python3 -m pet_rx_recall.api

# 容器一键启动（宿主机端口 18208 -> 容器端口 8000，原生支持 arm64/amd64）
docker compose up --build -d
curl -s http://127.0.0.1:18208/healthz
curl -s http://127.0.0.1:18208/routes
```

## HTTP API 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务存活探针与活跃 SQLite WAL 版本摘要 |
| `GET` | `/routes` | 查询所有已注册 HTTP 路由 |
| `POST` | `/api/recall/channels` | M1 三路病症/营养/复购召回 |
| `POST` | `/api/calibrator/fuse` | M2 分位数/RRF 融合、IPS 纠偏与 OOD 门控 |
| `POST` | `/api/permits/adjudicate` | M3 兽药批文优先级与生效窗重叠核验 |
| `GET` | `/api/quarantine/active` | M4 读取活跃疫区检疫限运版本 |
| `POST` | `/api/quarantine/publish` | M4 发布新疫区版本并触发下游缓存失效 |
| `POST` | `/api/warehouse/allocate` | M5 近效期拦截与最大余额法跨仓配额分配 |
| `POST` | `/api/offers/assemble` | M6 完整合规处方粮清单与拦截明细组装 |
| `POST` | `/api/audit/reconcile` | M7 候选守恒对账与可选原子 JSON 导出 |
| `GET` | `/api/audit/ledger` | M7 查询已落盘对账台账 |
