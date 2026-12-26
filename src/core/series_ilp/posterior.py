"""Вероятности длин серий: точный расчёт и Loopy BP.

Обе процедуры работают с одним распределением: ``exp(сумма весов)`` по всем
допустимым разборам компоненты. Пик — фактор, который зависит только от числа
занявших его ступеней ``n``: ``1 + S`` при ``n < cap``, ``1`` при ``n = cap`` и
``0`` при большем, где ``S`` — сумма ``exp(вес)`` альтернатив.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

import numpy as np

from .model import Problem


@dataclass
class Posterior:
    """``lengths[(root, exp)][L]`` — вероятность длины ``L``."""

    lengths: dict
    log_z: float
    exact: bool
    converged: bool = True
    iterations: int = 0


class StateLimit(RuntimeError):
    """Компонента слишком велика для точного расчёта."""


def _peak_factor(problem: Problem, key, use_max=False):
    alternatives = problem.alternatives[key]
    if use_max:
        free = max([0.0, *alternatives])
    else:
        free = float(np.logaddexp.reduce([0.0, *alternatives]))
    cap = problem.capacity[key]
    return [free if n < cap else 0.0 for n in range(cap + 1)]


def _chain_states(chain, shared, factors, combine, max_states):
    """Свернуть серию до состояний ``(длина, занятые общие пики) → ln веса``.

    Пик, на который претендует одна серия, учитывается сразу как отношение
    факторов ``f(1) / f(0)``.
    """
    exp = chain.exp
    done = {(0, frozenset()): 0.0}
    current = {(frozenset(), False): 0.0}
    for k, step in enumerate(chain.steps, 1):
        following: dict = {}
        for (used, gap), weight in current.items():
            weight += chain.bias[k - 1]
            for p, w in step:
                key = (exp, p)
                if key in shared:
                    target, value = used | {key}, weight + w
                else:
                    f = factors[key]
                    target, value = used, weight + w + f[1] - f[0]
                state = (target, False)
                following[state] = combine(following.get(state, -np.inf), value)
            if not gap and k < len(chain.steps):
                state, value = (used, True), weight + chain.gaps[k - 1]
                following[state] = combine(following.get(state, -np.inf), value)
        for (used, gap), weight in following.items():
            if not gap:
                done[(k, used)] = weight
        current = following
        if len(done) + len(current) > max_states:
            raise StateLimit(f"состояний серии больше {max_states}")
    return done


def _root_states(problem, root, shared, factors, combine, max_states):
    """Совместные состояния опытов А и Б с лимитом кислорода."""
    empty = {(0, frozenset()): 0.0}
    side = {
        e: (
            _chain_states(
                problem.chains[(root, e)], shared, factors, combine, max_states
            )
            if (root, e) in problem.chains
            else empty
        )
        for e in "AB"
    }
    if len(side["A"]) * len(side["B"]) > max_states:
        raise StateLimit(f"состояний корня больше {max_states}")
    limit = problem.oxygen[root]
    return [
        (la, lb, ua | ub, wa + wb + (problem.root_cost[root] if la or lb else 0.0))
        for (la, ua), wa in side["A"].items()
        for (lb, ub), wb in side["B"].items()
        if 2 * la + lb <= limit
    ]


def _prepare(problem, use_max, max_states):
    combine = max if use_max else np.logaddexp
    users = problem.users()
    factors = {k: _peak_factor(problem, k, use_max) for k in users}
    shared = {k for k, r in users.items() if len(r) > 1}
    base = sum(factors[k][0] for k in users if k not in shared)
    states = {
        r: _root_states(problem, r, shared, factors, combine, max_states)
        for r in problem.roots
    }
    return combine, users, factors, shared, base, states


def _eliminate(order, users, factors, shared, base, states, combine, max_states):
    """Прямой проход; возвращает таблицу длин последнего корня."""
    last_use = {}
    for key in shared:
        last_use[key] = max(order.index(r) for r in users[key])
    table = {(): base}
    target: dict = {}
    for position, root in enumerate(order):
        final = position == len(order) - 1
        following: dict = {}
        for counts, weight in table.items():
            counts = dict(counts)
            for la, lb, used, w in states[root]:
                new = dict(counts)
                for key in used:
                    new[key] = new.get(key, 0) + 1
                if any(n >= len(factors[k]) for k, n in new.items()):
                    continue
                value = weight + w
                for key in shared:
                    if last_use[key] == position:
                        value += factors[key][new.pop(key, 0)]
                if final:
                    target[(la, lb)] = combine(target.get((la, lb), -np.inf), value)
                else:
                    state = tuple(sorted(new.items()))
                    following[state] = combine(following.get(state, -np.inf), value)
        table = following
        if len(table) > max_states:
            raise StateLimit(f"состояний границы больше {max_states}")
    return target


def exact_optimum(problem: Problem, max_states=200_000) -> float:
    """Максимум той же цели, что у ILP, без линейного программирования."""
    prepared = _prepare(problem, True, max_states)
    combine, users, factors, shared, base, states = prepared
    table = _eliminate(
        list(problem.roots), users, factors, shared, base, states, combine, max_states
    )
    return float(max(table.values()))


def _marginals(problem, root, table):
    keys = list(table)
    logs = np.array([table[k] for k in keys])
    log_z = float(np.logaddexp.reduce(logs))
    p = np.exp(logs - log_z)
    out = {}
    for i, e in enumerate("AB"):
        if (root, e) not in problem.chains:
            continue
        v = np.zeros(len(problem.chains[(root, e)].steps) + 1)
        for key, value in zip(keys, p):
            v[key[i]] += value
        out[(root, e)] = v
    return out, log_z


def exact_posterior(problem: Problem, max_states=200_000) -> Posterior:
    """Точные вероятности исключением переменных.

    Raises
    ------
    StateLimit
        Если компонента требует больше ``max_states`` состояний.
    """
    prepared = _prepare(problem, False, max_states)
    combine, users, factors, shared, base, states = prepared
    lengths, log_z = {}, 0.0
    for root in problem.roots:
        order = [r for r in problem.roots if r != root] + [root]
        table = _eliminate(
            order, users, factors, shared, base, states, combine, max_states
        )
        marginals, log_z = _marginals(problem, root, table)
        lengths.update(marginals)
    return Posterior(lengths, log_z, True)


def loopy_bp(
    problem: Problem, max_iter=200, tol=1e-8, damping=0.3, max_states=200_000
) -> Posterior:
    """Belief propagation: переменные — корни, факторы — общие пики.

    На графе без циклов результат точен. ``log_z`` не вычисляется.
    """
    prepared = _prepare(problem, False, max_states)
    _, users, factors, shared, _, states = prepared
    edges = [(key, r) for key in shared for r in users[key]]
    # Сообщение пика корню: ln отношения «пик занят корнем» к «не занят».
    to_root = {edge: 0.0 for edge in edges}
    by_root = defaultdict(list)
    for key, r in edges:
        by_root[r].append(key)
    member = {(key, r): np.array([key in s[2] for s in states[r]]) for key, r in edges}
    weight = {r: np.array([s[3] for s in states[r]]) for r in problem.roots}

    def belief(r, skip=None):
        total = weight[r].copy()
        for key in by_root[r]:
            if key != skip:
                total[member[(key, r)]] += to_root[(key, r)]
        return total

    iterations, change = 0, 0.0
    for iterations in range(1, max_iter + 1):
        prob = {}
        for key, r in edges:
            b = belief(r, key)
            m = member[(key, r)]
            on = np.logaddexp.reduce(b[m]) if m.any() else -np.inf
            prob[(key, r)] = float(np.exp(on - np.logaddexp.reduce(b)))
        change = 0.0
        for key, r in edges:
            count = np.ones(1)
            for other in users[key]:
                if other != r:
                    q = prob[(key, other)]
                    count = np.convolve(count, [1 - q, q])
            f = np.exp(np.array(factors[key]) - factors[key][0])
            off = sum(c * f[n] for n, c in enumerate(count) if n < len(f))
            on = sum(c * f[n + 1] for n, c in enumerate(count) if n + 1 < len(f))
            with np.errstate(divide="ignore"):
                new = float(np.maximum(np.log(on) - np.log(off), -700.0))
            old = to_root[(key, r)]
            to_root[(key, r)] = damping * old + (1 - damping) * new
            change = max(change, abs(np.tanh(new / 2) - np.tanh(old / 2)))
        if change < tol:
            break
    lengths = {}
    for r in problem.roots:
        table: dict = {}
        for (la, lb, _, _), b in zip(states[r], belief(r)):
            table[(la, lb)] = np.logaddexp(table.get((la, lb), -np.inf), b)
        lengths.update(_marginals(problem, r, table)[0])
    return Posterior(
        lengths, float("nan"), False, not edges or change < tol, iterations
    )
