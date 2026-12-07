"""核心状态机单元测试：派步规则、幂等报停、中途改字、缺字退回、单指令约束。"""

import pytest

from app import seed
from app.core import ApiError, WheelMachine, nearest_forward


# --------------------------------------------------------------------------- 派步

def test_nearest_forward_picks_minimum_with_duplicate_chars():
    chars = ["山", "河", "风", "山", "云", "石"]
    # 初始格 1（河）：格 3 的山距离 2，格 0 的山循环距离 5
    assert nearest_forward(chars, 1, "山") == (2, 3)
    # 实际停在格 2（风）后：格 3 的山距离 1
    assert nearest_forward(chars, 2, "山") == (1, 3)
    # 格 5（石）：回绕到格 0 的山只要 1 格
    assert nearest_forward(chars, 5, "山") == (1, 0)
    # 当前格本身就是目标字：0 格
    assert nearest_forward(chars, 0, "山") == (0, 0)
    # 字序里没有
    assert nearest_forward(chars, 0, "玉") is None


def test_demo_seed_dispatches_expected_minimum_steps():
    m = WheelMachine()
    seed.load_demo(m)
    state = m.full_state()
    assert state["latest_text"] == "山河锦绣"
    assert [c["id"] for c in state["commands"]] == [
        "CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"
    ]
    by_wheel = {c["wheel_id"]: c for c in state["commands"]}
    assert (by_wheel["w1"]["steps"], by_wheel["w1"]["target_index"]) == (2, 3)
    assert (by_wheel["w2"]["steps"], by_wheel["w2"]["target_index"]) == (3, 1)
    assert (by_wheel["w3"]["steps"], by_wheel["w3"]["target_index"]) == (1, 0)
    assert (by_wheel["w4"]["steps"], by_wheel["w4"]["target_index"]) == (2, 0)
    label = state["label"]
    assert label["visible"] is False
    assert label["phase"] == "occluded"
    assert label["mask"] == "■■■■"
    assert set(label["active_command_ids"]) == {
        "CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"
    }


# --------------------------------------------------------------------------- 正常换签

def test_happy_path_ideal_reports_reveals_latest_label():
    m = WheelMachine()
    seed.load_demo(m)
    command_ids = [c["id"] for c in m.list_commands()["commands"]]

    for cid in command_ids:
        receipt = m.report_stop(cid, None)  # 省略实际位 => 理想停在指令目标格
        assert receipt["duplicate"] is False
        assert receipt["next_command"] is None  # 落点即最新目标字，无需补派

    label = m.label_view()
    assert label["visible"] is True
    assert label["phase"] == "visible"
    assert label["display_text"] == "山河锦绣"
    assert label["mask"] == "山河锦绣"
    assert all(w["aligned"] for w in label["wheels"])
    assert all(c["status"] == "reported" for c in m.list_commands()["commands"])


def test_already_at_target_dispatches_nothing_and_label_visible():
    m = WheelMachine()
    m.configure([{"wheel_id": "a", "chars": ["A", "B", "A", "C"], "position": 0}])
    with pytest.raises(ApiError) as exc:
        m.submit_target("AA")  # 只有一轮，目标长度必须为 1
    assert exc.value.code == "target_length_mismatch"

    m.configure([
        {"wheel_id": "a", "chars": ["A", "B", "A", "C"], "position": 0},
        {"wheel_id": "b", "chars": ["x", "y"], "position": 1},
    ])
    result = m.submit_target("Ay")  # a 在格0=A（0步），b 在格1=y（0步）
    assert result["accepted"] is True
    assert result["dispatched"] == []
    label = m.label_view()
    assert label["visible"] is True
    assert label["display_text"] == "Ay"


# --------------------------------------------------------------------------- 报停幂等与实际停位

def test_duplicate_report_does_not_rewrite_position_and_recomputes_next():
    m = WheelMachine()
    seed.load_demo(m)

    # CMD-0001 指令去格 3（山），模拟实际停在格 2（风），停偏一格
    first = m.report_stop("CMD-0001", 2)
    assert first["duplicate"] is False
    assert first["report"]["actual_position"] == 2
    assert first["report"]["actual_char"] == "风"
    assert m.wheels["w1"].position == 2

    # 按实际停位 2 朝最新目标“山”算步：格 3 距离 1 -> 新指令 CMD-0005
    nxt = first["next_command"]
    assert nxt is not None
    assert nxt["id"] == "CMD-0005"
    assert (nxt["steps"], nxt["target_index"], nxt["target_char"]) == (1, 3, "山")
    assert m.wheels["w1"].active_command_id == "CMD-0005"

    # 同一指令重复回报，即使给了不同停位，也不得改写格位
    dup = m.report_stop("CMD-0001", 5)
    assert dup["duplicate"] is True
    assert dup["report"]["actual_position"] == 2
    assert dup["report"]["actual_char"] == "风"
    assert dup["wheel_position"] == 2
    assert m.wheels["w1"].position == 2
    assert m.wheels["w1"].active_command_id == "CMD-0005"
    assert m.commands["CMD-0001"].duplicate_reports == 1

    # 新指令按理想停位报停后对齐
    done = m.report_stop("CMD-0005", None)
    assert done["wheel_position"] == 3
    assert done["next_command"] is None
    w1 = next(w for w in m.label_view()["wheels"] if w["wheel_id"] == "w1")
    assert w1["aligned"] is True


def test_report_unknown_and_out_of_range():
    m = WheelMachine()
    seed.load_demo(m)
    with pytest.raises(ApiError) as exc:
        m.report_stop("CMD-9999", None)
    assert exc.value.status == 404 and exc.value.code == "command_not_found"

    with pytest.raises(ApiError) as exc:
        m.report_stop("CMD-0001", 99)
    assert exc.value.status == 422 and exc.value.code == "actual_position_out_of_range"

    with pytest.raises(ApiError) as exc:
        m.report_stop("CMD-0001", -1)
    assert exc.value.status == 422


# --------------------------------------------------------------------------- 途中改字

def test_change_target_mid_flight_keeps_dispatched_commands_and_continues():
    m = WheelMachine()
    seed.load_demo(m)

    old_ids = [c["id"] for c in m.list_commands()["commands"]]
    changed = m.submit_target("风河锦花")  # 四个字在各轮字序中都存在
    assert changed["accepted"] is True
    assert changed["target_version"] == 2
    # 四轮都有在途旧指令，不新增指令、不替换旧指令
    assert changed["dispatched"] == []
    assert [c["id"] for c in m.list_commands()["commands"]] == old_ids
    old_cmd = m.get_command("CMD-0001")["command"]
    assert old_cmd["target_char"] == "山" and old_cmd["target_version"] == 1

    # w1 旧指令照走；模拟实际停在另一个“山”格 0（而非指令格 3）
    r1 = m.report_stop("CMD-0001", 0)
    nxt = r1["next_command"]
    assert nxt is not None
    assert nxt["id"] == "CMD-0005"
    assert (nxt["target_char"], nxt["target_index"], nxt["steps"]) == ("风", 2, 2)

    # 其余三条旧指令按理想停位回报
    m.report_stop("CMD-0002", None)  # 落格1=河，恰是新目标 w2 的“河”
    m.report_stop("CMD-0003", None)  # 落格0=锦，恰是新目标 w3 的“锦”
    r4 = m.report_stop("CMD-0004", None)  # 落格0=绣，新目标 w4=花(格1)
    assert r4["next_command"]["id"] == "CMD-0006"
    assert (r4["next_command"]["target_char"], r4["next_command"]["steps"]) == ("花", 1)

    # 补派指令全部报停前，展签仍遮挡
    assert m.label_view()["visible"] is False
    assert m.label_view()["active_command_ids"] == ["CMD-0005", "CMD-0006"]

    m.report_stop("CMD-0005", None)  # w1 -> 格2 风
    m.report_stop("CMD-0006", None)  # w4 -> 格1 花

    label = m.label_view()
    assert label["visible"] is True
    assert label["display_text"] == "风河锦花"
    assert label["target_version"] == 2


def test_change_to_same_text_during_flight_needs_no_followups():
    m = WheelMachine()
    seed.load_demo(m)
    m.submit_target("山河锦绣")  # 与当前最新相同
    assert len(m.list_commands()["commands"]) == 4
    for cid in ["CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"]:
        m.report_stop(cid, None)
    assert m.label_view()["display_text"] == "山河锦绣"


# --------------------------------------------------------------------------- 缺字退回

def test_unturnable_new_target_is_rejected_and_original_change_continues():
    m = WheelMachine()
    seed.load_demo(m)

    rejected = m.submit_target("山河美玉")  # w3 无“美”，w4 无“玉”
    assert rejected["accepted"] is False
    assert rejected["error_code"] == "char_unavailable"
    assert {item["wheel_id"] for item in rejected["missing"]} == {"w3", "w4"}
    assert rejected["effective_text"] == "山河锦绣"
    # 退回不影响已派指令
    assert [c["id"] for c in m.list_commands()["commands"]] == [
        "CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"
    ]

    # 原来的换签继续并完成
    for cid in ["CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"]:
        m.report_stop(cid, None)
    label = m.label_view()
    assert label["visible"] is True
    assert label["display_text"] == "山河锦绣"


def test_target_length_mismatch_and_empty_config():
    m = WheelMachine()
    seed.load_demo(m)
    with pytest.raises(ApiError) as exc:
        m.submit_target("山河")
    assert exc.value.code == "target_length_mismatch"
    assert exc.value.status == 422

    fresh = WheelMachine()
    with pytest.raises(ApiError) as exc:
        fresh.submit_target("x")
    assert exc.value.code == "no_wheels"


# --------------------------------------------------------------------------- 录入校验与重置

@pytest.mark.parametrize(
    "wheels,code",
    [
        ([], "no_wheels"),
        ([{"chars": []}], "bad_chars"),
        ([{"chars": ["ab"]}], "bad_char"),
        ([{"chars": ["A"], "position": 1}], "position_out_of_range"),
        ([{"wheel_id": "w", "chars": ["A"]}, {"wheel_id": "w", "chars": ["B"]}],
         "duplicate_wheel"),
    ],
)
def test_configure_validation(wheels, code):
    m = WheelMachine()
    with pytest.raises(ApiError) as exc:
        m.configure(wheels)
    assert exc.value.code == code


def test_configure_resets_runtime_and_command_sequence():
    m = WheelMachine()
    seed.load_demo(m)
    assert m._command_seq == 4
    m.configure([{"wheel_id": "a", "chars": ["甲", "乙"], "position": 0}])
    assert m.commands == {} and m.latest_text is None and m.target_version == 0
    result = m.submit_target("乙")
    assert result["dispatched"][0]["id"] == "CMD-0001"
    assert result["dispatched"][0]["steps"] == 1


def test_add_wheel_duplicate_conflict():
    m = WheelMachine()
    m.configure([{"wheel_id": "w1", "chars": ["A"], "position": 0}])
    with pytest.raises(ApiError) as exc:
        m.add_wheel({"wheel_id": "w1", "chars": ["B"]})
    assert exc.value.status == 409

    # 先提交单行目标并稳定，再追加一轮：旧目标长度覆盖不到新轮 -> config_mismatch
    m.submit_target("A")
    assert m.label_view()["visible"] is True
    m.add_wheel({"wheel_id": "w2", "chars": ["B", "C"], "position": 1})
    view = m.label_view()
    assert view["phase"] == "config_mismatch"
    assert view["visible"] is False

    # 重新提交与轮数一致的整行目标后恢复编排：w1 已在位，w2 向前 1 格到 B
    result = m.submit_target("AB")
    assert result["accepted"] is True
    assert {c["wheel_id"] for c in result["dispatched"]} == {"w2"}
    assert result["dispatched"][0]["steps"] == 1


# --------------------------------------------------------------------------- 不变量

def test_at_most_one_active_command_per_wheel_under_repeated_changes():
    m = WheelMachine()
    m.configure([{"wheel_id": "a", "chars": ["A", "B", "C", "A"], "position": 0}])

    m.submit_target("C")  # 格2，2步 -> CMD-0001
    assert m.wheels["a"].active_command_id == "CMD-0001"

    m.submit_target("B")  # 途中改字：旧指令照走
    assert m.wheels["a"].active_command_id == "CMD-0001"

    m.report_stop("CMD-0001", 3)  # 实际停在格3（另一个 A）
    assert m.wheels["a"].position == 3
    active = m.wheels["a"].active_command_id
    assert active == "CMD-0002"
    assert m.commands[active].target_char == "B"
    assert m.commands[active].steps == 2  # 格3 -> 格1

    # 重复回报旧指令
    m.report_stop("CMD-0001", 0)
    assert m.wheels["a"].position == 3
    assert m.wheels["a"].active_command_id == "CMD-0002"

    m.report_stop("CMD-0002", 1)
    assert m.label_view()["visible"] is True
    assert m.label_view()["display_text"] == "B"

    # 全程任意时刻每轮至多一条在途指令
    for w in m.list_wheels()["wheels"]:
        assert w["active_command"] is None
