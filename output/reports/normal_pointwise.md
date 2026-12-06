# 复现报告：正常级联数据集（调薪/工时 → 部门 → 项目，含扇出与计算中间行） —— 逐次执行（pointwise）

- 数据集：`normal`
- 执行策略：**逐次执行（pointwise）**
- 终止结论：**✅ 正常停止：级联排空，到达不动点**
- 终止解释：触发队列排空，所有级联分支结束
- 实际应用修改步数：11

## 数据集与引用关系

5 张表、4 条触发器。一次批量调薪（e1、e2 两行）与一次工时调整（a1）作为同一输入变更集合；薪资汇总重算部门 payroll，再扇出重算该部门所有项目的 allocation；工时先写入 calc_line 计算中间行，再汇总回 project.spent。无环，级联必然排空。

引用/触发图：

```
employee.salary ──trg_payroll──▶ department.payroll ──trg_alloc(扇出)──▶ project.allocation
assignment.hours ──trg_cost_line──▶ calc_line.amount(中间行) ──trg_project_spent──▶ project.spent
```

## 每轮修改位置

逐次执行是“一条一执行”，没有原生批次轮次；下表按**因果跳数 hop** 分层（hop0=用户种子直写，hop1=第一代连带写入，依此类推）。注意同一层可能包含不同种子链在不同时刻产生的同一位置的多次写入。

| 因果层 | 修改位置（按实际应用先后） |
|---|---|
| h0 | step#1 `employee[e1]` `salary`: 60000→72000<br>step#5 `employee[e2]` `salary`: 40000→44000<br>step#9 `assignment[a1]` `hours`: 100→120 |
| h1 | step#2 `department[d1]` `payroll`: 100000→112000<br>step#6 `department[d1]` `payroll`: 112000→116000<br>step#10 `calc_line[cl-a1]` `amount`: 2800→3360 |
| h2 | step#3 `project[p1]` `allocation`: 60000→52800<br>step#4 `project[p2]` `allocation`: 40000→35200<br>step#7 `project[p1]` `allocation`: 52800→50400<br>step#8 `project[p2]` `allocation`: 35200→33600<br>step#11 `project[p1]` `spent`: 3750→4310 |

**严格修改顺序（FIFO 队列实际应用次序）：**

`#1employee[e1] → #2department[d1] → #3project[p1] → #4project[p2] → #5employee[e2] → #6department[d1] → #7project[p1] → #8project[p2] → #9assignment[a1] → #10calc_line[cl-a1] → #11project[p1]`

## 修改步骤明细（写入追踪）

| step | 轮/跳 | 来源 | 位置 | 列变更（前像→后像） | 触发说明 |
|---|---|---|---|---|---|
| 1 | R0/h0 | user | `employee[e1]` | `salary`: 60000→72000 | 批量调薪①：Alice(e1) salary 60000→72000（+12000） |
| 2 | —/h1 | trigger:trg_payroll←step1 | `department[d1]` | `payroll`: 100000→112000 | 重算部门 d1 工资总额 = 下属员工 salary 之和 = 112000 |
| 3 | —/h2 | trigger:trg_alloc←step2 | `project[p1]` | `allocation`: 60000→52800 | 项目 p1 分配 = (预算 200000 - 工资 112000) × 60% = 52800 |
| 4 | —/h2 | trigger:trg_alloc←step2 | `project[p2]` | `allocation`: 40000→35200 | 项目 p2 分配 = (预算 200000 - 工资 112000) × 40% = 35200 |
| 5 | R0/h0 | user | `employee[e2]` | `salary`: 40000→44000 | 批量调薪②：Bob(e2) salary 40000→44000（+4000） |
| 6 | —/h1 | trigger:trg_payroll←step5 | `department[d1]` | `payroll`: 112000→116000 | 重算部门 d1 工资总额 = 下属员工 salary 之和 = 116000 |
| 7 | —/h2 | trigger:trg_alloc←step6 | `project[p1]` | `allocation`: 52800→50400 | 项目 p1 分配 = (预算 200000 - 工资 116000) × 60% = 50400 |
| 8 | —/h2 | trigger:trg_alloc←step6 | `project[p2]` | `allocation`: 35200→33600 | 项目 p2 分配 = (预算 200000 - 工资 116000) × 40% = 33600 |
| 9 | R0/h0 | user | `assignment[a1]` | `hours`: 100→120 | 工时调整：assignment[a1].hours 100→120（触发成本中间行链路） |
| 10 | —/h1 | trigger:trg_cost_line←step9 | `calc_line[cl-a1]` | `amount`: 2800→3360 | 计算中间行：工时 120 × 时薪 28 = 3360 |
| 11 | —/h2 | trigger:trg_project_spent←step10 | `project[p1]` | `spent`: 3750→4310 | 项目 p1 已耗成本 = 其 calc_line.amount 之和 = 4310 |

## 最终状态（提交后）

### 表 `department`（2 行）

| id | name | budget | payroll |
|---|---|---|---|
| d1 | Engineering | 200000 | 116000 |
| d2 | Sales | 80000 | 50000 |

### 表 `employee`（3 行）

| id | name | dept_id | salary | rate |
|---|---|---|---|---|
| e1 | Alice Chen | d1 | 72000 | 28 |
| e2 | Bob Li | d1 | 44000 | 19 |
| e3 | Carol Wu | d2 | 50000 | 24 |

### 表 `project`（3 行）

| id | name | dept_id | share_pct | allocation | spent |
|---|---|---|---|---|---|
| p1 | Platform | d1 | 60 | 50400 | 4310 |
| p2 | Tools | d1 | 40 | 33600 | 1520 |
| p3 | Campaign | d2 | 100 | 30000 | 960 |

### 表 `assignment`（4 行）

| id | project_id | employee_id | hours |
|---|---|---|---|
| a1 | p1 | e1 | 120 |
| a2 | p1 | e2 | 50 |
| a3 | p2 | e2 | 80 |
| a4 | p3 | e3 | 40 |

### 表 `calc_line`（4 行）

| id | assignment_id | project_id | amount |
|---|---|---|---|
| cl-a1 | a1 | p1 | 3360 |
| cl-a2 | a2 | p1 | 950 |
| cl-a3 | a3 | p2 | 1520 |
| cl-a4 | a4 | p3 | 960 |

---

## 附：完整触发队列日志（逐事件，含停止/继续/中止解释）

```text
# 触发队列日志 —— 数据集 normal / 逐次执行（pointwise：一条写入立即应用并驱动 FIFO 队列）

终止原因：[drained] 级联排空（无更多变更，到达不动点）
说明：触发队列排空，所有级联分支结束

| # | 轮/跳 | 事件 | 位置/规则 | 队列长 | 解释 |
|---|---|---|---|---|---|
| 1 |  | RUN_START |  |  | 逐次执行开始：3 条种子写入按顺序逐条执行；每条写入立即应用到事务视图，其派生变更进入 FIFO 队列并排空后才执行下一条种子 |
| 2 | R0/h0 | SEED_APPLY | employee[e1] |  | 种子 #1 应用：UPDATE employee[e1] salary: 60000->72000（step#1，用户直写立即对本连接可见）；意图：批量调薪①：Alice(e1) salary 60000→72000（+12000） |
| 3 | h0 | QUEUE_DEQUEUE | employee[e1] | 0 | 出队 employee[e1]（update，变更列 [salary]，因果跳数 h0）；队列剩余 0，开始匹配触发器 |
| 4 | h0 | RULE_FIRE | employee[e1] @trg_payroll |  | 触发器 trg_payroll《员工调薪/调动 → 重算部门工资总额》命中 employee[e1]：按变更后（删除用前像）的 dept_id 汇总该部门全部员工 salary，回写 department.payroll |
| 5 | h0 | INTENT_COLLECT | employee[e1] @trg_payroll |  | 规则 trg_payroll 产出 1 个写入意图，将逐条立即应用并入队 |
| 6 | h1 | WRITE_APPLY | department[d1] @trg_payroll |  | 连带写入应用（step#2）：UPDATE department[d1] payroll: 100000->112000；来源 trg_payroll <- step#1；重算部门 d1 工资总额 = 下属员工 salary 之和 = 112000 |
| 7 | h1 | QUEUE_ENQUEUE | department[d1] @trg_payroll | 1 | 变更 department[d1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 8 | h1 | QUEUE_DEQUEUE | department[d1] | 0 | 出队 department[d1]（update，变更列 [payroll]，因果跳数 h1）；队列剩余 0，开始匹配触发器 |
| 9 | h1 | RULE_FIRE | department[d1] @trg_alloc |  | 触发器 trg_alloc《部门工资变化 → 按份额重算全部项目分配（扇出）》命中 department[d1]：对该部门下每个 project 计算 allocation=(budget-payroll)*share_pct/100，一次命中产出多行 |
| 10 | h1 | INTENT_COLLECT | department[d1] @trg_alloc |  | 规则 trg_alloc 产出 2 个写入意图，将逐条立即应用并入队 |
| 11 | h2 | WRITE_APPLY | project[p1] @trg_alloc |  | 连带写入应用（step#3）：UPDATE project[p1] allocation: 60000->52800；来源 trg_alloc <- step#2；项目 p1 分配 = (预算 200000 - 工资 112000) × 60% = 52800 |
| 12 | h2 | QUEUE_ENQUEUE | project[p1] @trg_alloc | 1 | 变更 project[p1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 13 | h2 | WRITE_APPLY | project[p2] @trg_alloc |  | 连带写入应用（step#4）：UPDATE project[p2] allocation: 40000->35200；来源 trg_alloc <- step#2；项目 p2 分配 = (预算 200000 - 工资 112000) × 40% = 35200 |
| 14 | h2 | QUEUE_ENQUEUE | project[p2] @trg_alloc | 2 | 变更 project[p2] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 15 | h2 | QUEUE_DEQUEUE | project[p1] | 1 | 出队 project[p1]（update，变更列 [allocation]，因果跳数 h2）；队列剩余 1，开始匹配触发器 |
| 16 | h2 | RULE_SKIP | project[p1] | 1 | project[p1] 没有任何触发器匹配（表/事件/监听列均不命中），该分支自然结束；继续处理队列中的其余事件 |
| 17 | h2 | QUEUE_DEQUEUE | project[p2] | 0 | 出队 project[p2]（update，变更列 [allocation]，因果跳数 h2）；队列剩余 0，开始匹配触发器 |
| 18 | h2 | RULE_SKIP | project[p2] | 0 | project[p2] 没有任何触发器匹配（表/事件/监听列均不命中），该分支自然结束；继续处理队列中的其余事件 |
| 19 | R0/h0 | SEED_APPLY | employee[e2] |  | 种子 #2 应用：UPDATE employee[e2] salary: 40000->44000（step#5，用户直写立即对本连接可见）；意图：批量调薪②：Bob(e2) salary 40000→44000（+4000） |
| 20 | h0 | QUEUE_DEQUEUE | employee[e2] | 0 | 出队 employee[e2]（update，变更列 [salary]，因果跳数 h0）；队列剩余 0，开始匹配触发器 |
| 21 | h0 | RULE_FIRE | employee[e2] @trg_payroll |  | 触发器 trg_payroll《员工调薪/调动 → 重算部门工资总额》命中 employee[e2]：按变更后（删除用前像）的 dept_id 汇总该部门全部员工 salary，回写 department.payroll |
| 22 | h0 | INTENT_COLLECT | employee[e2] @trg_payroll |  | 规则 trg_payroll 产出 1 个写入意图，将逐条立即应用并入队 |
| 23 | h1 | WRITE_APPLY | department[d1] @trg_payroll |  | 连带写入应用（step#6）：UPDATE department[d1] payroll: 112000->116000；来源 trg_payroll <- step#5；重算部门 d1 工资总额 = 下属员工 salary 之和 = 116000 |
| 24 | h1 | QUEUE_ENQUEUE | department[d1] @trg_payroll | 1 | 变更 department[d1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 25 | h1 | QUEUE_DEQUEUE | department[d1] | 0 | 出队 department[d1]（update，变更列 [payroll]，因果跳数 h1）；队列剩余 0，开始匹配触发器 |
| 26 | h1 | RULE_FIRE | department[d1] @trg_alloc |  | 触发器 trg_alloc《部门工资变化 → 按份额重算全部项目分配（扇出）》命中 department[d1]：对该部门下每个 project 计算 allocation=(budget-payroll)*share_pct/100，一次命中产出多行 |
| 27 | h1 | INTENT_COLLECT | department[d1] @trg_alloc |  | 规则 trg_alloc 产出 2 个写入意图，将逐条立即应用并入队 |
| 28 | h2 | WRITE_APPLY | project[p1] @trg_alloc |  | 连带写入应用（step#7）：UPDATE project[p1] allocation: 52800->50400；来源 trg_alloc <- step#6；项目 p1 分配 = (预算 200000 - 工资 116000) × 60% = 50400 |
| 29 | h2 | QUEUE_ENQUEUE | project[p1] @trg_alloc | 1 | 变更 project[p1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 30 | h2 | WRITE_APPLY | project[p2] @trg_alloc |  | 连带写入应用（step#8）：UPDATE project[p2] allocation: 35200->33600；来源 trg_alloc <- step#6；项目 p2 分配 = (预算 200000 - 工资 116000) × 40% = 33600 |
| 31 | h2 | QUEUE_ENQUEUE | project[p2] @trg_alloc | 2 | 变更 project[p2] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 32 | h2 | QUEUE_DEQUEUE | project[p1] | 1 | 出队 project[p1]（update，变更列 [allocation]，因果跳数 h2）；队列剩余 1，开始匹配触发器 |
| 33 | h2 | RULE_SKIP | project[p1] | 1 | project[p1] 没有任何触发器匹配（表/事件/监听列均不命中），该分支自然结束；继续处理队列中的其余事件 |
| 34 | h2 | QUEUE_DEQUEUE | project[p2] | 0 | 出队 project[p2]（update，变更列 [allocation]，因果跳数 h2）；队列剩余 0，开始匹配触发器 |
| 35 | h2 | RULE_SKIP | project[p2] | 0 | project[p2] 没有任何触发器匹配（表/事件/监听列均不命中），该分支自然结束；继续处理队列中的其余事件 |
| 36 | R0/h0 | SEED_APPLY | assignment[a1] |  | 种子 #3 应用：UPDATE assignment[a1] hours: 100->120（step#9，用户直写立即对本连接可见）；意图：工时调整：assignment[a1].hours 100→120（触发成本中间行链路） |
| 37 | h0 | QUEUE_DEQUEUE | assignment[a1] | 0 | 出队 assignment[a1]（update，变更列 [hours]，因果跳数 h0）；队列剩余 0，开始匹配触发器 |
| 38 | h0 | RULE_FIRE | assignment[a1] @trg_cost_line |  | 触发器 trg_cost_line《工时变化 → 写计算中间行 calc_line》命中 assignment[a1]：用 assignment.hours × employee.rate 生成/更新 calc_line 中间计算行 |
| 39 | h0 | INTENT_COLLECT | assignment[a1] @trg_cost_line |  | 规则 trg_cost_line 产出 1 个写入意图，将逐条立即应用并入队 |
| 40 | h1 | WRITE_APPLY | calc_line[cl-a1] @trg_cost_line |  | 连带写入应用（step#10）：UPDATE calc_line[cl-a1] amount: 2800->3360；来源 trg_cost_line <- step#9；计算中间行：工时 120 × 时薪 28 = 3360 |
| 41 | h1 | QUEUE_ENQUEUE | calc_line[cl-a1] @trg_cost_line | 1 | 变更 calc_line[cl-a1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 42 | h1 | QUEUE_DEQUEUE | calc_line[cl-a1] | 0 | 出队 calc_line[cl-a1]（update，变更列 [amount]，因果跳数 h1）；队列剩余 0，开始匹配触发器 |
| 43 | h1 | RULE_FIRE | calc_line[cl-a1] @trg_project_spent |  | 触发器 trg_project_spent《计算中间行变化 → 汇总回写项目已耗成本》命中 calc_line[cl-a1]：按 project_id 汇总 calc_line.amount，回写 project.spent |
| 44 | h1 | INTENT_COLLECT | calc_line[cl-a1] @trg_project_spent |  | 规则 trg_project_spent 产出 1 个写入意图，将逐条立即应用并入队 |
| 45 | h2 | WRITE_APPLY | project[p1] @trg_project_spent |  | 连带写入应用（step#11）：UPDATE project[p1] spent: 3750->4310；来源 trg_project_spent <- step#10；项目 p1 已耗成本 = 其 calc_line.amount 之和 = 4310 |
| 46 | h2 | QUEUE_ENQUEUE | project[p1] @trg_project_spent | 1 | 变更 project[p1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 47 | h2 | QUEUE_DEQUEUE | project[p1] | 0 | 出队 project[p1]（update，变更列 [spent]，因果跳数 h2）；队列剩余 0，开始匹配触发器 |
| 48 | h2 | RULE_SKIP | project[p1] | 0 | project[p1] 没有任何触发器匹配（表/事件/监听列均不命中），该分支自然结束；继续处理队列中的其余事件 |
| 49 |  | STOP_DRAINED |  |  | 全部种子的 FIFO 触发队列均已排空：没有新的变更入队，逐次执行到达不动点，正常停止 |

## 决策口径

- `QUEUE_ENQUEUE / ROUND_BEGIN`：**继续**——新变更进入队列/下一轮变更集合，触发器尚未到达不动点。
- `WRITE_NOOP / INTENT_DEDUP`：该写入不会改变状态，不产生新的触发，队列继续处理其余事件。
- `STOP_DRAINED`：**正常停止**——队列空（逐次）或下一轮意图集为空（分轮）。
- `STOP_CYCLE`：**停止（环守卫）**——因果路径重放同一引用边；break 策略保留已产生的写入并结束。
- `ABORT` + `CascadeCycleError`：**整体中止**——abort 策略下异常上抛，事务回滚，全部私有写入丢弃。
```
