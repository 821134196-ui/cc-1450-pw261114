# 复现报告：循环引用数据集（A↔B 互相写回） —— 逐次执行（pointwise）

- 数据集：`cycle`
- 执行策略：**逐次执行（pointwise）**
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

逐次执行是“一条一执行”，没有原生批次轮次；下表按**因果跳数 hop** 分层（hop0=用户种子直写，hop1=第一代连带写入，依此类推）。注意同一层可能包含不同种子链在不同时刻产生的同一位置的多次写入。

| 因果层 | 修改位置（按实际应用先后） |
|---|---|
| h0 | step#1 `signal_a[a1]` `value`: 0→10 |
| h1 | step#2 `signal_b[b1]` `value`: 0→11 |
| h2 | step#3 `signal_a[a1]` `value`: 10→12 |

**严格修改顺序（FIFO 队列实际应用次序）：**

`#1signal_a[a1] → #2signal_b[b1] → #3signal_a[a1]`

## 修改步骤明细（写入追踪）

| step | 轮/跳 | 来源 | 位置 | 列变更（前像→后像） | 触发说明 |
|---|---|---|---|---|---|
| 1 | R0/h0 | user | `signal_a[a1]` | `value`: 0→10 | 外部触发：signal_a[a1].value 0→10（给环一个初值） |
| 2 | —/h1 | trigger:trg_a_to_b←step1 | `signal_b[b1]` | `value`: 0→11 | 引用 signal_b.a_id→signal_a.id：B[b1].value = A[a1].value(10)+1 = 11 |
| 3 | —/h2 | trigger:trg_b_to_a←step2 | `signal_a[a1]` | `value`: 10→12 | 写回源表：A[a1].value = B[b1].value(11)+1 = 12（环的回程边） |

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
# 触发队列日志 —— 数据集 cycle / 逐次执行（pointwise：一条写入立即应用并驱动 FIFO 队列）

终止原因：[cycle_break] 检测到引用环，按 break 策略停止环上重复触发
说明：引用环 signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1] 在重复边处被 break 策略拦截，级联停止

| # | 轮/跳 | 事件 | 位置/规则 | 队列长 | 解释 |
|---|---|---|---|---|---|
| 1 |  | RUN_START |  |  | 逐次执行开始：1 条种子写入按顺序逐条执行；每条写入立即应用到事务视图，其派生变更进入 FIFO 队列并排空后才执行下一条种子 |
| 2 | R0/h0 | SEED_APPLY | signal_a[a1] |  | 种子 #1 应用：UPDATE signal_a[a1] value: 0->10（step#1，用户直写立即对本连接可见）；意图：外部触发：signal_a[a1].value 0→10（给环一个初值） |
| 3 | h0 | QUEUE_DEQUEUE | signal_a[a1] | 0 | 出队 signal_a[a1]（update，变更列 [value]，因果跳数 h0）；队列剩余 0，开始匹配触发器 |
| 4 | h0 | RULE_FIRE | signal_a[a1] @trg_a_to_b |  | 触发器 trg_a_to_b《A.value 变化 → 联动 B.value = A.value+1》命中 signal_a[a1]：沿有限引用 signal_b.a_id→signal_a.id 找到对应 B 行并更新 |
| 5 | h0 | INTENT_COLLECT | signal_a[a1] @trg_a_to_b |  | 规则 trg_a_to_b 产出 1 个写入意图，将逐条立即应用并入队 |
| 6 | h1 | WRITE_APPLY | signal_b[b1] @trg_a_to_b |  | 连带写入应用（step#2）：UPDATE signal_b[b1] value: 0->11；来源 trg_a_to_b <- step#1；引用 signal_b.a_id→signal_a.id：B[b1].value = A[a1].value(10)+1 = 11 |
| 7 | h1 | QUEUE_ENQUEUE | signal_b[b1] @trg_a_to_b | 1 | 变更 signal_b[b1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 8 | h1 | QUEUE_DEQUEUE | signal_b[b1] | 0 | 出队 signal_b[b1]（update，变更列 [value]，因果跳数 h1）；队列剩余 0，开始匹配触发器 |
| 9 | h1 | RULE_FIRE | signal_b[b1] @trg_b_to_a |  | 触发器 trg_b_to_a《B.value 变化 → 写回 A.value = B.value+1（形成环）》命中 signal_b[b1]：沿引用反向找到源 A 行并写回，与 trg_a_to_b 构成 A→B→A 引用环 |
| 10 | h1 | INTENT_COLLECT | signal_b[b1] @trg_b_to_a |  | 规则 trg_b_to_a 产出 1 个写入意图，将逐条立即应用并入队 |
| 11 | h2 | WRITE_APPLY | signal_a[a1] @trg_b_to_a |  | 连带写入应用（step#3）：UPDATE signal_a[a1] value: 10->12；来源 trg_b_to_a <- step#2；写回源表：A[a1].value = B[b1].value(11)+1 = 12（环的回程边） |
| 12 | h2 | QUEUE_ENQUEUE | signal_a[a1] @trg_b_to_a | 1 | 变更 signal_a[a1] 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续 |
| 13 | h2 | QUEUE_DEQUEUE | signal_a[a1] | 0 | 出队 signal_a[a1]（update，变更列 [value]，因果跳数 h2）；队列剩余 0，开始匹配触发器 |
| 14 | h2 | CYCLE_DETECTED | signal_a[a1] @trg_a_to_b | 0 | 引用环闭合：准备再次触发 trg_a_to_b@signal_a[a1]，但该边已在本因果链中走过；环路径 = signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1] |
| 15 | h2 | STOP_CYCLE | signal_a[a1] @trg_a_to_b | 0 | 环策略为 break：拦截重复边 trg_a_to_b@signal_a[a1]，不再产生下一跳；级联在此停止（队列中剩余事件不再调度），此前 3 条写入保留 |

## 决策口径

- `QUEUE_ENQUEUE / ROUND_BEGIN`：**继续**——新变更进入队列/下一轮变更集合，触发器尚未到达不动点。
- `WRITE_NOOP / INTENT_DEDUP`：该写入不会改变状态，不产生新的触发，队列继续处理其余事件。
- `STOP_DRAINED`：**正常停止**——队列空（逐次）或下一轮意图集为空（分轮）。
- `STOP_CYCLE`：**停止（环守卫）**——因果路径重放同一引用边；break 策略保留已产生的写入并结束。
- `ABORT` + `CascadeCycleError`：**整体中止**——abort 策略下异常上抛，事务回滚，全部私有写入丢弃。

## 环路径

`signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]`
```
