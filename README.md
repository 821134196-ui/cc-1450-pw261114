# cascadestore —— 支持有限引用关系的小型事务存储

一个**零第三方依赖**（仅 Python 3.11 标准库）的事务型内存存储，用来精确演示
“一行修改 → 触发器联动另一张表 → 后者写回源表（含循环）”的完整机制，以及：

- 触发队列与事务日志如何解释**继续 / 停止 / 整体中止**；
- **逐次执行（pointwise）** 与 **按变更集合分轮执行（rounds）** 的轨迹差异；
- `SAVEPOINT` 回滚如何连同被追踪到的**全部连带写入**一起撤销；
- 事务失败后，计算中间行如何对其他连接保持不可见（私有 overlay + 提交合并）。

## 快速开始

```bash
python3 -m cascadestore.demo              # 跑全部实验，生成 output/ 下报告与日志
python3 -m unittest discover -s tests    # 27 个测试（或 ./run_tests.sh）
python3 examples/quickstart.py           # 最小 API 演示
```

生成的关键交付物：

| 文件 | 内容 |
|---|---|
| `output/comparison.md` | 两种策略 × 两套数据的总对照、每轮修改位置、终态一致性、结论 |
| `output/reports/{normal,cycle}_{pointwise,rounds}.md` | 每个 break 运行的完整报告（轮次位置、逐步明细、环证据、队列日志） |
| `output/reports/cycle_abort.md` | 环 abort → 整体中止运行的完整队列日志与回滚后状态 |
| `output/traces/*.json` | 机器可读的触发队列轨迹（每个事件的原因、前后像、轮/跳） |
| `output/logs/txn_log_*.jsonl` | 事务日志（BEGIN/WRITE/SAVEPOINT/ROLLBACK TO/COMMIT/ABORT） |
| `output/savepoint_demo.md` | 保存点撤销 7 条记录（含 4 条连带写入）的证据 |
| `output/isolation_demo.md` + `logs/isolation_log.json` | 三幕连接隔离实验与探针数据 |

## 需求与实现对照

| 需求 | 实现位置 | 如何验证 |
|---|---|---|
| 有限引用关系，改一行触发另一张表更新 | `scenarios.py` 声明 FK 式引用与 `TriggerRule`；`triggers.py` 引擎 | normal 数据集 4 条规则、5 张表 |
| 后者可能改回源表（循环） | `cycle_rules()` 的 `trg_a_to_b` / `trg_b_to_a` | cycle 数据集；`output/reports/cycle_*.md` 环证据 |
| 保存点撤销同时撤掉追踪到的连带写入 | `model.Connection.rollback_to_savepoint` 按 undo 栈逆序恢复前像；所有级联写入都以 `Origin(rule_id, cause_step)` 登记同一 undo 栈 | `tests/test_storage.py::test_savepoint_undoes_cascade_writes`；`savepoint_demo.md` 撤销清单 |
| 触发队列解释停止/继续/中止 | `trace.Trace` 事件 + 中文 message，原因码 `drained/cycle_break/cycle_abort/budget/aborted` | 各报告附录队列日志；`tests/test_cascades.py`、`test_cycle.py`、`test_logs.py` |
| 事务日志解释停止/继续/中止 | `model.TxnLog` 只增日志，WRITE 带来源，SAVEPOINT_ROLLBACK 带 undone 清单，TXN_ABORTED 带丢弃记录 | `output/logs/txn_log_*.jsonl`；`tests/test_logs.py` |
| 逐次 vs 按变更集合分轮，含两种复现数据 | `PointwiseEngine`（一条一应用 + FIFO 排空）与 `RoundEngine`（整轮应用 + 集合归并） | `comparison.md` 第 3 节；`tests/test_cascades.py` |
| 给出每轮修改位置 | `RunResult.rounds` / `Step`；报告表格与 `index.json` | 见下方“实验结果” |
| 事务失败后中间行不泄露给其他连接 | 每连接事务私有 overlay；读路径只合并已提交表；rollback/abort 丢弃 overlay | `isolation_demo.md` 三幕；`tests/test_isolation.py` |

## 核心语义

### 1. 事务与连接隔离

`Database` 只保存**已提交**数据与全局事务日志；`Connection.begin()` 后得到私有的
`Transaction`：

- 所有写入（用户 DML 与触发器派生写入）都进入 `tx.overlay`，并追加一条带**前像**的
  `WriteRecord`（含 `Origin`：`user` 或 `trigger:<rule>←step`）；
- 连接自己的读路径合并 overlay（read-your-writes）；其他连接的读路径只看已提交表；
- `commit()` 把 overlay 合并回共享表、推进版本号；`rollback()` / 异常中止直接丢弃 overlay。

因此 `calc_line` 这类“用于计算的中间行”即使由触发器写出，也只存在于 writer 的私有
overlay 中；事务失败回滚后，任何连接（包括 writer 自己）都只能读到基线。

### 2. 两种执行策略

**逐次执行 `PointwiseEngine`**：种子写入按顺序一条一条应用；每条写入立即进入事务视图，
其变更进入 FIFO 队列；引擎逐条出队 → 匹配触发器 → 动作产出 `Intent` →
**立即应用**派生写入并入队，直到该种子的队列排空才处理下一条种子。
这与行级触发器的即时语义一致：下游可能读到同一批中前一条修改造成的中间聚合值。

**分轮执行 `RoundEngine`**：R0 把全部种子作为一个变更集合**整批应用**；然后对本轮所有
变更统一求值触发器，收集下一轮意图；同一位置的重复意图去重、互补补丁合并为一次写入；
R1、R2…… 每轮先整体应用集合再求值，直到下一轮意图为空。规则读到的始终是
“整轮应用后”的一致状态。

两种策略在相同输入下**最终状态必然一致**（测试逐表逐行断言），但修改轨迹与写入次数不同。

### 3. 环检测与三种终止决策

环守卫按**因果路径边重放**工作：每个 `Change` 携带从种子出发的转换链
`{rule, from, to}`；准备触发 `(rule_id, 源位置)` 时若该边已在当前链中出现，
即判定引用环闭合（例如
`signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]`）。

- `cycle_policy="break"`：记录 `CYCLE_DETECTED` + `STOP_CYCLE`，停止环上重复触发，
  保留已应用写入，`stop_reason="cycle_break"`；
- `cycle_policy="abort"`：记录 `CYCLE_DETECTED` + `ABORT` 并抛出 `CascadeCycleError`，
  上层 `conn.rollback(aborted=True)`，事务日志写 `TXN_ABORTED` 与全部被丢弃记录；
- 无环且队列/下一轮集合为空：`STOP_DRAINED`（正常停止）；
- 另有步数/轮数/跳数预算兜底 `STOP_BUDGET`。

路径作用域保证：不同种子分支合法地重复触发同一规则+同一行（如两笔调薪都重算
`department[d1].payroll`）不会被误判为环——`tests/test_cascades.py` 中有专门断言。

### 4. 保存点

`SAVEPOINT sp` 记录 undo 栈长度；`ROLLBACK TO SAVEPOINT sp` 把该长度之后的
`WriteRecord` 逆序用前像恢复（新插入的行直接移除 overlay 键），并截断记录与保存点栈。
由于触发器连带写入与用户直写共用同一 undo 栈和同一批记录，保存点撤销天然覆盖
“追踪到的连带写入”。回滚到保存点后事务保持活动，可以继续执行新的级联并提交。

## 实验结果（已由运行与测试锁定）

### 正常级联：输入 3 条种子（e1 调薪 60000→72000、e2 40000→44000、a1 工时 100→120）

**分轮执行的每轮修改位置（7 条写入）：**

- R0（用户集合）：`employee[e1]`、`employee[e2]`、`assignment[a1]`
- R1（派生）：`department[d1].payroll=116000`（两个相同汇总意图去重）、
  `calc_line[cl-a1].amount=3360`
- R2（派生）：`project[p1]`（`allocation=50400` 与 `spent=4310` 互补合并为一行一次写入）、
  `project[p2].allocation=33600`

**逐次执行的严格顺序（11 步）：**

```
#1 employee[e1].salary=72000
#2 department[d1].payroll=112000        ← 只含 e1 新值的中间聚合
#3 project[p1].allocation=52800        ← 中间分配
#4 project[p2].allocation=35200
#5 employee[e2].salary=44000
#6 department[d1].payroll=116000        ← 最终聚合（同位置第二次写）
#7 project[p1].allocation=50400         ← 最终分配（同位置第二次写）
#8 project[p2].allocation=33600
#9 assignment[a1].hours=120
#10 calc_line[cl-a1].amount=3360        ← 计算中间行
#11 project[p1].spent=4310
```

两者终态一致：`d1.payroll=116000`、`p1=(allocation=50400, spent=4310)`、
`p2.allocation=33600`、`cl-a1.amount=3360`。差异的本质是逐次执行会把批次内的
**中间聚合值**立刻扇出到下游（额外 4 次重复位置写入），分轮执行则以整轮一致状态收敛。

### 循环数据集：种子 `signal_a[a1].value 0→10`，规则使每跳 +1

| 策略 | 修改轨迹 | 终止 |
|---|---|---|
| pointwise（break） | `A[a1]=10` → `B[b1]=11` → `A[a1]=12`，第 4 次求值命中重复边 | `cycle_break` |
| rounds（break） | R0 `A[a1]=10`；R1 `B[b1]=11`；R2 `A[a1]=12`；R2 求值时拦截本应产生的 R3 `B[b1]` | `cycle_break` |
| pointwise（abort） | 同样 3 步进入私有 overlay，随后抛 `CascadeCycleError`；回滚后两连接均见 `0/0` | `cycle_abort` → `TXN_ABORTED` |

### 隔离探针（详见 `output/isolation_demo.md`）

- 幕 A：writer 事务内跑完正常级联（reader 视角 `d1.payroll=100000`、`cl-a1=2800`、
  `p1.spent=3750`），writer 自己看到 116000/3360/4310；模拟语句失败并 abort 后，
  reader 与 writer 均回到基线。
- 幕 B：环 abort 时 writer 私有值为 `A=12/B=11`，reader 始终 `0/0`；回滚后仍 `0/0`。
- 幕 C：writer 提交 `e3` 调薪级联后，reader 立即读到 `e3.salary=51000`、
  `d2.payroll=51000`、`p3.allocation=29000`——隔离边界即提交点。

## 编程接口示例

```python
from cascadestore import Database, run_rounds, run_pointwise, SeedWrite
from cascadestore.scenarios import build_normal_database, normal_rules, normal_seeds

db = build_normal_database()
conn = db.connect("app-1")
conn.begin()
conn.savepoint("sp")
result = run_rounds(conn, normal_rules(), "demo", normal_seeds())
print(result.stop_reason, [(r.round, r.positions) for r in result.rounds])
conn.rollback_to_savepoint("sp")          # 连带写入一并撤销
conn.commit()                             # 或 conn.rollback()
```

自定义触发器就是一个返回 `Intent` 列表的函数：

```python
from cascadestore import TriggerRule

def my_rule(ctx, change):
    total = sum(r["amount"] for r in ctx.where("ledger", account_id=change.after["id"]))
    return [__import__("cascadestore").Intent("account", change.after["id"],
                                             patch={"balance": total}, note="汇总")]

rule = TriggerRule(id="trg_balance", title="流水→余额", table="ledger",
                   action=my_rule, watch=("amount",))
```

## 目录结构

```
cascadestore/
  errors.py       # CascadeCycleError / 事务错误
  model.py        # Table/Database/Connection/Transaction/WriteRecord/Savepoint/TxnLog
  trace.py        # Trace/TraceEvent 与队列日志渲染、终止原因码
  triggers.py     # TriggerRule/Intent/Change/Step + PointwiseEngine/RoundEngine
  scenarios.py    # normal / cycle 两套数据、规则、种子与手工核算的期望基准
  report.py       # Markdown 报告与总对照渲染
  demo.py         # 一键实验与产物生成（python -m cascadestore.demo）
tests/            # 27 个 unittest（存储/级联/环/隔离/日志/端到端产物）
examples/         # quickstart.py 最小可运行示例
output/           # 由 demo 生成的报告、轨迹 JSON、事务日志 JSONL
run_tests.sh      # 测试入口
```

## 设计边界

- 存储为内存态、单进程内多连接共享；持久化与网络协议不在本次范围（事务日志以 JSONL
  落盘作为审计证据）。
- 触发器动作是 Python 函数，可读连接事务视图并声明式产出写入意图；引擎负责应用、
  追踪、去重、环检测与终止解释。
- 环检测针对“同一因果链上重复的 `(规则, 源位置)` 边”；配合步数/轮数/跳数预算，
  保证任何规则图都能在有限步内停止并给出可解释原因。
