"""领题 API 端到端测试：登记清单 -> 领题 -> 凭单裁定，以及各类退回与持久化。"""

import os

os.environ["DATABASE_URL"] = "sqlite://"  # 应用自身引擎用内存库，避免落盘

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import logic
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


def report(client, paper, teacher, total, subs=None):
    return client.post(
        f"/papers/{paper}/reports",
        json={"teacher_id": teacher, "total": total, "subs": subs or {}},
    )


def setup_papers(client):
    """三份卷：P001/Q1、P002/Q2、P003/Q1 均已确认超差（分差 10 > 阈值 5）。"""
    assert client.put("/config", json=CONFIG).status_code == 200
    assert report(client, "P001", "teacher-A", 70, {"Q1": 40}).status_code == 201
    assert report(client, "P001", "teacher-B", 60, {"Q1": 30}).status_code == 201
    assert report(client, "P002", "teacher-A", 65, {"Q2": 25}).status_code == 201
    assert report(client, "P002", "teacher-B", 55, {"Q2": 15}).status_code == 201
    assert report(client, "P003", "teacher-A", 70, {"Q1": 40}).status_code == 201
    assert report(client, "P003", "teacher-B", 60, {"Q1": 30}).status_code == 201


def claim_list_body(**overrides):
    body = {
        "items": [
            {"paper_id": "P001", "question_id": "Q1"},
            {"paper_id": "P002", "question_id": "Q2"},
        ],
        "teachers": [
            {"teacher_id": "teacher-C", "question_ids": ["Q1", "Q2"], "quota": 1},
            {"teacher_id": "teacher-D", "question_ids": ["Q1", "Q2"], "quota": 1},
        ],
    }
    body.update(overrides)
    return body


def register(client, **overrides):
    return client.put("/claim-list", json=claim_list_body(**overrides))


def claim(client, teacher):
    return client.post("/claims", json={"teacher_id": teacher})


def arbitrate(client, paper, teacher, question, score, claim_id=None):
    body = {"teacher_id": teacher, "question_id": question, "score": score}
    if claim_id is not None:
        body["claim_id"] = claim_id
    return client.post(f"/papers/{paper}/arbitrations", json=body)


# ------------------------------------------------------------ 纯函数：匹配与选题

def test_max_matching_size():
    adj = {"i1": {"t1", "t2"}, "i2": {"t2"}}
    assert logic.max_matching_size(adj, {"t1": 1, "t2": 1}) == 2
    assert logic.max_matching_size(adj, {"t1": 1}) == 1  # t2 无额度 -> i2 派不出
    assert logic.max_matching_size({"a": {"t"}, "b": {"t"}, "c": {"t"}}, {"t": 2}) == 2
    assert logic.max_matching_size({}, {"t": 5}) == 0
    assert logic.max_matching_size({"a": set()}, {"t": 5}) == 0


def test_choose_claim_item_order_and_quota():
    items = [("i1", {"t1"}), ("i2", {"t1"})]
    # 额度为 0 -> 领不到，上限 0
    chosen, limit = logic.choose_claim_item(items, {"t1": 0}, "t1")
    assert (chosen, limit) == (None, 0)
    # 按清单顺序发第一道
    chosen, limit = logic.choose_claim_item(items, {"t1": 2}, "t1")
    assert (chosen, limit) == ("i1", 2)
    # 不在可领集合里 -> 领不到
    chosen, _ = logic.choose_claim_item(items, {"t1": 2}, "t9")
    assert chosen is None


def test_choose_claim_item_no_regret():
    """i1 两人都能领、i2 只有 t2 能领：t2 领 i1 会把上限从 2 压到 1，应跳过发 i2。"""
    items = [("i1", {"t1", "t2"}), ("i2", {"t2"})]
    remaining = {"t1": 1, "t2": 1}
    chosen, limit = logic.choose_claim_item(items, remaining, "t2")
    assert (chosen, limit) == ("i2", 2)
    # t1 只能领 i1
    chosen, _ = logic.choose_claim_item(items, remaining, "t1")
    assert chosen == "i1"


# ------------------------------------------------------------ 登记清单

def test_register_claim_list_ok(client):
    setup_papers(client)
    body = register(client).json()
    assert [i["paper_id"] for i in body["items"]] == ["P001", "P002"]
    assert all(i["status"] == "pending" for i in body["items"])
    by_t = {t["teacher_id"]: t for t in body["teachers"]}
    assert by_t["teacher-C"]["remaining"] == 1 and by_t["teacher-C"]["used"] == 0
    assert body["pending_count"] == 2
    assert body["max_dispatchable"] == 2  # 两题两人各 1 额度，最多还能派 2 题


def test_register_requires_config(client):
    assert register(client).status_code == 409


def test_register_item_validation(client):
    setup_papers(client)
    # 卷号不存在
    resp = register(client, items=[{"paper_id": "NOPE", "question_id": "Q1"}])
    assert resp.status_code == 422 and "整批退回" in resp.json()["detail"]
    # 未知小题号
    assert register(client, items=[{"paper_id": "P001", "question_id": "Q9"}]).status_code == 422
    # 未确认超差（P001/Q2 当前为提示补分）
    resp = register(client, items=[{"paper_id": "P001", "question_id": "Q2"}])
    assert resp.status_code == 422 and "未确认超差" in resp.json()["detail"]
    # 已收裁定的不收
    assert arbitrate(client, "P003", "teacher-E", "Q1", 35).status_code == 201
    resp = register(client, items=[{"paper_id": "P003", "question_id": "Q1"}])
    assert resp.status_code == 409 and "已收裁定" in resp.json()["detail"]
    # 两位老师未全部初报，无法确认超差
    assert report(client, "P009", "teacher-A", 70, {"Q1": 40}).status_code == 201
    assert register(client, items=[{"paper_id": "P009", "question_id": "Q1"}]).status_code == 409
    # 整批退回：以上失败都没有落库
    assert client.get("/claim-list").json()["items"] == []


def test_register_batch_shape_validation(client):
    setup_papers(client)
    # 清单内重复卷题
    dup = [{"paper_id": "P001", "question_id": "Q1"}] * 2
    assert register(client, items=dup).status_code == 422
    # 超过 30 项
    many = [
        {"paper_id": f"P{i:03d}", "question_id": q}
        for i in range(11)
        for q in ("Q1", "Q2", "Q3")
    ]
    assert len(many) == 33
    assert register(client, items=many).status_code == 422
    # 支援老师重复登记 / 额度为 0 / 能裁题号为空
    teachers = [
        {"teacher_id": "teacher-C", "question_ids": ["Q1"], "quota": 1},
        {"teacher_id": "teacher-C", "question_ids": ["Q2"], "quota": 1},
    ]
    assert register(client, teachers=teachers).status_code == 422
    bad = [{"teacher_id": "teacher-C", "question_ids": ["Q1"], "quota": 0}]
    assert register(client, teachers=bad).status_code == 422
    empty = [{"teacher_id": "teacher-C", "question_ids": [], "quota": 1}]
    assert register(client, teachers=empty).status_code == 422
    # 能裁题号不在配置内
    unknown = [{"teacher_id": "teacher-C", "question_ids": ["Q9"], "quota": 1}]
    resp = register(client, teachers=unknown)
    assert resp.status_code == 422 and "整批退回" in resp.json()["detail"]


def test_register_exactly_30_items_ok(client):
    assert client.put("/config", json=CONFIG).status_code == 200
    items = []
    for i in range(10):  # 10 卷 x 3 题 = 30 项，每题双方已填、分差 10 必超阈值
        paper = f"P{i:03d}"
        assert report(client, paper, "t1", 100, {"Q1": 50, "Q2": 30, "Q3": 20}).status_code == 201
        assert report(client, paper, "t2", 70, {"Q1": 40, "Q2": 20, "Q3": 10}).status_code == 201
        items += [
            {"paper_id": paper, "question_id": "Q1"},
            {"paper_id": paper, "question_id": "Q2"},
            {"paper_id": paper, "question_id": "Q3"},
        ]
    teachers = [{"teacher_id": "teacher-C", "question_ids": ["Q1", "Q2", "Q3"], "quota": 30}]
    resp = register(client, items=items, teachers=teachers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["max_dispatchable"] == 30


def test_register_twice_rejected(client):
    setup_papers(client)
    assert register(client).status_code == 200
    assert register(client).status_code == 409


# ------------------------------------------------------------ 领题

def test_claim_flow_two_teachers(client):
    setup_papers(client)
    assert register(client).status_code == 200
    # teacher-C 领到清单第一题 P001/Q1，领后仍达上限 2
    resp = claim(client, "teacher-C")
    assert resp.status_code == 201
    body = resp.json()
    assert body["claimed"] is True and body["paper_id"] == "P001" and body["question_id"] == "Q1"
    assert body["remaining_quota"] == 0 and body["max_dispatchable_before"] == 2
    claim_c = body["claim_id"]
    # teacher-D 领到 P002/Q2
    resp = claim(client, "teacher-D")
    assert resp.status_code == 201 and resp.json()["paper_id"] == "P002"
    # 同一卷题只发一单：清单已空，再领提示
    state = client.get("/claim-list").json()
    assert [i["status"] for i in state["items"]] == ["claimed", "claimed"]
    assert state["items"][0]["claim"]["claim_id"] == claim_c
    assert state["pending_count"] == 0 and state["max_dispatchable"] == 0


def test_claim_unregistered_teacher_and_empty_list(client):
    setup_papers(client)
    assert claim(client, "teacher-C").status_code == 409  # 尚未登记清单
    assert register(client).status_code == 200
    assert claim(client, "teacher-E").status_code == 403  # 未登记为支援老师


def test_claim_quota_exhausted_keeps_hint(client):
    setup_papers(client)
    assert register(client).status_code == 200
    assert claim(client, "teacher-C").status_code == 201
    resp = claim(client, "teacher-C")  # 额度已用完
    assert resp.status_code == 200
    body = resp.json()
    assert body["claimed"] is False and "额度" in body["message"]
    assert body["remaining_quota"] == 0
    # 额度照旧：清单里 teacher-C 用量仍是 1
    by_t = {t["teacher_id"]: t for t in client.get("/claim-list").json()["teachers"]}
    assert by_t["teacher-C"]["used"] == 1 and by_t["teacher-C"]["remaining"] == 0


def test_claim_grader_cannot_take_own_paper(client):
    """原评老师不得领自己评过的卷：teacher-A 登记了也领不到 P001/P002。"""
    setup_papers(client)
    teachers = [
        {"teacher_id": "teacher-A", "question_ids": ["Q1", "Q2"], "quota": 2},
        {"teacher_id": "teacher-C", "question_ids": ["Q1", "Q2"], "quota": 2},
    ]
    assert register(client, teachers=teachers).status_code == 200
    resp = claim(client, "teacher-A")
    assert resp.status_code == 200
    assert resp.json()["claimed"] is False and "原评" in resp.json()["message"]
    assert resp.json()["remaining_quota"] == 2  # 额度照旧
    # teacher-C 正常领到第一题
    assert claim(client, "teacher-C").status_code == 201


def test_claim_no_regret_skip_via_api(client):
    """I1 两人可领、I2 只有 teacher-C 可领（teacher-D 是该卷原评）：

    teacher-C 先领时若拿 I1，整体可派从 2 掉到 1，应跳过 I1 发 I2。
    """
    assert client.put("/config", json=CONFIG).status_code == 200
    assert report(client, "P010", "teacher-A", 70, {"Q1": 40}).status_code == 201
    assert report(client, "P010", "teacher-B", 60, {"Q1": 30}).status_code == 201
    assert report(client, "P011", "teacher-D", 70, {"Q1": 40}).status_code == 201  # D 是 P011 原评
    assert report(client, "P011", "teacher-B", 60, {"Q1": 30}).status_code == 201
    items = [
        {"paper_id": "P010", "question_id": "Q1"},
        {"paper_id": "P011", "question_id": "Q1"},
    ]
    teachers = [
        {"teacher_id": "teacher-C", "question_ids": ["Q1"], "quota": 1},
        {"teacher_id": "teacher-D", "question_ids": ["Q1"], "quota": 1},
    ]
    assert register(client, items=items, teachers=teachers).status_code == 200
    resp = claim(client, "teacher-C")
    assert resp.status_code == 201
    assert resp.json()["paper_id"] == "P011"  # 跳过 P010，保住整体上限
    assert resp.json()["max_dispatchable_before"] == 2
    # teacher-D 再领，拿到 P010，两题全部派出
    resp = claim(client, "teacher-D")
    assert resp.status_code == 201 and resp.json()["paper_id"] == "P010"


def test_claim_hint_when_nothing_dispatchable(client):
    setup_papers(client)
    teachers = [{"teacher_id": "teacher-C", "question_ids": ["Q3"], "quota": 1}]  # 只裁 Q3
    assert register(client, teachers=teachers).status_code == 200
    resp = claim(client, "teacher-C")  # 清单里都是 Q1/Q2，无可领
    assert resp.status_code == 200
    assert resp.json()["claimed"] is False and resp.json()["remaining_quota"] == 1


# ------------------------------------------------------------ 凭单裁定

def test_listed_arbitration_requires_own_claim(client):
    setup_papers(client)
    assert register(client).status_code == 200
    claim_id = claim(client, "teacher-C").json()["claim_id"]  # P001/Q1
    # 清单内：不带 claim_id -> 409（本人也不例外）；旁人直接裁 -> 409
    assert arbitrate(client, "P001", "teacher-C", "Q1", 35).status_code == 409
    assert arbitrate(client, "P001", "teacher-E", "Q1", 35).status_code == 409
    # 领单号不存在 / 领单与题不符 -> 422
    assert arbitrate(client, "P001", "teacher-C", "Q1", 35, claim_id=999).status_code == 422
    claim_d = claim(client, "teacher-D").json()["claim_id"]  # P002/Q2
    assert arbitrate(client, "P001", "teacher-C", "Q1", 35, claim_id=claim_d).status_code == 422
    # 他人的领单 -> 403
    assert arbitrate(client, "P001", "teacher-D", "Q1", 35, claim_id=claim_id).status_code == 403
    # 本人领单 -> 201，原裁定规则照用（分数超限仍 422）
    assert arbitrate(client, "P001", "teacher-C", "Q1", 51, claim_id=claim_id).status_code == 422
    resp = arbitrate(client, "P001", "teacher-C", "Q1", 35, claim_id=claim_id)
    assert resp.status_code == 201 and resp.json()["claim_id"] == claim_id
    # 裁完仍计入本轮用量：额度不退还
    by_t = {t["teacher_id"]: t for t in client.get("/claim-list").json()["teachers"]}
    assert by_t["teacher-C"]["used"] == 1 and by_t["teacher-C"]["remaining"] == 0
    # 清单状态变为已裁定；重复裁定仍 409
    items = client.get("/claim-list").json()["items"]
    assert items[0]["status"] == "arbitrated"
    assert arbitrate(client, "P001", "teacher-C", "Q1", 36, claim_id=claim_id).status_code == 409


def test_unlisted_arbitration_as_usual(client):
    """清单外照常提交：不需要也不能带领单。"""
    setup_papers(client)
    assert register(client).status_code == 200
    claim_id = claim(client, "teacher-C").json()["claim_id"]
    # P003/Q1 不在清单：带 claim_id -> 422；不带 -> 201（原规则）
    resp = arbitrate(client, "P003", "teacher-E", "Q1", 35, claim_id=claim_id)
    assert resp.status_code == 422
    resp = arbitrate(client, "P003", "teacher-E", "Q1", 35)
    assert resp.status_code == 201 and resp.json()["claim_id"] is None
    # 评卷老师裁定仍 403（原有规则不受影响）
    assert arbitrate(client, "P002", "teacher-A", "Q2", 20).status_code == 403


# ------------------------------------------------------------ 重启持久化

def test_claims_persist_across_restart(tmp_path):
    """换引擎重开同一 SQLite 文件（模拟重启），已领的题仍可查。"""
    db_file = tmp_path / "claims.db"
    url = f"sqlite:///{db_file}"

    def make_client():
        engine = create_engine(url, connect_args={"check_same_thread": False})
        Base.metadata.create_all(bind=engine)
        TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)

        def override_get_db():
            db = TestingSession()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        return TestClient(app), engine

    client, engine1 = make_client()
    setup_papers(client)
    assert register(client).status_code == 200
    resp = claim(client, "teacher-C")
    assert resp.status_code == 201
    claim_id = resp.json()["claim_id"]
    assert arbitrate(client, "P001", "teacher-C", "Q1", 35, claim_id=claim_id).status_code == 201
    engine1.dispose()

    client2, engine2 = make_client()  # 模拟重启：新引擎、新会话
    try:
        state = client2.get("/claim-list").json()
        first = state["items"][0]
        assert first["status"] == "arbitrated"
        assert first["claim"]["claim_id"] == claim_id
        assert first["claim"]["teacher_id"] == "teacher-C"
        by_t = {t["teacher_id"]: t for t in state["teachers"]}
        assert by_t["teacher-C"]["used"] == 1 and by_t["teacher-C"]["remaining"] == 0
        # 已凭单提交的裁定也还在
        arbs = client2.get("/papers/P001").json()["arbitrations"]
        assert arbs == [{"question_id": "Q1", "teacher_id": "teacher-C", "score": 35}]
    finally:
        engine2.dispose()
        app.dependency_overrides.clear()
