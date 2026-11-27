"""双评复核 API。

流程：设配置 -> 两位老师初报（总分 + 可填的小题分）-> 复核查看分歧
-> 必超阈值的小题交第三位老师裁定 -> 补分（只填缺项，须凑得出原总分）
-> 细分和所需裁定齐全后出总分（超差项用裁定分，其余取双评均分）。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Path, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from . import logic, models, schemas
from .db import Base, engine, get_db

MAX_TOTAL_SCORE = 100  # 全卷满分至多 100


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(
    title="双评复核 API",
    version="1.0.0",
    description=(
        "两位老师背对背评同一匿名卷：先记总分也能查分歧。"
        "逐小题按所有合法补法判断分差——必超阈值的交第三位老师裁定，"
        "必不超过的免复核，其余提示补分；细分和所需裁定齐全后出总分。"
    ),
    lifespan=lifespan,
)

PaperIdPath = Path(min_length=1, max_length=64, description="匿名卷号")


# ---------------------------------------------------------------- 工具

def require_config(db: Session) -> tuple[int, list[models.Question]]:
    """取考试配置（阈值 + 按序小题列表），未设置则 409。"""
    cfg = db.get(models.ExamConfig, 1)
    if cfg is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "尚未设置考试配置，请先 PUT /config")
    questions = db.query(models.Question).order_by(models.Question.position).all()
    return cfg.threshold, questions


def get_paper_or_404(db: Session, paper_id: str) -> models.Paper:
    paper = db.get(models.Paper, paper_id)
    if paper is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"卷号 {paper_id} 不存在")
    return paper


def validate_subs(subs: dict[str, int], qmap: dict[str, models.Question]) -> None:
    """校验小题分本身合法（题号存在、不超满分），不合法整次退回。"""
    for qid, value in subs.items():
        question = qmap.get(qid)
        if question is None:
            raise HTTPException(
                422, f"未知小题号 {qid}，整次退回"
            )
        if value > question.max_score:
            raise HTTPException(
                422,
                f"小题 {qid} 分值 {value} 超过满分 {question.max_score}，整次退回",
            )


def get_reports(db: Session, paper_id: str) -> list[models.Report]:
    return (
        db.query(models.Report)
        .filter_by(paper_id=paper_id)
        .order_by(models.Report.slot)
        .all()
    )


def get_filled(db: Session, paper_id: str) -> dict[str, dict[str, int]]:
    """各槽位已填小题分：{"A": {qid: score}, "B": {...}}。"""
    filled: dict[str, dict[str, int]] = {"A": {}, "B": {}}
    for row in db.query(models.SubScore).filter_by(paper_id=paper_id).all():
        filled[row.slot][row.question_id] = row.score
    return filled


def get_arbitrations(db: Session, paper_id: str) -> dict[str, models.Arbitration]:
    rows = db.query(models.Arbitration).filter_by(paper_id=paper_id).all()
    return {row.question_id: row for row in rows}


def resolve_current(
    db: Session, paper_id: str
) -> tuple[list[models.Report], dict, list[models.Question], int]:
    """汇总当前复核状态；要求配置已设且两位老师均已初报。"""
    threshold, questions = require_config(db)
    reports = get_reports(db, paper_id)
    if len(reports) < 2:
        raise HTTPException(status.HTTP_409_CONFLICT, "两位老师尚未全部初报，无法复核")
    filled = get_filled(db, paper_id)
    arbitrations = get_arbitrations(db, paper_id)
    report_a, report_b = reports[0], reports[1]
    result = logic.resolve_paper(
        questions=[logic.QuestionSpec(q.question_id, q.max_score) for q in questions],
        threshold=threshold,
        filled_a=filled["A"],
        total_a=report_a.total,
        filled_b=filled["B"],
        total_b=report_b.total,
        arbitrations={qid: arb.score for qid, arb in arbitrations.items()},
    )
    return reports, {"filled": filled, "arbitrations": arbitrations, "result": result}, questions, threshold


# ---------------------------------------------------------------- 根与配置

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.put("/config", summary="设置考试配置（小题满分 + 统一分差阈值）")
def put_config(body: schemas.ConfigIn, db: Session = Depends(get_db)):
    total_max = sum(q.max_score for q in body.questions)
    if total_max > MAX_TOTAL_SCORE:
        raise HTTPException(
            422,
            f"全卷满分至多 {MAX_TOTAL_SCORE}，当前合计 {total_max}",
        )
    if db.query(models.Paper).count() > 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "已有答卷数据，禁止修改考试配置")
    db.query(models.Question).delete()
    cfg = db.get(models.ExamConfig, 1)
    if cfg is None:
        db.add(models.ExamConfig(id=1, threshold=body.threshold))
    else:
        cfg.threshold = body.threshold
    for position, q in enumerate(body.questions):
        db.add(models.Question(question_id=q.question_id, max_score=q.max_score, position=position))
    db.commit()
    return get_config(db)


@app.get("/config", summary="查看考试配置")
def get_config(db: Session = Depends(get_db)):
    threshold, questions = require_config(db)
    return {
        "threshold": threshold,
        "total_max_score": sum(q.max_score for q in questions),
        "questions": [
            {"question_id": q.question_id, "max_score": q.max_score} for q in questions
        ],
    }


# ---------------------------------------------------------------- 初报与补分

@app.post(
    "/papers/{paper_id}/reports",
    status_code=status.HTTP_201_CREATED,
    summary="老师初报：总分 + 可选小题分（须凑得出总分，否则整次退回）",
)
def submit_report(
    body: schemas.ReportIn,
    db: Session = Depends(get_db),
    paper_id: str = PaperIdPath,
):
    _, questions = require_config(db)
    qmap = {q.question_id: q for q in questions}
    validate_subs(body.subs, qmap)
    specs = [logic.QuestionSpec(q.question_id, q.max_score) for q in questions]
    if not logic.is_consistent(specs, body.total, body.subs):
        raise HTTPException(
            422,
            "已填小题分与总分凑不拢（剩余总分无法由未填小题凑出），整次退回",
        )
    paper = db.get(models.Paper, paper_id)
    if paper is None:
        paper = models.Paper(paper_id=paper_id)
        db.add(paper)
    reports = get_reports(db, paper_id)
    if any(r.teacher_id == body.teacher_id for r in reports):
        raise HTTPException(status.HTTP_409_CONFLICT, "该老师已提交初报，请改用补分接口")
    if len(reports) >= 2:
        raise HTTPException(status.HTTP_409_CONFLICT, "该卷已有两位评卷老师，无法再添加")
    slot = "A" if not reports else ("B" if reports[0].slot == "A" else "A")
    db.add(
        models.Report(paper_id=paper_id, slot=slot, teacher_id=body.teacher_id, total=body.total)
    )
    for qid, value in body.subs.items():
        db.add(models.SubScore(paper_id=paper_id, slot=slot, question_id=qid, score=value))
    db.commit()
    return {
        "paper_id": paper_id,
        "slot": slot,
        "teacher_id": body.teacher_id,
        "total": body.total,
        "subs": body.subs,
    }


@app.post(
    "/papers/{paper_id}/supplements",
    status_code=status.HTTP_201_CREATED,
    summary="补分：只填缺项，补后仍须凑得出初报总分，否则整次退回",
)
def submit_supplement(
    body: schemas.SupplementIn,
    db: Session = Depends(get_db),
    paper_id: str = PaperIdPath,
):
    _, questions = require_config(db)
    qmap = {q.question_id: q for q in questions}
    get_paper_or_404(db, paper_id)
    report = (
        db.query(models.Report)
        .filter_by(paper_id=paper_id, teacher_id=body.teacher_id)
        .one_or_none()
    )
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "该老师尚未对本卷初报，无法补分")
    validate_subs(body.subs, qmap)
    filled = get_filled(db, paper_id)[report.slot]
    overlap = sorted(set(body.subs) & set(filled))
    if overlap:
        raise HTTPException(
            422,
            f"补分只填缺项，小题 {overlap} 已填过分，整次退回",
        )
    merged = {**filled, **body.subs}
    specs = [logic.QuestionSpec(q.question_id, q.max_score) for q in questions]
    if not logic.is_consistent(specs, report.total, merged):
        raise HTTPException(
            422,
            "补分后与初报总分凑不拢（剩余总分无法由未填小题凑出），整次退回",
        )
    for qid, value in body.subs.items():
        db.add(
            models.SubScore(
                paper_id=paper_id, slot=report.slot, question_id=qid, score=value
            )
        )
    db.commit()
    return {
        "paper_id": paper_id,
        "slot": report.slot,
        "teacher_id": body.teacher_id,
        "added": body.subs,
        "filled": merged,
        "total": report.total,
    }


# ---------------------------------------------------------------- 复核与裁定

@app.get("/papers/{paper_id}/review", summary="复核状态：逐小题分类（裁定/免复核/提示补分）")
def review_paper(db: Session = Depends(get_db), paper_id: str = PaperIdPath):
    get_paper_or_404(db, paper_id)
    reports, state, questions, threshold = resolve_current(db, paper_id)
    filled = state["filled"]
    arbitrations = state["arbitrations"]
    result = state["result"]

    action_by_status = {
        logic.NEEDS_ARBITRATION: "所有合法补法下分差必超阈值，需第三位老师裁定",
        logic.EXEMPT: "所有合法补法下分差必不超阈值，免复核",
        logic.UNDETERMINED: "分差取决于未填小题，提示补分",
    }
    items = []
    pending = []
    for item in result["questions"]:
        qid = item["question_id"]
        arb = arbitrations.get(qid)
        entry = {
            "question_id": qid,
            "max_score": item["max_score"],
            "teacher_a": {
                "score": filled["A"].get(qid),
                "possible": list(item["interval_a"]),
            },
            "teacher_b": {
                "score": filled["B"].get(qid),
                "possible": list(item["interval_b"]),
            },
            "min_possible_diff": item["min_diff"],
            "max_possible_diff": item["max_diff"],
        }
        if arb is not None:
            entry["status"] = "arbitrated"
            entry["action"] = "已收裁定，补分后照用"
            entry["arbitration"] = {"teacher_id": arb.teacher_id, "score": arb.score}
        else:
            entry["status"] = item["status"]
            entry["action"] = action_by_status[item["status"]]
            entry["arbitration"] = None
        if item["needed"] == "arbitration":
            pending.append(f"{qid}：需第三位老师裁定")
        elif item["needed"] == "supplement":
            missing = [
                name
                for name, slot in (("A", "A"), ("B", "B"))
                if qid not in filled[slot]
            ]
            pending.append(f"{qid}：提示补分（老师 {', '.join(missing)} 未填该题）")
        items.append(entry)

    return {
        "paper_id": paper_id,
        "threshold": threshold,
        "reports": {
            r.slot: {
                "teacher_id": r.teacher_id,
                "total": r.total,
                "filled": filled[r.slot],
                "missing": [q.question_id for q in questions if q.question_id not in filled[r.slot]],
            }
            for r in reports
        },
        "questions": items,
        "ready_for_final": result["ready"],
        "pending": pending,
    }


@app.post(
    "/papers/{paper_id}/arbitrations",
    status_code=status.HTTP_201_CREATED,
    summary="第三位老师提交裁定（仅限当前必超阈值的小题）",
)
def submit_arbitration(
    body: schemas.ArbitrationIn,
    db: Session = Depends(get_db),
    paper_id: str = PaperIdPath,
):
    _, questions = require_config(db)
    qmap = {q.question_id: q for q in questions}
    question = qmap.get(body.question_id)
    if question is None:
        raise HTTPException(
            422, f"未知小题号 {body.question_id}"
        )
    if body.score > question.max_score:
        raise HTTPException(
            422,
            f"裁定分 {body.score} 超过小题 {body.question_id} 满分 {question.max_score}",
        )
    get_paper_or_404(db, paper_id)
    reports, state, _, _ = resolve_current(db, paper_id)
    graders = {r.teacher_id for r in reports}
    if body.teacher_id in graders:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "裁定须由第三位老师（非两位评卷老师）提交")
    if body.question_id in state["arbitrations"]:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "该小题已有裁定，补分后照用，不可更改"
        )
    item = next(i for i in state["result"]["questions"] if i["question_id"] == body.question_id)
    if item["status"] != logic.NEEDS_ARBITRATION:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"小题 {body.question_id} 当前状态为 {item['status']}，不需要裁定",
        )
    arb = models.Arbitration(
        paper_id=paper_id,
        question_id=body.question_id,
        teacher_id=body.teacher_id,
        score=body.score,
    )
    db.add(arb)
    db.commit()
    return {
        "paper_id": paper_id,
        "question_id": body.question_id,
        "teacher_id": body.teacher_id,
        "score": body.score,
    }


# ---------------------------------------------------------------- 出总分与查询

@app.get("/papers/{paper_id}/final", summary="出总分（细分和所需裁定齐全后）")
def final_score(db: Session = Depends(get_db), paper_id: str = PaperIdPath):
    get_paper_or_404(db, paper_id)
    _, state, questions, threshold = resolve_current(db, paper_id)
    result = state["result"]
    if not result["ready"]:
        missing = [
            {"question_id": item["question_id"], "needs": item["needed"]}
            for item in result["questions"]
            if not item["resolved"]
        ]
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"message": "细分或所需裁定未齐全，暂不能出总分", "missing": missing},
        )
    breakdown = []
    for item in result["questions"]:
        entry = {
            "question_id": item["question_id"],
            "source": item["source"],  # arbitration=超差项用裁定分, average=双评均分
            "score": logic.to_number(item["final_score"]),
        }
        if item["source"] == "average":
            entry["teacher_a"] = item["interval_a"][0]
            entry["teacher_b"] = item["interval_b"][0]
            entry["diff"] = abs(item["interval_a"][0] - item["interval_b"][0])
        else:
            entry["arbitration"] = item["arbitration"]
        breakdown.append(entry)
    return {
        "paper_id": paper_id,
        "threshold": threshold,
        "total": logic.to_number(result["total"]),
        "max_total": sum(q.max_score for q in questions),
        "breakdown": breakdown,
    }


@app.get("/papers/{paper_id}", summary="查看卷面原始数据（初报、小题分、裁定）")
def get_paper(db: Session = Depends(get_db), paper_id: str = PaperIdPath):
    paper = get_paper_or_404(db, paper_id)
    filled = get_filled(db, paper_id)
    reports = get_reports(db, paper_id)
    arbitrations = get_arbitrations(db, paper_id)
    return {
        "paper_id": paper.paper_id,
        "created_at": paper.created_at.isoformat(),
        "reports": [
            {
                "slot": r.slot,
                "teacher_id": r.teacher_id,
                "total": r.total,
                "subs": filled[r.slot],
            }
            for r in reports
        ],
        "arbitrations": [
            {"question_id": qid, "teacher_id": a.teacher_id, "score": a.score}
            for qid, a in sorted(arbitrations.items())
        ],
    }


@app.get("/papers", summary="列出所有匿名卷")
def list_papers(db: Session = Depends(get_db)):
    papers = db.query(models.Paper).order_by(models.Paper.created_at).all()
    return [
        {
            "paper_id": p.paper_id,
            "created_at": p.created_at.isoformat(),
            "report_count": db.query(models.Report).filter_by(paper_id=p.paper_id).count(),
        }
        for p in papers
    ]
