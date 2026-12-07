"""FastAPI 接口测试：通过 TestClient 走完整 HTTP 流程（含 /docs 与 OpenAPI）。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    # 进入上下文会触发 lifespan：启动时载入演示轮组并预置报停。
    with TestClient(app) as c:
        yield c


# ----------------------------------------------------------- 基础可达与演示初始态

def test_health_and_docs(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "wheel-maintenance"}

    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()

    spec = client.get("/openapi.json").json()
    for path in ["/api/stops", "/api/backfills", "/api/inspections",
                 "/api/wheels/{wheel_id}/inspection"]:
        assert path in spec["paths"]


def test_demo_seed_state(client):
    state = client.get("/api/state").json()
    assert [r["receipt_id"] for r in state["receipts"]] == [
        "RCP-0001", "RCP-0002", "RCP-0003", "RCP-0004"
    ]
    w1 = next(w for w in state["wheels"] if w["wheel_id"] == "w1")
    assert w1["slot_lower_bounds"] == [1, 2, 1, 1, 1, 1]
    assert w1["slots_with_missing_report"] == [1, 2, 3, 4, 5]
    assert set(w1["pending_backfill_receipts"]) == {"RCP-0001", "RCP-0002"}


# ----------------------------------------------------------- 报停计数

def test_confirmed_and_provisional_stop_over_http(client):
    client.post("/api/reset")
    # 演示态 w1 当前停在格 1
    r = client.post("/api/stops", json={
        "wheel_id": "w1", "actual_position": 3, "steps": 2
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["receipt_id"] == "RCP-0005"
    assert body["status"] == "confirmed"
    assert body["traversed_slots"] == [2, 3]

    r2 = client.post("/api/stops", json={"wheel_id": "w1", "actual_position": 5})
    assert r2.status_code == 200
    assert r2.json()["status"] == "provisional"
    assert r2.json()["recorded_steps"] == 2  # 从格 3 到格 5 最少 2 格


def test_stop_steps_mismatch_returns_422_and_rolls_back(client):
    client.post("/api/reset")
    before = client.get("/api/wheels").json()
    w1_before = next(w for w in before["wheels"] if w["wheel_id"] == "w1")

    # w1 在格 1，走 3 格只能到格 4，到不了所报格 3
    r = client.post("/api/stops", json={
        "wheel_id": "w1", "actual_position": 3, "steps": 3
    })
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "steps_stop_mismatch"
    assert err["extra"]["implied_stop"] == 4

    after = client.get("/api/wheels").json()
    w1_after = next(w for w in after["wheels"] if w["wheel_id"] == "w1")
    assert w1_after["slot_lower_bounds"] == w1_before["slot_lower_bounds"]
    assert w1_after["position"] == w1_before["position"]
    # 没有新增回执
    assert len(client.get("/api/receipts").json()["receipts"]) == 4


def test_stop_validation_error_paths(client):
    client.post("/api/reset")
    r = client.post("/api/stops", json={
        "wheel_id": "w1", "actual_position": 99, "steps": 1
    })
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "actual_position_out_of_range"

    r = client.post("/api/stops", json={
        "wheel_id": "ghost", "actual_position": 0
    })
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "wheel_not_found"


# ----------------------------------------------------------- 补记：跨圈、幂等、冲突

def test_backfill_cross_circle_then_idempotent_then_conflict(client):
    client.post("/api/reset")

    # 漏报补记为跨圈 9 格
    r = client.post("/api/backfills", json={"receipt_id": "RCP-0001", "steps": 9})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["action"] == "backfilled"
    assert body["status"] == "confirmed"
    assert body["traversed_slots"] == [1, 2, 3, 4, 5, 0, 1, 2, 3]

    wheels = client.get("/api/wheels").json()["wheels"]
    w1 = next(w for w in wheels if w["wheel_id"] == "w1")
    assert w1["slot_lower_bounds"] == [2, 3, 2, 2, 2, 2]

    # 重复填同一个数：幂等，只记一次
    r2 = client.post("/api/backfills", json={"receipt_id": "RCP-0001", "steps": 9})
    assert r2.status_code == 200
    assert r2.json()["action"] == "duplicate_backfill"
    wheels = client.get("/api/wheels").json()["wheels"]
    w1 = next(w for w in wheels if w["wheel_id"] == "w1")
    assert w1["slot_lower_bounds"] == [2, 3, 2, 2, 2, 2]

    # 填不同的数：冲突整笔退回
    r3 = client.post("/api/backfills", json={"receipt_id": "RCP-0001", "steps": 15})
    assert r3.status_code == 422
    assert r3.json()["error"]["code"] == "count_conflict"
    wheels = client.get("/api/wheels").json()["wheels"]
    w1 = next(w for w in wheels if w["wheel_id"] == "w1")
    assert w1["slot_lower_bounds"] == [2, 3, 2, 2, 2, 2]


def test_backfill_mismatch_and_stale_receipt(client):
    client.post("/api/reset")
    # 补记格数到不了回执停位（RCP-0001 停格 3，起点 0；填 4 格只能到格 4）
    r = client.post("/api/backfills", json={"receipt_id": "RCP-0001", "steps": 4})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "steps_stop_mismatch"

    # 重置后旧回执失效
    client.post("/api/exhibit/configure", json={
        "wheels": [{"wheel_id": "w1", "slot_count": 6, "position": 0}]
    })
    r2 = client.post("/api/backfills", json={"receipt_id": "RCP-0001", "steps": 9})
    assert r2.status_code == 404
    assert r2.json()["error"]["code"] == "receipt_not_found"


# ----------------------------------------------------------- 检修查询三分类

def test_inspection_classification_and_snapshot_consistency(client):
    client.post("/api/reset")
    r = client.post("/api/inspections", json={"wheel_id": "w1", "threshold": 2})
    assert r.status_code == 200
    body = r.json()
    assert body["due_slots"] == [1]
    assert body["pending_verification_slots"] == [2, 3, 4, 5]
    assert body["not_due_slots"] == [0]
    assert body["summary"] == {"due": 1, "pending_verification": 4, "not_due": 1}
    assert "snapshot_at" in body

    # GET 形态等价
    r2 = client.get("/api/wheels/w1/inspection?threshold=2")
    assert r2.status_code == 200
    assert r2.json()["due_slots"] == [1]


def test_inspection_reflects_backfill_in_same_running_state(client):
    client.post("/api/reset")
    client.post("/api/backfills", json={"receipt_id": "RCP-0001", "steps": 9})
    body = client.post("/api/inspections",
                       json={"wheel_id": "w1", "threshold": 2}).json()
    assert body["due_slots"] == [0, 1, 2, 3, 4, 5]
    assert body["pending_verification_slots"] == []


def test_inspection_unknown_wheel_404(client):
    client.post("/api/reset")
    r = client.post("/api/inspections", json={"wheel_id": "nope", "threshold": 1})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "wheel_not_found"


# ----------------------------------------------------------- 盘点不阻断写入

def test_inventory_toggle_does_not_block_writes(client):
    client.post("/api/reset")
    r = client.post("/api/inventory", json={"active": True})
    assert r.status_code == 200 and r.json()["inventory_active"] is True

    # 盘点期间照常报停与补记
    r1 = client.post("/api/stops", json={"wheel_id": "w1", "actual_position": 4})
    assert r1.status_code == 200
    r2 = client.post("/api/backfills", json={"receipt_id": "RCP-0001", "steps": 9})
    assert r2.status_code == 200

    insp = client.post("/api/inspections",
                       json={"wheel_id": "w1", "threshold": 2}).json()
    assert insp["inventory_active"] is True

    client.post("/api/inventory", json={"active": False})
    assert client.get("/api/state").json()["inventory_active"] is False


# ----------------------------------------------------------- 录入与重置

def test_configure_batch_array_single_and_validation(client):
    r = client.post("/api/exhibit/configure", json={
        "wheels": [
            {"wheel_id": "a", "slot_count": 4, "position": 0},
            {"wheel_id": "b", "slot_count": 5, "position": 2},
        ]
    })
    assert r.status_code == 200
    assert r.json()["wheel_count"] == 2

    # 裸数组整行重置
    r = client.post("/api/wheels", json=[{"wheel_id": "x", "slot_count": 3}])
    assert r.status_code == 200 and r.json()["wheel_count"] == 1

    # 单对象追加
    r = client.post("/api/wheels", json={"wheel_id": "y", "slot_count": 2})
    assert r.status_code == 200 and r.json()["wheel_id"] == "y"

    # 校验
    r = client.post("/api/exhibit/configure", json={"wheels": []})
    assert r.status_code == 422
    r = client.post("/api/exhibit/configure", json={
        "wheels": [{"wheel_id": "w", "slot_count": 3, "position": 3}]
    })
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "position_out_of_range"
    r = client.post("/api/wheels", json={"unexpected": True})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "bad_request"


def test_reset_restores_demo(client):
    r = client.post("/api/reset")
    assert r.status_code == 200
    body = r.json()
    assert body["reset"] == "demo"
    assert len(body["receipts"]) == 4
    assert body["inspection_w1"]["due_slots"] == [1]
    assert client.get("/api/receipts").json()["count"] == 4


def test_cross_circle_end_to_end_over_http(client):
    """完整跨圈剧情：8 格轮从格 2 报 10 格，落点格 4，格 3/4 各两次。"""
    client.post("/api/exhibit/configure", json={
        "wheels": [{"wheel_id": "w2", "slot_count": 8, "position": 2}]
    })
    r = client.post("/api/stops", json={
        "wheel_id": "w2", "actual_position": 4, "steps": 10
    })
    assert r.status_code == 200
    assert r.json()["traversed_slots"] == [3, 4, 5, 6, 7, 0, 1, 2, 3, 4]
    insp = client.post("/api/inspections",
                       json={"wheel_id": "w2", "threshold": 2}).json()
    due = {row["slot"]: row["lower_bound"] for row in insp["slots"]
           if row["classification"] == "due"}
    assert due == {3: 2, 4: 2}
