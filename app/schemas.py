"""请求体的 Pydantic 校验：录入分值一律为非负整数（StrictInt，拒绝小数/字符串/布尔）。"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints, field_validator

QuestionId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
TeacherId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
PaperId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
NonNegScore = Annotated[StrictInt, Field(ge=0)]


class QuestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: QuestionId
    max_score: Annotated[StrictInt, Field(ge=1)]  # 小题满分至少 1 分


class ConfigIn(BaseModel):
    """设置考试配置：各小题满分 + 统一分差阈值。全卷满分至多 100。"""

    model_config = ConfigDict(extra="forbid")

    threshold: NonNegScore
    questions: Annotated[list[QuestionIn], Field(min_length=1)]

    @field_validator("questions")
    @classmethod
    def unique_question_ids(cls, value: list[QuestionIn]) -> list[QuestionIn]:
        ids = [q.question_id for q in value]
        if len(ids) != len(set(ids)):
            raise ValueError("小题号重复")
        return value


class ReportIn(BaseModel):
    """初报：总分 + 可选的已填小题分。已填部分必须能凑出总分，否则整次退回。"""

    model_config = ConfigDict(extra="forbid")

    teacher_id: TeacherId
    total: NonNegScore
    subs: dict[QuestionId, NonNegScore] = Field(default_factory=dict)


class SupplementIn(BaseModel):
    """补分：只填缺项，且补后仍须凑得出初报总分，否则整次退回。"""

    model_config = ConfigDict(extra="forbid")

    teacher_id: TeacherId
    subs: Annotated[dict[QuestionId, NonNegScore], Field(min_length=1)]


class ArbitrationIn(BaseModel):
    """第三位老师对某小题的裁定分。清单内题目须带本人领单 claim_id。"""

    model_config = ConfigDict(extra="forbid")

    teacher_id: TeacherId
    question_id: QuestionId
    score: NonNegScore
    claim_id: Annotated[StrictInt, Field(ge=1)] | None = None  # 清单内题目须凭本人领单


# ------------------------------------------------------------ 领题


class ClaimItemIn(BaseModel):
    """清单项：卷号 + 题号。只收已确认超差（必超阈值）且未裁定的题。"""

    model_config = ConfigDict(extra="forbid")

    paper_id: PaperId
    question_id: QuestionId


class ClaimTeacherIn(BaseModel):
    """支援老师登记：能裁的题号 + 本轮额度（至少 1 题）。"""

    model_config = ConfigDict(extra="forbid")

    teacher_id: TeacherId
    question_ids: Annotated[list[QuestionId], Field(min_length=1)]
    quota: Annotated[StrictInt, Field(ge=1)]

    @field_validator("question_ids")
    @classmethod
    def unique_question_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("能裁题号重复")
        return value


class ClaimListIn(BaseModel):
    """组长登记领题清单：按优先顺序至多 30 项 + 支援老师能裁题号与本轮额度。

    整批原子登记：任一项不合格则整批退回，一项都不落库。
    """

    model_config = ConfigDict(extra="forbid")

    items: Annotated[list[ClaimItemIn], Field(min_length=1, max_length=30)]
    teachers: Annotated[list[ClaimTeacherIn], Field(min_length=1)]

    @field_validator("items")
    @classmethod
    def unique_items(cls, value: list[ClaimItemIn]) -> list[ClaimItemIn]:
        keys = [(i.paper_id, i.question_id) for i in value]
        if len(keys) != len(set(keys)):
            raise ValueError("清单内卷号+题号重复")
        return value

    @field_validator("teachers")
    @classmethod
    def unique_teachers(cls, value: list[ClaimTeacherIn]) -> list[ClaimTeacherIn]:
        ids = [t.teacher_id for t in value]
        if len(ids) != len(set(ids)):
            raise ValueError("支援老师重复登记")
        return value


class ClaimIn(BaseModel):
    """领题：只报老师号，按清单顺序发第一道能领且领后仍达可派上限的题。"""

    model_config = ConfigDict(extra="forbid")

    teacher_id: TeacherId
