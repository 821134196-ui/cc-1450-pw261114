"""两套复现数据与触发器定义。

数据集 1 ``normal``（正常级联，含扇出与计算中间行表）：

    employee.salary ──trg_payroll──▶ department.payroll
                                          │ trg_alloc（扇出到该部门全部项目）
                                          ▼
                                     project.allocation
    assignment.hours ──trg_cost_line──▶ calc_line.amount（计算中间行）
                                          │ trg_project_spent
                                          ▼
                                     project.spent

数据集 2 ``cycle``（引用环 A↔B 写回）：

    signal_a.value ──trg_a_to_b──▶ signal_b.value
          ▲                            │
          └──── trg_b_to_a ───────────┘

所有数字都固定且经过手工核算，测试与报告据此断言每一轮的修改位置与终值。
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import Column, Database
from .triggers import Change, Intent, SeedWrite, TriggerContext, TriggerRule


# --------------------------------------------------------------------------- #
# 数据集 1：正常级联
# --------------------------------------------------------------------------- #

def build_normal_database() -> Database:
    db = Database(name="normal-cascade")
    db.create_table("department", [
        Column("id", "text"), Column("name", "text"),
        Column("budget", "int"), Column("payroll", "int"),
    ])
    db.create_table("employee", [
        Column("id", "text"), Column("name", "text"), Column("dept_id", "text"),
        Column("salary", "int"), Column("rate", "int"),
    ])
    db.create_table("project", [
        Column("id", "text"), Column("name", "text"), Column("dept_id", "text"),
        Column("share_pct", "int"), Column("allocation", "int"), Column("spent", "int"),
    ])
    db.create_table("assignment", [
        Column("id", "text"), Column("project_id", "text"),
        Column("employee_id", "text"), Column("hours", "int"),
    ])
    # calc_line 是触发器动作写入的“用于计算的中间行”落表位置。
    db.create_table("calc_line", [
        Column("id", "text"), Column("assignment_id", "text"),
        Column("project_id", "text"), Column("amount", "int"),
    ])

    db.seed("department", [
        {"id": "d1", "name": "Engineering", "budget": 200000, "payroll": 100000},
        {"id": "d2", "name": "Sales", "budget": 80000, "payroll": 50000},
    ])
    db.seed("employee", [
        {"id": "e1", "name": "Alice Chen", "dept_id": "d1", "salary": 60000, "rate": 28},
        {"id": "e2", "name": "Bob Li", "dept_id": "d1", "salary": 40000, "rate": 19},
        {"id": "e3", "name": "Carol Wu", "dept_id": "d2", "salary": 50000, "rate": 24},
    ])
    db.seed("project", [
        # allocation = floor((budget - payroll) * share_pct / 100)
        {"id": "p1", "name": "Platform", "dept_id": "d1", "share_pct": 60,
         "allocation": 60000, "spent": 3750},
        {"id": "p2", "name": "Tools", "dept_id": "d1", "share_pct": 40,
         "allocation": 40000, "spent": 1520},
        {"id": "p3", "name": "Campaign", "dept_id": "d2", "share_pct": 100,
         "allocation": 30000, "spent": 960},
    ])
    db.seed("assignment", [
        {"id": "a1", "project_id": "p1", "employee_id": "e1", "hours": 100},
        {"id": "a2", "project_id": "p1", "employee_id": "e2", "hours": 50},
        {"id": "a3", "project_id": "p2", "employee_id": "e2", "hours": 80},
        {"id": "a4", "project_id": "p3", "employee_id": "e3", "hours": 40},
    ])
    db.seed("calc_line", [
        {"id": "cl-a1", "assignment_id": "a1", "project_id": "p1", "amount": 2800},  # 100*28
        {"id": "cl-a2", "assignment_id": "a2", "project_id": "p1", "amount": 950},   # 50*19
        {"id": "cl-a3", "assignment_id": "a3", "project_id": "p2", "amount": 1520},  # 80*19
        {"id": "cl-a4", "assignment_id": "a4", "project_id": "p3", "amount": 960},  # 40*24
    ])
    return db


def _trg_payroll(ctx: TriggerContext, ch: Change) -> list[Intent]:
    dept_id = (ch.after or ch.before or {}).get("dept_id")
    total = sum(e["salary"] for e in ctx.where("employee", dept_id=dept_id))
    return [Intent(
        "department", dept_id, patch={"payroll": total},
        note=f"重算部门 {dept_id} 工资总额 = 下属员工 salary 之和 = {total}",
    )]


def _trg_alloc(ctx: TriggerContext, ch: Change) -> list[Intent]:
    dept = ctx.row("department", ch.pk)
    remaining = dept["budget"] - dept["payroll"]
    intents: list[Intent] = []
    for p in ctx.where("project", dept_id=dept["id"]):
        allocation = remaining * p["share_pct"] // 100
        intents.append(Intent(
            "project", p["id"], patch={"allocation": allocation},
            note=f"项目 {p['id']} 分配 = (预算 {dept['budget']} - 工资 {dept['payroll']}) "
                 f"× {p['share_pct']}% = {allocation}",
        ))
    return intents


def _trg_cost_line(ctx: TriggerContext, ch: Change) -> list[Intent]:
    assignment = ch.after
    employee = ctx.row("employee", assignment["employee_id"])
    amount = assignment["hours"] * employee["rate"]
    return [Intent(
        "calc_line", f"cl-{assignment['id']}",
        patch={"assignment_id": assignment["id"], "project_id": assignment["project_id"],
               "amount": amount},
        note=f"计算中间行：工时 {assignment['hours']} × 时薪 {employee['rate']} = {amount}",
    )]


def _trg_project_spent(ctx: TriggerContext, ch: Change) -> list[Intent]:
    line = ch.after
    total = sum(c["amount"] for c in ctx.where("calc_line", project_id=line["project_id"]))
    return [Intent(
        "project", line["project_id"], patch={"spent": total},
        note=f"项目 {line['project_id']} 已耗成本 = 其 calc_line.amount 之和 = {total}",
    )]


def normal_rules() -> list[TriggerRule]:
    return [
        TriggerRule(
            id="trg_payroll", title="员工调薪/调动 → 重算部门工资总额",
            table="employee", events=("update", "insert", "delete"), watch=("salary", "dept_id"),
            action=_trg_payroll, refs=("employee.dept_id->department.id",),
            explanation="按变更后（删除用前像）的 dept_id 汇总该部门全部员工 salary，回写 department.payroll",
        ),
        TriggerRule(
            id="trg_alloc", title="部门工资变化 → 按份额重算全部项目分配（扇出）",
            table="department", events=("update",), watch=("payroll", "budget"),
            action=_trg_alloc, refs=("project.dept_id->department.id",),
            explanation="对该部门下每个 project 计算 allocation=(budget-payroll)*share_pct/100，一次命中产出多行",
        ),
        TriggerRule(
            id="trg_cost_line", title="工时变化 → 写计算中间行 calc_line",
            table="assignment", events=("update",), watch=("hours",),
            action=_trg_cost_line, refs=("assignment.employee_id->employee.id",
                                          "assignment.project_id->project.id"),
            explanation="用 assignment.hours × employee.rate 生成/更新 calc_line 中间计算行",
        ),
        TriggerRule(
            id="trg_project_spent", title="计算中间行变化 → 汇总回写项目已耗成本",
            table="calc_line", events=("update", "insert"), watch=("amount", "project_id"),
            action=_trg_project_spent, refs=("calc_line.project_id->project.id",),
            explanation="按 project_id 汇总 calc_line.amount，回写 project.spent",
        ),
    ]


def normal_seeds() -> list[SeedWrite]:
    return [
        SeedWrite("employee", "e1", patch={"salary": 72000},
                  label="批量调薪①：Alice(e1) salary 60000→72000（+12000）"),
        SeedWrite("employee", "e2", patch={"salary": 44000},
                  label="批量调薪②：Bob(e2) salary 40000→44000（+4000）"),
        SeedWrite("assignment", "a1", patch={"hours": 120},
                  label="工时调整：assignment[a1].hours 100→120（触发成本中间行链路）"),
    ]


# 手工核算的期望终值（两种策略都必须收敛到这里）
NORMAL_EXPECTED_FINAL = {
    "department": {"d1": {"payroll": 116000}, "d2": {"payroll": 50000, "budget": 80000}},
    "project": {
        "p1": {"allocation": 50400, "spent": 4310},
        "p2": {"allocation": 33600, "spent": 1520},
        "p3": {"allocation": 30000, "spent": 960},
    },
    "calc_line": {"cl-a1": {"amount": 3360}},
}

# 分轮策略期望的每轮修改位置（测试与报告的基准）
NORMAL_ROUNDS_EXPECTED = [
    {"round": 0, "positions": ["employee[e1]", "employee[e2]", "assignment[a1]"]},
    {"round": 1, "positions": ["department[d1]", "calc_line[cl-a1]"]},
    {"round": 2, "positions": ["project[p1]", "project[p2]"]},
]

# 逐次策略期望的严格修改顺序位置（11 步）
NORMAL_POINTWISE_EXPECTED_STEPS = [
    "employee[e1]", "department[d1]", "project[p1]", "project[p2]",
    "employee[e2]", "department[d1]", "project[p1]", "project[p2]",
    "assignment[a1]", "calc_line[cl-a1]", "project[p1]",
]


# --------------------------------------------------------------------------- #
# 数据集 2：引用环
# --------------------------------------------------------------------------- #

def build_cycle_database() -> Database:
    db = Database(name="cycle-feedback")
    db.create_table("signal_a", [Column("id", "text"), Column("value", "int")])
    db.create_table("signal_b", [
        Column("id", "text"), Column("a_id", "text"), Column("value", "int"),
    ])
    db.seed("signal_a", [{"id": "a1", "value": 0}])
    db.seed("signal_b", [{"id": "b1", "a_id": "a1", "value": 0}])
    return db


def _trg_a_to_b(ctx: TriggerContext, ch: Change) -> list[Intent]:
    a = ch.after
    out: list[Intent] = []
    for b in ctx.where("signal_b", a_id=a["id"]):
        new_value = a["value"] + 1
        out.append(Intent(
            "signal_b", b["id"], patch={"value": new_value},
            note=f"引用 signal_b.a_id→signal_a.id：B[{b['id']}].value = A[{a['id']}].value({a['value']})+1 = {new_value}",
        ))
    return out


def _trg_b_to_a(ctx: TriggerContext, ch: Change) -> list[Intent]:
    b = ch.after
    a = ctx.row("signal_a", b["a_id"])
    new_value = b["value"] + 1
    return [Intent(
        "signal_a", a["id"], patch={"value": new_value},
        note=f"写回源表：A[{a['id']}].value = B[{b['id']}].value({b['value']})+1 = {new_value}（环的回程边）",
    )]


def cycle_rules() -> list[TriggerRule]:
    return [
        TriggerRule(
            id="trg_a_to_b", title="A.value 变化 → 联动 B.value = A.value+1",
            table="signal_a", events=("update",), watch=("value",),
            action=_trg_a_to_b, refs=("signal_b.a_id->signal_a.id",),
            explanation="沿有限引用 signal_b.a_id→signal_a.id 找到对应 B 行并更新",
        ),
        TriggerRule(
            id="trg_b_to_a", title="B.value 变化 → 写回 A.value = B.value+1（形成环）",
            table="signal_b", events=("update",), watch=("value",),
            action=_trg_b_to_a, refs=("signal_a.id<-signal_b.a_id",),
            explanation="沿引用反向找到源 A 行并写回，与 trg_a_to_b 构成 A→B→A 引用环",
        ),
    ]


def cycle_seeds() -> list[SeedWrite]:
    return [SeedWrite("signal_a", "a1", patch={"value": 10},
                      label="外部触发：signal_a[a1].value 0→10（给环一个初值）")]


CYCLE_EXPECTED_BREAK_FINAL = {"signal_a": {"a1": {"value": 12}}, "signal_b": {"b1": {"value": 11}}}
CYCLE_ROUNDS_EXPECTED = [
    {"round": 0, "positions": ["signal_a[a1]"]},
    {"round": 1, "positions": ["signal_b[b1]"]},
    {"round": 2, "positions": ["signal_a[a1]"]},
]
CYCLE_POINTWISE_EXPECTED_STEPS = ["signal_a[a1]", "signal_b[b1]", "signal_a[a1]"]

# 环的文本表示（报告用）
CYCLE_LOOP_TEXT = "signal_a[a1] --[trg_a_to_b]--> signal_b[b1] --[trg_b_to_a]--> signal_a[a1]"


@dataclass
class ScenarioSpec:
    key: str
    title: str
    database_factory: object
    rules_factory: object
    seeds_factory: object
    description: str
    graph: str


SCENARIOS: dict[str, ScenarioSpec] = {
    "normal": ScenarioSpec(
        key="normal",
        title="正常级联数据集（调薪/工时 → 部门 → 项目，含扇出与计算中间行）",
        database_factory=build_normal_database,
        rules_factory=normal_rules,
        seeds_factory=normal_seeds,
        description=(
            "5 张表、4 条触发器。一次批量调薪（e1、e2 两行）与一次工时调整（a1）作为同一输入变更集合；"
            "薪资汇总重算部门 payroll，再扇出重算该部门所有项目的 allocation；"
            "工时先写入 calc_line 计算中间行，再汇总回 project.spent。无环，级联必然排空。"
        ),
        graph=(
            "employee.salary ──trg_payroll──▶ department.payroll ──trg_alloc(扇出)──▶ project.allocation\n"
            "assignment.hours ──trg_cost_line──▶ calc_line.amount(中间行) ──trg_project_spent──▶ project.spent"
        ),
    ),
    "cycle": ScenarioSpec(
        key="cycle",
        title="循环引用数据集（A↔B 互相写回）",
        database_factory=build_cycle_database,
        rules_factory=cycle_rules,
        seeds_factory=cycle_seeds,
        description=(
            "2 张表、1 条引用关系 signal_b.a_id→signal_a.id 与 2 条触发器："
            "A 的 value 变化把 B 置为 A+1，B 的变化又把 A 置为 B+1，形成 A→B→A 环且数值每跳 +1。"
            "环守卫在因果路径重放同一边时闭合：break 策略停止并保留 3 步写入；abort 策略整体回滚。"
        ),
        graph=CYCLE_LOOP_TEXT,
    ),
}
