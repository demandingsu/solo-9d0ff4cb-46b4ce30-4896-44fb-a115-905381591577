"""请求数据模型（Pydantic）。"""

from pydantic import BaseModel, Field, model_validator

from .data import DAY_MINUTES


class ClosureIn(BaseModel):
    """一条封道申报：当日分钟区间，含起点、不含终点。"""

    corridor_id: str = Field(description="过道编号，如 C3", examples=["C3"])
    start_minute: int = Field(
        ge=0, le=DAY_MINUTES - 1, description="开始分钟（含），0-1439", examples=[620]
    )
    end_minute: int = Field(
        ge=1, le=DAY_MINUTES, description="结束分钟（不含），1-1440", examples=[700]
    )

    @model_validator(mode="after")
    def start_before_end(self):
        if self.start_minute >= self.end_minute:
            raise ValueError("start_minute 必须小于 end_minute（含起点、不含终点）")
        return self


class BatchIn(BaseModel):
    """一批封道申报：整批同过同退。"""

    note: str | None = Field(default=None, description="批次备注", examples=["换展封道"])
    closures: list[ClosureIn] = Field(min_length=1, description="封道明细，至少一条")
