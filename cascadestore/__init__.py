"""cascadestore —— 支持有限引用关系、触发级联、保存点追踪与连接隔离的小型事务存储。

公开入口：

* :class:`Database` / :class:`Connection` —— 存储与连接（事务、保存点、隔离读）；
* :class:`TriggerRule` / :class:`Intent` / :class:`SeedWrite` —— 触发器定义；
* :func:`run_pointwise` / :func:`run_rounds` —— 两种级联执行策略；
* :mod:`cascadestore.scenarios` —— 正常级联与循环两套复现数据；
* :mod:`cascadestore.demo` —— 一键复现并生成报告（``python -m cascadestore.demo``）。
"""

from .errors import CascadeCycleError, CascadeStoreError, SavepointError, TransactionError
from .model import Column, Database, Connection, TxnLog, WriteRecord
from .trace import Trace
from .triggers import (
    Change,
    Intent,
    PointwiseEngine,
    RoundEngine,
    RunResult,
    SeedWrite,
    Step,
    TriggerContext,
    TriggerRule,
    run_pointwise,
    run_rounds,
)

__all__ = [
    "CascadeCycleError",
    "CascadeStoreError",
    "SavepointError",
    "TransactionError",
    "Column",
    "Database",
    "Connection",
    "TxnLog",
    "WriteRecord",
    "Trace",
    "Change",
    "Intent",
    "PointwiseEngine",
    "RoundEngine",
    "RunResult",
    "SeedWrite",
    "Step",
    "TriggerContext",
    "TriggerRule",
    "run_pointwise",
    "run_rounds",
]

__version__ = "1.0.0"
