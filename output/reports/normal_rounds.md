# 复现报告：正常级联数据集（调薪/工时 → 部门 → 项目，含扇出与计算中间行） —— 分轮执行（rounds）

- 数据集：`normal`
- 执行策略：**分轮执行（rounds）**
- 终止结论：**✅ 正常停止：级联排空，到达不动点**
- 终止解释：第 2 轮之后无新变更集合，级联排空
- 实际应用修改步数：7

## 数据集与引用关系

5 张表、4 条触发器。一次批量调薪（e1、e2 两行）与一次工时调整（a1）作为同一输入变更集合；薪资汇总重算部门 payroll，再扇出重算该部门所有项目的 allocation；工时先写入 calc_line 计算中间行，再汇总回 project.spent。无环，级联必然排空。

引用/触发图：

```
employee.salary ──trg_payroll──▶ department.payroll ──trg_alloc(扇出)──▶ project.allocation
assignment.hours ──trg_cost_line──▶ calc_line.amount(中间行) ──trg_project_spent──▶ project.spent
```

## 每轮修改位置

| 轮次 | 性质 | 本轮修改位置（按应用顺序） | 步骤序号 |
|---|---|---|---|
| R0 | 用户种子集合 | 1. `employee[e1]`<br>2. `employee[e2]`<br>3. `assignment[a1]` | 1, 2, 3 |
| R1 | 触发器派生集合 | 1. `department[d1]`<br>2. `calc_line[cl-a1]` | 4, 5 |
| R2 | 触发器派生集合 | 1. `project[p1]`<br>2. `project[p2]` | 6, 7 |

> R0 是用户直接提交的变更集合；R1…Rn 是每轮触发器求值后归并出的派生变更集合。

## 修改步骤明细（写入追踪）

| step | 轮/跳 | 来源 | 位置 | 列变更（前像→后像） | 触发说明 |
|---|---|---|---|---|---|
| 1 | R0/h0 | user | `employee[e1]` | `salary`: 60000→72000 | 批量调薪①：Alice(e1) salary 60000→72000（+12000） |
| 2 | R0/h0 | user | `employee[e2]` | `salary`: 40000→44000 | 批量调薪②：Bob(e2) salary 40000→44000（+4000） |
| 3 | R0/h0 | user | `assignment[a1]` | `hours`: 100→120 | 工时调整：assignment[a1].hours 100→120（触发成本中间行链路） |
| 4 | R1/h1 | trigger:trg_payroll←step1 | `department[d1]` | `payroll`: 100000→116000 | 重算部门 d1 工资总额 = 下属员工 salary 之和 = 116000；重算部门 d1 工资总额 = 下属员工 salary 之和 = 116000 |
| 5 | R1/h1 | trigger:trg_cost_line←step3 | `calc_line[cl-a1]` | `amount`: 2800→3360 | 计算中间行：工时 120 × 时薪 28 = 3360 |
| 6 | R2/h2 | trigger:trg_alloc←step4 | `project[p1]` | `allocation`: 60000→50400，`spent`: 3750→4310 | 项目 p1 分配 = (预算 200000 - 工资 116000) × 60% = 50400；项目 p1 已耗成本 = 其 calc_line.amount 之和 = 4310 |
| 7 | R2/h2 | trigger:trg_alloc←step4 | `project[p2]` | `allocation`: 40000→33600 | 项目 p2 分配 = (预算 200000 - 工资 116000) × 40% = 33600 |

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
# 触发队列日志 —— 数据集 normal / 分轮执行（rounds：按变更集合整轮应用，再统一求值触发器）

终止原因：[drained] 级联排空（无更多变更，到达不动点）
说明：第 2 轮之后无新变更集合，级联排空

| # | 轮/跳 | 事件 | 位置/规则 | 队列长 | 解释 |
|---|---|---|---|---|---|
| 1 |  | RUN_START |  |  | 分轮执行开始：3 条种子写入构成第 0 轮变更集合；每轮先整体应用集合，再统一求值触发器，收集并去重出下一轮集合 |
| 2 | R0 | ROUND_BEGIN |  |  | 第 0 轮（用户种子变更集合，3 个位置）：批次内写入先全部落库，触发器在整轮应用之后才求值，因此规则读到的是整批完成后的一致状态 |
| 3 | R0/h0 | SEED_APPLY | employee[e1] |  | 第 0 轮应用种子（step#1）：UPDATE employee[e1] salary: 60000->72000；批量调薪①：Alice(e1) salary 60000→72000（+12000） |
| 4 | R0/h0 | SEED_APPLY | employee[e2] |  | 第 0 轮应用种子（step#2）：UPDATE employee[e2] salary: 40000->44000；批量调薪②：Bob(e2) salary 40000→44000（+4000） |
| 5 | R0/h0 | SEED_APPLY | assignment[a1] |  | 第 0 轮应用种子（step#3）：UPDATE assignment[a1] hours: 100->120；工时调整：assignment[a1].hours 100→120（触发成本中间行链路） |
| 6 | R0 | ROUND_APPLY |  |  | 第 0 轮变更集合应用完毕：['employee[e1]', 'employee[e2]', 'assignment[a1]'] |
| 7 | R0 | ROUND_EVAL |  |  | 求值第 0 轮的 3 个变更，按注册顺序匹配触发器并收集下一轮意图 |
| 8 | R0/h0 | RULE_FIRE | employee[e1] @trg_payroll |  | 第 0 轮：触发器 trg_payroll《员工调薪/调动 → 重算部门工资总额》命中 employee[e1]：按变更后（删除用前像）的 dept_id 汇总该部门全部员工 salary，回写 department.payroll |
| 9 | R0 | INTENT_COLLECT | employee[e1] @trg_payroll |  | 规则 trg_payroll 对 employee[e1] 产出 1 个意图（归入下一轮集合） |
| 10 | R0/h0 | RULE_FIRE | employee[e2] @trg_payroll |  | 第 0 轮：触发器 trg_payroll《员工调薪/调动 → 重算部门工资总额》命中 employee[e2]：按变更后（删除用前像）的 dept_id 汇总该部门全部员工 salary，回写 department.payroll |
| 11 | R0 | INTENT_COLLECT | employee[e2] @trg_payroll |  | 规则 trg_payroll 对 employee[e2] 产出 1 个意图（归入下一轮集合） |
| 12 | R0/h0 | RULE_FIRE | assignment[a1] @trg_cost_line |  | 第 0 轮：触发器 trg_cost_line《工时变化 → 写计算中间行 calc_line》命中 assignment[a1]：用 assignment.hours × employee.rate 生成/更新 calc_line 中间计算行 |
| 13 | R0 | INTENT_COLLECT | assignment[a1] @trg_cost_line |  | 规则 trg_cost_line 对 assignment[a1] 产出 1 个意图（归入下一轮集合） |
| 14 | R1 | INTENT_DEDUP | department[d1] @trg_payroll |  | 第 1 轮位置 department[d1] 的意图与已归并意图完全相同（规则 trg_payroll 的计算结果一致），去重，不产生第二次写入；级联继续 |
| 15 | R1 | ROUND_BEGIN |  |  | 第 1 轮（级联变更集合）：3 个意图按位置归并为 2 个位置变更 （重复意图去重、同位置补丁合并），本轮整体应用后再求值下游——队列继续推进 |
| 16 | R1 | WRITE_APPLY | department[d1] @trg_payroll |  | 第 1 轮整体应用 UPDATE department[d1] payroll: 100000->116000（step#4，来源规则 trg_payroll，贡献意图 2 个）；重算部门 d1 工资总额 = 下属员工 salary 之和 = 116000；重算部门 d1 工资总额 = 下属员工 salary 之和 = 116000 |
| 17 | R1 | WRITE_APPLY | calc_line[cl-a1] @trg_cost_line |  | 第 1 轮整体应用 UPDATE calc_line[cl-a1] amount: 2800->3360（step#5，来源规则 trg_cost_line，贡献意图 1 个）；计算中间行：工时 120 × 时薪 28 = 3360 |
| 18 | R1 | ROUND_APPLY |  |  | 第 1 轮变更集合整体应用完成：['department[d1]', 'calc_line[cl-a1]']；本轮产生 2 个待求值变更 |
| 19 | R1 | ROUND_EVAL |  |  | 求值第 1 轮的 2 个变更，按注册顺序匹配触发器并收集下一轮意图 |
| 20 | R1/h1 | RULE_FIRE | department[d1] @trg_alloc |  | 第 1 轮：触发器 trg_alloc《部门工资变化 → 按份额重算全部项目分配（扇出）》命中 department[d1]：对该部门下每个 project 计算 allocation=(budget-payroll)*share_pct/100，一次命中产出多行 |
| 21 | R1 | INTENT_COLLECT | department[d1] @trg_alloc |  | 规则 trg_alloc 对 department[d1] 产出 2 个意图（归入下一轮集合） |
| 22 | R1/h1 | RULE_FIRE | calc_line[cl-a1] @trg_project_spent |  | 第 1 轮：触发器 trg_project_spent《计算中间行变化 → 汇总回写项目已耗成本》命中 calc_line[cl-a1]：按 project_id 汇总 calc_line.amount，回写 project.spent |
| 23 | R1 | INTENT_COLLECT | calc_line[cl-a1] @trg_project_spent |  | 规则 trg_project_spent 对 calc_line[cl-a1] 产出 1 个意图（归入下一轮集合） |
| 24 | R2 | INTENT_MERGE | project[p1] @trg_project_spent |  | 第 2 轮位置 project[p1] 的互补补丁（新增列 ['spent']）合并到同一行一次写入（贡献规则 trg_alloc,trg_project_spent）；级联继续 |
| 25 | R2 | ROUND_BEGIN |  |  | 第 2 轮（级联变更集合）：3 个意图按位置归并为 2 个位置变更 （重复意图去重、同位置补丁合并），本轮整体应用后再求值下游——队列继续推进 |
| 26 | R2 | WRITE_APPLY | project[p1] @trg_alloc |  | 第 2 轮整体应用 UPDATE project[p1] allocation: 60000->50400, spent: 3750->4310（step#6，来源规则 trg_alloc,trg_project_spent，贡献意图 2 个）；项目 p1 分配 = (预算 200000 - 工资 116000) × 60% = 50400；项目 p1 已耗成本 = 其 calc_line.amount 之和 = 4310 |
| 27 | R2 | WRITE_APPLY | project[p2] @trg_alloc |  | 第 2 轮整体应用 UPDATE project[p2] allocation: 40000->33600（step#7，来源规则 trg_alloc，贡献意图 1 个）；项目 p2 分配 = (预算 200000 - 工资 116000) × 40% = 33600 |
| 28 | R2 | ROUND_APPLY |  |  | 第 2 轮变更集合整体应用完成：['project[p1]', 'project[p2]']；本轮产生 2 个待求值变更 |
| 29 | R2 | ROUND_EVAL |  |  | 求值第 2 轮的 2 个变更，按注册顺序匹配触发器并收集下一轮意图 |
| 30 | R2 | STOP_DRAINED |  |  | 第 2 轮求值后下一轮变更集合为空：没有任何派生写入，分轮执行到达不动点，正常停止 |

## 决策口径

- `QUEUE_ENQUEUE / ROUND_BEGIN`：**继续**——新变更进入队列/下一轮变更集合，触发器尚未到达不动点。
- `WRITE_NOOP / INTENT_DEDUP`：该写入不会改变状态，不产生新的触发，队列继续处理其余事件。
- `STOP_DRAINED`：**正常停止**——队列空（逐次）或下一轮意图集为空（分轮）。
- `STOP_CYCLE`：**停止（环守卫）**——因果路径重放同一引用边；break 策略保留已产生的写入并结束。
- `ABORT` + `CascadeCycleError`：**整体中止**——abort 策略下异常上抛，事务回滚，全部私有写入丢弃。
```
