# 双评复核 API

两位老师背对背评同一匿名卷：**先记总分、细分未补齐也能先查分歧**。
FastAPI + SQLite 实现，Docker Compose 一键启动，交互文档在 `/docs`。

## 规则

- 考试配置：各小题满分 + 统一分差阈值；**全卷满分至多 100**；录入分值一律为**非负整数**。
- 初报：老师报总分，可同时填部分小题分；已填部分必须**凑得出总分**（剩余总分能由未填小题凑出），否则**整次退回**。
- 补分：**只填缺项**，且补后仍须凑得出初报总分，否则**整次退回**（一项都不落库）。
- 复核：逐小题枚举**所有合法补法**（每题可能取值为连续整数区间）：
  - 分差**必超阈值** → 交第三位老师**裁定**；
  - 分差**必不超过** → **免复核**；
  - 其余 → **提示补分**。
- 裁定：每卷每题至多一条，**已收裁定在补分后照用**（不可更改、不被补分推翻）。
- 出总分：**细分和所需裁定齐全**才出；**超差项用裁定分，其余取双评均分**（均分可能出现 `.5`）。

## 启动

```bash
docker compose up --build   # 然后打开 http://localhost:8000/docs
```

本地开发（Python 3.11+）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
pytest                      # 19 个端到端测试
```

## 在 /docs 演示「先裁定再补分」

依次执行（卷号 `P001`，阈值 5，小题满分 Q1=50 / Q2=30 / Q3=20）：

1. **`PUT /config`**
   ```json
   {"threshold": 5, "questions": [
     {"question_id": "Q1", "max_score": 50},
     {"question_id": "Q2", "max_score": 30},
     {"question_id": "Q3", "max_score": 20}]}
   ```
2. **`POST /papers/P001/reports`** 老师A 初报（只记总分和 Q1）：
   `{"teacher_id": "teacher-A", "total": 70, "subs": {"Q1": 40}}`
3. **`POST /papers/P001/reports`** 老师B 初报：
   `{"teacher_id": "teacher-B", "total": 60, "subs": {"Q1": 30}}`
4. **`GET /papers/P001/review`** 细分未齐先查分歧：
   - Q1：分差 10 > 5，`needs_arbitration`（需裁定）；
   - Q2/Q3：合法补法下分差 0~20，`undetermined`（提示补分，并给出各自可能区间）。
5. **先裁定 — `POST /papers/P001/arbitrations`**：
   `{"teacher_id": "teacher-C", "question_id": "Q1", "score": 35}`
   （此刻 `GET /papers/P001/final` 仍 409，提示缺 Q2/Q3 细分。）
6. **再补分 — `POST /papers/P001/supplements`**（各自凑回原总分）：
   - 老师A：`{"teacher_id": "teacher-A", "subs": {"Q2": 18, "Q3": 12}}`（40+18+12=70）
   - 老师B：`{"teacher_id": "teacher-B", "subs": {"Q2": 17, "Q3": 13}}`（30+17+13=60）
7. **`GET /papers/P001/final`** 出总分：
   Q1 用裁定分 35，Q2/Q3 取均分 17.5 / 12.5，**总分 65**。

可顺带演示的退回：补 `{"Q2": 5}`（剩余 25 超过 Q3 满分 20）→ 422 整次退回；
补已填的 Q1 → 422；评卷老师提交裁定 → 403；分值填小数 → 422。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT/GET | `/config` | 设置/查看小题满分与统一阈值（有答卷后禁止改配置） |
| POST | `/papers/{id}/reports` | 老师初报：总分 + 可选小题分 |
| POST | `/papers/{id}/supplements` | 补分：只填缺项，须凑得出原总分 |
| GET | `/papers/{id}/review` | 逐小题分类：裁定 / 免复核 / 提示补分 |
| POST | `/papers/{id}/arbitrations` | 第三位老师裁定（仅限当前必超阈值的题） |
| GET | `/papers/{id}/final` | 出总分（未齐全则 409 并列出缺项） |
| GET | `/papers/{id}`、`/papers` | 卷面原始数据 / 卷列表 |

## 设计说明

- **合法补法用区间表示**：未填小题分值是 `[0, 满分]` 整数，其和恰好覆盖
  `[0, 满分之和]` 全部整数，因此每题可能取值是连续区间 `[lo, hi]`，
  分类只需比较区间端点，无需枚举。
- **「细分齐全」按"可确定"理解**：未填但被总分与其他已填项唯一确定的小题
  （如总分等于满分时所有未填题必为满分）视为已确定，可直接出总分；
  已被裁定的小题由裁定分替代，不再要求双评细分。
- 即使全部小题免复核，也按题面要求等细分齐全才出总分，
  未做"直接平均两个总分"的捷径。
- SQLite 单文件持久化（Compose 用命名卷 `grading-data`），配置在已有答卷后锁定。

## 剩余工作

- 本环境无 Docker 守护进程，`docker compose up` 未实际运行；
  Dockerfile 与 compose 文件已静态核对，请在有 Docker 的机器上验证。
- 未做鉴权（teacher_id 为自报字符串），生产环境需接统一认证。
- 可扩展：多科目/多卷型配置、裁定理由字段、操作审计日志、批量导入。
