"""Целочисленный оптимум компоненты (HiGHS).

Переменные бинарные: ``u[r]`` — корень используется; ``y[r,e,k]`` — длина не
меньше ``k``; ``x[r,e,k,p]`` — ступень ``k`` есть пик ``p``; ``g[r,e,k]`` —
ступень пропущена; ``z[e,p,a]`` — пик объяснён без серии.

Статус ``Optimal`` при нулевом зазоре доказывает оптимум этой модели, а не
структуру вещества.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .model import Problem


def is_available() -> bool:
    """Установлен ли необязательный решатель ``highspy``."""
    try:
        import highspy  # noqa: F401
    except ImportError:
        return False
    return True


@dataclass
class Solution:
    lengths: dict
    links: dict
    objective: float
    proven: bool


def solve_ilp(problem: Problem, time_limit: float | None = None) -> Solution:
    """Решить компоненту с нулевым допустимым зазором."""
    import highspy

    cost: list[float] = []
    index: dict = {}
    rows: list = []

    def var(key, value):
        index[key] = len(cost)
        cost.append(float(value))
        return index[key]

    users: dict = {}
    for r in problem.roots:
        var(("u", r), problem.root_cost[r])
    for (r, e), chain in problem.chains.items():
        size = len(chain.steps)
        for k in range(1, size + 1):
            y = var(("y", r, e, k), chain.bias[k - 1])
            row = [(y, -1)]
            for p, w in chain.steps[k - 1]:
                x = var(("x", r, e, k, p), w)
                row.append((x, 1))
                users.setdefault((e, p), []).append(x)
            if k < size:
                row.append((var(("g", r, e, k), chain.gaps[k - 1]), 1))
            rows.append((0, 0, row))
            before = index[("y", r, e, k - 1)] if k > 1 else index[("u", r)]
            rows.append((-np.inf, 0, [(y, 1), (before, -1)]))
        for k in range(1, size):
            g = index[("g", r, e, k)]
            rows.append((-np.inf, 0, [(g, 1), (index[("y", r, e, k + 1)], -1)]))
            if k + 1 < size:
                rows.append((-np.inf, 1, [(g, 1), (index[("g", r, e, k + 1)], 1)]))
    for r in problem.roots:
        row = [
            (index[("y", r, e, k)], 2 if e == "A" else 1)
            for e in "AB"
            if (r, e) in problem.chains
            for k in range(1, len(problem.chains[(r, e)].steps) + 1)
        ]
        rows.append((-np.inf, problem.oxygen[r], row))
    for key, taken in users.items():
        other = [
            var(("z", *key, a), w)
            for a, w in enumerate(problem.alternatives[key])
            if w > 0
        ]
        both = [(i, 1) for i in taken + other]
        rows.append((-np.inf, problem.capacity[key], both))
        if len(other) > 1:
            rows.append((-np.inf, 1, [(i, 1) for i in other]))

    h = highspy.Highs()
    for name, value in (
        ("output_flag", False),
        ("mip_rel_gap", 0.0),
        ("mip_abs_gap", 1e-7),
        ("threads", 1),
    ):
        h.setOptionValue(name, value)
    if time_limit:
        h.setOptionValue("time_limit", float(time_limit))
    n = len(cost)
    ids = np.arange(n, dtype=np.int32)
    h.addVars(n, np.zeros(n), np.ones(n))
    h.changeColsCost(n, ids, np.array(cost))
    h.changeColsIntegrality(n, ids, np.array([highspy.HighsVarType.kInteger] * n))
    for lo, hi, row in rows:
        h.addRow(
            float(lo),
            float(hi),
            len(row),
            np.array([i for i, _ in row], np.int32),
            np.array([c for _, c in row], float),
        )
    h.changeObjectiveSense(highspy.ObjSense.kMaximize)
    h.run()
    proven = h.getModelStatus() == highspy.HighsModelStatus.kOptimal
    info = h.getInfo()
    if not proven and not np.isfinite(info.objective_function_value):
        return Solution({key: 0 for key in problem.chains}, {}, -np.inf, False)
    value = np.asarray(h.getSolution().col_value) > 0.5
    lengths = {
        (r, e): int(
            sum(value[index[("y", r, e, k)]] for k in range(1, len(c.steps) + 1))
        )
        for (r, e), c in problem.chains.items()
    }
    links = {k[1:4]: k[4] for k, i in index.items() if k[0] == "x" and value[i]}
    return Solution(lengths, links, float(info.objective_function_value), proven)
