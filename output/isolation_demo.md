# 连接隔离与事务失败演示

核心命题：**事务失败后用于计算的中间行不能泄露给其他连接。**
实现方式：每个连接的事务持有私有 overlay 与 undo 记录；其他连接的读路径只合并
`Database` 中已提交的表数据；回滚/中止直接丢弃 overlay。

## 幕 A：正常级联写入计算中间行 → 模拟语句失败 → 整体回滚

基线（另一连接 `iso-reader` 提交前读到的已提交值）：

| 位置 | 基线值 |
|---|---|
| `department[d1].payroll` | 100000 |
| `employee[e1].salary` | 60000 |
| `calc_line[cl-a1].amount` | 2800 |
| `project[p1].spent` | 3750 |
| `project[p1].allocation` | 60000 |

`iso-writer` 在一个事务内用 rounds 策略跑完整正常级联（含 `calc_line` 中间行），
随后对不存在的 `project[p999-missing]` 执行更新触发 `KeyError`，并以 aborted 原因回滚。

| 探针时点 | 连接 | d1.payroll | cl-a1.amount | p1.spent | p1.allocation |
|---|---|---|---|---|---|
| 级联完成、事务仍活动 | iso-writer（读自己） | 116000 | 3360 | 4310 | 50400 |
| 同一时点 | **iso-reader（其他连接）** | 100000 | 2800 | 3750 | 60000 |
| 失败回滚后 | iso-reader | 100000 | 2800 | 3750 | 60000 |

诱导失败：`KeyError: "更新失败：表 project 中不存在主键 'p999-missing'（请使用 insert）"`。

## 幕 B：循环数据集 abort 策略 → CascadeCycleError → 事务中止

异常：`CascadeCycleError: 引用环导致级联无法收敛：signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]`

环路径：`signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]`。异常抛出前引擎已在 writer 私有 overlay 中应用 3 步环上写入。

| 探针时点 | 连接 | signal_a[a1].value | signal_b[b1].value |
|---|---|---|---|
| 异常抛出、回滚前 | cycle-writer（读自己） | 12 | 11 |
| 同一时点 | **cycle-reader（其他连接）** | 0 | 0 |
| 回滚后 | cycle-reader | 0 | 0 |

## 幕 C：提交可见性对照

writer 新事务执行 `employee[e3].salary 50000→51000` 的级联（e3→d2.payroll=51000→p3.allocation=29000）并 COMMIT；
此后 iso-reader 读到：`employee[e3].salary=51000`、`department[d2].payroll=51000`、`project[p3].allocation=29000`。

结论：隔离边界是**事务提交**——未提交的中间行对其他连接不可见；事务失败后私有 overlay 被丢弃，
中间行不会残留、不会泄露；只有成功提交的级联结果对所有连接可见。

结构化探针数据：`output/logs/isolation_log.json`；事务日志：`output/logs/txn_log_isolation_normal.jsonl`、
`txn_log_cycle_abort.jsonl`、`txn_log_isolation_commit.jsonl`；abort 队列轨迹：`output/traces/cycle_abort.json`。
