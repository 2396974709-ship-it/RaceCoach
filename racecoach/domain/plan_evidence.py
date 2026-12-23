"""保存模型对资料的理解，将原文含义和个人训练建议分开，供复算和独立复核。"""

from math import isfinite
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class SessionRange(BaseModel):
    """仅用于明确适用于本人的单课约束，不把示例区间当作强制范围。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    minimum: Positive
    maximum: Positive
    unit: Literal["m", "min", "sets", "reps"]

    @model_validator(mode="after")
    def ordered(self):
        """上下限必须有序。"""
        if self.minimum > self.maximum:
            raise ValueError("单课范围上下限颠倒")
        return self


class Evidence(BaseModel):
    """summary 说明原文，application 解释适用条件及个人取舍。示例数量不自动成为处方。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    kind: Literal["principle", "example", "range", "limit"]
    summary: Note
    application: Note
    # 仅当原文明确给出单课工作距离上限时填，和每趟距离、整周总量分开。
    per_session: SessionRange | None = None
    max_work_m: Positive | None = None
    inclusive: bool | None = None

    @model_validator(mode="after")
    def check_limit(self):
        """严格小于和不超过不可互换，两项须成对出现。"""
        if (self.max_work_m is None) != (self.inclusive is None):
            raise ValueError("工作距离上限和是否包含边界须同时填写")
        if self.kind == "limit" and self.max_work_m is None:
            raise ValueError("距离上限必须给出米数和边界；若原句只给时长、心率或恢复原则，应改用 principle，禁止把个人目标当成原文上限")
        return self


class Example(BaseModel):
    """原文中单个等距或等时练习组的结构，混合课可分成多个示例块。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    sets: int = Field(gt=0, le=86400)
    reps_per_set: int = Field(gt=0, le=86400)
    distance_m: Positive | None = None
    duration_s: Positive | None = None

    @model_validator(mode="after")
    def check_unit(self):
        """每趟按米或按秒表示，区分未知与零。"""
        if (self.distance_m is None) == (self.duration_s is None):
            raise ValueError("原例每趟距离和时间选一项")
        if not isfinite(self.sets * self.reps_per_set * (self.distance_m or self.duration_s)):
            raise ValueError("原例训练总量超出可计算范围")
        return self
