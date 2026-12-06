"""触发器规则与两种级联执行引擎。

两种执行策略（本任务要对比的核心）：

* ``pointwise``（逐次执行）：种子写入按给定顺序一条一条应用；每条写入立即进入
  连接的事务视图，其产生的变更进入 FIFO 触发队列，引擎逐条出队、匹配触发器、
  立即应用派生写入并继续入队，直到该种子的队列排空，才处理下一条种子。
  因此下游触发器可能读到**同一批中前一条种子造成的中间聚合值**，
  产生额外的中间修改（报告中会逐步骤列出）。

* ``rounds``（按变更集合分轮执行）：每一轮先把整轮变更集合作为一个批次
  一次性应用，然后才对整轮的所有变更统一求值触发器，收集下一轮的意图集合；
  同一轮内指向同一位置的重复意图去重、互补补丁合并；直到下一轮集合为空。
  触发器读到的总是“整轮应用后”的一致状态，修改位置按轮归集。

环检测采用**因果路径边重放**（而不是全局去重）：每个变更携带来自种子的
转换链 ``(rule, from_position, to_position)``；若准备触发的
``(rule_id, 源位置)`` 已在当前因果链中出现，即判定引用环闭合。
这样不同种子分支上合法的同规则同行重触发（如两笔调薪都重算同一部门薪资）
不会被误判为环。环策略 ``break`` 停止级联并保留已写内容；``abort`` 抛
:class:`CascadeCycleError`，由上层回滚整个事务。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .errors import CascadeCycleError
from .model import Connection, Origin, WriteRecord
from .trace import Trace


# --------------------------------------------------------------------------- #
# 规则 / 意图 / 变更
# --------------------------------------------------------------------------- #

@dataclass
class Intent:
    """触发器动作产出的一个写入意图（尚未落库）。"""

    table: str
    pk: Any
    patch: Optional[dict[str, Any]] = None
    row: Optional[dict[str, Any]] = None
    note: str = ""


@dataclass
class SeedWrite:
    """一次用户直接修改（对比实验的输入变更集合中的一员）。"""

    table: str
    pk: Any
    patch: Optional[dict[str, Any]] = None
    row: Optional[dict[str, Any]] = None
    label: str = ""


class TriggerContext:
    """传给触发器动作的只读上下文（读取走连接的事务可见视图）。"""

    def __init__(self, conn: Connection, trace: Trace) -> None:
        self.conn = conn
        self.trace = trace

    def row(self, table: str, pk: Any) -> Optional[dict[str, Any]]:
        return self.conn.read_row(table, pk)

    def rows(self, table: str) -> list[dict[str, Any]]:
        return self.conn.read_table(table)

    def where(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        return self.conn.find(table, **filters)


TriggerAction = Callable[[TriggerContext, "Change"], list[Intent]]


@dataclass(frozen=True)
class TriggerRule:
    id: str
    title: str
    table: str                                   # 监听的源表
    action: TriggerAction
    events: tuple[str, ...] = ("update",)        # update / insert / delete
    watch: tuple[str, ...] = ()                  # update 时监听的列；空=任意列
    refs: tuple[str, ...] = ()                   # 涉及的引用边（文档/依赖图）
    explanation: str = ""

    def matches(self, ch: "Change") -> bool:
        if ch.table != self.table or ch.op not in self.events:
            return False
        if ch.op == "update" and self.watch and not (set(ch.changed_columns) & set(self.watch)):
            return False
        return True


@dataclass
class Change:
    """一个已经应用、等待触发求值的变更。"""

    table: str
    pk: Any
    op: str
    before: Optional[dict[str, Any]]
    after: Optional[dict[str, Any]]
    changed_columns: tuple[str, ...]
    hop: int
    chain: tuple[dict[str, Any], ...]
    step_idx: int
    round: Optional[int] = None

    @property
    def position(self) -> str:
        return f"{self.table}[{self.pk}]"

    @classmethod
    def from_record(cls, rec: WriteRecord, *, hop: int, chain: tuple[dict, ...],
                    step_idx: int, round_: Optional[int] = None) -> "Change":
        return cls(
            table=rec.table, pk=rec.pk, op=rec.op, before=rec.before, after=rec.after,
            changed_columns=rec.changed_columns, hop=hop, chain=chain,
            step_idx=step_idx, round=round_,
        )


@dataclass
class Step:
    """一次实际落库的修改（报告中“每轮/每步修改位置”的最小单位）。"""

    idx: int
    trace_seq: int
    round: Optional[int]
    hop: int
    origin_kind: str
    rule_id: Optional[str]
    cause_idx: Optional[int]
    table: str
    pk: Any
    before: Optional[dict[str, Any]]
    after: Optional[dict[str, Any]]
    changed_columns: tuple[str, ...]
    note: str = ""

    @property
    def position(self) -> str:
        return f"{self.table}[{self.pk}]"

    def to_dict(self) -> dict[str, Any]:
        return {
            "idx": self.idx,
            "trace_seq": self.trace_seq,
            "round": self.round,
            "hop": self.hop,
            "origin_kind": self.origin_kind,
            "rule_id": self.rule_id,
            "cause_idx": self.cause_idx,
            "table": self.table,
            "pk": self.pk,
            "position": self.position,
            "changed_columns": list(self.changed_columns),
            "before": self.before,
            "after": self.after,
            "note": self.note,
        }


@dataclass
class RoundInfo:
    round: int
    kind: str                 # 'seed' | 'cascade'
    positions: list[str] = field(default_factory=list)
    step_idxs: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"round": self.round, "kind": self.kind, "positions": self.positions,
                "step_idxs": self.step_idxs, "notes": self.notes}


@dataclass
class RunResult:
    scenario: str
    strategy: str
    trace: Trace
    steps: list[Step]
    rounds: list[RoundInfo]

    @property
    def stop_reason(self) -> str:
        return self.trace.stop_reason or "unknown"

    def steps_dicts(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.steps]

    def rounds_dicts(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.rounds]


# --------------------------------------------------------------------------- #
# 引擎基类
# --------------------------------------------------------------------------- #

class BaseEngine:
    strategy = "base"

    def __init__(
        self,
        conn: Connection,
        rules: list[TriggerRule],
        trace: Trace,
        *,
        cycle_policy: str = "break",   # 'break' | 'abort'
        max_steps: int = 200,
        max_rounds: int = 64,
        max_hops: int = 32,
    ) -> None:
        self.conn = conn
        self.rules = list(rules)
        self.trace = trace
        self.cycle_policy = cycle_policy
        self.max_steps = max_steps
        self.max_rounds = max_rounds
        self.max_hops = max_hops
        self.steps: list[Step] = []
        self.rounds: list[RoundInfo] = []
        self._step_seq = 0
        self.terminated = False

    # -- 共用工具 ----------------------------------------------------------- #

    def _record_step(self, rec: WriteRecord, *, trace_event_seq: int, round_: Optional[int],
                     hop: int, note: str) -> Step:
        self._step_seq += 1
        step = Step(
            idx=self._step_seq,
            trace_seq=trace_event_seq,
            round=round_,
            hop=hop,
            origin_kind=rec.origin.kind,
            rule_id=rec.origin.rule_id,
            cause_idx=rec.origin.cause_step,
            table=rec.table,
            pk=rec.pk,
            before=rec.before,
            after=rec.after,
            changed_columns=rec.changed_columns,
            note=note,
        )
        self.steps.append(step)
        return step

    def _budget_check(self, *, where: str) -> bool:
        """返回 True 表示已触发预算停止。"""
        if self._step_seq >= self.max_steps:
            self.trace.add(
                "STOP_BUDGET",
                f"已应用 {self._step_seq} 条修改，达到步数预算 {self.max_steps}（{where}）；"
                "为防止失控写入强制停止级联",
            )
            self.trace.finish("budget", f"达到最大修改步数 {self.max_steps}")
            self.terminated = True
            return True
        return False

    def _cycle_guard(self, rule: TriggerRule, ch: Change, *, queue_len: Optional[int] = None) -> str:
        """在触发规则前检查因果路径环。返回 'ok' | 'cycle_break'；abort 直接抛异常。"""
        repeat_idx = next(
            (i for i, t in enumerate(ch.chain)
             if t["rule"] == rule.id and t["from"] == ch.position),
            None,
        )
        if repeat_idx is None:
            if ch.hop >= self.max_hops:
                self.trace.add(
                    "STOP_BUDGET",
                    f"因果跳数达到 {ch.hop}（上限 {self.max_hops}），疑似超长引用链，强制停止",
                    rule_id=rule.id, position=ch.position, hop=ch.hop,
                )
                self.trace.finish("budget", f"因果跳数上限 {self.max_hops}")
                self.terminated = True
                return "cycle_break"
            return "ok"

        loop_transitions = list(ch.chain[repeat_idx:])
        loop_text = self._loop_text(loop_transitions)
        cycle_info = {
            "repeated_edge": {"rule": rule.id, "rule_title": rule.title, "position": ch.position},
            "loop": loop_transitions,
            "loop_text": loop_text,
        }
        self.trace.add(
            "CYCLE_DETECTED",
            f"引用环闭合：准备再次触发 {rule.id}@{ch.position}，但该边已在本因果链中走过；"
            f"环路径 = {loop_text}",
            rule_id=rule.id, position=ch.position, hop=ch.hop,
            queue_len=queue_len, data=cycle_info,
        )
        if self.cycle_policy == "abort":
            self.trace.add(
                "ABORT",
                f"环策略为 abort：抛出 CascadeCycleError，触发队列停止调度，本次事务整体中止；"
                f"已追踪的 {self._step_seq} 条写入（含连带写入）将随事务回滚全部丢弃",
                rule_id=rule.id, position=ch.position, hop=ch.hop, queue_len=queue_len,
            )
            self.trace.finish(
                "cycle_abort",
                f"检测到引用环（{loop_text}），策略 abort → 整体中止",
                cycle=cycle_info,
            )
            raise CascadeCycleError(
                f"引用环导致级联无法收敛：{loop_text}",
                loop=loop_transitions,
                repeated_edge=cycle_info["repeated_edge"],
                trace=self.trace,
            )

        self.trace.add(
            "STOP_CYCLE",
            f"环策略为 break：拦截重复边 {rule.id}@{ch.position}，不再产生下一跳；"
            f"级联在此停止（队列中剩余事件不再调度），此前 {self._step_seq} 条写入保留",
            rule_id=rule.id, position=ch.position, hop=ch.hop, queue_len=queue_len,
        )
        self.trace.finish(
            "cycle_break",
            f"引用环 {loop_text} 在重复边处被 break 策略拦截，级联停止",
            cycle=cycle_info,
        )
        self.terminated = True
        return "cycle_break"

    @staticmethod
    def _loop_text(transitions: list[dict[str, Any]]) -> str:
        """把转换链渲染成 ``A --[rule]--> B --[rule]--> A`` 的闭合环文本。"""
        nodes = [transitions[0]["from"]] + [t["to"] for t in transitions]
        parts = [nodes[0]]
        for t, node in zip(transitions, nodes[1:]):
            parts.append(f"--[{t['rule']}]--> {node}")
        return " ".join(parts)

    def build_result(self, scenario: str) -> RunResult:
        return RunResult(
            scenario=scenario, strategy=self.strategy, trace=self.trace,
            steps=list(self.steps), rounds=list(self.rounds),
        )

    def _rules_for(self, ch: Change) -> list[TriggerRule]:
        return [r for r in self.rules if r.matches(ch)]


# --------------------------------------------------------------------------- #
# 逐次执行引擎
# --------------------------------------------------------------------------- #

class PointwiseEngine(BaseEngine):
    strategy = "pointwise"

    def run(self, scenario: str, seeds: list[SeedWrite]) -> RunResult:
        self.trace.add(
            "RUN_START",
            f"逐次执行开始：{len(seeds)} 条种子写入按顺序逐条执行；"
            "每条写入立即应用到事务视图，其派生变更进入 FIFO 队列并排空后才执行下一条种子",
            data={"seed_count": len(seeds), "cycle_policy": self.cycle_policy},
        )
        ctx = TriggerContext(self.conn, self.trace)

        for seed_no, seed in enumerate(seeds, start=1):
            pos = f"{seed.table}[{seed.pk}]"
            rec = self.conn.write(
                seed.table, seed.pk, patch=seed.patch, row=seed.row,
                origin=Origin(kind="user"),
            )
            if rec is None:
                self.trace.add("WRITE_NOOP", f"种子 #{seed_no} 写入 {pos} 值未变化，不产生变更",
                               position=pos, round=0, hop=0)
                continue
            step = self._record_step(
                rec, trace_event_seq=0, round_=0, hop=0, note=seed.label or "用户直接修改",
            )
            ev = self.trace.add(
                "SEED_APPLY",
                f"种子 #{seed_no} 应用：{rec.summary()}（step#{step.idx}，用户直写立即对本连接可见）"
                + (f"；意图：{seed.label}" if seed.label else ""),
                round=0, hop=0, position=pos,
                data={"step_idx": step.idx, "record_seq": rec.seq},
            )
            step.trace_seq = ev.seq
            root = Change.from_record(rec, hop=0, chain=(), step_idx=step.idx, round_=0)
            queue: deque[Change] = deque([root])

            while queue and not self.terminated:
                ch = queue.popleft()
                self.trace.add(
                    "QUEUE_DEQUEUE",
                    f"出队 {ch.position}（{ch.op}，变更列 [{', '.join(ch.changed_columns)}]，"
                    f"因果跳数 h{ch.hop}）；队列剩余 {len(queue)}，开始匹配触发器",
                    hop=ch.hop, position=ch.position, queue_len=len(queue),
                    data={"step_idx": ch.step_idx},
                )
                matched = self._dispatch(ch, ctx, queue)
                if self.terminated:
                    return self.build_result(scenario)
                if not matched:
                    self.trace.add(
                        "RULE_SKIP",
                        f"{ch.position} 没有任何触发器匹配（表/事件/监听列均不命中），该分支自然结束；"
                        "继续处理队列中的其余事件",
                        hop=ch.hop, position=ch.position, queue_len=len(queue),
                    )
                if self._budget_check(where=f"处理 {ch.position}"):
                    return self.build_result(scenario)

        if not self.terminated:
            self.trace.add(
                "STOP_DRAINED",
                "全部种子的 FIFO 触发队列均已排空：没有新的变更入队，逐次执行到达不动点，正常停止",
            )
            self.trace.finish("drained", "触发队列排空，所有级联分支结束")
        return self.build_result(scenario)

    def _dispatch(self, ch: Change, ctx: TriggerContext, queue: deque[Change]) -> bool:
        matched_any = False
        for rule in self._rules_for(ch):
            guard = self._cycle_guard(rule, ch, queue_len=len(queue))
            if guard != "ok":
                return matched_any
            matched_any = True
            fire_ev = self.trace.add(
                "RULE_FIRE",
                f"触发器 {rule.id}《{rule.title}》命中 {ch.position}：{rule.explanation}",
                rule_id=rule.id, position=ch.position, hop=ch.hop,
                data={"refs": list(rule.refs), "changed_columns": list(ch.changed_columns)},
            )
            try:
                intents = rule.action(ctx, ch) or []
            except Exception as exc:  # 触发器动作失败 -> 整体中止
                self.trace.add(
                    "ABORT",
                    f"触发器 {rule.id} 动作执行失败：{type(exc).__name__}: {exc}；级联整体中止",
                    rule_id=rule.id, position=ch.position, hop=ch.hop,
                )
                self.trace.finish("aborted", f"触发器 {rule.id} 动作失败：{exc}")
                raise
            self.trace.add(
                "INTENT_COLLECT",
                f"规则 {rule.id} 产出 {len(intents)} 个写入意图，将逐条立即应用并入队",
                rule_id=rule.id, position=ch.position, hop=ch.hop,
                data={"intents": [{"table": i.table, "pk": i.pk, "note": i.note} for i in intents]},
            )
            for intent in intents:
                if self._budget_check(where=f"应用 {intent.table}[{intent.pk}]"):
                    return matched_any
                self._apply_intent(intent, rule, ch, queue, fire_seq=fire_ev.seq)
                if self.terminated:
                    return matched_any
        return matched_any

    def _apply_intent(self, intent: Intent, rule: TriggerRule, ch: Change,
                      queue: deque[Change], *, fire_seq: int) -> None:
        pos = f"{intent.table}[{intent.pk}]"
        rec = self.conn.write(
            intent.table, intent.pk, patch=intent.patch, row=intent.row,
            origin=Origin(kind="trigger", rule_id=rule.id, cause_step=ch.step_idx, hop=ch.hop + 1),
            trace_seq=fire_seq,
        )
        if rec is None:
            self.trace.add(
                "WRITE_NOOP",
                f"连带写入 {pos}（由 {rule.id} 产生）计算结果与现值相同，抑制写入且不再入队——"
                "这是级联收敛的信号，队列继续",
                rule_id=rule.id, position=pos, hop=ch.hop + 1,
                data={"rule_id": rule.id, "cause_step": ch.step_idx, "note": intent.note},
            )
            return
        step = self._record_step(
            rec, trace_event_seq=0, round_=None, hop=ch.hop + 1,
            note=intent.note or f"触发器 {rule.id}",
        )
        # 回填 trace 事件序号关联（Step.trace_seq 记录随后的 APPLY 事件序号由下方事件决定）
        apply_ev = self.trace.add(
            "WRITE_APPLY",
            f"连带写入应用（step#{step.idx}）：{rec.summary()}；来源 {rule.id} <- step#{ch.step_idx}；"
            f"{intent.note}",
            rule_id=rule.id, position=pos, hop=ch.hop + 1,
            data={"step_idx": step.idx, "record_seq": rec.seq, "rule_id": rule.id,
                  "cause_step": ch.step_idx},
        )
        step.trace_seq = apply_ev.seq
        transition = {"rule": rule.id, "from": ch.position, "to": pos}
        child = Change.from_record(
            rec, hop=ch.hop + 1, chain=ch.chain + (transition,),
            step_idx=step.idx, round_=None,
        )
        queue.append(child)
        self.trace.add(
            "QUEUE_ENQUEUE",
            f"变更 {pos} 已进入触发队列（FIFO 队尾），等待匹配其下游触发器——继续",
            rule_id=rule.id, position=pos, hop=ch.hop + 1, queue_len=len(queue),
            data={"step_idx": step.idx},
        )


# --------------------------------------------------------------------------- #
# 分轮执行引擎
# --------------------------------------------------------------------------- #

@dataclass
class _MergedIntent:
    key: tuple[str, Any]
    table: str
    pk: Any
    patch: dict[str, Any]
    row: Optional[dict[str, Any]]
    notes: list[str]
    rule_ids: list[str]
    cause_step: int
    hop: int
    chain: tuple[dict[str, Any], ...]
    primary_rule: str


class RoundEngine(BaseEngine):
    strategy = "rounds"

    def run(self, scenario: str, seeds: list[SeedWrite]) -> RunResult:
        self.trace.add(
            "RUN_START",
            f"分轮执行开始：{len(seeds)} 条种子写入构成第 0 轮变更集合；"
            "每轮先整体应用集合，再统一求值触发器，收集并去重出下一轮集合",
            data={"seed_count": len(seeds), "cycle_policy": self.cycle_policy},
        )
        ctx = TriggerContext(self.conn, self.trace)

        # ---- 第 0 轮：种子集合整批应用 ------------------------------------ #
        round_no = 0
        seed_changes: list[Change] = []
        seed_positions: list[str] = []
        seed_step_idxs: list[int] = []
        self.trace.add(
            "ROUND_BEGIN",
            f"第 0 轮（用户种子变更集合，{len(seeds)} 个位置）：批次内写入先全部落库，"
            "触发器在整轮应用之后才求值，因此规则读到的是整批完成后的一致状态",
            round=0, data={"seed_positions": [f"{s.table}[{s.pk}]" for s in seeds]},
        )
        for seed_no, seed in enumerate(seeds, start=1):
            pos = f"{seed.table}[{seed.pk}]"
            rec = self.conn.write(
                seed.table, seed.pk, patch=seed.patch, row=seed.row, origin=Origin(kind="user"),
            )
            if rec is None:
                self.trace.add("WRITE_NOOP", f"种子 #{seed_no} {pos} 值未变化", position=pos, round=0)
                continue
            step = self._record_step(
                rec, trace_event_seq=0, round_=0, hop=0, note=seed.label or "用户直接修改",
            )
            ev = self.trace.add(
                "SEED_APPLY",
                f"第 0 轮应用种子（step#{step.idx}）：{rec.summary()}"
                + (f"；{seed.label}" if seed.label else ""),
                round=0, hop=0, position=pos, data={"step_idx": step.idx},
            )
            step.trace_seq = ev.seq
            seed_changes.append(Change.from_record(rec, hop=0, chain=(), step_idx=step.idx, round_=0))
            seed_positions.append(pos)
            seed_step_idxs.append(step.idx)
        self.rounds.append(RoundInfo(0, "seed", positions=seed_positions, step_idxs=seed_step_idxs,
                                      notes=["用户直接修改的初始变更集合"]))
        self.trace.add(
            "ROUND_APPLY", f"第 0 轮变更集合应用完毕：{seed_positions}",
            round=0, data={"positions": seed_positions, "step_idxs": seed_step_idxs},
        )

        current = seed_changes
        while current and not self.terminated:
            if round_no >= self.max_rounds:
                self.trace.add("STOP_BUDGET", f"达到最大轮数 {self.max_rounds}，强制停止", round=round_no)
                self.trace.finish("budget", f"最大轮数 {self.max_rounds}")
                self.terminated = True
                return self.build_result(scenario)

            # ---- 对当前轮的变更集合统一求值，收集意图 ---------------------- #
            intents: list[tuple[Intent, TriggerRule, Change]] = []
            self.trace.add(
                "ROUND_EVAL",
                f"求值第 {round_no} 轮的 {len(current)} 个变更，按注册顺序匹配触发器并收集下一轮意图",
                round=round_no,
                data={"changes": [c.position for c in current]},
            )
            for ch in current:
                for rule in self._rules_for(ch):
                    guard = self._cycle_guard(rule, ch)
                    if guard != "ok":
                        return self.build_result(scenario)
                    fire_ev = self.trace.add(
                        "RULE_FIRE",
                        f"第 {round_no} 轮：触发器 {rule.id}《{rule.title}》命中 {ch.position}：{rule.explanation}",
                        round=round_no, rule_id=rule.id, position=ch.position, hop=ch.hop,
                        data={"refs": list(rule.refs)},
                    )
                    try:
                        produced = rule.action(ctx, ch) or []
                    except Exception as exc:
                        self.trace.add("ABORT", f"触发器 {rule.id} 动作失败：{exc}；整体中止",
                                       round=round_no, rule_id=rule.id, position=ch.position)
                        self.trace.finish("aborted", f"触发器 {rule.id} 失败：{exc}")
                        raise
                    self.trace.add(
                        "INTENT_COLLECT",
                        f"规则 {rule.id} 对 {ch.position} 产出 {len(produced)} 个意图（归入下一轮集合）",
                        round=round_no, rule_id=rule.id, position=ch.position,
                        data={"fire_trace_seq": fire_ev.seq,
                              "intents": [{"table": i.table, "pk": i.pk, "note": i.note} for i in produced]},
                    )
                    for intent in produced:
                        intents.append((intent, rule, ch))

            if not intents:
                self.trace.add(
                    "STOP_DRAINED",
                    f"第 {round_no} 轮求值后下一轮变更集合为空：没有任何派生写入，分轮执行到达不动点，正常停止",
                    round=round_no,
                )
                self.trace.finish("drained", f"第 {round_no} 轮之后无新变更集合，级联排空")
                return self.build_result(scenario)

            # ---- 按位置去重 / 合并，形成下一轮集合 ------------------------- #
            merged = self._merge_intents(intents, round_no=round_no)
            round_no += 1
            positions = [m.key and f"{m.table}[{m.pk}]" for m in merged]
            self.trace.add(
                "ROUND_BEGIN",
                f"第 {round_no} 轮（级联变更集合）：{len(intents)} 个意图按位置归并为 {len(merged)} 个位置变更 "
                f"（重复意图去重、同位置补丁合并），本轮整体应用后再求值下游——队列继续推进",
                round=round_no, data={"positions": positions},
            )

            next_changes: list[Change] = []
            step_idxs: list[int] = []
            applied_positions: list[str] = []
            notes: list[str] = []
            for m in merged:
                if self._budget_check(where=f"第 {round_no} 轮 {m.table}[{m.pk}]"):
                    return self.build_result(scenario)
                rec = self.conn.write(
                    m.table, m.pk, patch=m.patch, row=m.row,
                    origin=Origin(kind="trigger", rule_id=m.primary_rule, cause_step=m.cause_step, hop=m.hop),
                )
                if rec is None:
                    self.trace.add(
                        "WRITE_NOOP",
                        f"第 {round_no} 轮位置 {m.table}[{m.pk}] 的归并结果与现值相同，整轮中抑制该写入",
                        round=round_no, rule_id=m.primary_rule, position=f"{m.table}[{m.pk}]",
                    )
                    continue
                step = self._record_step(
                    rec, trace_event_seq=0, round_=round_no, hop=m.hop,
                    note="；".join(m.notes) or f"触发器 {m.primary_rule}",
                )
                ev = self.trace.add(
                    "WRITE_APPLY",
                    f"第 {round_no} 轮整体应用 {rec.summary()}（step#{step.idx}，"
                    f"来源规则 {','.join(dict.fromkeys(m.rule_ids))}，贡献意图 {len(m.rule_ids)} 个）；"
                    + "；".join(m.notes),
                    round=round_no, rule_id=m.primary_rule, position=f"{m.table}[{m.pk}]",
                    data={"step_idx": step.idx, "record_seq": rec.seq, "rule_ids": m.rule_ids,
                          "contributors": len(m.rule_ids)},
                )
                step.trace_seq = ev.seq
                # m.chain 在归并时已包含“原因变更 -> 本位置”的转换，直接作为子变更链。
                ch = Change.from_record(rec, hop=m.hop, chain=m.chain, step_idx=step.idx, round_=round_no)
                next_changes.append(ch)
                applied_positions.append(step.position)
                step_idxs.append(step.idx)
                notes.append(step.note)

            self.rounds.append(RoundInfo(round_no, "cascade", positions=applied_positions,
                                         step_idxs=step_idxs, notes=notes))
            self.trace.add(
                "ROUND_APPLY",
                f"第 {round_no} 轮变更集合整体应用完成：{applied_positions}；"
                f"本轮产生 {len(next_changes)} 个待求值变更",
                round=round_no, data={"positions": applied_positions, "step_idxs": step_idxs},
            )
            if not next_changes:
                self.trace.add(
                    "STOP_DRAINED",
                    f"第 {round_no} 轮归并后的写入全部是无变化写入，没有可继续触发的变更，正常停止",
                    round=round_no,
                )
                self.trace.finish("drained", f"第 {round_no} 轮全部写入 no-op，级联收敛")
                return self.build_result(scenario)
            current = next_changes

        return self.build_result(scenario)

    def _merge_intents(self, intents: list[tuple[Intent, TriggerRule, Change]], *, round_no: int) -> list[_MergedIntent]:
        merged_map: dict[tuple[str, Any], _MergedIntent] = {}
        order: list[tuple[str, Any]] = []
        for intent, rule, ch in intents:
            key = (intent.table, intent.pk)
            pos = f"{intent.table}[{intent.pk}]"
            transition_seed = {"rule": rule.id, "from": ch.position, "to": pos}
            if key not in merged_map:
                order.append(key)
                merged_map[key] = _MergedIntent(
                    key=key, table=intent.table, pk=intent.pk,
                    patch=dict(intent.patch or {}), row=intent.row,
                    notes=[intent.note] if intent.note else [],
                    rule_ids=[rule.id], cause_step=ch.step_idx, hop=ch.hop + 1,
                    chain=ch.chain + (transition_seed,), primary_rule=rule.id,
                )
                continue
            m = merged_map[key]
            m.rule_ids.append(rule.id)
            if intent.note:
                m.notes.append(intent.note)
            new_patch = dict(intent.patch or {})
            # 先在合并前判断与已有补丁的关系，再写入，避免把互补合并误判为重复。
            overlap = set(new_patch) & set(m.patch)
            identical_duplicate = bool(new_patch) and all(
                c in m.patch and m.patch[c] == v for c, v in new_patch.items()
            )
            conflicts = [
                {"column": col, "first": m.patch[col], "later": value, "later_rule": rule.id}
                for col, value in new_patch.items()
                if col in m.patch and m.patch[col] != value
            ]
            for col, value in new_patch.items():
                m.patch[col] = value  # 稳定顺序下后者覆盖；本任务数据中无同列冲突
            if conflicts:
                self.trace.add(
                    "INTENT_MERGE",
                    f"第 {round_no + 1} 轮位置 {pos} 收到同列冲突补丁 {conflicts}；按规则/变更稳定顺序以后者为准合并",
                    round=round_no + 1, position=pos, rule_id=rule.id, data={"conflicts": conflicts},
                )
            elif identical_duplicate:
                self.trace.add(
                    "INTENT_DEDUP",
                    f"第 {round_no + 1} 轮位置 {pos} 的意图与已归并意图完全相同（规则 {rule.id} 的计算结果一致），"
                    "去重，不产生第二次写入；级联继续",
                    round=round_no + 1, position=pos, rule_id=rule.id,
                    data={"merged_columns": list(m.patch.keys()), "duplicate_rules": m.rule_ids},
                )
            else:
                self.trace.add(
                    "INTENT_MERGE",
                    f"第 {round_no + 1} 轮位置 {pos} 的互补补丁（新增列 {sorted(set(new_patch) - overlap)}）"
                    f"合并到同一行一次写入（贡献规则 {','.join(dict.fromkeys(m.rule_ids))}）；级联继续",
                    round=round_no + 1, position=pos, rule_id=rule.id,
                    data={"merged_columns": list(m.patch.keys()), "merged_rules": m.rule_ids},
                )
        return [merged_map[k] for k in order]


def run_pointwise(conn: Connection, rules: list[TriggerRule], scenario: str,
                  seeds: list[SeedWrite], *, cycle_policy: str = "break",
                  max_steps: int = 200) -> RunResult:
    trace = Trace(strategy="pointwise", scenario=scenario)
    engine = PointwiseEngine(conn, rules, trace, cycle_policy=cycle_policy, max_steps=max_steps)
    return engine.run(scenario, seeds)


def run_rounds(conn: Connection, rules: list[TriggerRule], scenario: str,
               seeds: list[SeedWrite], *, cycle_policy: str = "break",
               max_rounds: int = 64) -> RunResult:
    trace = Trace(strategy="rounds", scenario=scenario)
    engine = RoundEngine(conn, rules, trace, cycle_policy=cycle_policy, max_rounds=max_rounds)
    return engine.run(scenario, seeds)
