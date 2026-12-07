"""FastAPI 请求/响应模型（仅用于入参校验与 /docs 展示）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WheelIn(BaseModel):
    """一个字轮的录入数据。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "wheel_id": "w1",
                "chars": ["山", "河", "风", "山", "云", "石"],
                "position": 1,
            }
        }
    )

    wheel_id: Optional[str] = Field(
        default=None, description="轮编号；缺省时按录入顺序生成 w1、w2…"
    )
    chars: list[str] = Field(
        ...,
        description="循环字序，按格位 0..n-1 排列；同一个字允许出现在多个格位",
    )
    position: int = Field(
        default=0, ge=0, description="当前格位（0 基序号），即录入时字轮停在的格子"
    )

    @field_validator("chars")
    @classmethod
    def _validate_chars(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("chars 循环字序不能为空")
        for ch in value:
            if not isinstance(ch, str) or len(ch) != 1:
                raise ValueError(f"每个字必须是单个字符，收到：{ch!r}")
        return value


class ConfigureIn(BaseModel):
    """整行字轮批量录入。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "wheels": [
                    {"wheel_id": "w1", "chars": ["山", "河", "风", "山", "云", "石"], "position": 1},
                    {"wheel_id": "w2", "chars": ["水", "河", "川", "河", "海", "潮"], "position": 4},
                ]
            }
        }
    )

    wheels: list[WheelIn] = Field(..., min_length=1, description="按展柜从左到右的轮序")


class TargetIn(BaseModel):
    """整行目标文字。"""

    model_config = ConfigDict(
        json_schema_extra={"example": {"text": "山河锦绣"}}
    )

    text: str = Field(
        ..., min_length=1, description="整行目标文字；第 i 个字对应第 i 个字轮"
    )


class ReportIn(BaseModel):
    """模拟报停：凭指令回报实际停位。"""

    model_config = ConfigDict(
        json_schema_extra={"example": {"actual_position": 3}}
    )

    actual_position: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "实际停位格位（0 基）。省略时按指令的 target_index 回报，"
            "用于 /docs 一键模拟理想停位；可故意填别的格位模拟停偏"
        ),
    )


class ReportByCommandIn(BaseModel):
    """兼容式报停入口：指令号放在请求体里。"""

    model_config = ConfigDict(
        json_schema_extra={"example": {"command_id": "CMD-0001", "actual_position": 3}}
    )

    command_id: str = Field(..., description="要回报的指令编号，如 CMD-0001")
    actual_position: Optional[int] = Field(default=None, ge=0)
