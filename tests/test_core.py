"""核心状态机单元测试。

覆盖：逐格计数、最少格数下限、跨圈累计、报停格数冲突整笔退回、漏报后补记、
补记幂等与冲突、旧轮组回执失效、检修查询三分类、盘点不阻断写入、录入校验。
"""

from __future__ import annotations

import pytest

from app import seed
from app.core import (
    ApiError,
    MaintenanceMachine,
    minimum_forward_steps,
    traversed_slots,
)


# ----------------------------------------------------------- 纯函数：步数与途经格

def test_minimum_forward_steps_basic_and_wrap():
    assert minimum_forward_steps(0, 3, 6) == 3
    assert minimum_forward_steps(5, 1, 6) == 2      # 5 -> 0 -> 1
    assert minimum_forward_steps(2, 2, 8) == 0      # 原地不动
    assert minimum_forward_steps(4, 2, 8) == 6      # 回绕距离


def test_traversed_slots_includes_destination_excludes_origin_and_supports_laps():
    assert traversed_slots(0, 3, 6) == [1, 2, 3]
    assert traversed_slots(5, 2, 6) == [0, 1]
    assert traversed_slots(0, 0, 6) == []
    # 跨圈：9 格 = 一圈 + 3 格，格 1/2/3 各出现两次
    assert traversed_slots(0, 9, 6) == [1, 2, 3, 4, 5, 0, 1, 2, 3]


# ----------------------------------------------------------- 报停：逐格计数

def test_confirmed_report_counts_each_entered_slot_and_moves_position():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt = m.report_stop("w1", 3, steps=3)
    assert rcpt["status"] == "confirmed"
    assert rcpt["is_minimum"] is False
    assert rcpt["traversed_slots"] == [1, 2, 3]
    assert m.wheels["w1"].counts == [0, 1, 1, 1, 0, 0]
    assert m.wheels["w1"].position == 3


def test_report_without_steps_records_minimum_as_provisional_lower_bound():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt = m.report_stop("w1", 3)  # 未报格数
    assert rcpt["status"] == "provisional"
    assert rcpt["is_minimum"] is True
    assert rcpt["recorded_steps"] == 3
    assert rcpt["has_missing_report"] is True
    wheel = m.wheels["w1"]
    assert wheel.counts == [0, 1, 1, 1, 0, 0]
    assert wheel.has_missing == [False, True, True, True, False, False]


def test_cross_circle_report_counts_slots_more_than_once():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w2", "slot_count": 8, "position": 2}])
    rcpt = m.report_stop("w2", 4, steps=10)  # 跨一圈 + 2 格
    assert rcpt["actual_position"] == 4
    assert rcpt["traversed_slots"] == [3, 4, 5, 6, 7, 0, 1, 2, 3, 4]
    assert m.wheels["w2"].counts == [1, 1, 1, 2, 2, 1, 1, 1]


def test_zero_steps_means_staying_put_and_counts_nothing():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 2}])
    rcpt = m.report_stop("w1", 2, steps=0)
    assert rcpt["status"] == "confirmed"
    assert rcpt["traversed_slots"] == []
    assert m.wheels["w1"].counts == [0] * 6
    assert m.wheels["w1"].position == 2

    # 不带格数且停在原地：最少格数也是 0，记一张不缺报的 provisional（无途经格）
    rcpt2 = m.report_stop("w1", 2)
    assert rcpt2["recorded_steps"] == 0
    assert rcpt2["traversed_slots"] == []
    assert not any(m.wheels["w1"].has_missing)


# ----------------------------------------------------------- 报停：格数冲突整笔退回

def test_report_steps_that_cannot_reach_stop_is_rolled_back_entirely():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    before_counts = list(m.wheels["w1"].counts)
    before_pos = m.wheels["w1"].position
    receipt_count = len(m.receipts)

    with pytest.raises(ApiError) as exc:
        m.report_stop("w1", 3, steps=4)  # 走 4 格应停格 4，到不了格 3
    assert exc.value.code == "steps_stop_mismatch"
    assert exc.value.status == 422
    assert exc.value.extra["implied_stop"] == 4

    # 整笔退回：不产生回执、不改计数、不改格位
    assert len(m.receipts) == receipt_count
    assert m.wheels["w1"].counts == before_counts
    assert m.wheels["w1"].position == before_pos


def test_report_validation_errors():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    with pytest.raises(ApiError) as exc:
        m.report_stop("w1", 9, steps=1)
    assert exc.value.code == "actual_position_out_of_range"
    with pytest.raises(ApiError) as exc:
        m.report_stop("w1", 1, steps=-1)
    assert exc.value.code == "steps_negative"
    with pytest.raises(ApiError) as exc:
        m.report_stop("ghost", 1)
    assert exc.value.code == "wheel_not_found" and exc.value.status == 404


# ----------------------------------------------------------- 补记：漏报后补齐

def test_backfill_replaces_minimum_with_real_steps_and_recomputes_counts():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt = m.report_stop("w1", 3)  # 最少 3 格，缺报
    assert m.wheels["w1"].counts == [0, 1, 1, 1, 0, 0]

    bf = m.backfill(rcpt["receipt_id"], 9)  # 真实跨圈 9 格
    assert bf["action"] == "backfilled"
    assert bf["status"] == "confirmed"
    assert bf["recorded_steps"] == 9
    # 旧途经 [1,2,3] 撤掉，新途经 9 格入账
    assert m.wheels["w1"].counts == [1, 2, 2, 2, 1, 1]
    # 该轮已无缺报
    assert not any(m.wheels["w1"].has_missing)


def test_backfill_legal_steps_are_minimum_plus_full_laps():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt = m.report_stop("w1", 3)  # 最少 3 格
    # 合法：3 + 6 = 9；再合法：3 + 12 = 15（先 9 确认后再填 15 属冲突，这里单独验 15）
    m2 = MaintenanceMachine()
    m2.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt2 = m2.report_stop("w1", 3)
    bf = m2.backfill(rcpt2["receipt_id"], 15)
    assert bf["recorded_steps"] == 15
    assert m2.wheels["w1"].counts == [2, 3, 3, 3, 2, 2]


def test_backfill_same_value_is_idempotent_and_counts_once():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt = m.report_stop("w1", 3)
    first = m.backfill(rcpt["receipt_id"], 9)
    counts_after = list(m.wheels["w1"].counts)

    again = m.backfill(rcpt["receipt_id"], 9)  # 重复填同一个数
    assert again["action"] == "duplicate_backfill"
    assert m.wheels["w1"].counts == counts_after
    assert m.receipts[rcpt["receipt_id"]].duplicate_backfills == 1

    # 对 provisional 重复填最少格数同样幂等，且不升级为 confirmed
    # 当前 w1 在格 3，报停到格 5，最少 2 格
    r2 = m.report_stop("w1", 5)
    same_min = m.backfill(r2["receipt_id"], minimum_forward_steps(3, 5, 6))
    assert same_min["action"] == "duplicate_backfill"
    assert m.receipts[r2["receipt_id"]].status == "provisional"


def test_backfill_different_value_conflicts_and_is_rolled_back():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt_view = m.report_stop("w1", 3)
    rcpt = rcpt_view["receipt_id"]
    m.backfill(rcpt, 9)
    counts_before = list(m.wheels["w1"].counts)

    # 已确认回执改填不同数 -> count_conflict
    with pytest.raises(ApiError) as exc:
        m.backfill(rcpt, 15)
    assert exc.value.code == "count_conflict"
    assert m.wheels["w1"].counts == counts_before
    assert m.receipts[rcpt].steps == 9

    # provisional 回执填一个到不了停位的数 -> steps_stop_mismatch
    # 当前格位已在 3；报停到格 1（最少 4 格），补 1 格只能到格 4
    r2 = m.report_stop("w1", 1)
    assert m.wheels["w1"].position == 1
    with pytest.raises(ApiError) as exc:
        m.backfill(r2["receipt_id"], 1)
    assert exc.value.code == "steps_stop_mismatch"
    assert m.receipts[r2["receipt_id"]].status == "provisional"


def test_backfill_unknown_and_below_minimum():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    with pytest.raises(ApiError) as exc:
        m.backfill("RCP-9999", 3)
    assert exc.value.status == 404 and exc.value.code == "receipt_not_found"

    # 独立回执：从格 0 报停到格 3，最少 3 格；填 2 格到不了格 3（只能到格 2）
    m2 = MaintenanceMachine()
    m2.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    rcpt = m2.report_stop("w1", 3)
    with pytest.raises(ApiError) as exc:
        m2.backfill(rcpt["receipt_id"], 2)
    assert exc.value.code == "steps_stop_mismatch"


def test_old_receipt_cannot_backfill_after_reconfigure_or_reset():
    m = MaintenanceMachine()
    seed.load_demo(m)
    old_id = "RCP-0001"
    assert m.receipts[old_id].generation == m.generation

    # 重新录入 -> 新一代轮组，旧回执清空
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    with pytest.raises(ApiError) as exc:
        m.backfill(old_id, 9)
    assert exc.value.code == "receipt_not_found"

    # 重置回演示态后，演示里的 RCP-0001 属于新一代，也不能套用“旧回执”
    seed.load_demo(m)
    new_generation = m.generation
    fresh = m.receipts["RCP-0001"]
    assert fresh.generation == new_generation
    m.configure([{"wheel_id": "w1", "slot_count": 6, "position": 0}])
    with pytest.raises(ApiError) as exc:
        m.backfill("RCP-0001", 9)
    assert exc.value.code == "receipt_not_found"


# ----------------------------------------------------------- 检修查询三分类

def test_inspection_classifies_due_pending_and_not_due_at_one_snapshot():
    m = MaintenanceMachine()
    seed.load_demo(m)
    insp = m.inspect("w1", 2)
    # 初始下限 [1,2,1,1,1,1]，缺报格 1..5
    assert insp["due_slots"] == [1]
    assert insp["pending_verification_slots"] == [2, 3, 4, 5]
    assert insp["not_due_slots"] == [0]
    assert insp["summary"] == {"due": 1, "pending_verification": 4, "not_due": 1}
    # 同一时点快照：逐格视图与分类一致
    for row in insp["slots"]:
        if row["slot"] == 1:
            assert row["classification"] == "due" and row["lower_bound"] == 2
        elif row["slot"] == 0:
            assert row["classification"] == "not_due"
        else:
            assert row["classification"] == "pending_verification"


def test_inspection_after_backfill_promotes_slots_to_due_and_clears_missing():
    m = MaintenanceMachine()
    seed.load_demo(m)
    m.backfill("RCP-0001", 9)
    insp = m.inspect("w1", 2)
    assert insp["due_slots"] == [0, 1, 2, 3, 4, 5]
    assert insp["pending_verification_slots"] == []
    # RCP-0002 仍缺报，但所有格下限都已达门槛，故不再有待核实
    assert m.wheels["w1"].has_missing[4] is True


def test_inspection_threshold_zero_marks_everything_due():
    m = MaintenanceMachine()
    seed.load_demo(m)
    insp = m.inspect("w1", 0)
    assert insp["due_slots"] == list(range(6))


def test_inspection_bad_threshold_and_unknown_wheel():
    m = MaintenanceMachine()
    seed.load_demo(m)
    with pytest.raises(ApiError) as exc:
        m.inspect("w1", -1)
    assert exc.value.code == "threshold_negative"
    with pytest.raises(ApiError) as exc:
        m.inspect("nope", 1)
    assert exc.value.code == "wheel_not_found"


# ----------------------------------------------------------- 盘点不阻断写入

def test_inventory_period_does_not_block_reports_or_backfills():
    m = MaintenanceMachine()
    seed.load_demo(m)
    m.set_inventory(True)
    assert m.inventory_active is True

    # 盘点期间照常报停（含缺报）
    rcpt = m.report_stop("w1", 4)
    assert rcpt["receipt_id"] == "RCP-0005"
    # 盘点期间照常补记
    bf = m.backfill("RCP-0001", 9)
    assert bf["action"] == "backfilled"
    # 查询视图带盘点标记
    insp = m.inspect("w1", 2)
    assert insp["inventory_active"] is True

    m.set_inventory(False)
    assert m.inspect("w1", 2)["inventory_active"] is False


# ----------------------------------------------------------- 录入校验与重置

@pytest.mark.parametrize(
    "wheels,code",
    [
        ([], "no_wheels"),
        ([{"wheel_id": "w", "slot_count": 0}], "bad_slot_count"),
        ([{"wheel_id": "w", "slot_count": -2}], "bad_slot_count"),
        ([{"wheel_id": "w", "slot_count": 4, "position": 4}], "position_out_of_range"),
        ([{"wheel_id": "w", "slot_count": 4}, {"wheel_id": "w", "slot_count": 2}],
         "duplicate_wheel"),
    ],
)
def test_configure_validation(wheels, code):
    m = MaintenanceMachine()
    with pytest.raises(ApiError) as exc:
        m.configure(wheels)
    assert exc.value.code == code


def test_configure_generates_new_generation_and_clears_receipts():
    m = MaintenanceMachine()
    seed.load_demo(m)
    gen1 = m.generation
    assert len(m.receipts) == 4
    m.configure([{"wheel_id": "a", "slot_count": 3, "position": 0}])
    assert m.generation == gen1 + 1
    assert m.receipts == {}
    assert m.inventory_active is False


def test_add_wheel_keeps_existing_state():
    m = MaintenanceMachine()
    m.configure([{"wheel_id": "w1", "slot_count": 4, "position": 0}])
    m.report_stop("w1", 2, steps=2)
    added = m.add_wheel({"wheel_id": "w2", "slot_count": 5, "position": 1})
    assert added["slot_count"] == 5
    assert m.wheels["w1"].counts[2] == 1  # 既有计数保留
    with pytest.raises(ApiError) as exc:
        m.add_wheel({"wheel_id": "w2", "slot_count": 2})
    assert exc.value.status == 409


# ----------------------------------------------------------- 不变量：计数守恒

def test_lower_bounds_always_equal_sum_of_recorded_receipt_traversals():
    m = MaintenanceMachine()
    seed.load_demo(m)
    m.backfill("RCP-0001", 9)
    m.report_stop("w1", 0)                  # 又一笔缺报（w1 当前在格 1）
    m.report_stop("w2", 1, steps=5)         # w2 当前在格 4，走 5 格到格 1
    for wheel in m.wheels.values():
        recomputed = [0] * wheel.slot_count
        for rid in wheel.receipt_ids:
            r = m.receipts[rid]
            for slot in traversed_slots(r.from_position, r.steps, wheel.slot_count):
                recomputed[slot] += 1
        assert wheel.counts == recomputed
