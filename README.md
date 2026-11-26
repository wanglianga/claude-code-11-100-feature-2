# 定尺构件加工与领料平台

把回收建材加工成项目定尺构件的加工 / 领料平台。**逐根排料、逐刀报工、按实际成品签收**：
相同总长度不代表可互换，成品不得跨越禁切区，每刀扣 5mm 锯缝，余料只有实际切出、量测合格且
≥1000mm 才取得独立可回用编号。

- 后端：FastAPI（Python 3.12）+ PostgreSQL 18
- 前端：Vue 3 + Vite + Pinia（含扫码枪 / 锯床模拟端）
- 交付：Dockerfile + docker-compose（一键启动），另有本地直跑脚本

---

## 1. 一键启动

### 1.1 Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

Compose 会启动 PostgreSQL 18 与应用容器；首次启动自动建表并写入虚构库存与演示账号。
应用容器同时托管构建好的前端页面与 `/api`。

> 本仓库的 Docker 镜像在**当前开发容器内未实际构建**（该容器无 Docker 守护进程）。
> 等价的本地链路（PostgreSQL 18 + FastAPI + 构建后的 Vue）已实际运行并完成验证，见第 5 节。

### 1.2 本地直接运行（已实测）

前置：PostgreSQL 已运行在 `127.0.0.1:5432`（库/用户/密码 `ccdev`）。

```bash
./scripts/run_local.sh
# 打开 http://localhost:8000
```

脚本会：检查/创建 `cutplan` 库 → 建 venv 装依赖 → 构建前端 → 启动后端并托管前端。

前后端分离开发（可选）：

```bash
./scripts/dev_backend.sh          # http://localhost:8000
./scripts/dev_frontend.sh         # http://localhost:5173 （/api 代理到 8000，支持热更新）
```

重置演示数据：

```bash
./scripts/reset_db.sh && ./scripts/dev_backend.sh
```

---

## 2. 测试账号（虚构）

| 账号 | 密码 | 角色 | 可做操作 |
| --- | --- | --- | --- |
| `planner` | `planner123` | 项目负责人 / 工艺员 | 需求录入、排料比较、批准方案、拼接批准/验收后发货、项目签收 |
| `picker` | `picker123` | 领料员 / 工装员 | 扫码领料、确认锁定物理原材、拼接用料预留/领取、退单 |
| `picker2` | `picker123` | 第二领料员 | 并发领料演示（两人领同一根） |
| `cutter` | `cutter123` | 锯切员 | 开切、分刀报工、结束并登记余料 |
| `joiner` | `joiner123` | 拼接工 | 拼接胶接报工、固化计时 |
| `inspector` | `inspector123` | 余料/接头验收员 | 实测余料、判定可回用；接头验收通过/失败 |

如需在本会话内执行交互式命令，可在 Claude Code 提示符输入 `! command`（例如 `! docker compose up -d`），输出会回到会话。

---

## 3. 核心业务规则（系统如何落地）

| 规则 | 实现位置 |
| --- | --- |
| 原材按物理编号保存材质、等级、实测长度、缺陷禁切区 | `bars` 表；`models.py` |
| 排料逐根进行，禁切区把原材切成可用段，成品不得跨越 | `optimizer.py: BarSnapshot.segments / BarLayout` |
| 每刀扣 5mm 锯缝，切割自料头顺序推进 | `Placement.kerf_mm`、`_plan_segments()` |
| 方案逐根列出切割顺序、合格件、锯缝、预计余料 | `plans` / `plan_bars.segments`（`cut`/`offcut`/`defect`） |
| 两种目标：少领料优先 / 余料回用优先，并说明代价 | `optimizer.solve()` → `comparison.explanation` |
| 领料确认才锁定物理原材（行级锁，防两人领同一根） | `planning.confirm_pick_ticket()`（`SELECT … FOR UPDATE`） |
| 未领整材仍如实保留 | 方案 `untouched_bars`；库存不变 |
| 开切后取消订单不能返库成整材 | `planning.cancel_pick_ticket()`：未切返库、已切保持 `in_process` |
| 分刀报工幂等、防重复切同一件、强制顺序 | `execution.report_cut()`（唯一约束 + 幂等键 + `cut_no` 校验） |
| 成品、余料、损耗、锯缝与领出长度守恒 | `CutJob` 台账 + 每根 `conservation` 校验 |
| 预计余料不是库存；≥1000mm 实测验收才入可回用库 | `Remnant` 状态机；`accept_remnant()` |
| 报废/少切/实测偏短进入处理，由项目方确认补做，不改旧计划 | `ReworkTask`；缺件只在 `recompute_requirement_progress()` 呈现 |
| 拼接：净长 3000 / 最多 1 接头 / 搭接 100 / 每段 ≥600 / 1400–1600 禁接区 / 连接件匹配 / 固化 30 分钟 | `splice.py: compute_geometry / evaluate`（服务端硬校验） |
| 客户确认「有接头外观」后才可生成拼接工单 | `splice.create_order`（`customer_not_accepted`） |
| 一次锁定全部短料+连接件，任一不足整体失败 | `splice._reserve_all`（全有或全无） |
| 用料承诺协议：获批即预留 / 临领时锁定 | `splice.approve_order` / `pick_order`；`commitment_policy` |
| 胶接幂等、固化未满拒验收/拒发货 | `splice.glue_order`（幂等键）/ `inspect_order` / `ship_order`（`cure_not_done`） |
| 接头验收通过才出成品；失败进入成品处置、订单缺件 | `splice.inspect_order`（`splice_inspect_fail`） |
| 已胶撤单只进成品处置，短料不自动归还；候选失效不撤销已胶成品 | `splice.cancel_order` / `expire_order`（`already_glued`） |

---

## 4. 例题复现（题目算例）
库存：同等级 `6000mm ×2`、`4000mm ×1`；需求：`2500mm ×2` + `1500mm ×2`。

**少领料方案**（领出 10,000mm）

| 原材 | 切割顺序 | 成品 | 锯缝 | 余料 |
| --- | --- | --- | --- | --- |
| Y-A-6000-01 | 0–2500、2505–5005 | 2500×2 | 10 | 990（不足门槛） |
| Y-A-4000-01 | 0–1500、1505–3005 | 1500×2 | 10 | 990（不足门槛） |

**余料回用方案**（领出 12,000mm，多领 2000mm）

| 原材 | 切割顺序 | 成品 | 锯缝 | 余料 |
| --- | --- | --- | --- | --- |
| Y-A-6000-01 | 0–2500、2505–5005 | 2500×2 | 10 | 990（不足门槛） |
| Y-A-6000-02 | 0–1500、1505–3005 | 1500×2 | 10 | **2990（达回用门槛）** |

两案均满足当前订单；代价是少领料方案只剩两段不可回用小料，余料方案多领一根长料、少保留
一根完整长料（例中未领的整材仍如实保留）。可用脚本复现：

```bash
./scripts/reproduce_example.py     # 需后端已在 8000 端口运行
./scripts/reproduce_splice.py      # 拼接例题：1900+1200（通过）vs 1600+1500（禁接区拒绝）
```

### 4.1 拼接例题（本次增量）

需求：非承重装饰构件，客户要求每件净长 3000mm（`REQ-SPLICE-UI`）。库存含 4000mm 完整原材，
以及两根已验收短料 1900mm、1200mm、连接件 `CN-Q235-01`。

**整材路线（父任务已有能力）**：4000mm 原材切出 3000mm，扣 5mm 锯缝后余 **995mm**（不足 1000 回用门槛）。
交付直接、无接头与固化等待，但占用稀缺完整长材。

**拼接路线**：1900 + 1200 − 搭接 100 = **3000mm**；接头覆盖 **1800–1900mm**，避开 1400–1600 禁接区；
1 个接头 → 1 个连接件；固化 30 分钟 + 接头验收通过后才发货。回用 3100mm 短料，0 完整长材占用。

| 路线 | 完整长材占用 | 回用短料 | 接头/连接件 | 固化 | 最早发货 |
| --- | --- | --- | --- | --- | --- |
| 整材 | 4000mm（余 995） | 0 | 0 / 0 | 0 分钟 | 开切后即刻 |
| 拼接 | 0 | 3100mm | 1 / 1 | 30 分钟 | 胶接 + 30 分钟固化 + 接头验收通过 |

**反例**：把两根短料改为 1600 与 1500，接头覆盖 **1500–1600mm** 恰在禁接区 → 服务端 `joint_in_forbidden_zone`
拒绝批准；换序得 1400–1500mm 同样相交，须重新取料（例如 2000 + 1100 → 接头 1900–2000）后复核。

**跨页面联动演示**（`/splice` 页面 + 需求详情 + 项目签收 + 物理库存）：
固化中抢发货被 `cure_not_done` 拒绝；同一短料参加两份拼接时预留/临领均整体失败（不留下半份有效工单）；
重复胶接报工幂等；接头验收失败 → 成品处置 + 订单缺件（需求进度仍缺件）。每个通过验收的成品都带
段序、搭接覆盖、接头、连接件、固化与验收证据，可回查全部实际来源。

---

## 5. 验证方式与实测结论

### 5.1 后端场景测试（已实测通过：38 passed）

```bash
./scripts/run_tests.sh
```

原 15 条覆盖题目五类关键场景与边界；新增 `tests/test_splice.py` 共 23 条覆盖拼接、固化验收、裁短与几何/校验单元；

1. **两人领同一根**：两份方案含同一物理原材，先确认者锁定；后确认者返回 409 `bar_already_locked`，
   库存中该原材仅有一个持有者。
2. **禁切区恰在成品内部**：排料将成品避开禁切区（从缺陷段之后起切）；若事后补录缺陷使成品跨越，
   锯切报工被 409 `defect_zone_violation` 拒绝，且不扣料。
3. **切到一半退单**：已切原材保持 `in_process`、不返库成整材；未切整材 `available` 返库；
   生成 `cancel` 补做任务，已切成品仍作为实际产出保留。
4. **重复报工**：同一幂等键返回首次结果且不二次扣料；同一成品换键再报返回 `piece_already_cut`；
   乱序报工返回 `out_of_order`。
5. **实测余料不足门槛**：实测 820mm（或 990mm）低于 1000mm → 不生成可回用原材、按损耗登记，
   台账仍守恒；实测 ≥1000mm 则生成新的可用原材编号。
6. 附加：**预计余料不可提前验收**（409 `not_cut_yet`）；**签收缺件/拒收生成补做任务**且旧方案不改写；
   **退单后重排只补缺件**（已切成品抵扣需求，不重复生产）；**余料实测不得超过原材可登记剩余**。

拼接（`tests/test_splice.py`，23 条）：

7. **1900+1200 例题**：净长 3000、接头 1800–1900 避开禁区、连接件匹配；整材对照 4000 切 3000 余 995。
   整材路线仍由原排料能力对 3000×1 完成（无接头）。
8. **1600+1500 禁接区反例**：接头 1500–1600 命中禁区 → 生成/批准均被 `joint_in_forbidden_zone` 拒绝；
   换序复核 1400–1500 同样相交；换 2000+1100 复核通过。
9. **客户确认前置**：未确认「有接头外观」不能生成工单（`customer_not_accepted`）。
10. **四种状态与固化守卫**：获批→预留→已领→胶接；固化中 `ship`/`inspect` 均 `cure_not_done`；
    固化完成后验收通过生成成品、再发货；成品可回查全部来源。
11. **重复胶接幂等**：同键返回首次、换键 `already_glued`。
12. **同一短料两份拼接**：预留原子失败、无半份工单；换另一根后重新批准成功。
13. **预留 vs 临领协议**：预留保住原单、第二单临领失败；临领时第二单先完成、原单领取失败后重选再批准。
14. **验收失败**：进入成品处置、短料 `consumed` 不归还、生成 `splice_inspect_fail`、需求仍缺件；不能重复验收通过。
15. **撤单**：胶接前释放、胶接后只进成品处置；预留逾期释放未领并通知重排；已胶成品不被逾期释放撤销。
16. **连接件**：材质不匹配被拒；连接件不足时预留整体失败、短料仍可用。
17. **验收余料成为拼接候选**：验收合格余料 `short_stock_accepted=True` 进入候选；整材不入候选。
18. **默认承诺协议**：省略 `commitment_policy` 时取配置默认（`approval_reserve`）；几何/校验单元覆盖
    1900+1200 通过、1600+1500 禁区拒绝、短段/净长不符；`arrangement_valid` 区分「几何成立但暂缺料」。
19. **裁短位置**：工艺员可把 2000 短料裁到 1900 再与 1200 拼（接头 1800–1900），裁短量记入证据；
    裁到 1000+1200 净长不符被拒。

### 5.2 前端 UI 全流程（已实测，Playwright 驱动真实浏览器）

```bash
cd scripts/ui && npm i && node flow.mjs   # 原加工流程，截图输出到 ui-shots/
cd scripts/ui && npm i && node splice_flow.mjs   # 拼接流程，截图输出到 ui-shots-splice/
```

原流程在真实浏览器中跑通：新建例题需求 → 生成两方案并比较代价 → 批准 → 生成领料单 →
领料员扫码确认锁定 → 锯切员开切 → 两刀报工 → 重复报工被拦截 → 结束登记 990mm 余料 →
长度守恒平衡 → 验收员判为低于门槛不入库 → 物理库存与余料台账状态一致。
另有 `extra.mjs` 复现「两人领同一根」的 409 冲突与项目签收缺件/补做。

拼接流程 `splice_flow.mjs` 实测跑通：新建 3000×1 需求 → 页面选 1900+1200 并服务端复核（接头 1800–1900）→
勾选客户确认 → 生成工单 → 批准（获批即预留）→ 工装员领取 → 拼接工胶接（固化中）→ 验证固化中抢发货被
`cure_not_done` 拒绝 → 演示推进固化 → 接头验收通过 → 发货 → 需求详情显示拼接工单、项目签收页签收、
物理库存短料/连接件为已耗用；再跑 1600+1500 反例确认页面标出「落入禁区」。

实测环境：Linux 容器内 PostgreSQL 18 + FastAPI + 构建后的 Vue；原流程截图保存在 `docs/screenshots/`。

![排料比较](docs/screenshots/01-plans.png)

![领料锁定](docs/screenshots/02-picking.png)

![分刀报工与守恒](docs/screenshots/03-cutting.png)

![两人领同一根冲突](docs/screenshots/06-conflict.png)

![余料实测验收](docs/screenshots/07-remnant.png)

![拼接复核：1900+1200 接头 1800–1900](docs/screenshots/08-splice-eval.png)

![拼接预留：全部短料与连接件一次性锁定](docs/screenshots/09-splice-reserved.png)

![胶接固化中：未满 30 分钟拒发货](docs/screenshots/10-splice-glued.png)

![接头验收通过后生成可签收成品](docs/screenshots/11-splice-inspected.png)

![反例 1600+1500：接头落入禁接区](docs/screenshots/12-splice-forbidden.png)

---

## 6. 目录结构

```
backend/
  app/
    main.py            # FastAPI 入口，托管前端静态文件
    models.py          # 物理原材/需求/方案/成品/余料/领料/锯切/签收/补做；拼接工单/段序/占用/接头报工
    services/
      optimizer.py     # 逐根排料求解器（两目标 + 代价说明）
      planning.py      # 需求、排料、领料锁定与退单
      execution.py     # 开切、分刀报工、结束、余料验收、签收
      splice.py        # 拼接：几何/禁接区/连接件/预留与临领/胶接固化/接头验收/成品与处置
      common.py        # 领域异常、编号、进度与库存快照
    routers/api.py     # REST API（含 `/api/splice/*`）
    seed.py            # 虚构库存、已验收短料、连接件与演示账号
  tests/               # 场景测试（test_scenarios.py + test_splice.py）
frontend/
  src/views/           # 需求/排料/领料/报工/余料/签收/库存/拼接/模拟端
  src/components/      # 原材切割可视化、方案卡片
scripts/               # 启停、测试、例题复现、UI 流程（flow.mjs / splice_flow.mjs）
docker-compose.yml · backend/Dockerfile
```

## 7. 主要 API（全栈项目，不要求 OpenAPI UI，FastAPI 自动生成 `/docs`）

`/api/auth/login` · `/api/requirements` · `/api/requirements/{id}/plans` · `/api/plans/{id}/approve`
· `/api/plans/{id}/pick-tickets` · `/api/pick-tickets/{id}/scan|confirm|cancel` · `/api/plan-bars/{id}/start`
· `/api/cut-jobs/{id}/report|close` · `/api/remnants/{id}/accept` · `/api/requirements/{id}/deliveries`
· `/api/inventory/bars` · `/api/inventory/remnants` · `/api/rework-tasks` · `/api/meta`

拼接：`/api/splice/catalog` · `/api/splice/evaluate` · `/api/splice/orders`（列表/创建）
· `/api/splice/orders/{id}` · `/revise|approve|reserve|pick|glue|inspect|ship|cancel|expire`
· `/api/splice/orders/{id}/demo-advance-cure`（仅演示开关下可用）

## 8. 设计取舍与边界

- 默认「同根同定尺」批量切割（换规格少、误切风险低）；当单根同规格无法完成排料时自动放宽为允许同根混切，
  并在方案 `policy` 字段标注 `fallback_mixed`，不会把可行需求误判为不可行。
- 「余料回用优先」只在「少领料长度 + 预算（默认 2000mm）」内搜索，避免为堆余料而无节制多领；预算可通过
  `CUTPLAN_REUSE_EXTRA_ALLOWANCE_MM` 配置。
- 锯缝固定 5mm、余料门槛固定 1000mm，均作为服务端硬约束（不接受前端传入）。
- 拼接参数（净长 3000 / 搭接 100 / 每段 ≥600 / 禁接区 1400–1600 / 固化 30 分钟）同样为服务端硬约束，
  规则来自虚构客户确认，应用只校验与留痕，不判断真实结构安全。
- 用料承诺协议默认 `approval_reserve`（获批即预留），可在 `/splice` 每张工单切换为 `allot_on_pick`
  （临领时锁定）。两种协议都保证「一处不足即整体失败、不留半份工单」。
- 演示开关 `CUTPLAN_DEMO_TIME_TRAVEL=1`（compose 默认开、生产默认关）只把固化**计时**推进到完成，
  不降低固化 30 分钟与接头验收规则；关闭后须真实等待 30 分钟。
- 全流程写审计日志 `audit_logs`；库存/余料状态机只由实际动作推进，预计余料永不进入可售库存。
