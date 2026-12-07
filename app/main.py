"""FastAPI 入口：展柜字轮换签接口。

启动后打开 http://localhost:8000/docs 即可：

1. ``POST /api/label/target`` 提交整行目标（启动时已自带演示目标与 4 条指令，
   也可以先 ``POST /api/reset`` 回到初始演示态）。
2. ``GET /api/label`` 查看展签是 visible（可见）还是 occluded（遮挡），
   以及每轮的 ``active_command.id``。
3. ``POST /api/commands/{command_id}/report`` 在 /docs 里模拟报停：
   body 留空（或 ``{}``）按指令目标格理想停位回报；填 ``actual_position``
   可模拟实际停偏。重复对同一指令回报不会改写格位。
4. 每次报停后若尚未拼出最新文字，会自动按实际停位补派下一条指令，
   回报响应里的 ``next_command`` 就是下一条要报停的指令。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import Body, FastAPI, Request
from fastapi.responses import JSONResponse

from . import seed
from .core import ApiError, WheelMachine
from .schemas import ConfigureIn, ReportByCommandIn, ReportIn, TargetIn, WheelIn

machine = WheelMachine()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动即载入演示展柜并派出首批指令，方便直接在 /docs 模拟报停。
    seed.load_demo(machine)
    yield


app = FastAPI(
    title="展柜字轮换签 API",
    version="1.0.0",
    description=(
        "展柜循环字轮换签服务：录入各轮循环字序与当前格位 → 提交整行目标文字 → "
        "每轮每时刻至多一条“向前最少格数”指令 → 在 /docs 凭指令回报实际停位 → "
        "全部停稳且拼出最新文字后返回可见展签，其余时间显示遮挡。\n\n"
        "状态保存在进程内存中；`POST /api/reset` 可随时回到演示初始态。"
    ),
    lifespan=lifespan,
    openapi_tags=[
        {"name": "01-字轮录入", "description": "录入/查看各轮循环字序与当前格位"},
        {"name": "02-目标换签", "description": "提交整行目标文字，驱动派步与可见性"},
        {"name": "03-报停模拟", "description": "凭指令回报实际停位（幂等）"},
        {"name": "04-状态查询", "description": "展签可见性、指令与整机状态"},
        {"name": "05-运维", "description": "健康检查与演示重置"},
    ],
)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                **({"extra": exc.extra} if exc.extra else {}),
            }
        },
    )


@app.get("/healthz", tags=["05-运维"], summary="健康检查")
def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "wheel-label"}


@app.get("/", tags=["05-运维"], summary="服务信息与入口")
def root() -> dict[str, Any]:
    return {
        "service": "wheel-label",
        "description": "展柜字轮换签接口",
        "docs": "/docs",
        "redoc": "/redoc",
        "openapi": "/openapi.json",
        "workflow": [
            "POST /api/exhibit/configure 录入各轮字序与当前格位",
            "POST /api/label/target 提交整行目标文字",
            "GET /api/label 查看 visible / occluded",
            "POST /api/commands/{command_id}/report 模拟报停（可重复调用验证幂等）",
        ],
    }


# --------------------------------------------------------------------------- 录入


@app.post(
    "/api/exhibit/configure",
    tags=["01-字轮录入"],
    summary="整行录入各轮循环字序与当前格位（重置全部运行态）",
)
def configure(payload: ConfigureIn) -> dict[str, Any]:
    return machine.configure([w.model_dump() for w in payload.wheels])


# 兼容别名：POST /api/setup
@app.post("/api/setup", tags=["01-字轮录入"], summary="同 /api/exhibit/configure（别名）")
def setup_alias(payload: ConfigureIn) -> dict[str, Any]:
    return machine.configure([w.model_dump() for w in payload.wheels])


@app.post(
    "/api/wheels",
    tags=["01-字轮录入"],
    summary="录入字轮：单个轮对象则追加；传 {\"wheels\": [...]} 或裸数组则整行重置录入",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "oneOf": [
                            {"$ref": "#/components/schemas/WheelIn"},
                            {"$ref": "#/components/schemas/ConfigureIn"},
                            {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/WheelIn"},
                            },
                        ]
                    }
                }
            },
        }
    },
)
async def add_wheel(request: Request) -> dict[str, Any]:
    try:
        raw = await request.json()
    except Exception:
        raise ApiError("bad_json", "请求体不是合法 JSON", 422)
    if isinstance(raw, list):
        return machine.configure(raw)
    if isinstance(raw, dict) and isinstance(raw.get("wheels"), list):
        return machine.configure(raw["wheels"])
    if isinstance(raw, dict) and "chars" in raw:
        return machine.add_wheel(raw)
    raise ApiError(
        "bad_request",
        "请求体需为字轮对象、{\"wheels\": [...]} 或字轮数组",
        422,
    )


@app.get("/api/wheels", tags=["01-字轮录入"], summary="查看各轮配置与当前格位/在途指令")
def list_wheels() -> dict[str, Any]:
    return machine.list_wheels()


# --------------------------------------------------------------------------- 目标


@app.post(
    "/api/label/target",
    tags=["02-目标换签"],
    summary="提交整行目标文字（途中可改字；缺字则退回新目标并继续原换签）",
)
def submit_target(payload: TargetIn) -> Any:
    result = machine.submit_target(payload.text)
    if not result["accepted"]:
        # 有字转不出来：422 退回新目标，body 中带 missing 与当前有效展签状态。
        return JSONResponse(status_code=422, content=result)
    return result


# 兼容别名：POST /api/target
@app.post("/api/target", tags=["02-目标换签"], summary="同 /api/label/target（别名）")
def submit_target_alias(payload: TargetIn) -> Any:
    return submit_target(payload)


@app.get(
    "/api/label",
    tags=["02-目标换签"],
    summary="返回当前展签：全部停稳且拼出最新文字时 visible，否则 occluded 遮挡",
)
def get_label() -> dict[str, Any]:
    return machine.label_view()


@app.get("/api/current-label", tags=["02-目标换签"], summary="同 /api/label（别名）")
def get_current_label() -> dict[str, Any]:
    return machine.label_view()


# --------------------------------------------------------------------------- 报停


@app.post(
    "/api/commands/{command_id}/report",
    tags=["03-报停模拟"],
    summary="凭指令回报实际停位（重复回报不改写格位）",
)
@app.post(
    "/api/commands/{command_id}/stop",
    tags=["03-报停模拟"],
    summary="同 report（别名）",
)
def report_command(
    command_id: str, payload: Optional[ReportIn] = Body(default=None)
) -> dict[str, Any]:
    actual = payload.actual_position if payload is not None else None
    return machine.report_stop(command_id, actual)


@app.post(
    "/api/report",
    tags=["03-报停模拟"],
    summary="按请求体中的 command_id 报停（兼容入口）",
)
@app.post(
    "/api/commands/report",
    tags=["03-报停模拟"],
    summary="按请求体中的 command_id 报停（兼容入口）",
)
def report_by_body(payload: ReportByCommandIn) -> dict[str, Any]:
    return machine.report_stop(payload.command_id, payload.actual_position)


@app.get("/api/commands", tags=["04-状态查询"], summary="列出全部指令（可按 wheel_id 过滤）")
def list_commands(wheel_id: Optional[str] = None) -> dict[str, Any]:
    return machine.list_commands(wheel_id=wheel_id)


@app.get("/api/commands/{command_id}", tags=["04-状态查询"], summary="查看单条指令与回报")
def get_command(command_id: str) -> dict[str, Any]:
    return machine.get_command(command_id)


# --------------------------------------------------------------------------- 状态/运维


@app.get("/api/state", tags=["04-状态查询"], summary="整机完整状态（轮、指令、展签）")
def full_state() -> dict[str, Any]:
    return machine.full_state()


@app.post("/api/reset", tags=["05-运维"], summary="重置为内置演示展柜并重新派出首批指令")
def reset_demo() -> dict[str, Any]:
    result = seed.load_demo(machine)
    return {
        "reset": "demo",
        "target": result["target"],
        "wheel_count": result["configured"]["wheel_count"],
        "dispatched": result["target_result"]["dispatched"],
        "label": result["target_result"]["label"],
    }
