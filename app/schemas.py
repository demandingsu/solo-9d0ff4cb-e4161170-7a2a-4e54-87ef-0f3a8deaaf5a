"""FastAPI 请求/响应模型（仅用于入参校验与 /docs 展示）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WheelIn(BaseModel):
    """一个字轮的录入数据：格数与当前已确认格位。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"wheel_id": "w1", "slot_count": 6, "position": 0}
        }
    )

    wheel_id: Optional[str] = Field(
        default=None, description="轮编号；缺省时按录入顺序生成 w1、w2…"
    )
    slot_count: int = Field(
        ..., gt=0, description="该轮格位总数（格位按 0..slot_count-1 编号）"
    )
    position: int = Field(
        default=0, ge=0, description="录入时字轮停在的当前格位（0 基序号）"
    )


class ConfigureIn(BaseModel):
    """整行字轮批量录入（重置运行态并启用新一代轮组，旧回执随即作废）。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "wheels": [
                    {"wheel_id": "w1", "slot_count": 6, "position": 0},
                    {"wheel_id": "w2", "slot_count": 8, "position": 2},
                ]
            }
        }
    )

    wheels: list[WheelIn] = Field(..., min_length=1, description="按展柜从左到右的轮序")


class StopReportIn(BaseModel):
    """报停：给实际停位，可选带实际前进格数。

    不带 ``steps`` 时按“能到实际停位的最少向前格数”记一个下限（缺报），
    返回的回执可用于之后补记。
    """

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"wheel_id": "w1", "actual_position": 3, "steps": 9}
        }
    )

    wheel_id: str = Field(..., description="报停的轮编号")
    actual_position: int = Field(
        ..., ge=0, description="本次转动结束后字轮实际停在的格位（0 基）"
    )
    steps: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "实际前进格数。省略则按到达实际停位的最少向前格数记下限；"
            "填写时必须能从当前格位到达实际停位，否则整笔退回"
        ),
    )


class BackfillIn(BaseModel):
    """凭原回执补记真实前进格数。"""

    model_config = ConfigDict(
        json_schema_extra={"example": {"receipt_id": "RCP-0001", "steps": 9}}
    )

    receipt_id: str = Field(..., description="缺报报停返回的原回执编号，如 RCP-0001")
    steps: int = Field(
        ..., ge=0, description="补记的实际前进格数；必须能到该回执的实际停位"
    )


class InspectIn(BaseModel):
    """检修查询入参（轮号 + 检修次数门槛）。"""

    model_config = ConfigDict(
        json_schema_extra={"example": {"wheel_id": "w1", "threshold": 3}}
    )

    wheel_id: str = Field(..., description="要查询的轮编号")
    threshold: int = Field(
        ..., ge=0, description="检修次数门槛：某格次数下限达到该值即列为应检"
    )


class InventoryIn(BaseModel):
    """开始 / 结束盘点。"""

    model_config = ConfigDict(
        json_schema_extra={"example": {"active": True}}
    )

    active: bool = Field(..., description="true 开始盘点，false 结束盘点")
