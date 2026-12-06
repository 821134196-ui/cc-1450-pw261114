# 复现报告：循环引用数据集（A↔B 互相写回） —— 分轮执行（rounds）

- 数据集：`cycle`
- 执行策略：**分轮执行（rounds）**
- 终止结论：**⛔ 停止：检测到引用环，break 策略拦截重复边**
- 终止解释：引用环 signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1] 在重复边处被 break 策略拦截，级联停止
- 实际应用修改步数：3

## 数据集与引用关系

2 张表、1 条引用关系 signal_b.a_id→signal_a.id 与 2 条触发器：A 的 value 变化把 B 置为 A+1，B 的变化又把 A 置为 B+1，形成 A→B→A 环且数值每跳 +1。环守卫在因果路径重放同一边时闭合：break 策略停止并保留 3 步写入；abort 策略整体回滚。

引用/触发图：

```
signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]
```

## 每轮修改位置

| 轮次 | 性质 | 本轮修改位置（按应用顺序） | 步骤序号 |
|---|---|---|---|
| R0 | 用户种子集合 | 1. `signal_a[a1]` | 1 |
| R1 | 触发器派生集合 | 1. `signal_b[b1]` | 2 |
| R2 | 触发器派生集合 | 1. `signal_a[a1]` | 3 |

> R0 是用户直接提交的变更集合；R1…Rn 是每轮触发器求值后归并出的派生变更集合。

## 修改步骤明细（写入追踪）

| step | 轮/跳 | 来源 | 位置 | 列变更（前像→后像） | 触发说明 |
|---|---|---|---|---|---|
| 1 | R0/h0 | user | `signal_a[a1]` | `value`: 0→10 | 外部触发：signal_a[a1].value 0→10（给环一个初值） |
| 2 | R1/h1 | trigger:trg_a_to_b←step1 | `signal_b[b1]` | `value`: 0→11 | 引用 signal_b.a_id→signal_a.id：B[b1].value = A[a1].value(10)+1 = 11 |
| 3 | R2/h2 | trigger:trg_b_to_a←step2 | `signal_a[a1]` | `value`: 10→12 | 写回源表：A[a1].value = B[b1].value(11)+1 = 12（环的回程边） |

## 环检测证据

环文本：`signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]`

重复边：`trg_a_to_b@signal_a[a1]`

## 最终状态（提交后）

### 表 `signal_a`（1 行）

| id | value |
|---|---|
| a1 | 12 |

### 表 `signal_b`（1 行）

| id | a_id | value |
|---|---|---|
| b1 | a1 | 11 |

---

## 附：完整触发队列日志（逐事件，含停止/继续/中止解释）

```text
# 触发队列日志 —— 数据集 cycle / 分轮执行（rounds：按变更集合整轮应用，再统一求值触发器）

终止原因：[cycle_break] 检测到引用环，按 break 策略停止环上重复触发
说明：引用环 signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1] 在重复边处被 break 策略拦截，级联停止

| # | 轮/跳 | 事件 | 位置/规则 | 队列长 | 解释 |
|---|---|---|---|---|---|
| 1 |  | RUN_START |  |  | 分轮执行开始：1 条种子写入构成第 0 轮变更集合；每轮先整体应用集合，再统一求值触发器，收集并去重出下一轮集合 |
| 2 | R0 | ROUND_BEGIN |  |  | 第 0 轮（用户种子变更集合，1 个位置）：批次内写入先全部落库，触发器在整轮应用之后才求值，因此规则读到的是整批完成后的一致状态 |
| 3 | R0/h0 | SEED_APPLY | signal_a[a1] |  | 第 0 轮应用种子（step#1）：UPDATE signal_a[a1] value: 0->10；外部触发：signal_a[a1].value 0→10（给环一个初值） |
| 4 | R0 | ROUND_APPLY |  |  | 第 0 轮变更集合应用完毕：['signal_a[a1]'] |
| 5 | R0 | ROUND_EVAL |  |  | 求值第 0 轮的 1 个变更，按注册顺序匹配触发器并收集下一轮意图 |
| 6 | R0/h0 | RULE_FIRE | signal_a[a1] @trg_a_to_b |  | 第 0 轮：触发器 trg_a_to_b《A.value 变化 → 联动 B.value = A.value+1》命中 signal_a[a1]：沿有限引用 signal_b.a_id→signal_a.id 找到对应 B 行并更新 |
| 7 | R0 | INTENT_COLLECT | signal_a[a1] @trg_a_to_b |  | 规则 trg_a_to_b 对 signal_a[a1] 产出 1 个意图（归入下一轮集合） |
| 8 | R1 | ROUND_BEGIN |  |  | 第 1 轮（级联变更集合）：1 个意图按位置归并为 1 个位置变更 （重复意图去重、同位置补丁合并），本轮整体应用后再求值下游——队列继续推进 |
| 9 | R1 | WRITE_APPLY | signal_b[b1] @trg_a_to_b |  | 第 1 轮整体应用 UPDATE signal_b[b1] value: 0->11（step#2，来源规则 trg_a_to_b，贡献意图 1 个）；引用 signal_b.a_id→signal_a.id：B[b1].value = A[a1].value(10)+1 = 11 |
| 10 | R1 | ROUND_APPLY |  |  | 第 1 轮变更集合整体应用完成：['signal_b[b1]']；本轮产生 1 个待求值变更 |
| 11 | R1 | ROUND_EVAL |  |  | 求值第 1 轮的 1 个变更，按注册顺序匹配触发器并收集下一轮意图 |
| 12 | R1/h1 | RULE_FIRE | signal_b[b1] @trg_b_to_a |  | 第 1 轮：触发器 trg_b_to_a《B.value 变化 → 写回 A.value = B.value+1（形成环）》命中 signal_b[b1]：沿引用反向找到源 A 行并写回，与 trg_a_to_b 构成 A→B→A 引用环 |
| 13 | R1 | INTENT_COLLECT | signal_b[b1] @trg_b_to_a |  | 规则 trg_b_to_a 对 signal_b[b1] 产出 1 个意图（归入下一轮集合） |
| 14 | R2 | ROUND_BEGIN |  |  | 第 2 轮（级联变更集合）：1 个意图按位置归并为 1 个位置变更 （重复意图去重、同位置补丁合并），本轮整体应用后再求值下游——队列继续推进 |
| 15 | R2 | WRITE_APPLY | signal_a[a1] @trg_b_to_a |  | 第 2 轮整体应用 UPDATE signal_a[a1] value: 10->12（step#3，来源规则 trg_b_to_a，贡献意图 1 个）；写回源表：A[a1].value = B[b1].value(11)+1 = 12（环的回程边） |
| 16 | R2 | ROUND_APPLY |  |  | 第 2 轮变更集合整体应用完成：['signal_a[a1]']；本轮产生 1 个待求值变更 |
| 17 | R2 | ROUND_EVAL |  |  | 求值第 2 轮的 1 个变更，按注册顺序匹配触发器并收集下一轮意图 |
| 18 | h2 | CYCLE_DETECTED | signal_a[a1] @trg_a_to_b |  | 引用环闭合：准备再次触发 trg_a_to_b@signal_a[a1]，但该边已在本因果链中走过；环路径 = signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1] |
| 19 | h2 | STOP_CYCLE | signal_a[a1] @trg_a_to_b |  | 环策略为 break：拦截重复边 trg_a_to_b@signal_a[a1]，不再产生下一跳；级联在此停止（队列中剩余事件不再调度），此前 3 条写入保留 |

## 决策口径

- `QUEUE_ENQUEUE / ROUND_BEGIN`：**继续**——新变更进入队列/下一轮变更集合，触发器尚未到达不动点。
- `WRITE_NOOP / INTENT_DEDUP`：该写入不会改变状态，不产生新的触发，队列继续处理其余事件。
- `STOP_DRAINED`：**正常停止**——队列空（逐次）或下一轮意图集为空（分轮）。
- `STOP_CYCLE`：**停止（环守卫）**——因果路径重放同一引用边；break 策略保留已产生的写入并结束。
- `ABORT` + `CascadeCycleError`：**整体中止**——abort 策略下异常上抛，事务回滚，全部私有写入丢弃。

## 环路径

`signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]`
```
