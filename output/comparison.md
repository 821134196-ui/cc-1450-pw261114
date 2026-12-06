# 级联存储实验总览：逐次执行 vs 按变更集合分轮执行

本报告由 `python -m cascadestore.demo` 自动生成，所有数字来自实际运行。

## 1. 实验设置

两套复现数据（定义见 `cascadestore/scenarios.py`）：

- **normal（正常级联）**：5 表 4 触发器，含 `employee→department→project` 扇出链、
  `assignment→calc_line(计算中间行)→project` 汇总链；输入为同一批 3 条用户修改。
- **cycle（循环引用）**：`signal_a↔signal_b` 通过一条引用关系互相写回，数值每跳 +1，
  用于验证环检测与停止/中止解释。

两种策略使用**完全相同的种子写入与规则**，每个运行使用全新的已提交数据集与独立事务。

## 2. 四个运行的终止结论

| 数据集 | 策略 | 终止原因 | 修改步数 | 轮/层归集 |
|---|---|---|---|---|
| normal | pointwise | `drained` 触发队列排空，所有级联分支结束… | 11 | 3 个因果层 |
| normal | rounds | `drained` 第 2 轮之后无新变更集合，级联排空… | 7 | 3 个轮次 |
| cycle | pointwise | `cycle_break` 引用环 signal_a[a1] --[trg_a_to_b]--> signal_b[b1] … | 3 | 3 个因果层 |
| cycle | rounds | `cycle_break` 引用环 signal_a[a1] --[trg_a_to_b]--> signal_b[b1] … | 3 | 3 个轮次 |

## 3. 每轮修改位置对照（核心交付）

### 3.1 正常级联数据集

**分轮执行（rounds）——每轮修改位置：**

| 轮次 | 修改位置 | 关键新值 |
|---|---|---|
| R0 | `employee[e1]`<br>`employee[e2]`<br>`assignment[a1]` | `employee[e1]`（`salary`: 60000→72000）<br>`employee[e2]`（`salary`: 40000→44000）<br>`assignment[a1]`（`hours`: 100→120） |
| R1 | `department[d1]`<br>`calc_line[cl-a1]` | `department[d1]`（`payroll`: 100000→116000）<br>`calc_line[cl-a1]`（`amount`: 2800→3360） |
| R2 | `project[p1]`<br>`project[p2]` | `project[p1]`（`allocation`: 60000→50400，`spent`: 3750→4310）<br>`project[p2]`（`allocation`: 40000→33600） |

**逐次执行（pointwise）——严格顺序与分层：**

| step | 因果层 | 位置 | 变更 |
|---|---|---|---|
| 1 | h0 | `employee[e1]` | `salary`: 60000→72000 |
| 2 | h1 | `department[d1]` | `payroll`: 100000→112000 |
| 3 | h2 | `project[p1]` | `allocation`: 60000→52800 |
| 4 | h2 | `project[p2]` | `allocation`: 40000→35200 |
| 5 | h0 | `employee[e2]` | `salary`: 40000→44000 |
| 6 | h1 | `department[d1]` | `payroll`: 112000→116000 |
| 7 | h2 | `project[p1]` | `allocation`: 52800→50400 |
| 8 | h2 | `project[p2]` | `allocation`: 35200→33600 |
| 9 | h0 | `assignment[a1]` | `hours`: 100→120 |
| 10 | h1 | `calc_line[cl-a1]` | `amount`: 2800→3360 |
| 11 | h2 | `project[p1]` | `spent`: 3750→4310 |

**差异解读：**

1. 逐次执行在处理第一条调薪 `employee[e1]` 时，立刻用“只有 e1 新、e2 旧”的状态算出
   中间工资总额 `department[d1].payroll=112000`（step#2），并立即扇出写出中间分配
   `project[p1].allocation=52800`、`project[p2].allocation=35200`（step#3/#4）；
   处理第二条调薪后又把 payroll 改为 116000（step#6），下游分配再写一次
   50400/33600（step#7/#8）。同一位置 `department[d1]`、`project[p1]`、`project[p2]` 各被写两次。
2. 分轮执行把两条调薪放在 R0 整批应用，R1 对两个 employee 变更求值时读到的都是
   两人新薪资，两个相同的 payroll 意图去重为一个 `department[d1]=116000`；
   R2 中 `project[p1]` 的 allocation 补丁与 spent 补丁互补合并为一行一次写入。
3. **两种策略最终状态完全一致**（见下节断言），但修改轨迹不同：分轮的写入次数更少、
   每轮位置集合清晰无中间聚合值外泄到下游；逐次执行更接近行级触发器的即时语义，
   会留下可追踪的中间修改（本存储中它们同样受事务与保存点管理）。

### 3.2 循环数据集

| 策略 | 每轮/每层修改位置 | 环守卫结论 |
|---|---|---|
| pointwise | `signal_a[a1]`=10 → `signal_b[b1]`=11 → `signal_a[a1]`=12；随后在第 4 次求值时拦截重复边 | `cycle_break` |
| rounds | R0: `signal_a[a1]`=10；R1: `signal_b[b1]`=11；R2: `signal_a[a1]`=12；R2 求值时拦截本应产生的 R3 `signal_b[b1]` | `cycle_break` |

环路径（两次运行一致）：`signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]`

break 策略下两个运行的终态均为 `signal_a[a1].value=12`、`signal_b[b1].value=11`；
被拦截的是下一次 `A→B`（pointwise 的第 4 跳 / rounds 的 R3）。

## 4. 终态一致性校验

| 数据集 | 位置 | pointwise 终值 | rounds 终值 | 一致 |
|---|---|---|---|---|
| normal | `department[d1]` | {'budget': 200000, 'name': 'Engineering', 'payroll': 116000} | {'budget': 200000, 'name': 'Engineering', 'payroll': 116000} | ✅  |
| normal | `department[d2]` | {'budget': 80000, 'name': 'Sales', 'payroll': 50000} | {'budget': 80000, 'name': 'Sales', 'payroll': 50000} | ✅  |
| normal | `project[p1]` | {'allocation': 50400, 'dept_id': 'd1', 'name': 'Platform', 'share_pct': 60, 'spent': 4310} | {'allocation': 50400, 'dept_id': 'd1', 'name': 'Platform', 'share_pct': 60, 'spent': 4310} | ✅  |
| normal | `project[p2]` | {'allocation': 33600, 'dept_id': 'd1', 'name': 'Tools', 'share_pct': 40, 'spent': 1520} | {'allocation': 33600, 'dept_id': 'd1', 'name': 'Tools', 'share_pct': 40, 'spent': 1520} | ✅  |
| normal | `project[p3]` | {'allocation': 30000, 'dept_id': 'd2', 'name': 'Campaign', 'share_pct': 100, 'spent': 960} | {'allocation': 30000, 'dept_id': 'd2', 'name': 'Campaign', 'share_pct': 100, 'spent': 960} | ✅  |
| normal | `calc_line[cl-a1]` | {'amount': 3360, 'assignment_id': 'a1', 'project_id': 'p1'} | {'amount': 3360, 'assignment_id': 'a1', 'project_id': 'p1'} | ✅  |
| normal | `calc_line[cl-a2]` | {'amount': 950, 'assignment_id': 'a2', 'project_id': 'p1'} | {'amount': 950, 'assignment_id': 'a2', 'project_id': 'p1'} | ✅  |
| normal | `calc_line[cl-a3]` | {'amount': 1520, 'assignment_id': 'a3', 'project_id': 'p2'} | {'amount': 1520, 'assignment_id': 'a3', 'project_id': 'p2'} | ✅  |
| normal | `calc_line[cl-a4]` | {'amount': 960, 'assignment_id': 'a4', 'project_id': 'p3'} | {'amount': 960, 'assignment_id': 'a4', 'project_id': 'p3'} | ✅  |
| cycle | `signal_a[a1]` | {'value': 12} | {'value': 12} | ✅  |
| cycle | `signal_b[b1]` | {'a_id': 'a1', 'value': 11} | {'a_id': 'a1', 'value': 11} | ✅  |

## 5. 日志如何解释停止 / 继续 / 中止

每个运行都产出两份互补日志：

- `output/traces/<name>.json` 与 `output/reports/<name>.md` 内嵌的**触发队列日志**：
  逐事件记录 `QUEUE_ENQUEUE/QUEUE_DEQUEUE/ROUND_BEGIN/ROUND_APPLY/RULE_FIRE/WRITE_APPLY/WRITE_NOOP`，
  以及终止事件 `STOP_DRAINED`（排空正常停止）、`STOP_CYCLE`（环 break 停止）、`ABORT`+`cycle_abort`（整体中止），
  每条事件都有中文原因说明。
- `output/logs/txn_log_*.jsonl` 与保存点/隔离演示中的**事务日志**：
  `TXN_BEGIN/WRITE/SAVEPOINT_CREATE/SAVEPOINT_ROLLBACK/TXN_COMMIT/TXN_ROLLBACK/TXN_ABORTED`，
  每条 WRITE 带 `origin`（user 或 trigger:规则←step）与前像/后像；
  保存点回滚事件列出被撤销的全部连带写入；中止事件列出被丢弃的全部私有记录。

## 6. 保存点与连接隔离

详见 `savepoint_demo.md` 与 `isolation_demo.md`（由 demo 同步生成）：

- 保存点之后的整轮级联（7 条记录，含 calc_line 中间行与 project 派生列）被
  `ROLLBACK TO SAVEPOINT` 连同直接写入一起撤销，随后新的级联可正常继续并提交；
- 事务活动期间与失败回滚后，第二个连接始终只能读到已提交基线，
  计算中间行 `calc_line` 与环上的中间值均不泄露；提交后读者才能看到新值。

## 7. 复现方式

```bash
python3 -m cascadestore.demo          # 生成 output/ 下全部报告与日志
python3 -m unittest discover -s tests -v   # 运行测试
```

