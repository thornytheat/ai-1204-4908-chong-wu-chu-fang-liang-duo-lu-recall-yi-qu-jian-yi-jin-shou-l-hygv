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
| `POST` | `/api/quarantine/publish` | M4 发布新疫区版本并同步触发 M5 已占配额撤单释放（响应含 `quarantine_hold_release`）与下游缓存失效 |
| `POST` | `/api/warehouse/allocate` | M5 近效期拦截与最大余额法分配；**无处方身份=预览不占批**，带 `prescription_id/order_id/idempotency_key` 或 `intent=order` 时原子占批 |
| `POST` | `/api/warehouse/orders` | M5 多诊所处方单并发下单入口：事务内锁定仓批件数、幂等重试、返回合规配货清单与占批明细 |
| `POST` | `/api/warehouse/reserve` | `/api/warehouse/orders` 的别名 |
| `GET` | `/api/warehouse/orders` | 查询处方配货单列表（可按 `status` 过滤） |
| `GET` | `/api/warehouse/orders/{key}` | 按幂等键/处方号/订单号读取配货清单与占批明细（重试回读） |
| `POST` | `/api/warehouse/orders/{key}/confirm` | 确认出库：`HELD → CONFIRMED`（仍占库存） |
| `POST` | `/api/warehouse/orders/{key}/cancel` | 取消处方单：`HELD → RELEASED` 并回补可用库存 |
| `GET` | `/api/warehouse/reservations` | 查询仓批占批台账（`status` / `order_id` / `lot_key` 过滤） |
| `GET` | `/api/warehouse/inventory` | 查询仓批权威账本 `total_units / reserved_units / available_units` |
| `POST` | `/api/warehouse/release-quarantine` | 对活跃（或指定）疫区版本重跑占批撤单与释放裁决 |
| `POST` | `/api/warehouse/reap-expired` | 清扫超过 `hold_ttl_seconds` 的过期占批并释放 |
| `POST` | `/api/offers/assemble` | M6 完整合规处方粮清单与拦截明细组装 |
| `POST` | `/api/audit/reconcile` | M7 候选守恒对账与可选原子 JSON 导出 |
| `GET` | `/api/audit/ledger` | M7 查询已落盘对账台账 |

## 多诊所并发下单：占批、幂等与疫区撤单口径

系统对“寻源即锁批”与“静态余量估算”两个极端给出明确裁定（详见 [docs/SPEC.md](docs/SPEC.md) §2.6）：

- **寻源空查不占批**：`/api/recall/*`、`/api/offers/assemble` 以及不带处方身份的 `/api/warehouse/allocate` 只做合规筛选与最大余额法推演，不写占批台账，杜绝空查反复请求占满近效期批号。
- **真实处方单才锁批**：`POST /api/warehouse/orders`（或带 `prescription_id` 的 `/api/warehouse/allocate`）在 SQLite `BEGIN IMMEDIATE` 事务内重读 `warehouse_lot_inventory` 剩余容量、重算分摊，并用 `WHERE total_units - reserved_units >= ?` 条件更新逐仓批原子锁定；多诊所并发分配同一仓批时活跃占批件数之和永不超过实际可用件数。
- **同处方单重试幂等**：以 `prescription_id` / `order_id` / `idempotency_key` 为幂等键，重试返回首次配货清单与同一批 `reservation_id`（`idempotent_replay=true`），不重复扣减；同键异载荷返回 `409 IDEMPOTENCY_CONFLICT`。
- **疫区封控同步撤单**：`POST /api/quarantine/publish` 提交新版本后，M5 监听器在同一调用链内对所有 `HELD` 占批复用 M4 路由裁决；命中封控路由的占批立即置 `QUARANTINE_CANCELLED` 并把件数释放回 `available_units`，订单全失效则置 `QUARANTINE_CANCELLED`，部分命中则保留其余合规仓批。发布响应的 `quarantine_hold_release` 给出释放明细。
- **占批 TTL 与生命周期**：策略 `warehouse.hold_ttl_seconds`（默认 1800s，`0` 表示不过期）；`confirm` 确认出库、`cancel` 取消释放、`POST /api/warehouse/reap-expired` 清扫过期占批。

并发与口径回归：

```bash
PYTHONPATH=src python3 -m unittest tests.test_warehouse_order_concurrency -v
```

并发下单示例（两张诊所处方单竞争同一仓批）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/warehouse/orders \
  -H 'Content-Type: application/json' \
  -d '{
    "sku_id": "RX-CAN-RENAL-01",
    "prescription_id": "RX-CLINIC-A-20261205-001",
    "clinic_id": "CLINIC-A",
    "destination_region": "CN-310000",
    "species": "canine",
    "requested_units": 6,
    "eval_timestamp": "2026-12-04T08:00:00Z"
  }' | python3 -m json.tool
```

响应顶层即合规配货清单（`allocations` / `blocked_lots` / `conserved` / `fulfillable`），并附加 `order_status`、`idempotent_replay` 与 `reservations` 占批明细；用同一 `prescription_id` 重放将得到 `idempotent_replay=true` 的同一清单。
