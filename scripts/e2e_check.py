#!/usr/bin/env python3
"""端到端 HTTP 自检：对正在运行的换签服务跑完整业务剧情。

用法：
    python3 scripts/e2e_check.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

仅使用 Python 标准库；可在宿主机直接运行，也可在装好 Python 的容器外运行。
覆盖：健康检查、演示初始派步、理想报停揭签、停偏续算、重复回报幂等、
途中改字、缺字退回后原换签继续、/docs 与 OpenAPI 可达。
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


def report(cid: str, actual: int | None = None):
    return call("POST", f"/api/commands/{cid}/report",
                {} if actual is None else {"actual_position": actual})


def main() -> int:
    print(f"== 对 {BASE} 运行端到端自检 ==")

    # 0. 基础可达性
    st, health = call("GET", "/healthz")
    check("GET /healthz 200", st == 200 and health.get("status") == "ok", str(health))

    st, docs_html = call("GET", "/docs")
    check("GET /docs Swagger 页面可达", st == 200 and isinstance(docs_html, str)
          and "swagger" in docs_html.lower(), str(docs_html)[:120])

    st, spec = call("GET", "/openapi.json")
    check("GET /openapi.json 含报停路由",
          st == 200 and "/api/commands/{command_id}/report" in spec.get("paths", {}))

    # 1. 重置到演示态
    st, reset = call("POST", "/api/reset")
    check("POST /api/reset 200", st == 200)
    dispatched = reset.get("dispatched", []) if isinstance(reset, dict) else []
    check("演示态派出 4 条指令", len(dispatched) == 4, f"got {len(dispatched)}")
    check("首批指令编号 CMD-0001..0004",
          [c["id"] for c in dispatched] == [f"CMD-000{i}" for i in range(1, 5)],
          str([c["id"] for c in dispatched]))

    st, label = call("GET", "/api/label")
    check("初始展签遮挡", st == 200 and label["visible"] is False
          and label["mask"] == "■■■■" and len(label["active_command_ids"]) == 4,
          json.dumps(label, ensure_ascii=False)[:300])

    # 2. 停偏 + 重复回报幂等 + 按实际停位续算
    st, r1 = report("CMD-0001", 2)
    check("CMD-0001 按实际格2报停", st == 200 and r1["report"]["actual_position"] == 2,
          json.dumps(r1, ensure_ascii=False)[:300])
    nxt = r1.get("next_command") or {}
    check("按实际停位续算 CMD-0005 走1格停格3",
          nxt.get("id") == "CMD-0005" and nxt.get("steps") == 1
          and nxt.get("target_index") == 3, str(nxt))

    st, dup = report("CMD-0001", 5)
    check("重复回报标记 duplicate 且不改格位",
          st == 200 and dup["duplicate"] is True
          and dup["report"]["actual_position"] == 2
          and dup["wheel_position"] == 2,
          json.dumps(dup, ensure_ascii=False)[:300])

    st, r5 = report("CMD-0005")
    check("CMD-0005 理想报停后 w1 对齐", st == 200 and r5["next_command"] is None)

    for cid in ["CMD-0002", "CMD-0003", "CMD-0004"]:
        st, r = report(cid)
        check(f"{cid} 理想报停 200", st == 200 and r["duplicate"] is False, str(r)[:200])

    st, label = call("GET", "/api/label")
    check("全部报停后可见展签=山河锦绣",
          st == 200 and label["visible"] is True
          and label["display_text"] == "山河锦绣",
          json.dumps(label, ensure_ascii=False)[:300])

    # 3. 途中改字（已派指令照走，回报后按新目标补派）
    call("POST", "/api/reset")
    st, changed = call("POST", "/api/label/target", {"text": "风河锦花"})
    check("途中提交可行新目标 accepted", st == 200 and changed["accepted"] is True
          and changed["target_version"] == 2 and changed["dispatched"] == [],
          json.dumps(changed, ensure_ascii=False)[:300])

    st, r1 = report("CMD-0001", 0)  # 停在另一个“山”格 0
    nxt = r1.get("next_command") or {}
    check("旧指令照走；按实际格0为新风续算 CMD-0005(风,2格,格2)",
          nxt.get("id") == "CMD-0005" and nxt.get("target_char") == "风"
          and nxt.get("steps") == 2 and nxt.get("target_index") == 2, str(nxt))

    report("CMD-0002")  # 落格1=河，恰好新目标 w2=河
    report("CMD-0003")  # 落格0=锦，恰好新目标 w3=锦
    st, r4 = report("CMD-0004")  # 落格0=绣，新目标 w4=花 -> 补派
    nxt4 = r4.get("next_command") or {}
    check("w4 补派 CMD-0006(花,1格)",
          nxt4.get("id") == "CMD-0006" and nxt4.get("target_char") == "花"
          and nxt4.get("steps") == 1, str(nxt4))

    st, label = call("GET", "/api/label")
    check("补派未完成前仍遮挡", label["visible"] is False
          and set(label["active_command_ids"]) == {"CMD-0005", "CMD-0006"},
          str(label.get("active_command_ids")))

    report("CMD-0005")
    report("CMD-0006")
    st, label = call("GET", "/api/label")
    check("改字完成后可见最新文字=风河锦花",
          label["visible"] is True and label["display_text"] == "风河锦花"
          and label["target_version"] == 2,
          json.dumps(label, ensure_ascii=False)[:300])

    # 4. 缺字新目标退回，原换签继续
    call("POST", "/api/reset")
    st, rejected = call("POST", "/api/label/target", {"text": "山河美玉"}, expect_status=422)
    check("缺字目标返回 422 且 accepted=False",
          st == 422 and rejected.get("accepted") is False
          and rejected.get("error_code") == "char_unavailable",
          json.dumps(rejected, ensure_ascii=False)[:300])
    missing_wheels = {m["wheel_id"] for m in rejected.get("missing", [])}
    check("退回明细指出 w3/w4 缺字", missing_wheels == {"w3", "w4"}, str(missing_wheels))
    check("退回后有效目标仍是山河锦绣", rejected.get("effective_text") == "山河锦绣")

    st, label = call("GET", "/api/label")
    check("退回后在途指令仍是原 4 条",
          label["latest_text"] == "山河锦绣"
          and len(label["active_command_ids"]) == 4,
          str(label.get("active_command_ids")))

    for cid in ["CMD-0001", "CMD-0002", "CMD-0003", "CMD-0004"]:
        report(cid)
    st, label = call("GET", "/api/label")
    check("原换签继续完成，可见=山河锦绣",
          label["visible"] is True and label["display_text"] == "山河锦绣",
          json.dumps(label, ensure_ascii=False)[:200])

    # 5. 错误路径（先重置，保证 CMD-0001 处于在途未报停状态）
    call("POST", "/api/reset")
    st, err = call("POST", "/api/commands/NOPE/report", {}, expect_status=404)
    check("未知指令报停 404", st == 404 and err["error"]["code"] == "command_not_found")
    st, err = call("POST", "/api/commands/CMD-0001/report",
                   {"actual_position": 99}, expect_status=422)
    check("在途指令越界停位 422 且不改状态",
          st == 422 and err["error"]["code"] == "actual_position_out_of_range",
          str(err)[:200])
    st, label = call("GET", "/api/label")
    check("越界回报后指令仍在途", "CMD-0001" in label["active_command_ids"])
    st, err = call("POST", "/api/label/target", {"text": "山河"}, expect_status=422)
    check("目标长度不符 422", st == 422 and err["error"]["code"] == "target_length_mismatch")

    print(f"\n== 结果：{PASS} 通过，{FAIL} 失败 ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
