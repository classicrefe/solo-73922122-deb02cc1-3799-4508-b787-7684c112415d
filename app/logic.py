"""双评复核核心规则（纯函数，不依赖数据库）。

关键概念：
- 每位老师对每道小题的"合法补法"：在已填小题分和初报总分的约束下，
  该小题所有可能的取值。由于各小题分值都是 [0, 满分] 的整数，
  未填小题的可行总分恰好是 [0, 满分之和] 的全部整数，
  因此某小题的可能取值也是一个连续整数区间 [lo, hi]。
- 按所有合法补法下两位老师的分差分类：
    min_diff >  阈值  -> needs_arbitration（必超阈值，交第三位老师裁定）
    max_diff <= 阈值  -> exempt（必不超过，免复核）
    其他              -> undetermined（视补分而定，提示补分）
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

# 小题复核状态
NEEDS_ARBITRATION = "needs_arbitration"  # 必超阈值 -> 需裁定
EXEMPT = "exempt"                        # 必不超阈值 -> 免复核
UNDETERMINED = "undetermined"            # 取决于未填项 -> 提示补分


@dataclass(frozen=True)
class QuestionSpec:
    question_id: str
    max_score: int


def is_consistent(questions: list[QuestionSpec], total: int, filled: dict[str, int]) -> bool:
    """已填小题分是否可能凑出初报总分（存在至少一种合法补法）。

    即：剩余总分 R = total - 已填之和 必须满足 0 <= R <= 未填小题满分之和。
    """
    remaining = total - sum(filled.values())
    if remaining < 0:
        return False
    capacity = sum(q.max_score for q in questions if q.question_id not in filled)
    return remaining <= capacity


def teacher_intervals(
    questions: list[QuestionSpec], total: int, filled: dict[str, int]
) -> dict[str, tuple[int, int]]:
    """每位老师对每小题的可能取值区间 [lo, hi]（已填题退化为 [v, v]）。

    小题 i 取值 v 合法 <=> 0 <= v <= 满分 且 0 <= R - v <= 其他未填题满分之和。
    """
    remaining = total - sum(filled.values())
    unknown = [q for q in questions if q.question_id not in filled]
    result: dict[str, tuple[int, int]] = {}
    for q in questions:
        if q.question_id in filled:
            v = filled[q.question_id]
            result[q.question_id] = (v, v)
        else:
            others_cap = sum(u.max_score for u in unknown if u.question_id != q.question_id)
            lo = max(0, remaining - others_cap)
            hi = min(q.max_score, remaining)
            result[q.question_id] = (lo, hi)
    return result


def classify(
    iv_a: tuple[int, int], iv_b: tuple[int, int], threshold: int
) -> tuple[str, int, int]:
    """按双方可能取值区间分类，返回 (status, min_diff, max_diff)。"""
    lo_a, hi_a = iv_a
    lo_b, hi_b = iv_b
    max_diff = max(hi_a - lo_b, hi_b - lo_a)
    min_diff = max(lo_a - hi_b, lo_b - hi_a, 0)  # 区间相交时为 0，否则为区间间隙
    if min_diff > threshold:
        return NEEDS_ARBITRATION, min_diff, max_diff
    if max_diff <= threshold:
        return EXEMPT, min_diff, max_diff
    return UNDETERMINED, min_diff, max_diff


def resolve_paper(
    questions: list[QuestionSpec],
    threshold: int,
    filled_a: dict[str, int],
    total_a: int,
    filled_b: dict[str, int],
    total_b: int,
    arbitrations: dict[str, int],
) -> dict:
    """汇总整卷复核结果。

    返回 {
      "ready": bool,            # 细分和所需裁定是否齐全
      "total": Fraction | None, # 齐全时的最终总分
      "questions": [ 每小题 {
          question_id, max_score, interval_a, interval_b,
          min_diff, max_diff, status, arbitration(或 None),
          resolved, needed(None/"supplement"/"arbitration"),
          final_score(Fraction 或 None), source(None/"average"/"arbitration"),
      }],
    }

    出分规则：已收裁定的一律用裁定分（补分后照用）；否则双方取值都已确定
    且分差 <= 阈值时取双评均分；其余视为未齐全（需补分或需裁定）。
    """
    iv_a = teacher_intervals(questions, total_a, filled_a)
    iv_b = teacher_intervals(questions, total_b, filled_b)
    items = []
    ready = True
    total = Fraction(0)
    for q in questions:
        qid = q.question_id
        status, min_diff, max_diff = classify(iv_a[qid], iv_b[qid], threshold)
        arb = arbitrations.get(qid)
        determined = iv_a[qid][0] == iv_a[qid][1] and iv_b[qid][0] == iv_b[qid][1]
        resolved = False
        needed = None
        final_score = None
        source = None
        if arb is not None:
            resolved, final_score, source = True, Fraction(arb), "arbitration"
        elif determined:
            diff = abs(iv_a[qid][0] - iv_b[qid][0])
            if diff > threshold:
                needed = "arbitration"
            else:
                resolved = True
                final_score = Fraction(iv_a[qid][0] + iv_b[qid][0], 2)
                source = "average"
        else:
            needed = "supplement"
        if not resolved:
            ready = False
        else:
            total += final_score
        items.append(
            {
                "question_id": qid,
                "max_score": q.max_score,
                "interval_a": iv_a[qid],
                "interval_b": iv_b[qid],
                "min_diff": min_diff,
                "max_diff": max_diff,
                "status": status,
                "arbitration": arb,
                "resolved": resolved,
                "needed": needed,
                "final_score": final_score,
                "source": source,
            }
        )
    return {"ready": ready, "total": total if ready else None, "questions": items}


def to_number(value: Fraction) -> int | float:
    """Fraction 转 JSON 友好的数字：整数给 int，半分给 float（如 17.5）。"""
    if value.denominator == 1:
        return value.numerator
    return float(value)


# ------------------------------------------------------------ 领题派单


def max_matching_size(adj: dict, capacity: dict) -> int:
    """二分图最大匹配：左侧待领题（各 1 份），右侧老师（容量 = 剩余额度）。

    adj: {题 key: 可领老师 id 集合}；capacity: {老师 id: 剩余额度}。
    返回最多还能派几题。老师节点按剩余额度复制为单位容量后跑标准增广路。
    """
    units: list = []
    for teacher, cap in capacity.items():
        units.extend([teacher] * min(cap, len(adj)))  # 超过待领题数的额度用不上
    match_unit = [-1] * len(units)  # 单位容量 -> 题 key

    def augment(item, seen: set) -> bool:
        for u, teacher in enumerate(units):
            if u in seen or teacher not in adj[item]:
                continue
            seen.add(u)
            if match_unit[u] == -1 or augment(match_unit[u], seen):
                match_unit[u] = item
                return True
        return False

    matched = 0
    for item in adj:
        if augment(item, set()):
            matched += 1
    return matched


def choose_claim_item(ordered_items: list, remaining: dict, claimer: str):
    """按清单顺序选第一道"当前老师能领、且领后仍能达到可派上限"的题。

    ordered_items: [(题 key, 可领老师集合)]，已按清单优先顺序排好；
    remaining: {老师 id: 剩余额度}；claimer: 当前领题老师。
    返回 (题 key 或 None, 当前可派上限)。领不到时上限照旧返回，便于提示。

    「领后仍能达到上限」：试派该题（题出列、当前老师额度减一）后，
    剩余题目与老师仍能凑出 上限-1 对，即把这道算上仍能达到原上限。
    """
    adj = {key: eligible for key, eligible in ordered_items}
    capacity = {t: r for t, r in remaining.items() if r > 0}
    limit = max_matching_size(adj, capacity)
    for key, eligible in ordered_items:
        if claimer not in eligible or remaining.get(claimer, 0) <= 0:
            continue
        rest_adj = {k: v for k, v in adj.items() if k != key}
        rest_cap = dict(capacity)
        rest_cap[claimer] = rest_cap.get(claimer, 0) - 1
        if rest_cap[claimer] <= 0:
            del rest_cap[claimer]
        if max_matching_size(rest_adj, rest_cap) == limit - 1:
            return key, limit
    return None, limit
