#!/usr/bin/env python3
"""端到端 HTTP 自检：对正在运行的格位检修计数服务跑完整业务剧情。

用法：
    python3 scripts/e2e_check.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

仅使用 Python 标准库；可在宿主机直接运行。覆盖：健康检查 / /docs / OpenAPI、
演示初始态、报停逐格计数、格数冲突整笔退回、漏报后凭回执补记（含跨圈）、补记
幂等与冲突、旧轮组回执失效、检修查询三分类、盘点期间照常写入。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def call(method: str, path: str, body: dict | None = None, expect_status: int = 200):
    url = f"{BASE}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        status = exc.code
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = raw
    if status != expect_status:
        print(f"  !! {method} {path} 期望 {expect_status} 实际 {status}: {raw[:300]}")
    return status, payload


def stop(wheel_id: str, actual_position: int, steps: int | None = None,
         expect_status: int = 200):
    body: dict = {"wheel_id": wheel_id, "actual_position": actual_position}
    if steps is not None:
        body["steps"] = steps
    return call("POST", "/api/stops", body, expect_status=expect_status)


def backfill(receipt_id: str, steps: int, expect_status: int = 200):
    return call("POST", "/api/backfills",
                {"receipt_id": receipt_id, "steps": steps},
                expect_status=expect_status)


def inspect(wheel_id: str, threshold: int):
    return call("POST", "/api/inspections",
                {"wheel_id": wheel_id, "threshold": threshold})


def main() -> int:
    print(f"== 对 {BASE} 运行端到端自检 ==")

    # 0. 基础可达性
    st, health = call("GET", "/healthz")
    check("GET /healthz 200", st == 200 and health.get("status") == "ok", str(health))

    st, docs_html = call("GET", "/docs")
    check("GET /docs Swagger 页面可达", st == 200 and isinstance(docs_html, str)
          and "swagger" in docs_html.lower(), str(docs_html)[:120])

    st, spec = call("GET", "/openapi.json")
    check("GET /openapi.json 含报停/补记/检修路由",
          st == 200 and all(p in spec.get("paths", {})
                            for p in ["/api/stops", "/api/backfills", "/api/inspections"]))

    # 1. 演示初始态：w1 下限 [1,2,1,1,1,1]，缺报格 1..5
    st, reset = call("POST", "/api/reset")
    check("POST /api/reset 200 且预置 4 张回执",
          st == 200 and len(reset.get("receipts", [])) == 4, str(reset)[:200])
    demo_insp = reset["inspection_w1"]
    check("演示态 w1 门槛2：应检=[1] 待核实=[2,3,4,5] 未达=[0]",
          demo_insp["due_slots"] == [1]
          and demo_insp["pending_verification_slots"] == [2, 3, 4, 5]
          and demo_insp["not_due_slots"] == [0],
          json.dumps(demo_insp["summary"], ensure_ascii=False))

    # 2. 跨圈报停：自定义 8 格轮，从格 2 走 10 格停格 4，格 3/4 各两次
    st, cfg = call("POST", "/api/exhibit/configure", {
        "wheels": [
            {"wheel_id": "w1", "slot_count": 6, "position": 0},
            {"wheel_id": "w2", "slot_count": 8, "position": 2},
        ]
    })
    check("整行录入两枚字轮 200", st == 200 and cfg["wheel_count"] == 2, str(cfg)[:200])

    st, cross = stop("w2", 4, 10)
    check("跨圈报停 10 格停格 4，途经序列正确",
          st == 200 and cross["traversed_slots"] == [3, 4, 5, 6, 7, 0, 1, 2, 3, 4]
          and cross["status"] == "confirmed",
          json.dumps(cross, ensure_ascii=False)[:300])
    st, insp = inspect("w2", 2)
    due_bounds = {row["slot"]: row["lower_bound"] for row in insp["slots"]
                  if row["classification"] == "due"}
    check("跨圈后 w2 门槛2：仅格3/4 达到 2 次应检",
          due_bounds == {3: 2, 4: 2} and insp["not_due_slots"] == [0, 1, 2, 5, 6, 7],
          str(due_bounds))

    # 3. 报停格数到不了所报停位 -> 整笔退回（无新回执、计数/格位不变）
    st, before_state = call("GET", "/api/state")
    receipts_before = before_state["receipt_count"] if "receipt_count" in before_state \
        else len(before_state["receipts"])
    st, err = stop("w1", 3, 4)  # w1 在格0，走4格只能到格4
    check("报停格数冲突 422 steps_stop_mismatch",
          st == 422 and err["error"]["code"] == "steps_stop_mismatch"
          and err["error"]["extra"]["implied_stop"] == 4,
          json.dumps(err, ensure_ascii=False)[:300])
    st, after_state = call("GET", "/api/state")
    check("冲突整笔退回：回执数与 w1 计数不变",
          len(after_state["receipts"]) == receipts_before
          and next(w for w in after_state["wheels"]
                   if w["wheel_id"] == "w1")["slot_lower_bounds"] == [0] * 6,
          "state mutated after rollback")

    # 4. 漏报后补记：先不带格数报停（记最少格数下限），再凭回执补真实跨圈格数
    st, miss = stop("w1", 3)  # 格0 -> 格3，最少 3 格，缺报
    rid = miss["receipt_id"]
    check("不带格数报停记 provisional 下限 3 格",
          st == 200 and miss["status"] == "provisional"
          and miss["recorded_steps"] == 3 and miss["has_missing_report"] is True,
          json.dumps(miss, ensure_ascii=False)[:240])
    st, insp = inspect("w1", 2)
    check("补记前 w1 无应检格，格1/2/3 待核实、格0/4/5 未达",
          insp["due_slots"] == [] and insp["pending_verification_slots"] == [1, 2, 3]
          and insp["not_due_slots"] == [0, 4, 5], json.dumps(insp["summary"]))

    st, bf = backfill(rid, 9)  # 真实 9 格（跨一圈半）
    check("凭回执补记 9 格成功，途经 9 格且状态转 confirmed",
          st == 200 and bf["action"] == "backfilled" and bf["status"] == "confirmed"
          and bf["traversed_slots"] == [1, 2, 3, 4, 5, 0, 1, 2, 3],
          json.dumps(bf, ensure_ascii=False)[:240])
    st, insp = inspect("w1", 2)
    check("补记后 w1 各格下限 [1,2,2,2,1,1]，格1/2/3 应检",
          [row["lower_bound"] for row in insp["slots"]] == [1, 2, 2, 2, 1, 1]
          and insp["due_slots"] == [1, 2, 3]
          and insp["pending_verification_slots"] == [],
          json.dumps([row["lower_bound"] for row in insp["slots"]]))

    # 5. 补记幂等：重复填同一个数只记一次
    st, again = backfill(rid, 9)
    check("重复填同一格数幂等 duplicate_backfill，计数不变",
          st == 200 and again["action"] == "duplicate_backfill")
    st, wheels = call("GET", "/api/wheels")
    w1_bounds = next(w for w in wheels["wheels"] if w["wheel_id"] == "w1")[
        "slot_lower_bounds"]
    check("幂等后下限仍为 [1,2,2,2,1,1]", w1_bounds == [1, 2, 2, 2, 1, 1], str(w1_bounds))

    # 6. 补记冲突：填不同的数 / 到不了停位的数 -> 整笔退回
    st, err = backfill(rid, 15, expect_status=422)
    check("已确认回执填不同格数 -> 422 count_conflict",
          st == 422 and err["error"]["code"] == "count_conflict", str(err)[:200])
    st, miss2 = stop("w1", 5)  # 格3 -> 格5，最少 2 格
    rid2 = miss2["receipt_id"]
    st, err = backfill(rid2, 1, expect_status=422)  # 走1格到格4，到不了格5
    check("补记格数到不了停位 -> 422 steps_stop_mismatch",
          st == 422 and err["error"]["code"] == "steps_stop_mismatch", str(err)[:200])
    st, insp = inspect("w1", 2)
    # 第二笔缺报（2 格，途经格4/5）把格4/5 下限也推到 2 -> 达门槛为应检；
    # 但它们仍带缺报标记，补记更多格数只会更高。
    check("两次冲突退回后 w1 下限不变，格4/5 已达门槛应检且仍标记缺报",
          [row["lower_bound"] for row in insp["slots"]] == [1, 2, 2, 2, 2, 2]
          and insp["due_slots"] == [1, 2, 3, 4, 5]
          and all(row["has_missing_report"] for row in insp["slots"]
                  if row["slot"] in (4, 5)),
          json.dumps(insp["slots"], ensure_ascii=False)[:240])

    # 7. 旧回执不能给重录/重置后的轮组补记。
    # 回执号按轮组从 RCP-0001 重新编号：重置回演示态（仅 4 张回执）后，自定义轮组
    # 里编号更大的旧回执已不存在，补记应被拒（单元测试另覆盖“同号但跨代数”的场景）。
    stale_rid = "RCP-9999"
    call("POST", "/api/reset")
    st, existing = call("GET", "/api/receipts")
    existing_ids = {r["receipt_id"] for r in existing["receipts"]}
    check("用于失效验证的回执号在重置后确实不存在", stale_rid not in existing_ids,
          f"{stale_rid} in {sorted(existing_ids)}")
    st, err = backfill(stale_rid, 9, expect_status=404)
    check("重置后旧回执补记 -> 404 receipt_not_found",
          st == 404 and err["error"]["code"] == "receipt_not_found", str(err)[:200])

    # 8. 盘点期间照常报停与补记
    st, inv = call("POST", "/api/inventory", {"active": True})
    check("开始盘点 inventory_active=true",
          st == 200 and inv["inventory_active"] is True)
    st, during = stop("w1", 2)  # 演示态 w1 在格1 -> 格2，最少1格
    check("盘点期间照常报停 200", st == 200 and during["receipt_id"] == "RCP-0005")
    st, bf = backfill("RCP-0001", 9)
    check("盘点期间照常补记 200", st == 200 and bf["action"] == "backfilled")
    st, insp = inspect("w1", 2)
    check("检修查询带盘点标记", insp["inventory_active"] is True)
    call("POST", "/api/inventory", {"active": False})

    # 9. 错误路径
    st, err = stop("ghost", 0, expect_status=404)
    check("未知轮报停 404", st == 404 and err["error"]["code"] == "wheel_not_found")
    st, err = call("POST", "/api/stops",
                   {"wheel_id": "w1", "actual_position": 99, "steps": 1},
                   expect_status=422)
    check("停位越界 422", st == 422
          and err["error"]["code"] == "actual_position_out_of_range")
    st, raw = call("POST", "/api/inspections",
                   {"wheel_id": "w1", "threshold": -1}, expect_status=422)
    # 负门槛在 Pydantic 层即被拒（ge=0），返回 422 校验错误
    check("负门槛 422", st == 422, json.dumps(raw, ensure_ascii=False)[:160])

    print(f"\n== 结果：{PASS} 通过，{FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
