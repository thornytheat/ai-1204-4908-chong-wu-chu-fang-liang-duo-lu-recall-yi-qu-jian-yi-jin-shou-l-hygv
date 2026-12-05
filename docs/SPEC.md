# 规格与数学契约 · `pet_rx_recall`

本文档定义 `pet_rx_recall` 七个独立领域子系统的数据契约、数学公式、数值容限、时间区间约定、状态传播链路与退化原因码表。

## 1. 模块依赖 DAG 与跨模块状态传播

模块依赖关系构成严格有向无环图（DAG），所有跨模块调用仅通过 `contracts.py` 或 `service.py` 公开门面衔接：

- `M2 diet_score_calibrator` → `M1 symptom_channel_recall.contracts`
- `M5 warehouse_lot_guard` → `M4 quarantine_region_gate.{contracts,service}`
- `M6 pet_offer_assembler` → `M1..M5.{contracts,service}`
- `M7 vet_recall_audit` → `M6 pet_offer_assembler.contracts`

跨模块持久化状态传播路径（SQLite WAL）：

1. `M3 vet_permit_checker` 将兽药批文与活跃版本指纹（`vet_permit_epochs.content_hash`）写入 SQLite WAL。
2. `M4 quarantine_region_gate` 校验区域层级无环后，将疫区限运清单与版本指纹（`quarantine_epochs.content_hash`）写入 SQLite WAL。
3. `M5 warehouse_lot_guard` 在校验仓批效期后，实时读取 M4 活跃疫区版本拦截疫区调出仓，并将配额计划写入 `warehouse_lot_allocations`。
4. `M6 pet_offer_assembler` 按以下复合键检索 `recall_offer_cache`：
   `K = SHA256(code_version, policy_hash, permit_epoch_hash, quarantine_epoch_hash, query_signature)`
   当任一上游版本变更导致 `K` 变化时，旧缓存自动失效（`INVALIDATED_RECOMPUTED`）并全链路重算。
5. `M7 vet_recall_audit` 校验候选守恒与配额一致，写入 `vet_audit_ledger` 并通过临时文件 + `fsync` + `os.replace` 执行原子 JSON 导出。

## 2. 核心数学公式与数值容限

### 2.1 三路召回（M1）

- **病症 BM25 通道**：
  $$\text{BM25}(q, d) = \sum_{t \in q \cap d} \ln\left(1 + \frac{N - \text{df}(t) + 0.5}{\text{df}(t) + 0.5}\right) \cdot \frac{\text{tf}(t, d)(k_1 + 1)}{\text{tf}(t, d) + k_1 (1 - b + b \cdot |d|/\bar{L})}$$
  命中体重分档时乘以 `(1 + weight_tier_bonus)`。
- **营养配方语义通道**：目标营养素向量与处方粮营养向量的余弦相似度 `cos(u, v) ∈ [0, 1]`。
- **诊疗复购协同通道**：`log(1 + clinic_repurchase_count) * (1 + 0.35 * matched_symptoms)`。

### 2.2 分位数/RRF 融合与 IPS 纠偏（M2，）

- 通道内经验分位数映射 `q_c(i) = rank_asc(i) / n_c ∈ (0, 1]`，对任意正尺度变换 `s -> α·s (α > 0)` 严格不变。
- RRF 秩融合：`RRF(i) = (k + 1) * Σ_c w_c / (k + rank_c(i))`。
- 融合分与逆倾向纠偏：`fused(i) = ((1 - α) * RRF(i) + α * Q(i)) * IPS(pos_i)`，其中 `propensity(p) = max(p_min, p^(-γ))`，`IPS(p) = 1 + 0.18 * ln(1 + 1/propensity(p) - 1)`。

### 2.3 稳定 LogSumExp、温度缩放与能量 OOD 拒识（M2， / ）

- **移位 LogSumExp**：`LSE(z) = m + ln(Σ exp(z_i - m))`，`m = max(z)`；相对 80 位精度 `Decimal` 参考误差严格 `< 1e-6`，支持 `±500` 极端 Logits 无上溢/下溢。
- **温度缩放**：最小化验证集交叉熵 NLL 拟合标量 `T > 0`，输出校准概率 `softmax(z / T)`，使校准后 ECE 严格低于未校准基线。
- **能量 OOD 门限**：`E(z) = -T · LSE(z / T)`。若物种不在目录支持集、或病症词表覆盖率 `< ood_min_coverage`、或能量 `E(z) > ood_energy_threshold`，返回 `OOD_REJECTED` 并清空放行列表。

### 2.4 批文优先级与半开区间约定（M3， / ）

- 所有时间窗采用 UTC ISO-8601 半开区间 `[valid_from, valid_until)`，仅当 `valid_from <= eval_ts < valid_until` 视为有效。
- 同 SKU 两条批文区间重叠判据：`max(start_a, start_b) < min(end_a, end_b)`；相邻区间 `[t0, t1)` 与 `[t1, t2)` 不冲突。
- 显式规则优先级格表：`NATIONAL_REVOCATION(100) > EPIDEMIC_EMERGENCY_BAN(90) > PERMIT_EXPIRED(80) > WINDOW_OVERLAP_CONFLICT(75) > SPECIES_CONTRAINDICATION(70) > CONDITIONAL_VET_RX(40) > APPROVED_ACTIVE(10)`，同级按 `permit_id` 字典序决胜，结果与输入顺序无关。

### 2.5 最大余额法跨仓配额分配（M5，）

- 目标可分配量 `target = min(requested_units, Σ eligible_available)`。
- 先执行容量封顶注水（若某仓按权重份额超过自身可用库存，则先满额锁仓并重新分摊剩余量），再对未满仓执行最大余额法（按 `floor(share)` 分配基数，余量 `target - Σ floor` 按小数余额降序、同余数按 `depot_id` 升序逐一补 1），断言 `Σ allocated_units == target`。

### 2.6 占批、幂等与疫区撤单口径（M5 并发履约裁定）

针对“寻源即锁批可防超额却会被空查占满近效期批号、静态余量估算导致多院重抢同一仓批”的权衡，系统裁定如下口径（实现于 `warehouse_lot_guard/service.py` + SQLite 表 `warehouse_lot_inventory / warehouse_order_allocations / warehouse_lot_reservations`）：

1. **查询与下单分离（空查不占批）**：多路召回寻源与 `/api/warehouse/allocate` 不带处方身份时走 `evaluate_and_allocate` 预览路径，只输出筛选 + 最大余额法推演清单，**不写库存/占批表**；只有携带 `prescription_id` / `order_id` / `idempotency_key`（或 `intent=order`、`reserve/lock/commit=true`，或显式 `POST /api/warehouse/orders`、`/api/warehouse/reserve`）的真实处方单才进入 `submit_order` 占批路径。缺身份的占批请求返回 `400 ORDER_IDENTITY_REQUIRED`。
2. **持久化仓批账本与原子容量守卫**：`warehouse_lot_inventory(lot_key PK, total_units, reserved_units)` 中 `available = total_units - reserved_units`。下单在单个 `BEGIN IMMEDIATE` 事务内：幂等检查 → 清扫过期占批 → 确保账本行 → 重读各仓批剩余容量 → 以剩余容量替换静态快照后执行 2.5 分摊 → 对每条分摊执行条件更新
   `UPDATE warehouse_lot_inventory SET reserved_units = reserved_units + ? WHERE lot_key=? AND total_units - reserved_units >= ?`，`rowcount != 1` 即回滚并抛 `LOT_CAPACITY_EXCEEDED`。因此多诊所并发分配同一仓批时 `Σ HELD+CONFIRMED 件数 ≤ total_units` 为硬不变量，与输入顺序、线程数无关（内存库用连接锁串行化，文件 WAL 库靠写锁 + `busy_timeout` 串行化）。
3. **处方单幂等重试**：`warehouse_order_allocations.idempotency_key` 为主键，键解析优先级 `idempotency_key > prescription_id > order_id`。同键重试直接回读首次订单主行与占批明细，响应 `idempotent_replay=true`，不再插入任何占批；同键不同请求指纹抛 `IdempotencyConflictError`（HTTP `409 IDEMPOTENCY_CONFLICT`）。并发同键请求由 `BEGIN IMMEDIATE` 串行化，恰有一次落单。
4. **占批生命周期与 TTL**：`HELD → CONFIRMED`（`confirm_order`，出库确认，仍占容量）；`HELD → RELEASED`（`cancel_order`，件数回补）；`HELD → EXPIRED`（超过策略 `warehouse.hold_ttl_seconds`，默认 1800s，分配前与 `reap_expired_holds` 清扫）；`HELD → QUARANTINE_CANCELLED`（疫区封控联动）。已 `CONFIRMED` 的订单不可直接取消（`ORDER_STATE_CONFLICT` / HTTP 409）。
5. **疫区封控同步撤单与释放**：`QuarantineRegionGateService.publish_epoch` 提交新版本后同步通知 M5 监听器（DAG 方向仍为 M5→M4，监听器为运行时事件订阅，无反向导入）。`release_quarantine_holds(epoch, eval_timestamp)` 在一个 `BEGIN IMMEDIATE` 事务内对所有 `HELD` 占批按其订单路由上下文（发货仓 `region_code` + 目的区域 + 物种 + 蛋白源 + 公告半开生效窗）复用 M4 `evaluate_quarantine_gate` 裁决；命中者置 `QUARANTINE_CANCELLED`、写 `release_reason=QUARANTINE_LOCKDOWN:<notice>` 并把件数从 `reserved_units` 回补；订单全部占批失效时订单置 `QUARANTINE_CANCELLED`，部分仓批命中时订单保持 `HELD`（其余合规仓批继续履约）。发布响应携带 `quarantine_hold_release` 报告（释放条数/件数/订单/明细）；`POST /api/warehouse/release-quarantine` 可对指定版本或活跃版本重放该裁决（操作幂等）。

## 3. 退化与拦截原因码表

| 阶段 | 状态/原因码 | 语义 |
|---|---|---|
| M1 召回评测 | `EMPTY_GROUND_TRUTH_AND_ZERO_HITS` | 无正例标注且召回为空，跳过除零计算 |
| M1 召回评测 | `ALL_NEGATIVE_BUCKET` | 全负样本桶，拒绝输出虚假 1.0 准确率 |
| M1 召回评测 | `ZERO_HITS` | 存在正例但无候选命中，指标归 0 并计空命中 |
| M2 校准门控 | `OOD_REJECTED` | 异宠/低覆盖率/高能量分布外查询拒识 |
| M3 批文核验 | `NATIONAL_REVOCATION` | 全国撤销批文强制停售 |
| M3 批文核验 | `WINDOW_OVERLAP_CONFLICT` | 同 SKU 批文生效窗交叉重叠拦截 |
| M3 批文核验 | `SPECIES_CONTRAINDICATION` | 批文适用物种与宠主查询物种冲突 |
| M3 批文核验 | `PERMIT_EXPIRED` / `NO_PERMIT_REGISTERED` | 批文过期或缺失无批文停售 |
| M5 仓批核验 | `NEAR_EXPIRY_BLOCKED` | 剩余效期低于安全阈值（默认 45 天） |
| M5 仓批核验 | `QUARANTINE_REGION_BLOCKED` | 发货仓或目的区命中活跃疫区检疫限运公告 |
| M5 占批台账 | `LOT_CAPACITY_EXHAUSTED` | 仓批剩余容量已被其他处方单活跃占批占满 |
| M5 占批状态 | `HELD` / `CONFIRMED` / `RELEASED` / `EXPIRED` / `QUARANTINE_CANCELLED` | 占批锁定 / 出库确认 / 诊所取消释放 / TTL 过期释放 / 疫区封控撤销释放 |
| M5 订单状态 | `HELD` / `CONFIRMED` / `CANCELLED` / `QUARANTINE_CANCELLED` / `UNFULFILLABLE` | 处方单配货单生命周期；零可配量为 `UNFULFILLABLE` |
| M5 入口错误 | `ORDER_IDENTITY_REQUIRED`(400) / `ORDER_NOT_FOUND`(404) / `IDEMPOTENCY_CONFLICT`(409) / `LOT_CAPACITY_EXCEEDED`(409) / `ORDER_STATE_CONFLICT`(409) | 占批入口身份缺失、订单不存在、同幂等键异载荷、并发容量守卫兜底失败、终态订单非法迁移 |
| M6 缓存状态 | `CACHE_HIT` / `CACHE_MISS_COMPUTED` / `INVALIDATED_RECOMPUTED` | 版本键命中 / 首次计算 / 上游变更触发失效重算 |
