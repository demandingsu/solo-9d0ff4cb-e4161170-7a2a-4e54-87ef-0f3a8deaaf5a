"""字轮格位检修计数核心状态机（与 Web 框架无关，线程安全）。

业务规则（对应需求）：

* 每个字轮有若干格位（格位为 0 基序号）与一个当前已确认格位 ``position``；
  字轮只能沿“向前”方向转动。
* 馆员每次让字轮向前进入一格，就给被进入的格记一次。报停一笔代表一次转动的
  结束：从当前确认格位向前转若干格，落在某个实际停位；途经的每个格位（含落点、
  不含起点）各记一次。允许跨圈（步数大于一圈格数），同一格可在一圈内被记多次，
  也可跨圈累计。
* 报停可带“实际前进格数” ``steps``：它必须是正数，且从当前格位向前走该格数后
  恰好到达实际停位（``(position + steps) % n == actual_position``）。格数与停位
  对不上，或步数非法，则**整笔退回**，状态不变。
* 未报格数时，先按“能到达实际停位的最少向前格数”
  （``(actual_position - position) % n``，停在当前格时为 0）记一个**下限**
  （provisional），并返回一张回执；之后可凭原回执把真实格数补齐（backfill）。
* 凭回执补记：
    - 回执必须属于当前轮组（重置 / 重新录入会启用新一代轮组，旧回执作废）；
    - 补记格数必须与该回执的实际停位对得上，否则整笔退回；
    - 对同一个格位，重复填同一个数只记一次（幂等，不重复计数）；
    - 填了与已入账不同的数即冲突，整笔退回；
    - 已带明确格数入账的回执（confirmed）不接受补记；旧回执不能给重录或重置
      后的轮组补记。
* 查询检修情况：给轮号与检修次数门槛，按同一时点（一次快照）给出该轮各格的
  次数下限，并分类：
    - ``due`` 应检：次数下限已达到门槛；
    - ``pending_verification`` 待核实：下限低于门槛，但该格仍有缺报（存在只记了
      下限的回执），补记后可能达到门槛；
    - ``not_due`` 未达：下限低于门槛且没有缺报。
* 盘点期间照常换字（报停）和报停（含补记）；盘点只影响查询视图的展示，不阻断
  任何写入。

状态全部保存在进程内存中，所有公开方法都在同一把可重入锁内完成状态迁移。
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


def minimum_forward_steps(position: int, actual_position: int, n: int) -> int:
    """从 ``position`` 沿向前方向到 ``actual_position`` 的最少格数（0..n-1）。

    两个格位相同（停在原地）时返回 0；否则返回 1..n-1 的循环向前距离。
    """
    return (actual_position - position) % n


def traversed_slots(position: int, steps: int, n: int) -> list[int]:
    """从 ``position`` 向前走 ``steps`` 格依次进入的格位（含落点、不含起点）。

    ``steps`` 允许大于 ``n``（跨圈）：按实际步数逐格展开，因此同一格可能出现
    多次，每出现一次代表被进入一次。
    """
    return [(position + k) % n for k in range(1, steps + 1)]


@dataclass
class Receipt:
    """一次报停的回执，也是后续补记的凭证。"""

    id: str
    wheel_id: str
    generation: int
    seq: int
    from_position: int
    actual_position: int
    steps: int
    is_minimum: bool          # True = 未报格数，按最少格数记下限（缺报）
    status: str               # provisional（缺报）/ confirmed（已确认）
    created_at: float
    reported_at: float
    backfilled_at: Optional[float] = None
    duplicate_backfills: int = 0
    conflict_backfills: int = 0

    @property
    def has_missing_report(self) -> bool:
        """该回执是否仍只记了下限、等待补记真实格数。"""
        return self.status == "provisional"


@dataclass
class Wheel:
    wheel_id: str
    slot_count: int
    position: int
    row_index: int
    generation: int
    # 每个格位的累计“次数下限”：confirmed 与 provisional 的进入次数都计入。
    counts: list[int] = field(default_factory=list)
    # 每个格位是否仍有缺报（至少一张 provisional 回执途经该格）。
    has_missing: list[bool] = field(default_factory=list)
    receipt_ids: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.counts:
            self.counts = [0] * self.slot_count
        if not self.has_missing:
            self.has_missing = [False] * self.slot_count


class MaintenanceMachine:
    """字轮格位检修计数编排器。所有公开方法均在锁内完成状态迁移。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.wheels: dict[str, Wheel] = {}
        self.order: list[str] = []
        self.receipts: dict[str, Receipt] = {}
        self.generation: int = 0
        self.inventory_active: bool = False
        self._receipt_seq = 0

    # ------------------------------------------------------------------ config

    @staticmethod
    def _parse_wheel(raw: dict[str, Any], row_index: int, fallback_id: str) -> dict[str, Any]:
        wheel_id = raw.get("wheel_id") or raw.get("id") or fallback_id
        if not isinstance(wheel_id, str) or not wheel_id.strip():
            raise ApiError("bad_wheel_id", "轮编号必须是非空字符串", 422)
        wheel_id = wheel_id.strip()

        slot_count = raw.get("slot_count", raw.get("slots", raw.get("length")))
        if isinstance(slot_count, bool) or not isinstance(slot_count, int):
            raise ApiError(
                "bad_slot_count",
                f"轮 {wheel_id} 的格数 slot_count 必须是正整数，收到 {slot_count!r}",
                422,
            )
        if slot_count <= 0:
            raise ApiError(
                "bad_slot_count", f"轮 {wheel_id} 的格数 slot_count 必须是正整数", 422
            )

        position = raw.get("position", raw.get("current_position", 0))
        if isinstance(position, bool) or not isinstance(position, int):
            raise ApiError(
                "bad_position", f"轮 {wheel_id} 的当前格位 position 必须是整数", 422
            )
        if not 0 <= position < slot_count:
            raise ApiError(
                "position_out_of_range",
                f"轮 {wheel_id} 当前格位 {position} 越界，合法范围 0..{slot_count - 1}",
                422,
                extra={"wheel_id": wheel_id, "valid_range": [0, slot_count - 1]},
            )
        return {
            "wheel_id": wheel_id,
            "slot_count": slot_count,
            "position": position,
            "row_index": row_index,
        }

    def configure(self, wheels: list[dict[str, Any]]) -> dict[str, Any]:
        """整行录入：替换当前轮组并清空全部运行态（同时启用新一代轮组）。"""
        with self._lock:
            if not isinstance(wheels, list) or not wheels:
                raise ApiError("no_wheels", "至少录入一个字轮", 422)
            self.generation += 1
            new_wheels: dict[str, Wheel] = {}
            order: list[str] = []
            for i, raw in enumerate(wheels):
                parsed = self._parse_wheel(raw, i, f"w{i + 1}")
                wid = parsed["wheel_id"]
                if wid in new_wheels:
                    raise ApiError(
                        "duplicate_wheel",
                        f"轮编号重复：{wid}",
                        422,
                        extra={"duplicate_wheel_id": wid},
                    )
                new_wheels[wid] = Wheel(generation=self.generation, **parsed)
                order.append(wid)

            self.wheels = new_wheels
            self.order = order
            self.receipts.clear()
            self._receipt_seq = 0
            self.inventory_active = False
            return {
                "configured": True,
                "generation": self.generation,
                "wheel_count": len(order),
                "wheels": [self._wheel_view_locked(self.wheels[wid]) for wid in order],
            }

    def add_wheel(self, raw: dict[str, Any]) -> dict[str, Any]:
        """追加录入一个字轮（轮组代数不变；既有轮的计数与回执保留）。"""
        with self._lock:
            if not self.order:
                raise ApiError("no_wheels", "尚未录入任何字轮，请先整行录入", 409)
            parsed = self._parse_wheel(raw, len(self.order), f"w{len(self.order) + 1}")
            wid = parsed["wheel_id"]
            if wid in self.wheels:
                raise ApiError(
                    "duplicate_wheel",
                    f"轮编号已存在：{wid}",
                    409,
                    extra={"duplicate_wheel_id": wid},
                )
            self.wheels[wid] = Wheel(generation=self.generation, **parsed)
            self.order.append(wid)
            return self._wheel_view_locked(self.wheels[wid])

    # ------------------------------------------------------------------ reports

    def _next_receipt_id_locked(self) -> tuple[str, int]:
        self._receipt_seq += 1
        return f"RCP-{self._receipt_seq:04d}", self._receipt_seq

    def _validate_stop_locked(
        self, wheel: Wheel, actual_position: Any, steps: Any
    ) -> tuple[int, Optional[int]]:
        """校验实际停位与（可选）格数；返回规整后的 (actual_position, steps|None)。"""
        if isinstance(actual_position, bool) or not isinstance(actual_position, int):
            raise ApiError("bad_actual_position", "actual_position 必须是整数格位序号", 422)
        if not 0 <= actual_position < wheel.slot_count:
            raise ApiError(
                "actual_position_out_of_range",
                f"实际停位 {actual_position} 越界，合法范围 0..{wheel.slot_count - 1}",
                422,
                extra={
                    "wheel_id": wheel.wheel_id,
                    "valid_range": [0, wheel.slot_count - 1],
                },
            )

        if steps is None:
            return actual_position, None

        if isinstance(steps, bool) or not isinstance(steps, int):
            raise ApiError("bad_steps", "steps 必须是非负整数格数", 422)
        if steps < 0:
            raise ApiError(
                "steps_negative", "前进格数 steps 不能为负数", 422, extra={"steps": steps}
            )
        if (wheel.position + steps) % wheel.slot_count != actual_position:
            # 格数与停位对不上：整笔退回（调用方不做任何状态修改）。
            raise ApiError(
                "steps_stop_mismatch",
                (
                    f"报停格数 {steps} 到不了所报停位 {actual_position}："
                    f"当前格位 {wheel.position}，轮格数 {wheel.slot_count}，"
                    f"向前 {steps} 格应停在 "
                    f"{(wheel.position + steps) % wheel.slot_count}"
                ),
                422,
                extra={
                    "wheel_id": wheel.wheel_id,
                    "from_position": wheel.position,
                    "reported_steps": steps,
                    "reported_stop": actual_position,
                    "implied_stop": (wheel.position + steps) % wheel.slot_count,
                },
            )
        return actual_position, steps

    def report_stop(
        self, wheel_id: str, actual_position: Any, steps: Any = None
    ) -> dict[str, Any]:
        """报停一次转动并给途经格位计数；返回回执。

        带格数且与停位一致 -> confirmed；不带格数 -> 按最少格数记 provisional 下限。
        任何校验失败都在修改状态前抛出，整笔退回。
        """
        with self._lock:
            wheel = self._require_wheel_locked(wheel_id)
            actual_position, steps = self._validate_stop_locked(
                wheel, actual_position, steps
            )

            from_position = wheel.position
            if steps is None:
                effective_steps = minimum_forward_steps(
                    from_position, actual_position, wheel.slot_count
                )
                is_minimum = True
                status = "provisional"
            else:
                effective_steps = steps
                is_minimum = False
                status = "confirmed"

            now = time.time()
            receipt_id, seq = self._next_receipt_id_locked()
            receipt = Receipt(
                id=receipt_id,
                wheel_id=wheel.wheel_id,
                generation=self.generation,
                seq=seq,
                from_position=from_position,
                actual_position=actual_position,
                steps=effective_steps,
                is_minimum=is_minimum,
                status=status,
                created_at=now,
                reported_at=now,
            )
            self.receipts[receipt_id] = receipt
            wheel.receipt_ids.append(receipt_id)

            slots = traversed_slots(from_position, effective_steps, wheel.slot_count)
            for slot in slots:
                wheel.counts[slot] += 1
                if is_minimum:
                    wheel.has_missing[slot] = True

            wheel.position = actual_position
            return self._receipt_view_locked(receipt, wheel, action="reported")

    def backfill(self, receipt_id: str, steps: Any) -> dict[str, Any]:
        """凭原回执把缺报的真实前进格数补齐。

        幂等：同一回执重复填同一个数只记一次；填不同的数（或与停位对不上、回执
        已确认、回执属于旧轮组）则整笔退回，状态不变。
        """
        with self._lock:
            receipt = self.receipts.get(receipt_id)
            if receipt is None:
                raise ApiError(
                    "receipt_not_found",
                    f"回执 {receipt_id} 不存在",
                    404,
                    extra={"receipt_id": receipt_id},
                )
            wheel = self.wheels.get(receipt.wheel_id)
            if wheel is None or receipt.generation != self.generation:
                # 旧轮组（重录 / 重置后）的回执不能给当前轮组补记。
                raise ApiError(
                    "receipt_generation_stale",
                    f"回执 {receipt_id} 属于已重置/重录的旧轮组，不能用于当前轮组补记",
                    409,
                    extra={"receipt_id": receipt_id, "receipt_generation": receipt.generation,
                           "current_generation": self.generation},
                )

            if isinstance(steps, bool) or not isinstance(steps, int):
                raise ApiError("bad_steps", "steps 必须是非负整数格数", 422)
            if steps < 0:
                raise ApiError(
                    "steps_negative", "前进格数 steps 不能为负数", 422, extra={"steps": steps}
                )

            implied_stop = (
                receipt.from_position + steps
            ) % wheel.slot_count
            if implied_stop != receipt.actual_position:
                receipt.conflict_backfills += 1
                raise ApiError(
                    "steps_stop_mismatch",
                    (
                        f"补记格数 {steps} 到不了回执 {receipt_id} 的实际停位 "
                        f"{receipt.actual_position}：起点 {receipt.from_position}，"
                        f"轮格数 {wheel.slot_count}，向前 {steps} 格应停在 {implied_stop}"
                    ),
                    422,
                    extra={
                        "receipt_id": receipt_id,
                        "wheel_id": wheel.wheel_id,
                        "from_position": receipt.from_position,
                        "reported_steps": steps,
                        "receipt_stop": receipt.actual_position,
                        "implied_stop": implied_stop,
                    },
                )

            # 已带明确格数入账的回执不接受补记。
            if receipt.status == "confirmed":
                if steps == receipt.steps:
                    # 重复填同一个数：幂等，只记一次，不重复计数。
                    receipt.duplicate_backfills += 1
                    return self._receipt_view_locked(
                        receipt, wheel, action="duplicate_backfill"
                    )
                receipt.conflict_backfills += 1
                raise ApiError(
                    "count_conflict",
                    (
                        f"回执 {receipt_id} 已按格数 {receipt.steps} 确认入账，"
                        f"不能改记为 {steps}；同一格位重复填不同的数整笔退回"
                    ),
                    422,
                    extra={
                        "receipt_id": receipt_id,
                        "recorded_steps": receipt.steps,
                        "submitted_steps": steps,
                    },
                )

            # provisional 回执：当前只记了最少格数下限。
            minimum = minimum_forward_steps(
                receipt.from_position, receipt.actual_position, wheel.slot_count
            )
            if steps == minimum:
                # 与已入账的下限是同一个数：幂等，不重复计数，回执仍为缺报态。
                receipt.duplicate_backfills += 1
                return self._receipt_view_locked(
                    receipt, wheel, action="duplicate_backfill"
                )
            if steps < minimum:
                # 能到该停位的合法格数为 minimum + k*n，不会小于 minimum。
                receipt.conflict_backfills += 1
                raise ApiError(
                    "count_conflict",
                    (
                        f"补记格数 {steps} 少于到达停位 {receipt.actual_position} 所需的最少 "
                        f"{minimum} 格，整笔退回"
                    ),
                    422,
                    extra={"receipt_id": receipt_id, "minimum_steps": minimum,
                           "submitted_steps": steps},
                )

            # 合法补齐：把“最少格数”替换为真实格数，重算该回执途经格位的计数。
            old_slots = traversed_slots(
                receipt.from_position, minimum, wheel.slot_count
            )
            new_slots = traversed_slots(
                receipt.from_position, steps, wheel.slot_count
            )
            for slot in old_slots:
                wheel.counts[slot] -= 1
            for slot in new_slots:
                wheel.counts[slot] += 1

            receipt.steps = steps
            receipt.status = "confirmed"
            receipt.is_minimum = False
            receipt.backfilled_at = time.time()

            # 重算各格“是否仍有缺报”：只要还有别的 provisional 回执途经即为 True。
            self._recompute_missing_locked(wheel)
            return self._receipt_view_locked(receipt, wheel, action="backfilled")

    def _recompute_missing_locked(self, wheel: Wheel) -> None:
        wheel.has_missing = [False] * wheel.slot_count
        for rid in wheel.receipt_ids:
            r = self.receipts[rid]
            if r.status != "provisional":
                continue
            for slot in traversed_slots(r.from_position, r.steps, wheel.slot_count):
                wheel.has_missing[slot] = True

    # ------------------------------------------------------------------ queries

    def inspect(self, wheel_id: str, threshold: Any) -> dict[str, Any]:
        """按同一时点快照给出该轮各格次数下限与应检分类。"""
        with self._lock:
            wheel = self._require_wheel_locked(wheel_id)
            if isinstance(threshold, bool) or not isinstance(threshold, int):
                raise ApiError("bad_threshold", "检修次数门槛 threshold 必须是整数", 422)
            if threshold < 0:
                raise ApiError(
                    "threshold_negative", "检修次数门槛不能为负数", 422,
                    extra={"threshold": threshold},
                )

            slots: list[dict[str, Any]] = []
            due: list[int] = []
            pending: list[int] = []
            not_due: list[int] = []
            for slot in range(wheel.slot_count):
                lower_bound = wheel.counts[slot]
                missing = wheel.has_missing[slot]
                if lower_bound >= threshold:
                    classification = "due"
                    due.append(slot)
                elif missing:
                    classification = "pending_verification"
                    pending.append(slot)
                else:
                    classification = "not_due"
                    not_due.append(slot)
                slots.append(
                    {
                        "slot": slot,
                        "lower_bound": lower_bound,
                        "has_missing_report": missing,
                        "classification": classification,
                    }
                )

            return {
                "snapshot_at": time.time(),
                "wheel_id": wheel.wheel_id,
                "slot_count": wheel.slot_count,
                "threshold": threshold,
                "inventory_active": self.inventory_active,
                "current_position": wheel.position,
                "slots": slots,
                "due_slots": due,
                "pending_verification_slots": pending,
                "not_due_slots": not_due,
                "summary": {
                    "due": len(due),
                    "pending_verification": len(pending),
                    "not_due": len(not_due),
                },
            }

    # ------------------------------------------------------------------ inventory

    def set_inventory(self, active: bool) -> dict[str, Any]:
        """开始 / 结束盘点。盘点期间不阻断任何报停与补记。"""
        with self._lock:
            self.inventory_active = bool(active)
            return {
                "inventory_active": self.inventory_active,
                "message": (
                    "盘点已开始，期间照常换字、报停与补记"
                    if self.inventory_active
                    else "盘点已结束"
                ),
            }

    # ------------------------------------------------------------------ views

    def _require_wheel_locked(self, wheel_id: str) -> Wheel:
        wheel = self.wheels.get(wheel_id)
        if wheel is None:
            raise ApiError(
                "wheel_not_found",
                f"字轮 {wheel_id} 不存在",
                404,
                extra={"wheel_id": wheel_id},
            )
        return wheel

    def _receipt_view_locked(
        self, receipt: Receipt, wheel: Wheel, *, action: str
    ) -> dict[str, Any]:
        return {
            "receipt_id": receipt.id,
            "action": action,
            "wheel_id": wheel.wheel_id,
            "generation": receipt.generation,
            "status": receipt.status,
            "is_minimum": receipt.is_minimum,
            "has_missing_report": receipt.has_missing_report,
            "from_position": receipt.from_position,
            "actual_position": receipt.actual_position,
            "recorded_steps": receipt.steps,
            "traversed_slots": traversed_slots(
                receipt.from_position, receipt.steps, wheel.slot_count
            ),
            "wheel_position": wheel.position,
            "duplicate_backfills": receipt.duplicate_backfills,
            "conflict_backfills": receipt.conflict_backfills,
            "created_at": receipt.created_at,
            "backfilled_at": receipt.backfilled_at,
            "message": self._action_message(action),
            "inspection_hint": (
                "该回执只记了最少格数下限，可凭本回执调用补记接口补齐真实格数"
                if receipt.status == "provisional"
                else "该回执格数已确认"
            ),
        }

    @staticmethod
    def _action_message(action: str) -> str:
        return {
            "reported": "报停已入账",
            "backfilled": "补记成功，已按真实格数重算途经格位计数",
            "duplicate_backfill": "重复填写同一个数，幂等只记一次，计数不变",
        }.get(action, "ok")

    def _wheel_view_locked(self, wheel: Wheel) -> dict[str, Any]:
        provisional = [
            rid for rid in wheel.receipt_ids
            if self.receipts[rid].status == "provisional"
        ]
        return {
            "row": wheel.row_index,
            "wheel_id": wheel.wheel_id,
            "slot_count": wheel.slot_count,
            "position": wheel.position,
            "generation": wheel.generation,
            "slot_lower_bounds": list(wheel.counts),
            "slots_with_missing_report": [
                s for s, flag in enumerate(wheel.has_missing) if flag
            ],
            "receipt_count": len(wheel.receipt_ids),
            "pending_backfill_receipts": provisional,
        }

    def list_wheels(self) -> dict[str, Any]:
        with self._lock:
            return {
                "generation": self.generation,
                "inventory_active": self.inventory_active,
                "wheel_count": len(self.order),
                "wheels": [self._wheel_view_locked(self.wheels[wid]) for wid in self.order],
            }

    def get_receipt(self, receipt_id: str) -> dict[str, Any]:
        with self._lock:
            receipt = self.receipts.get(receipt_id)
            if receipt is None:
                raise ApiError(
                    "receipt_not_found", f"回执 {receipt_id} 不存在", 404,
                    extra={"receipt_id": receipt_id},
                )
            # 在册回执必然属于当前轮组（重新录入会清空回执），wheel 一定存在。
            wheel = self._require_wheel_locked(receipt.wheel_id)
            view = self._receipt_view_locked(receipt, wheel, action="lookup")
            view["stale"] = receipt.generation != self.generation
            return view

    def list_receipts(self, wheel_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            receipts = list(self.receipts.values())
            if wheel_id is not None:
                receipts = [r for r in receipts if r.wheel_id == wheel_id]
            receipts.sort(key=lambda r: r.seq)
            return {
                "count": len(receipts),
                "receipts": [
                    self._receipt_view_locked(r, self.wheels[r.wheel_id], action="lookup")
                    for r in receipts
                ],
            }

    def full_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "generation": self.generation,
                "inventory_active": self.inventory_active,
                "wheel_count": len(self.order),
                "wheels": [self._wheel_view_locked(self.wheels[wid]) for wid in self.order],
                "receipts": [
                    self._receipt_view_locked(
                        r, self.wheels[r.wheel_id], action="lookup"
                    )
                    for r in sorted(self.receipts.values(), key=lambda x: x.seq)
                ],
            }
