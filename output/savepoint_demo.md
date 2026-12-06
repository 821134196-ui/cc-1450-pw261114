# 保存点撤销连带写入演示

流程（同一个事务、同一个连接 `sp-writer`，另挂只读连接 `sp-reader` 验证隔离）：

1. `BEGIN` → `SAVEPOINT sp_before_cascade`；
2. 用 **rounds 策略**执行正常级联的 3 条种子（e1/e2 调薪、a1 工时），共 7 条写入记录；
3. 断言 `sp-reader` 在提交前只能看到基线（payroll=100000、cl-a1=2800、p1.alloc=60000）；
4. `ROLLBACK TO SAVEPOINT sp_before_cascade` —— 撤销栈上该保存点之后的 **7 条记录**，
   其中 **4 条是触发器连带写入**（`department[d1]`、`calc_line[cl-a1]`、`project[p1]`、`project[p2]`），
   直接写入与追踪到的连带写入一起恢复；
5. 事务不结束：再执行 `d2.budget 80000→90000` 的新级联，得到 `project[p3].allocation=40000`；
6. `COMMIT`：读者此后只看到保存点之后的新变更（d2=90000、p3=40000），
   而被撤销的调薪链终值（d1=116000、p1=50400、cl-a1=3360）**没有**落盘。

## 被保存点撤销的写入（按写入顺序）

| 事务记录# | 位置 | 操作 | 来源 | 列变更 |
|---|---|---|---|---|
| 1 | `employee[e1]` | update | `user` | salary: 60000->72000 |
| 2 | `employee[e2]` | update | `user` | salary: 40000->44000 |
| 3 | `assignment[a1]` | update | `user` | hours: 100->120 |
| 4 | `department[d1]` | update | `trigger:trg_payroll<-step1` | payroll: 100000->116000 |
| 5 | `calc_line[cl-a1]` | update | `trigger:trg_cost_line<-step3` | amount: 2800->3360 |
| 6 | `project[p1]` | update | `trigger:trg_alloc<-step4` | allocation: 60000->50400, spent: 3750->4310 |
| 7 | `project[p2]` | update | `trigger:trg_alloc<-step4` | allocation: 40000->33600 |

## 可见性探针

| 时点 | 连接 | department[d1].payroll | calc_line[cl-a1].amount | project[p1].allocation | department[d2].budget | project[p3].allocation |
|---|---|---|---|---|---|---|
| 级联进行中（未提交） | sp-reader | 100000 | 2800 | 60000 | — | — |
| 保存点回滚后 | sp-writer（本事务读） | 100000 | 2800 | 60000 | — | — |
| 新级联进行中（未提交） | sp-reader | — | — | — | 80000 | 30000 |
| COMMIT 后 | sp-reader | 100000 | 2800 | — | 90000 | 40000 |

## 保存点内级联的每轮修改位置

| 轮次 | 修改位置 | 步骤 |
|---|---|---|
| R0 | `employee[e1]`<br>`employee[e2]`<br>`assignment[a1]` | 1, 2, 3 |
| R1 | `department[d1]`<br>`calc_line[cl-a1]` | 4, 5 |
| R2 | `project[p1]`<br>`project[p2]` | 6, 7 |

## 保存点之后继续的新级联

| 轮次 | 修改位置 | 步骤 |
|---|---|---|
| R0 | `department[d2]` | 1 |
| R1 | `project[p3]` | 2 |

完整事务日志见 `output/logs/txn_log_savepoint.jsonl`（含每条 WRITE 的前像/后像与
`SAVEPOINT_ROLLBACK` 事件的 undone 清单）；队列轨迹见 `output/traces/savepoint_cascade.json`。
