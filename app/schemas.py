"""请求数据模型（Pydantic）。"""

from pydantic import AliasChoices, BaseModel, Field, model_validator

from .data import DAY_MINUTES
from .plan import MAX_CANDIDATES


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


class StopPlanIn(BaseModel):
    """停工预案演练请求：故障过道 + 演练分钟区间 + 最多 10 个可暂停获批批次。

    时间均为当日分钟，含起点、不含终点。故障与停工仅用于演练模拟，
    不会修改任何已获批封道。
    """

    note: str | None = Field(default=None, description="演练备注", examples=["换展前演练：C3 临时走不通"])
    fault_corridor_id: str = Field(
        validation_alias=AliasChoices(
            "fault_corridor_id", "fault_corridor", "fault"
        ),
        description="演练模拟的故障过道编号（演练区间内全程不可通行），如 C3",
        examples=["C3"],
    )
    start_minute: int = Field(
        ge=0, le=DAY_MINUTES - 1,
        validation_alias=AliasChoices("start_minute", "window_start", "window_start_minute"),
        description="演练区间开始分钟（含），0-1439",
        examples=[600],
    )
    end_minute: int = Field(
        ge=1, le=DAY_MINUTES,
        validation_alias=AliasChoices("end_minute", "window_end", "window_end_minute"),
        description="演练区间结束分钟（不含），1-1440",
        examples=[720],
    )
    candidate_batch_ids: list[int] = Field(
        default_factory=list,
        max_length=MAX_CANDIDATES,
        validation_alias=AliasChoices(
            "candidate_batch_ids",
            "batch_ids",
            "candidate_ids",
            "stop_candidate_batch_ids",
        ),
        description=(
            f"最多 {MAX_CANDIDATES} 个可暂停的已获批批次编号；"
            "求解器从中选出保证全程可达的最少停工子集。传空列表表示没有可暂停批次。"
        ),
        examples=[[1, 2]],
    )

    @model_validator(mode="after")
    def _validate_window_and_dedup(self):
        if self.start_minute >= self.end_minute:
            raise ValueError("start_minute 必须小于 end_minute（含起点、不含终点）")
        # 候选批次去重并保序；编号合法性（是否为已获批批次）由接口层查库校验
        self.candidate_batch_ids = list(dict.fromkeys(self.candidate_batch_ids))
        if any(bid <= 0 for bid in self.candidate_batch_ids):
            raise ValueError("批次编号必须为正整数")
        return self

