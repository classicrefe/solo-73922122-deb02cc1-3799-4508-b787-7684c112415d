"""SQLAlchemy 表结构：考试配置、小题满分、匿名卷、双评初报、小题分、裁定。"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, UniqueConstraint

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ExamConfig(Base):
    """考试配置（单行，id 固定为 1）：统一分差阈值。"""

    __tablename__ = "exam_config"

    id = Column(Integer, primary_key=True)  # 恒为 1
    threshold = Column(Integer, nullable=False)


class Question(Base):
    """各小题满分。全卷满分 = 各小题满分之和，要求 <= 100。"""

    __tablename__ = "question"

    question_id = Column(String(50), primary_key=True)
    max_score = Column(Integer, nullable=False)
    position = Column(Integer, nullable=False)  # 展示顺序


class Paper(Base):
    """匿名卷（按卷号标识）。"""

    __tablename__ = "paper"

    paper_id = Column(String(64), primary_key=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class Report(Base):
    """一位老师的初报：总分。每卷恰有两个评卷槽位 A / B。"""

    __tablename__ = "report"

    paper_id = Column(String(64), ForeignKey("paper.paper_id"), primary_key=True)
    slot = Column(String(1), primary_key=True)  # "A" 或 "B"
    teacher_id = Column(String(64), nullable=False)
    total = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (UniqueConstraint("paper_id", "teacher_id", name="uq_report_teacher"),)


class SubScore(Base):
    """某老师在某小题上已填的分值（初报或补分写入，只增不改）。"""

    __tablename__ = "sub_score"

    paper_id = Column(String(64), ForeignKey("paper.paper_id"), primary_key=True)
    slot = Column(String(1), primary_key=True)  # "A" 或 "B"
    question_id = Column(String(50), ForeignKey("question.question_id"), primary_key=True)
    score = Column(Integer, nullable=False)


class Arbitration(Base):
    """第三位老师对某小题的裁定分。每卷每题至多一条，收到后不可更改。"""

    __tablename__ = "arbitration"

    paper_id = Column(String(64), ForeignKey("paper.paper_id"), primary_key=True)
    question_id = Column(String(50), ForeignKey("question.question_id"), primary_key=True)
    teacher_id = Column(String(64), nullable=False)
    score = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class ClaimItem(Base):
    """领题清单项：组长按优先顺序登记（position 越小越优先），每卷每题至多一项。"""

    __tablename__ = "claim_item"

    id = Column(Integer, primary_key=True, autoincrement=True)
    position = Column(Integer, nullable=False)  # 优先顺序（0 起）
    paper_id = Column(String(64), ForeignKey("paper.paper_id"), nullable=False)
    question_id = Column(String(50), ForeignKey("question.question_id"), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("paper_id", "question_id", name="uq_claim_item_paper_question"),
    )


class ClaimTeacher(Base):
    """支援老师登记：本轮额度（成功领单即占，裁完仍计入，不退还）。"""

    __tablename__ = "claim_teacher"

    teacher_id = Column(String(64), primary_key=True)
    quota = Column(Integer, nullable=False)


class ClaimTeacherCapability(Base):
    """支援老师能裁的小题号。"""

    __tablename__ = "claim_teacher_capability"

    teacher_id = Column(String(64), ForeignKey("claim_teacher.teacher_id"), primary_key=True)
    question_id = Column(String(50), ForeignKey("question.question_id"), primary_key=True)


class ClaimOrder(Base):
    """领单：成功领题即占额度。item_id 唯一 —— 同一卷题只发一单。"""

    __tablename__ = "claim_order"

    id = Column(Integer, primary_key=True, autoincrement=True)
    item_id = Column(Integer, ForeignKey("claim_item.id"), unique=True, nullable=False)
    teacher_id = Column(String(64), ForeignKey("claim_teacher.teacher_id"), nullable=False)
    status = Column(String(10), nullable=False, default="active")  # active=已领未裁 / used=已凭单裁定
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
