"""FastAPI 入口：字轮格位检修计数接口。

启动后打开 http://localhost:8000/docs 即可：

1. ``POST /api/stops`` 报停：给轮号、实际停位，可选带实际前进格数。不带格数时
   先按“能到实际停位的最少向前格数”记下限并返回回执；带的格数到不了所报停位则
   整笔退回。
2. ``POST /api/backfills`` 凭原回执补记真实格数：重复填同一个数只记一次，填不同
   的数冲突退回，旧轮组回执不能补记。
3. ``POST /api/inspections``（或 ``GET /api/wheels/{id}/inspection?threshold=``）
   按同一时点查询各格次数下限与应检 / 待核实 / 未达分类。
4. ``POST /api/inventory`` 开始 / 结束盘点；盘点期间照常报停与补记。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import Body, FastAPI, Request
from fastapi.responses import JSONResponse

from . import seed
from .core import ApiError, MaintenanceMachine
from .schemas import (
    BackfillIn,
    ConfigureIn,
    InspectIn,
    InventoryIn,
    StopReportIn,
    WheelIn,
)

machine = MaintenanceMachine()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动即载入演示轮组并预置报停，方便直接在 /docs 演示补记与检修查询。
    seed.load_demo(machine)
    yield


app = FastAPI(
    title="字轮格位检修计数 API",
    version="1.0.0",
    description=(
        "馆员按字轮换字时的格位进入次数统计检修：每次字轮向前进入一格就给该格记一次；"
        "报停可带实际前进格数（到不了所报停位则整笔退回），未报格数先按最少格数记下限、"
        "之后凭原回执补齐；重复填同一个数只记一次，填不同的数冲突退回；旧回执不能给重录或"
        "重置后的轮组补记。查询给轮号与检修次数门槛，按同一时点给出各格次数下限，并分为"
        "应检 / 待核实 / 未达。盘点期间照常换字与报停。\n\n"
        "状态保存在进程内存中；`POST /api/reset` 可随时回到演示初始态。"
    ),
    lifespan=lifespan,
    openapi_tags=[
        {"name": "01-字轮录入", "description": "录入/查看各轮格数与当前格位"},
        {"name": "02-报停计数", "description": "报停登记、回执补记（幂等与冲突退回）"},
        {"name": "03-检修查询", "description": "按轮号与门槛查询各格次数下限与分类"},
        {"name": "04-盘点", "description": "开始/结束盘点（不阻断报停补记）"},
        {"name": "05-运维", "description": "健康检查、回执与整机状态、演示重置"},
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
    return {"status": "ok", "service": "wheel-maintenance"}


@app.get("/", tags=["05-运维"], summary="服务信息与入口")
def root() -> dict[str, Any]:
    return {
        "service": "wheel-maintenance",
        "description": "字轮格位检修计数接口",
        "docs": "/docs",
        "redoc": "/redoc",
        "openapi": "/openapi.json",
        "workflow": [
            "POST /api/exhibit/configure 录入各轮格数与当前格位",
            "POST /api/stops 报停（可带实际前进格数，不带则记最少格数下限）",
            "POST /api/backfills 凭原回执补记真实格数",
            "POST /api/inspections 按轮号+门槛查询应检/待核实/未达",
            "POST /api/inventory 开始或结束盘点",
        ],
    }


# --------------------------------------------------------------------------- 录入


@app.post(
    "/api/exhibit/configure",
    tags=["01-字轮录入"],
    summary="整行录入各轮格数与当前格位（重置运行态，旧回执作废）",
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
    if isinstance(raw, dict) and ("slot_count" in raw or "slots" in raw):
        return machine.add_wheel(raw)
    raise ApiError(
        "bad_request",
        "请求体需为字轮对象、{\"wheels\": [...]} 或字轮数组",
        422,
    )


@app.get("/api/wheels", tags=["01-字轮录入"], summary="查看各轮格数、当前格位与计数下限")
def list_wheels() -> dict[str, Any]:
    return machine.list_wheels()


# --------------------------------------------------------------------------- 报停/补记


@app.post(
    "/api/stops",
    tags=["02-报停计数"],
    summary="报停一次转动并给途经格位计数（不带格数则记最少格数下限）",
)
def report_stop(payload: StopReportIn) -> dict[str, Any]:
    return machine.report_stop(
        payload.wheel_id, payload.actual_position, payload.steps
    )


@app.post(
    "/api/backfills",
    tags=["02-报停计数"],
    summary="凭原回执补记真实前进格数（同数幂等、异数冲突退回、旧轮组回执拒绝）",
)
def backfill(payload: BackfillIn) -> dict[str, Any]:
    return machine.backfill(payload.receipt_id, payload.steps)


@app.get("/api/receipts", tags=["05-运维"], summary="列出全部回执（可按 wheel_id 过滤）")
def list_receipts(wheel_id: Optional[str] = None) -> dict[str, Any]:
    return machine.list_receipts(wheel_id=wheel_id)


@app.get("/api/receipts/{receipt_id}", tags=["05-运维"], summary="查看单张回执与补记状态")
def get_receipt(receipt_id: str) -> dict[str, Any]:
    return machine.get_receipt(receipt_id)


# --------------------------------------------------------------------------- 检修查询


@app.post(
    "/api/inspections",
    tags=["03-检修查询"],
    summary="按轮号与检修次数门槛查询各格次数下限与应检/待核实/未达分类（同一时点快照）",
)
def inspect(payload: InspectIn) -> dict[str, Any]:
    return machine.inspect(payload.wheel_id, payload.threshold)


@app.get(
    "/api/wheels/{wheel_id}/inspection",
    tags=["03-检修查询"],
    summary="同 /api/inspections 的 GET 形态（门槛走 query 参数）",
)
def inspect_get(wheel_id: str, threshold: int) -> dict[str, Any]:
    return machine.inspect(wheel_id, threshold)


# --------------------------------------------------------------------------- 盘点


@app.post(
    "/api/inventory",
    tags=["04-盘点"],
    summary="开始/结束盘点；盘点期间照常换字、报停与补记",
)
def set_inventory(payload: InventoryIn) -> dict[str, Any]:
    return machine.set_inventory(payload.active)


# --------------------------------------------------------------------------- 状态/运维


@app.get("/api/state", tags=["05-运维"], summary="整机完整状态（轮、计数、回执、盘点态）")
def full_state() -> dict[str, Any]:
    return machine.full_state()


@app.post("/api/reset", tags=["05-运维"], summary="重置为内置演示轮组并预置报停")
def reset_demo() -> dict[str, Any]:
    result = seed.load_demo(machine)
    return {
        "reset": "demo",
        "generation": result["configured"]["generation"],
        "wheel_count": result["configured"]["wheel_count"],
        "threshold": result["threshold"],
        "receipts": result["receipts"],
        "inspection_w1": result["inspection_w1"],
    }
