"""端到端 API 测试：配置 -> 初报 -> 复核 -> 裁定 -> 补分 -> 出总分，以及各类退回。"""

import os

os.environ["DATABASE_URL"] = "sqlite://"  # 应用自身引擎用内存库，避免落盘

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app

CONFIG = {
    "threshold": 5,
    "questions": [
        {"question_id": "Q1", "max_score": 50},
        {"question_id": "Q2", "max_score": 30},
        {"question_id": "Q3", "max_score": 20},
    ],
}


@pytest.fixture()
def client():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def setup_config(client):
    resp = client.put("/config", json=CONFIG)
    assert resp.status_code == 200, resp.text
    return resp


def report(client, paper, teacher, total, subs=None):
    return client.post(
        f"/papers/{paper}/reports",
        json={"teacher_id": teacher, "total": total, "subs": subs or {}},
    )


def supplement(client, paper, teacher, subs):
    return client.post(
        f"/papers/{paper}/supplements", json={"teacher_id": teacher, "subs": subs}
    )


def demo_paper(client, paper="P001"):
    """/docs 演示同款数据：Q1 必超阈值，Q2/Q3 提示补分。"""
    setup_config(client)
    assert report(client, paper, "teacher-A", 70, {"Q1": 40}).status_code == 201
    assert report(client, paper, "teacher-B", 60, {"Q1": 30}).status_code == 201
    return paper


# ------------------------------------------------------------ 配置

def test_config_ok(client):
    body = setup_config(client).json()
    assert body["threshold"] == 5
    assert body["total_max_score"] == 100
    assert [q["question_id"] for q in body["questions"]] == ["Q1", "Q2", "Q3"]


def test_config_total_over_100_rejected(client):
    bad = {
        "threshold": 5,
        "questions": [
            {"question_id": "Q1", "max_score": 60},
            {"question_id": "Q2", "max_score": 50},
        ],
    }
    resp = client.put("/config", json=bad)
    assert resp.status_code == 422
    assert "至多" in resp.json()["detail"]


def test_config_locked_after_papers_exist(client):
    demo_paper(client)
    assert client.put("/config", json=CONFIG).status_code == 409


def test_report_requires_config(client):
    resp = report(client, "PX", "t1", 10)
    assert resp.status_code == 409


# ------------------------------------------------------------ 初报校验

def test_report_subs_must_match_total(client):
    setup_config(client)
    # 已填之和 80 > 总分 70 -> 整次退回
    resp = report(client, "P1", "t1", 70, {"Q1": 50, "Q2": 30})
    assert resp.status_code == 422
    assert "整次退回" in resp.json()["detail"]
    # 剩余 55 超过未填题 Q2+Q3 满分 50 -> 整次退回
    assert report(client, "P1", "t1", 95, {"Q1": 40}).status_code == 422
    # 恰好能凑出：剩余 50 = Q2+Q3 满分
    assert report(client, "P1", "t1", 90, {"Q1": 40}).status_code == 201


def test_report_score_bounds_and_types(client):
    setup_config(client)
    assert report(client, "P1", "t1", 70, {"Q1": 51}).status_code == 422  # 超小题满分
    assert report(client, "P1", "t1", 70, {"Q9": 1}).status_code == 422  # 未知题号
    assert report(client, "P1", "t1", -1).status_code == 422  # 负总分
    assert report(client, "P1", "t1", 70, {"Q1": -1}).status_code == 422  # 负小题分
    assert report(client, "P1", "t1", 70.5).status_code == 422  # 非整数总分
    assert report(client, "P1", "t1", 70, {"Q1": 1.5}).status_code == 422  # 非整数小题分


def test_report_slots_and_third_teacher(client):
    demo_paper(client)
    assert report(client, "P001", "teacher-A", 70).status_code == 409  # 重复初报
    resp = report(client, "P001", "teacher-C", 65)  # 第三位评卷老师被拒
    assert resp.status_code == 409


# ------------------------------------------------------------ 复核分类

def test_review_classification(client):
    demo_paper(client)
    body = client.get("/papers/P001/review").json()
    assert body["ready_for_final"] is False
    by_q = {q["question_id"]: q for q in body["questions"]}
    # Q1：双方已填，分差 10 > 阈值 5 -> 必超阈值
    assert by_q["Q1"]["status"] == "needs_arbitration"
    assert by_q["Q1"]["min_possible_diff"] == 10
    # Q2/Q3：合法补法下分差可 0 可 20 -> 提示补分
    assert by_q["Q2"]["status"] == "undetermined"
    assert by_q["Q2"]["teacher_a"]["possible"] == [10, 30]
    assert by_q["Q3"]["status"] == "undetermined"
    assert any("Q1" in p and "裁定" in p for p in body["pending"])
    assert any("Q2" in p and "补分" in p for p in body["pending"])


def test_review_exempt_when_diff_never_exceeds(client):
    setup_config(client)
    # 双方总分相同且 Q1 相同：Q2/Q3 区间完全一致，最大分差 20 > 5 仍提示补分；
    # 把阈值调大场景放在 test_final_all_exempt，这里验证已填题免复核。
    assert report(client, "P2", "t1", 70, {"Q1": 40}).status_code == 201
    assert report(client, "P2", "t2", 70, {"Q1": 38}).status_code == 201
    by_q = {q["question_id"]: q for q in client.get("/papers/P2/review").json()["questions"]}
    assert by_q["Q1"]["status"] == "exempt"  # 分差 2 <= 5，免复核


# ------------------------------------------------------------ 裁定

def test_arbitration_rules(client):
    demo_paper(client)
    # 评卷老师不能裁定
    resp = client.post(
        "/papers/P001/arbitrations",
        json={"teacher_id": "teacher-A", "question_id": "Q1", "score": 35},
    )
    assert resp.status_code == 403
    # 未超阈值的小题不能裁定
    resp = client.post(
        "/papers/P001/arbitrations",
        json={"teacher_id": "teacher-C", "question_id": "Q2", "score": 20},
    )
    assert resp.status_code == 409
    # 裁定分超小题满分
    resp = client.post(
        "/papers/P001/arbitrations",
        json={"teacher_id": "teacher-C", "question_id": "Q1", "score": 51},
    )
    assert resp.status_code == 422
    # 正常裁定
    resp = client.post(
        "/papers/P001/arbitrations",
        json={"teacher_id": "teacher-C", "question_id": "Q1", "score": 35},
    )
    assert resp.status_code == 201
    # 重复裁定被拒
    assert (
        client.post(
            "/papers/P001/arbitrations",
            json={"teacher_id": "teacher-D", "question_id": "Q1", "score": 36},
        ).status_code
        == 409
    )


# ------------------------------------------------------------ 补分

def test_supplement_only_fills_missing(client):
    demo_paper(client)
    resp = supplement(client, "P001", "teacher-A", {"Q1": 41})
    assert resp.status_code == 422  # Q1 已填，补分只填缺项
    assert "整次退回" in resp.json()["detail"]


def test_supplement_must_still_match_total(client):
    demo_paper(client)
    # 补 Q2=5 后剩余 25 超过 Q3 满分 20 -> 整次退回，且不落库
    resp = supplement(client, "P001", "teacher-A", {"Q2": 5})
    assert resp.status_code == 422
    paper = client.get("/papers/P001").json()
    subs_a = next(r["subs"] for r in paper["reports"] if r["slot"] == "A")
    assert subs_a == {"Q1": 40}  # 整次退回：非法补分一项都没写入


def test_supplement_unknown_teacher(client):
    demo_paper(client)
    assert supplement(client, "P001", "nobody", {"Q2": 10}).status_code == 404


# ------------------------------------------------------------ 先裁定再补分 -> 出总分

def test_full_flow_arbitrate_then_supplement(client):
    demo_paper(client)
    # 未齐全时不能出总分
    resp = client.get("/papers/P001/final")
    assert resp.status_code == 409
    missing = resp.json()["detail"]["missing"]
    assert {"question_id": "Q1", "needs": "arbitration"} in missing
    assert {"question_id": "Q2", "needs": "supplement"} in missing

    # 先裁定 Q1
    assert (
        client.post(
            "/papers/P001/arbitrations",
            json={"teacher_id": "teacher-C", "question_id": "Q1", "score": 35},
        ).status_code
        == 201
    )
    # 再补分（补后各自凑回原总分 70 / 60）
    assert supplement(client, "P001", "teacher-A", {"Q2": 18, "Q3": 12}).status_code == 201
    assert supplement(client, "P001", "teacher-B", {"Q2": 17, "Q3": 13}).status_code == 201

    # 复核：Q1 显示已裁定（补分后照用）
    by_q = {q["question_id"]: q for q in client.get("/papers/P001/review").json()["questions"]}
    assert by_q["Q1"]["status"] == "arbitrated"
    assert by_q["Q2"]["status"] == "exempt"

    # 出总分：Q1 用裁定分 35，Q2/Q3 取均分 17.5 / 12.5
    body = client.get("/papers/P001/final").json()
    assert body["total"] == 65
    by_q = {q["question_id"]: q for q in body["breakdown"]}
    assert by_q["Q1"] == {"question_id": "Q1", "source": "arbitration", "score": 35, "arbitration": 35}
    assert by_q["Q2"]["source"] == "average" and by_q["Q2"]["score"] == 17.5
    assert by_q["Q3"]["score"] == 12.5


def test_arbitration_survives_later_supplement(client):
    """裁定先收，补分后照用：补分不得推翻已收裁定。"""
    demo_paper(client)
    assert (
        client.post(
            "/papers/P001/arbitrations",
            json={"teacher_id": "teacher-C", "question_id": "Q1", "score": 35},
        ).status_code
        == 201
    )
    assert supplement(client, "P001", "teacher-A", {"Q2": 18, "Q3": 12}).status_code == 201
    assert supplement(client, "P001", "teacher-B", {"Q2": 17, "Q3": 13}).status_code == 201
    body = client.get("/papers/P001/final").json()
    q1 = next(q for q in body["breakdown"] if q["question_id"] == "Q1")
    assert q1["source"] == "arbitration" and q1["score"] == 35


def test_final_all_exempt_uses_plain_average(client):
    """全部免复核时，总分 = 两总分均分（此处 70）。"""
    setup_config(client)
    assert report(client, "P3", "t1", 70, {"Q1": 40, "Q2": 18, "Q3": 12}).status_code == 201
    assert report(client, "P3", "t2", 70, {"Q1": 38, "Q2": 19, "Q3": 13}).status_code == 201
    body = client.get("/papers/P3/final").json()
    assert body["total"] == 70
    assert all(q["source"] == "average" for q in body["breakdown"])


def test_forced_values_count_as_determined(client):
    """未填但被总分约束唯一确定的小题视为已确定，可直接出总分。"""
    setup_config(client)
    # A：Q1=50，剩余 20 只能全给 Q3？不，Q2+Q3=50，剩 20 不唯一。
    # 构造唯一确定：A 总分 100 -> 所有小题必为满分。
    assert report(client, "P4", "t1", 100, {"Q1": 50, "Q2": 30}).status_code == 201
    assert report(client, "P4", "t2", 100, {"Q1": 50, "Q2": 30, "Q3": 20}).status_code == 201
    # A 的 Q3 未填但被唯一确定为 20，无需补分即可出总分
    body = client.get("/papers/P4/final").json()
    assert body["total"] == 100


# ------------------------------------------------------------ 文档与杂项

def test_docs_and_openapi_available(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 307


def test_paper_listing_and_detail(client):
    demo_paper(client)
    papers = client.get("/papers").json()
    assert papers[0]["paper_id"] == "P001" and papers[0]["report_count"] == 2
    detail = client.get("/papers/P001").json()
    assert {r["slot"] for r in detail["reports"]} == {"A", "B"}
    assert client.get("/papers/NOPE").status_code == 404
