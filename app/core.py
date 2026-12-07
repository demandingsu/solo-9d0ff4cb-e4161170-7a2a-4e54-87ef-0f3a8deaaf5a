"""展柜字轮换签核心状态机（与 Web 框架无关，线程安全）。

业务规则（对应需求）：

* 每个字轮有一条循环字序 ``chars`` 与当前已确认格位 ``position``（0 基）。
* 同一字可以出现在同一轮的多个格位；派指令时沿“向前”方向找距当前格位
  步数最少的那个目标字格，步数即指令格数。
* 每轮任意时刻至多一条已派出、未回报的指令（``active_command_id``）。
* 途中可以改目标文字：新目标立即成为“最新文字”，但已派指令照走；
  指令回报后按实际停位重新计算下一条指令。
* 回报按指令 id 幂等：首次回报写入实际停位并改写轮位；重复回报原样返回，
  不得改写格位。
* 只有所有轮都停稳（无在途指令）且当前格位字拼出最新文字时，展签才可见；
  否则一律显示遮挡。
* 新目标中若有任一字在对应轮的循环字序中不存在，则整行新目标退回
  （``accepted=False``），最新有效目标保持不变，原换签继续。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional


class ApiError(Exception):
    """可映射为 HTTP 错误响应的领域错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 400,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra or {}


def nearest_forward(
    chars: list[str], position: int, target: str
) -> Optional[tuple[int, int]]:
    """沿向前（格位索引递增、到末尾回绕）方向找最近的目标字格。

    返回 ``(最少步数, 命中格位索引)``；字序中没有目标字时返回 ``None``。
    同一字有多格时取循环距离 ``(idx - position) % n`` 最小者。
    """
    n = len(chars)
    best_steps: Optional[int] = None
    best_index: Optional[int] = None
    for idx, ch in enumerate(chars):
        if ch != target:
            continue
        steps = (idx - position) % n
        if best_steps is None or steps < best_steps:
            best_steps = steps
            best_index = idx
    if best_index is None or best_steps is None:
        return None
    return best_steps, best_index


@dataclass
class Wheel:
    wheel_id: str
    chars: list[str]
    position: int
    row_index: int
    active_command_id: Optional[str] = None
    command_ids: list[str] = field(default_factory=list)

    @property
    def length(self) -> int:
        return len(self.chars)


@dataclass
class Command:
    id: str
    wheel_id: str
    row_index: int
    target_version: int
    from_position: int
    target_char: str
    target_index: int
    steps: int
    created_at: float
    status: str = "dispatched"  # dispatched -> reported
    actual_position: Optional[int] = None
    actual_char: Optional[str] = None
    reported_at: Optional[float] = None
    duplicate_reports: int = 0


class WheelMachine:
    """整行展柜的字轮编排器。所有公开方法均在锁内完成状态迁移。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.wheels: dict[str, Wheel] = {}
        self.order: list[str] = []
        self.commands: dict[str, Command] = {}
        self.latest_text: Optional[str] = None
        self.target_version: int = 0
        self._command_seq = 0

    # ------------------------------------------------------------------ config

    @staticmethod
    def _parse_wheel(raw: dict[str, Any], row_index: int, fallback_id: str) -> Wheel:
        wheel_id = raw.get("wheel_id") or raw.get("id") or fallback_id
        if not isinstance(wheel_id, str) or not wheel_id.strip():
            raise ApiError("bad_wheel_id", "轮编号必须是非空字符串", 422)
        wheel_id = wheel_id.strip()

        chars = raw.get("chars")
        if not isinstance(chars, list) or not chars:
            raise ApiError(
                "bad_chars", f"轮 {wheel_id} 的循环字序 chars 必须是非空数组", 422
            )
        normalized: list[str] = []
        for ch in chars:
            if not isinstance(ch, str) or len(ch) != 1:
                raise ApiError(
                    "bad_char",
                    f"轮 {wheel_id} 的字序元素必须是单个字符，收到 {ch!r}",
                    422,
                )
            normalized.append(ch)

        position = raw.get("position", raw.get("current_position", 0))
        if isinstance(position, bool) or not isinstance(position, int):
            raise ApiError(
                "bad_position", f"轮 {wheel_id} 的当前格位 position 必须是整数", 422
            )
        if not 0 <= position < len(normalized):
            raise ApiError(
                "position_out_of_range",
                f"轮 {wheel_id} 当前格位 {position} 越界，合法范围 0..{len(normalized) - 1}",
                422,
            )
        return Wheel(wheel_id=wheel_id, chars=normalized, position=position,
                     row_index=row_index)

    def configure(self, wheels: list[dict[str, Any]]) -> dict[str, Any]:
        """整行录入：用给定字轮列表替换当前配置并清空全部运行态。"""
        with self._lock:
            if not isinstance(wheels, list) or not wheels:
                raise ApiError("no_wheels", "至少录入一个字轮", 422)
            new_wheels: dict[str, Wheel] = {}
            order: list[str] = []
            for i, raw in enumerate(wheels):
                wheel = self._parse_wheel(raw, i, f"w{i + 1}")
                if wheel.wheel_id in new_wheels:
                    raise ApiError(
                        "duplicate_wheel",
                        f"轮编号重复：{wheel.wheel_id}",
                        422,
                        extra={"duplicate_wheel_id": wheel.wheel_id},
                    )
                new_wheels[wheel.wheel_id] = wheel
                order.append(wheel.wheel_id)

            self.wheels = new_wheels
            self.order = order
            self.commands.clear()
            self.latest_text = None
            self.target_version = 0
            self._command_seq = 0
            return {
                "configured": True,
                "wheel_count": len(order),
                "wheels": [self._wheel_view_locked(self.wheels[wid]) for wid in order],
            }

    def add_wheel(self, raw: dict[str, Any]) -> dict[str, Any]:
        """追加录入一个字轮（行内位置即追加序号，既有轮的行位不变）。"""
        with self._lock:
            wheel = self._parse_wheel(raw, len(self.order), f"w{len(self.order) + 1}")
            if wheel.wheel_id in self.wheels:
                raise ApiError(
                    "duplicate_wheel",
                    f"轮编号已存在：{wheel.wheel_id}",
                    409,
                    extra={"duplicate_wheel_id": wheel.wheel_id},
                )
            self.wheels[wheel.wheel_id] = wheel
            self.order.append(wheel.wheel_id)
            return self._wheel_view_locked(wheel)

    # ------------------------------------------------------------------ targets

    def submit_target(self, text: str) -> dict[str, Any]:
        """提交整行目标文字；必要时为空闲轮派发指令。

        目标不可行（缺字 / 长度不符）时不改变最新有效目标，返回
        ``accepted=False`` 的结果供上层映射为 422。
        """
        with self._lock:
            if not self.order:
                raise ApiError(
                    "no_wheels",
                    "尚未录入任何字轮，请先调用 POST /api/exhibit/configure",
                    409,
                )
            if not isinstance(text, str) or len(text) == 0:
                raise ApiError("empty_target", "目标文字不能为空", 422)
            if len(text) != len(self.order):
                raise ApiError(
                    "target_length_mismatch",
                    f"目标文字长度 {len(text)} 与字轮数 {len(self.order)} 不一致",
                    422,
                    extra={
                        "expected_length": len(self.order),
                        "received_length": len(text),
                        "text": text,
                    },
                )

            missing: list[dict[str, Any]] = []
            for i, wid in enumerate(self.order):
                ch = text[i]
                wheel = self.wheels[wid]
                if ch not in wheel.chars:
                    missing.append(
                        {
                            "row": i,
                            "wheel_id": wid,
                            "char": ch,
                            "available": list(wheel.chars),
                        }
                    )

            if missing:
                # 有字转不出来：退回新目标；latest_text 保持原样，原换签继续。
                created = self._reconcile_locked()
                return {
                    "accepted": False,
                    "error_code": "char_unavailable",
                    "message": (
                        "新目标中存在对应字轮循环字序里没有的字，新目标已退回；"
                        "继续执行原来的换签"
                    ),
                    "rejected_text": text,
                    "missing": missing,
                    "effective_text": self.latest_text,
                    "target_version": self.target_version,
                    "dispatched": [self._command_brief(c) for c in created],
                    "label": self._label_view_locked(),
                }

            self.latest_text = text
            self.target_version += 1
            created = self._reconcile_locked()
            return {
                "accepted": True,
                "target_version": self.target_version,
                "text": text,
                "dispatched": [self._command_brief(c) for c in created],
                "label": self._label_view_locked(),
            }

    # ------------------------------------------------------------------ dispatch

    def _reconcile_locked(self) -> list[Command]:
        created: list[Command] = []
        for wid in self.order:
            cmd = self._dispatch_for_wheel_locked(self.wheels[wid])
            if cmd is not None:
                created.append(cmd)
        return created

    def _dispatch_for_wheel_locked(self, wheel: Wheel) -> Optional[Command]:
        """为单个空闲轮按“向前最少格数”派一条指令；已有在途指令则跳过。"""
        if wheel.active_command_id is not None:
            return None
        if self.latest_text is None:
            return None
        if wheel.row_index >= len(self.latest_text):
            # 行结构变化（追加了轮）后旧目标覆盖不到该轮，等待新整行目标。
            return None

        target = self.latest_text[wheel.row_index]
        plan = nearest_forward(wheel.chars, wheel.position, target)
        if plan is None:
            # 已接受的目标必然可拼出；防御性处理。
            return None
        steps, target_index = plan
        if steps == 0:
            # 当前格位就是目标字（可能命中多格中的当前格），无需派指令。
            return None

        self._command_seq += 1
        cmd = Command(
            id=f"CMD-{self._command_seq:04d}",
            wheel_id=wheel.wheel_id,
            row_index=wheel.row_index,
            target_version=self.target_version,
            from_position=wheel.position,
            target_char=target,
            target_index=target_index,
            steps=steps,
            created_at=time.time(),
        )
        self.commands[cmd.id] = cmd
        wheel.active_command_id = cmd.id
        wheel.command_ids.append(cmd.id)
        return cmd

    # ------------------------------------------------------------------ report

    def report_stop(
        self, command_id: str, actual_position: Optional[int]
    ) -> dict[str, Any]:
        """凭指令回报实际停位。首次回报生效；重复回报幂等且不改格位。"""
        with self._lock:
            cmd = self.commands.get(command_id)
            if cmd is None:
                raise ApiError(
                    "command_not_found",
                    f"指令 {command_id} 不存在",
                    404,
                    extra={"command_id": command_id},
                )
            wheel = self.wheels[cmd.wheel_id]

            if cmd.status == "reported":
                # 重复回报：不校验、不覆盖、不改写轮位。
                cmd.duplicate_reports += 1
                return self._receipt_locked(cmd, wheel, duplicate=True)

            if actual_position is None:
                # /docs 一键模拟理想停位：停在指令指定的目标格。
                actual_position = cmd.target_index
            if isinstance(actual_position, bool) or not isinstance(actual_position, int):
                raise ApiError(
                    "bad_actual_position",
                    "actual_position 必须是整数格位序号",
                    422,
                )
            if not 0 <= actual_position < wheel.length:
                raise ApiError(
                    "actual_position_out_of_range",
                    f"实际停位 {actual_position} 越界，合法范围 0..{wheel.length - 1}",
                    422,
                    extra={
                        "command_id": command_id,
                        "wheel_id": wheel.wheel_id,
                        "valid_range": [0, wheel.length - 1],
                    },
                )

            # 首次回报：结算指令，并以实际停位作为该轮最新格位。
            cmd.status = "reported"
            cmd.actual_position = actual_position
            cmd.actual_char = wheel.chars[actual_position]
            cmd.reported_at = time.time()
            wheel.position = actual_position
            wheel.active_command_id = None

            # 后续按实际停位为最新目标算步：朝最新文字补派下一条（如有必要）。
            self._dispatch_for_wheel_locked(wheel)
            return self._receipt_locked(cmd, wheel, duplicate=False)

    def _receipt_locked(
        self, cmd: Command, wheel: Wheel, *, duplicate: bool
    ) -> dict[str, Any]:
        active = (
            self.commands.get(wheel.active_command_id)
            if wheel.active_command_id is not None
            else None
        )
        return {
            "command_id": cmd.id,
            "wheel_id": wheel.wheel_id,
            "duplicate": duplicate,
            "message": (
                "重复回报已忽略，格位保持首次回报值"
                if duplicate
                else "报停已入账，格位按实际停位更新"
            ),
            "instruction": {
                "target_version": cmd.target_version,
                "from_position": cmd.from_position,
                "target_char": cmd.target_char,
                "target_index": cmd.target_index,
                "steps": cmd.steps,
            },
            "report": {
                "actual_position": cmd.actual_position,
                "actual_char": cmd.actual_char,
                "reported_at": cmd.reported_at,
                "duplicate_reports": cmd.duplicate_reports,
            },
            "wheel_position": wheel.position,
            "wheel_current_char": wheel.chars[wheel.position],
            "next_command": self._command_brief(active) if active is not None else None,
            "label": self._label_view_locked(),
        }

    # ------------------------------------------------------------------ views

    def _command_brief(self, cmd: Command) -> dict[str, Any]:
        return {
            "id": cmd.id,
            "wheel_id": cmd.wheel_id,
            "row": cmd.row_index,
            "target_version": cmd.target_version,
            "status": cmd.status,
            "from_position": cmd.from_position,
            "target_char": cmd.target_char,
            "target_index": cmd.target_index,
            "steps": cmd.steps,
            "created_at": cmd.created_at,
            "actual_position": cmd.actual_position,
            "actual_char": cmd.actual_char,
            "reported_at": cmd.reported_at,
            "duplicate_reports": cmd.duplicate_reports,
        }

    def _wheel_view_locked(self, wheel: Wheel) -> dict[str, Any]:
        active = (
            self.commands.get(wheel.active_command_id)
            if wheel.active_command_id is not None
            else None
        )
        last_cmd = (
            self.commands.get(wheel.command_ids[-1]) if wheel.command_ids else None
        )
        target_char: Optional[str] = None
        if self.latest_text is not None and wheel.row_index < len(self.latest_text):
            target_char = self.latest_text[wheel.row_index]
        current_char = wheel.chars[wheel.position]
        aligned = (
            active is None
            and target_char is not None
            and current_char == target_char
        )
        return {
            "row": wheel.row_index,
            "wheel_id": wheel.wheel_id,
            "chars": list(wheel.chars),
            "length": wheel.length,
            "position": wheel.position,
            "current_char": current_char,
            "target_char": target_char,
            "aligned": aligned,
            "active_command": self._command_brief(active) if active is not None else None,
            "last_command": self._command_brief(last_cmd) if last_cmd is not None else None,
            "command_count": len(wheel.command_ids),
        }

    def _label_view_locked(self) -> dict[str, Any]:
        wheels = [self._wheel_view_locked(self.wheels[wid]) for wid in self.order]
        count = len(wheels)

        if self.latest_text is None:
            return {
                "phase": "no_target",
                "visible": False,
                "latest_text": None,
                "target_version": self.target_version,
                "display_text": None,
                "mask": None,
                "reason": "尚未提交整行目标文字",
                "active_command_ids": [],
                "wheels": wheels,
            }

        if len(self.latest_text) != count:
            return {
                "phase": "config_mismatch",
                "visible": False,
                "latest_text": self.latest_text,
                "target_version": self.target_version,
                "display_text": None,
                "mask": "■" * count,
                "reason": "字轮数量与最新目标文字长度不一致，请重新提交整行目标",
                "active_command_ids": [
                    w["active_command"]["id"] for w in wheels if w["active_command"]
                ],
                "wheels": wheels,
            }

        active_ids = [
            w["active_command"]["id"] for w in wheels if w["active_command"] is not None
        ]
        visible = all(w["aligned"] for w in wheels)
        if visible:
            phase = "visible"
            reason = "全部字轮停稳且拼出最新文字，展签可见"
        elif active_ids:
            phase = "occluded"
            reason = "仍有字轮在转动/等待报停，展签遮挡中"
        else:
            phase = "occluded"
            reason = "字轮已停稳但尚未拼出最新文字，展签遮挡中"

        return {
            "phase": phase,
            "visible": visible,
            "latest_text": self.latest_text,
            "target_version": self.target_version,
            "display_text": self.latest_text if visible else None,
            "mask": self.latest_text if visible else "■" * len(self.latest_text),
            "reason": reason,
            "active_command_ids": active_ids,
            "wheels": wheels,
        }

    # ------------------------------------------------------------ public reads

    def list_wheels(self) -> dict[str, Any]:
        with self._lock:
            return {
                "wheel_count": len(self.order),
                "wheels": [self._wheel_view_locked(self.wheels[wid]) for wid in self.order],
            }

    def label_view(self) -> dict[str, Any]:
        with self._lock:
            return self._label_view_locked()

    def list_commands(self, wheel_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            cmds = list(self.commands.values())
            if wheel_id is not None:
                cmds = [c for c in cmds if c.wheel_id == wheel_id]
            cmds.sort(key=lambda c: c.created_at)
            return {"count": len(cmds), "commands": [self._command_brief(c) for c in cmds]}

    def get_command(self, command_id: str) -> dict[str, Any]:
        with self._lock:
            cmd = self.commands.get(command_id)
            if cmd is None:
                raise ApiError("command_not_found", f"指令 {command_id} 不存在", 404)
            wheel = self.wheels[cmd.wheel_id]
            return {
                "command": self._command_brief(cmd),
                "wheel_position": wheel.position,
                "wheel_current_char": wheel.chars[wheel.position],
                "label": self._label_view_locked(),
            }

    def full_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "target_version": self.target_version,
                "latest_text": self.latest_text,
                "wheel_count": len(self.order),
                "wheels": [self._wheel_view_locked(self.wheels[wid]) for wid in self.order],
                "commands": [self._command_brief(c) for c in self.commands.values()],
                "label": self._label_view_locked(),
            }
