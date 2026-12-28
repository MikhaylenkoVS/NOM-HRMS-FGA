"""Единая точка входа: таблицы пиков → длины серий, интервалы и вероятности."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd

from . import ilp
from .model import SeriesParams, build_problems
from .peaks import HD_SHIFT, SHIFT, PeakList, calibrate
from .posterior import StateLimit, exact_optimum, exact_posterior, loopy_bp
from .support import certified, step_features, step_support

logger = logging.getLogger(__name__)

#: Порог вероятности, при котором утверждение «групп не меньше k» принимается.
P_ACCEPT = 0.95

#: Меньшая ошибка масс не принимается: оценка по сильным пикам оптимистична.
MIN_SIGMA_PPM = 0.15


@dataclass
class DecodeResult:
    """``table`` — строка на корень в порядке входа; ``stats`` — отчёт решателя."""

    table: pd.DataFrame
    links: pd.DataFrame
    stats: dict = field(default_factory=dict)


def lower_bound(prob, level: float = P_ACCEPT) -> int:
    """Наибольшее ``k`` с ``P(L >= k) >= level``."""
    tail = np.cumsum(np.asarray(prob)[::-1])[::-1]
    tail[0] = 1.0
    return int(np.flatnonzero(tail >= level).max())


def _within_oxygen(sure, features, support, oxygen) -> dict:
    """Снять наименее доказанные ступени, если ``2 * N_A + N_B`` больше числа O."""
    q_of = dict(zip(zip(features.root_id, features.exp, features.k), support))
    sure = dict(sure)
    for root in {r for r, _ in sure}:
        while True:
            a, b = sure.get((root, "A"), 0), sure.get((root, "B"), 0)
            if 2 * a + b <= oxygen[root]:
                break
            q = {e: q_of[(root, e, n)] for e, n in (("A", a), ("B", b)) if n}
            sure[(root, min(q, key=q.get))] -= 1
    return sure


#: Награда за доказанную ступень: заведомо больше суммы обычных весов серии.
PROVEN_BONUS = 200.0


def _keep_proven(problems, sure, q_of) -> list:
    """Те же задачи, где оптимум обязан сохранить доказанные ступени.

    Награда вместо жёсткого условия: если две серии доказаны одним и тем же
    пиком, задача остаётся разрешимой и пик достаётся более доказанной.
    """
    out = []
    for problem in problems:
        chains = {}
        for (root, exp), chain in problem.chains.items():
            bias = list(chain.bias)
            for k in range(1, sure.get((root, exp), 0) + 1):
                bias[k - 1] += PROVEN_BONUS + 10.0 * q_of[(root, exp, k)]
            chains[(root, exp)] = replace(chain, bias=bias)
        out.append(replace(problem, chains=chains))
    return out


def _likely_at_least(prob, least: int) -> int:
    return least + int(np.argmax(np.asarray(prob)[least:]))


def _solve_map(problems, stats, time_limit):
    lengths, links = {}, []
    use_ilp = ilp.is_available()
    for problem in problems:
        if use_ilp:
            solution = ilp.solve_ilp(problem, time_limit)
            stats["proven"] += solution.proven
            try:
                gap = abs(exact_optimum(problem) - solution.objective)
                stats["cross_checked"] += 1
                stats["mismatch"] += gap > 1e-5
            except StateLimit:
                pass
            lengths.update(solution.lengths)
            links += [(*key, peak) for key, peak in solution.links.items()]
    return lengths, links, use_ilp


def _posteriors(problems, stats):
    out, log_z = {}, 0.0
    for problem in problems:
        try:
            post = exact_posterior(problem)
            log_z += post.log_z
        except StateLimit:
            post = loopy_bp(problem)
            stats["loopy"] += 1
            stats["loopy_failed"] += not post.converged
        out.update(post.lengths)
    return out, log_z


def calibrate_derivatives(peaks: dict, roots_mz) -> tuple[dict, dict]:
    """Калибровка опытов А и Б по корню и первым двум ступеням."""
    out, info = {}, {}
    roots_mz = np.asarray(roots_mz, dtype=float)
    for exp in "AB":
        refs = np.concatenate([roots_mz + k * SHIFT[exp] for k in (0, 1, 2)])
        out[exp], info[exp] = calibrate(peaks[exp], refs)
    return out, info


def _with_measured_sigma(params, info) -> SeriesParams:
    """Ошибка масс самого спектра вместо средней по прибору.

    Она оценена по отложенным опорам и не может превысить профильную: если
    корни назначены неверно, разброс опор растёт, а окно расширять нельзя.
    """
    sigma = dict(params.profile.sigma_ppm)
    for exp, item in info.items():
        if item.applied:
            sigma[exp] = min(sigma[exp], max(MIN_SIGMA_PPM, item.sigma))
    return replace(params, profile=replace(params.profile, sigma_ppm=sigma))


def decode_series(
    roots: pd.DataFrame,
    dmet: pd.DataFrame | PeakList,
    dacet: pd.DataFrame | PeakList,
    params: SeriesParams | None = None,
    *,
    calibrate_masses: bool = True,
    bias: dict | None = None,
    snr_min: float = 3.0,
    time_limit: float | None = None,
) -> DecodeResult:
    """Определить N_COOH и N_OH всех соединений совместно.

    Parameters
    ----------
    roots : pandas.DataFrame
        Колонки ``mz`` (теоретическая m/z иона) и ``O``; необязательная
        ``virtual`` отмечает корни, которых нет в исходном спектре.
    dmet, dacet : pandas.DataFrame or PeakList
        Спектры опытов А и Б.
    params : SeriesParams, optional
        Модель и профиль прибора.

    Returns
    -------
    DecodeResult
        Для каждого опыта ``e``: ``L_e`` — оптимум модели с обменом H/D,
        ``Lmin_e``/``Lmax_e`` — границы по двум моделям (с обменом и без),
        ``P_e`` — вероятность ``L_e``, ``P1_e`` — вероятность хотя бы одной
        группы, ``E_e`` — средняя длина, ``M_e``/``PM_e`` — самая вероятная
        длина и её вероятность; ни одна из длин не меньше ``N95_e``. ``N95_e`` — наибольшая ступень, доказанная
        собственным сигналом (:mod:`~src.core.series_ilp.support`): только
        «групп не меньше ``N95_e``» считается установленным. ``Q_e`` —
        доказанность этой ступени. ``Nmodel_e`` — наибольшее ``k`` с
        ``P(N >= k)`` не ниже :data:`P_ACCEPT` без перекалибровки. ``P_e`` и ``PM_e`` для точной длины завышены
        (последняя ступень часто ниже шума) и служат для сравнения вариантов.
    """
    params = params or SeriesParams()
    started = time.perf_counter()
    peaks = {
        e: v if isinstance(v, PeakList) else PeakList.from_frame(v, snr_min)
        for e, v in (("A", dmet), ("B", dacet))
    }
    mz = roots["mz"].to_numpy(dtype=float)
    oxygen = roots["O"].to_numpy(dtype=int)
    virtual = roots["virtual"].to_numpy(bool) if "virtual" in roots else None
    info = {}
    if calibrate_masses:
        peaks, info = calibrate_derivatives(peaks, mz)
        params = _with_measured_sigma(params, info)

    stats = dict(proven=0, cross_checked=0, mismatch=0, loopy=0, loopy_failed=0)
    problems = build_problems(peaks, mz, oxygen, params, virtual, bias)
    stats["components"] = len(problems)
    stats["max_roots"] = max((len(p.roots) for p in problems), default=0)
    post, stats["log_z"] = _posteriors(problems, stats)
    features = step_features(peaks, mz, post, params)
    support = step_support(features)
    sure = _within_oxygen(certified(features, support), features, support, oxygen)
    q_of = dict(zip(zip(features.root_id, features.exp, features.k), support))
    # Корень без пика в исходном спектре сам требует доказательства: награды нет.
    held = {k: n for k, n in sure.items() if virtual is None or not virtual[k[0]]}
    lengths, links, solved = _solve_map(
        _keep_proven(problems, held, q_of), stats, time_limit
    )
    if not solved:
        logger.warning(
            "highspy не установлен: длина взята как самая вероятная, "
            "целочисленный оптимум не вычислен"
        )
        lengths = {k: _likely_at_least(p, held.get(k, 0)) for k, p in post.items()}
    stats["solver"] = "highs" if solved else "marginal"
    if params.use_hd:
        other_stats = dict(stats)
        plain = build_problems(
            peaks, mz, oxygen, replace(params, use_hd=False), virtual, bias
        )
        other, _, _ = _solve_map(
            _keep_proven(plain, held, q_of), other_stats, time_limit
        )
        if not solved:
            marginals, _ = _posteriors(plain, other_stats)
            other = {
                k: _likely_at_least(p, held.get(k, 0)) for k, p in marginals.items()
            }
        stats["mismatch"] = other_stats["mismatch"]
        stats["unproven"] = (
            stats["components"] + len(plain) - other_stats["proven"] if solved else None
        )
    else:
        other = lengths
        stats["unproven"] = stats["components"] - stats["proven"] if solved else None

    # Две серии, доказанные одним пиком, вместе невозможны: граница снижается.
    stats["bounds_lowered"] = 0
    for key, bound in list(sure.items()):
        sure[key] = min(bound, lengths.get(key, 0), other.get(key, 0))
        stats["bounds_lowered"] += sure[key] < bound

    table = pd.DataFrame(index=np.arange(len(roots)))
    for e in "AB":
        n = len(roots)
        best, alt = np.zeros(n, int), np.zeros(n, int)
        p_best, p_any, mean = np.ones(n), np.zeros(n), np.zeros(n)
        likely, p_likely = np.zeros(n, int), np.ones(n)
        proven = np.zeros(n, int)
        model_bound, q_best = np.zeros(n, int), np.ones(n)
        for r in range(n):
            key = (r, e)
            best[r], alt[r] = lengths.get(key, 0), other.get(key, 0)
            if key in post:
                p = post[key]
                p_best[r], p_any[r] = p[best[r]], 1 - p[0]
                mean[r] = float(p @ np.arange(len(p)))
                likely[r] = _likely_at_least(p, sure.get(key, 0))
                p_likely[r] = float(p[likely[r]])
                model_bound[r] = lower_bound(p)
            proven[r] = sure.get(key, 0)
            if proven[r]:
                q_best[r] = q_of[(r, e, proven[r])]
        table[f"L_{e}"] = best
        table[f"Lmin_{e}"] = np.minimum(best, alt)
        table[f"Lmax_{e}"] = np.maximum(best, alt)
        table[f"P_{e}"], table[f"P1_{e}"], table[f"E_{e}"] = p_best, p_any, mean
        table[f"M_{e}"], table[f"PM_{e}"] = likely, p_likely
        # Для «нет кандидатов» вероятность 1 относится к модели наблюдаемых
        # пиков, а не к отсутствию групп в веществе.
        table[f"evidence_{e}"] = [(r, e) in post for r in range(n)]
        table[f"N95_{e}"], table[f"Q_{e}"] = proven, q_best
        table[f"Nmodel_{e}"] = model_bound

    rows = []
    for r, e, k, p in links:
        q = peaks[e]
        x = mz[r] + k * SHIFT[e]
        j, dev = q.nearest(q.mz[p] - HD_SHIFT)
        near = abs(float(dev)) <= params.profile.window_ppm
        exchange = params.profile.rho_hd[e] * q.intensity[j] if near else 0.0
        rows.append(
            dict(
                root=r,
                exp=e,
                k=k,
                mz=q.mz_raw[p],
                ppm=(q.mz[p] - x) / x * 1e6,
                intensity=q.intensity[p],
                snr=q.snr[p],
                hd_part=float(min(1.0, exchange / q.intensity[p])),
                net_intensity=float(max(0.0, q.intensity[p] - exchange)),
            )
        )
    columns = ["root", "exp", "k", "mz", "ppm", "intensity", "snr"]
    columns += ["hd_part", "net_intensity"]
    stats["calibration"] = info
    stats["seconds"] = round(time.perf_counter() - started, 2)
    return DecodeResult(table, pd.DataFrame(rows, columns=columns), stats)
