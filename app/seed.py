"""开箱即用的演示展柜数据。

四枚字轮组成一行，目标“山河锦绣”。字序里刻意安排了重复字与不同初始格位，
便于在 /docs 里验证“向前最少格数”“按实际停位续算”“重复回报幂等”等规则。

初始派步（reset / 启动后立即存在的在途指令）：

* w1 字序 [山,河,风,山,云,石]，初始格位 1（河），目标“山”：
  最近的山在格 3（另一个山在格 0，循环距离 5）-> CMD 走 2 格停格 3。
* w2 字序 [水,河,川,河,海,潮]，初始格位 4（海），目标“河”：
  最近的河在格 1（循环距离 3；格 3 的河距离 5）-> CMD 走 3 格停格 1。
* w3 字序 [锦,绣,缎,锦,绸,绫]，初始格位 5（绫），目标“锦”：
  最近的锦在格 0（距离 1；格 3 距离 4）-> CMD 走 1 格停格 0。
* w4 字序 [绣,花,绣,纹,丝,锦]，初始格位 4（丝），目标“绣”：
  最近的绣在格 0（距离 2；格 2 距离 4）-> CMD 走 2 格停格 0。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .core import WheelMachine

DEMO_WHEELS: list[dict] = [
    {"wheel_id": "w1", "chars": ["山", "河", "风", "山", "云", "石"], "position": 1},
    {"wheel_id": "w2", "chars": ["水", "河", "川", "河", "海", "潮"], "position": 4},
    {"wheel_id": "w3", "chars": ["锦", "绣", "缎", "锦", "绸", "绫"], "position": 5},
    {"wheel_id": "w4", "chars": ["绣", "花", "绣", "纹", "丝", "锦"], "position": 4},
]

DEMO_TARGET = "山河锦绣"


def load_demo(machine: "WheelMachine", *, with_target: bool = True) -> dict:
    """重置为演示展柜；默认同时提交演示目标并派出首批指令。"""
    config_result = machine.configure([dict(w) for w in DEMO_WHEELS])
    target_result = (
        machine.submit_target(DEMO_TARGET) if with_target else None
    )
    return {
        "reset": "demo",
        "target": DEMO_TARGET if with_target else None,
        "configured": config_result,
        "target_result": target_result,
    }
