"""开箱即用的演示数据：两枚字轮的格位检修计数。

设计目标：启动 / ``POST /api/reset`` 后即可在 ``/docs`` 演示“跨圈、漏报后补记、
格数冲突退回、检修查询分类”。

字轮 w1（6 格，初始格位 0）预置三笔报停：

* RCP-0001 报停在格 3、**未报格数** -> 按最少格数 3 记下限（provisional，缺报），
  途经格 [1, 2, 3] 各 +1；真实情况是转了 9 格（跨一圈半），待补记。
* RCP-0002 报停在格 5、**未报格数** -> 从格 3 最少 2 格，途经格 [4, 5] 各 +1
  （provisional，缺报）。
* RCP-0003 报停在格 1、带格数 2（confirmed）-> 从格 5 向前 2 格，途经格 [0, 1]
  各 +1，当前格位停在 1。

于是 w1 各格次数下限为 [1, 2, 1, 1, 1, 1]（格 1 被 RCP-0001 与 RCP-0003 各进入
一次），其中格 1..5 有缺报、格 0 无缺报。以门槛 2 查询：格 1 已达门槛为“应检”；
格 2..5 低于门槛且仍能补记，为“待核实”；格 0 低于门槛且无缺报，为“未达”。
把 RCP-0001 补记为 9 格后，它的途经格由 [1,2,3] 扩为跨圈的
[1,2,3,4,5,0,1,2,3]，格 0..5 的下限全部达到 2 -> 全部转为“应检”。

字轮 w2（8 格，初始格位 2）预置一笔带格数的跨圈报停：

* RCP-0004 从格 2 带 10 格报停（跨一圈，10 = 8 + 2）-> 停在格 4，途经
  [3,4,5,6,7,0,1,2,3,4]，格 3、4 各被进入两次。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import MaintenanceMachine

DEMO_WHEELS: list[dict] = [
    {"wheel_id": "w1", "slot_count": 6, "position": 0},
    {"wheel_id": "w2", "slot_count": 8, "position": 2},
]

# (wheel_id, actual_position, steps|None)；None 表示未报格数（先记最少格数下限）。
DEMO_REPORTS: list[tuple[str, int, int | None]] = [
    ("w1", 3, None),    # RCP-0001 漏报，最少 3 格，待补记为 9
    ("w1", 5, None),    # RCP-0002 漏报，最少 2 格
    ("w1", 1, 2),       # RCP-0003 确认 2 格
    ("w2", 4, 10),      # RCP-0004 跨圈确认 10 格
]

DEMO_THRESHOLD = 2


def load_demo(machine: "MaintenanceMachine") -> dict:
    """重置为演示轮组并预置三笔漏报/确认报停与一笔跨圈报停。"""
    config_result = machine.configure([dict(w) for w in DEMO_WHEELS])
    receipts: list[dict] = []
    for wheel_id, actual_position, steps in DEMO_REPORTS:
        receipts.append(
            machine.report_stop(wheel_id, actual_position, steps)
        )
    inspection_w1 = machine.inspect("w1", DEMO_THRESHOLD)
    return {
        "reset": "demo",
        "configured": config_result,
        "threshold": DEMO_THRESHOLD,
        "receipts": receipts,
        "inspection_w1": inspection_w1,
    }
