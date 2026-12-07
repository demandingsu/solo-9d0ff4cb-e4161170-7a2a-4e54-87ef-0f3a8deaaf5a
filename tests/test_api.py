"""FastAPI 接口测试：通过 TestClient 走完整 HTTP 流程（含 /docs 与 OpenAPI）。"""

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    # 进入上下文会触发 lifespan：启动时载入演示展柜并派出首批指令。
    with TestClient(app) as c:
        yield c


def test_health_and_docs(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "wheel-label"}

    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()

    spec = client.get("/openapi.json").json()
    assert "/api/commands/{command_id}/report" in spec["paths"]
    assert "/api/label/target" in spec["paths"]
    assert "/api/exhibit/configure" in spec["paths"]


def test_demo_seed_has_four_active_commands_and_occluded(client):
    label = client.get("/api/label").json()
    assert label["visible"] is False
    assert label["phase"] == "occluded"
    assert label["mask"] == "■■■■"
    assert len(label["active_command_ids"]) == 4

    commands = client.get("/api/commands").json()["commands"]
    assert [c["id"] for c in commands] == [
        "CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"
    ]


def test_full_report_flow_over_http_reveals_label(client):
    for cid in ["CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"]:
        r = client.post(f"/api/commands/{cid}/report", json={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["duplicate"] is False

    label = client.get("/api/label").json()
    assert label["visible"] is True
    assert label["display_text"] == "山河锦绣"


def test_duplicate_report_via_http_is_idempotent(client):
    r1 = client.post("/api/commands/CMD-0001/report", json={"actual_position": 2})
    assert r1.status_code == 200
    assert r1.json()["report"]["actual_position"] == 2
    assert r1.json()["next_command"]["id"] == "CMD-0005"

    # 重复回报（甚至带不同停位）不得改写格位
    r2 = client.post("/api/commands/CMD-0001/report", json={"actual_position": 5})
    assert r2.status_code == 200
    body = r2.json()
    assert body["duplicate"] is True
    assert body["report"]["actual_position"] == 2
    assert body["wheel_position"] == 2

    wheels = client.get("/api/wheels").json()["wheels"]
    w1 = next(w for w in wheels if w["wheel_id"] == "w1")
    assert w1["position"] == 2
    assert w1["active_command"]["id"] == "CMD-0005"


def test_report_error_codes(client):
    r = client.post("/api/commands/CMD-9999/report", json={})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "command_not_found"

    r = client.post("/api/commands/CMD-0001/report", json={"actual_position": 99})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "actual_position_out_of_range"

    r = client.post("/api/commands/CMD-0001/report", json={"actual_position": -3})
    assert r.status_code == 422


def test_invalid_target_is_returned_422_and_original_continues(client):
    r = client.post("/api/label/target", json={"text": "山河美玉"})
    assert r.status_code == 422
    body = r.json()
    assert body["accepted"] is False
    assert body["error_code"] == "char_unavailable"
    assert {m["wheel_id"] for m in body["missing"]} == {"w3", "w4"}
    assert body["effective_text"] == "山河锦绣"

    label = client.get("/api/label").json()
    assert label["latest_text"] == "山河锦绣"
    assert len(label["active_command_ids"]) == 4

    # 原换签继续并完成
    for cid in ["CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"]:
        assert client.post(f"/api/commands/{cid}/report", json={}).status_code == 200
    assert client.get("/api/label").json()["display_text"] == "山河锦绣"


def test_target_length_mismatch_http_error(client):
    r = client.post("/api/label/target", json={"text": "山河"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "target_length_mismatch"


def test_configure_custom_row_then_report_via_body_alias(client):
    config = client.post(
        "/api/exhibit/configure",
        json={
            "wheels": [
                {"wheel_id": "a", "chars": ["春", "夏", "秋", "冬"], "position": 0},
                {"wheel_id": "b", "chars": ["朝", "暮", "朝", "夕"], "position": 3},
            ]
        },
    )
    assert config.status_code == 200, config.text
    assert config.json()["wheel_count"] == 2

    target = client.post("/api/target", json={"text": "春朝"})
    assert target.status_code == 200, target.text
    dispatched = target.json()["dispatched"]
    # a: 格0=春，0 步无指令；b: 格3=夕，目标朝(格0/2)，最近格0循环距离1
    assert len(dispatched) == 1
    cmd = dispatched[0]
    assert cmd["wheel_id"] == "b" and cmd["steps"] == 1 and cmd["target_index"] == 0

    # 兼容式报停入口 + stop 别名路径
    r = client.post("/api/report", json={"command_id": cmd["id"], "actual_position": 0})
    assert r.status_code == 200
    assert r.json()["duplicate"] is False
    label = client.get("/api/label").json()
    assert label["visible"] is True
    assert label["display_text"] == "春朝"

    # stop 别名对已结算指令重复回报同样幂等
    r2 = client.post(f"/api/commands/{cmd['id']}/stop", json={"actual_position": 2})
    assert r2.status_code == 200
    assert r2.json()["duplicate"] is True
    assert r2.json()["report"]["actual_position"] == 0


def test_add_wheel_endpoint_and_reset(client):
    r = client.post(
        "/api/wheels",
        json={"wheel_id": "extra", "chars": ["X", "Y"], "position": 0},
    )
    assert r.status_code == 200
    assert r.json()["wheel_id"] == "extra"

    r = client.post("/api/wheels", json={"wheel_id": "extra", "chars": ["Z"]})
    assert r.status_code == 409

    reset = client.post("/api/reset")
    assert reset.status_code == 200
    body = reset.json()
    assert body["reset"] == "demo"
    assert len(body["dispatched"]) == 4
    label = client.get("/api/label").json()
    assert label["latest_text"] == "山河锦绣"
    assert label["visible"] is False


def test_configure_validation_http(client):
    r = client.post("/api/exhibit/configure", json={"wheels": []})
    assert r.status_code == 422  # pydantic min_length

    r = client.post(
        "/api/exhibit/configure",
        json={"wheels": [{"chars": ["山"], "position": 5}]},
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "position_out_of_range"


def test_post_wheels_accepts_array_batch_and_single(client):
    r = client.post(
        "/api/wheels",
        json=[
            {"wheel_id": "x", "chars": ["甲", "乙"], "position": 0},
            {"wheel_id": "y", "chars": ["丙", "丁"], "position": 1},
        ],
    )
    assert r.status_code == 200, r.text
    assert r.json()["wheel_count"] == 2

    r = client.post("/api/wheels", json={"wheels": [{"chars": ["A"]}]})
    assert r.status_code == 200
    assert r.json()["wheel_count"] == 1

    r = client.post("/api/wheels", json={"unexpected": True})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "bad_request"


def test_commands_report_body_alias(client):
    r = client.post("/api/commands/report", json={"command_id": "CMD-0001"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["duplicate"] is False
    assert body["report"]["actual_position"] == 3  # 省略停位 => 指令目标格
