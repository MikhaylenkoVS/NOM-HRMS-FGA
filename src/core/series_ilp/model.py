"""Вероятностная модель: кандидаты ступеней и альтернативные объяснения пиков.

Вес кандидата — логарифм отношения правдоподобия «пик создан ступенью» к
«пик случаен» плюс априорная вероятность ступени. Обмен H/D принят как рабочая
гипотеза: пик на ``-1.00628`` создаёт в позиции ступени сигнал ``rho * I``, и
этот сигнал конкурирует со ступенью за тот же пик.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .instrument import InstrumentProfile, broadening
from .peaks import C13_SHIFT, HD_SHIFT, SHIFT, PeakList

NEVER = -np.inf


@dataclass
class SeriesParams:
    """Настройки модели. Физические величины — в профиле прибора."""

    profile: InstrumentProfile = field(default_factory=InstrumentProfile)
    max_steps: dict = field(default_factory=lambda: {"A": 10, "B": 12})
    use_hd: bool = True
    use_oxygen: bool = True
    use_sum: bool = True
    ln_step: float = -1.0
    ln_hd: float = -1.0
    ln_c13: float = -0.3
    ln_root: float = -1.5
    s_c13: float = 0.35
    local_rho: float = 0.5
    ln_own: float = 0.5
    s_own: float = 1.3
    gap_cost: float = -4.0
    virtual_cost: float = -6.0


@dataclass
class Chain:
    """Серия одного корня в одном опыте.

    ``steps[k-1]`` — список ``(номер пика, вес)``; ``gaps[k-1]`` — цена
    пропуска ступени; ``bias[k-1]`` — добавка к весу ступени ``k`` от
    априорного распределения длин (по умолчанию ноль).
    """

    root: int
    exp: str
    steps: list
    gaps: list
    bias: list


@dataclass
class Problem:
    """Компонента связности: корни, серии и свойства их пиков.

    ``alternatives[(exp, peak)]`` — веса объяснений пика без серии,
    ``capacity[(exp, peak)]`` — сколько ионов может содержать пик.
    """

    roots: list
    oxygen: dict
    root_cost: dict
    chains: dict
    alternatives: dict
    capacity: dict

    def users(self) -> dict:
        """Пик → множество корней, которые на него претендуют."""
        out: dict = {}
        for (root, exp), chain in self.chains.items():
            for step in chain.steps:
                for peak, _ in step:
                    out.setdefault((exp, peak), set()).add(root)
        return out


def _log_mass(dev, sigma, density):
    norm = np.log(sigma * np.sqrt(2 * np.pi)) + np.log(density)
    return -0.5 * (dev / sigma) ** 2 - norm


def _density(peaks: PeakList, x):
    """Число пиков на 1 ppm в полосе ±0.06 Да вокруг соседних номиналов."""
    n = np.zeros(len(x))
    for shift in (-3, -2, -1, 1, 2, 3):
        lo = np.searchsorted(peaks.mz, x + shift - 0.06)
        hi = np.searchsorted(peaks.mz, x + shift + 0.06)
        n += hi - lo
    return np.maximum(n, 1) / (6 * 0.12 / x * 1e6)


def satellite_sum(peaks: PeakList, exp, params: SeriesParams):
    """Ожидаемая интенсивность пика без ступени и разброс её логарифма.

    Складываются вклады H/D (``rho * I(-1.00628)``) и 13C
    (``0.0108 * n_C * I(-1.00335)``). Для ``rho`` общая по спектру величина
    смешивается с отношением двух предыдущих членов той же лестницы.
    """
    profile = params.profile
    limit = 3 * max(profile.sigma_ppm[exp], 0.2)

    def source(shift):
        j, dev = peaks.nearest(peaks.mz - shift)
        return np.where(np.abs(dev) <= limit, peaks.intensity[j], 0.0)

    carbon = 0.0108 * 0.045 * peaks.mz * source(C13_SHIFT)
    exchange = np.zeros(len(peaks))
    if params.use_hd:
        one, two = source(HD_SHIFT), source(2 * HD_SHIFT)
        log_rho = np.full(len(peaks), np.log(profile.rho_hd[exp]))
        both = (one > 0) & (two > 0)
        local = np.clip(np.log(one[both] / two[both]), -2.0, 0.7)
        log_rho[both] += params.local_rho * (local - log_rho[both])
        exchange = np.exp(log_rho) * one
    total = carbon + exchange
    share = np.divide(exchange, total, out=np.zeros(len(peaks)), where=total > 0)
    spread = np.hypot(share * profile.s_hd[exp], (1 - share) * params.s_c13)
    return total, spread


def _excess_ratio(u, spread, params: SeriesParams):
    """ln отношения «только сателлиты» к «сателлиты и собственный ион».

    ``u = ln(I / E)``. Без своего иона ``u`` распределён около нуля; с ним
    ``I = E * (1 + v)``, где ``ln v`` нормально и широко. Интеграл по ``v``
    берётся квадратурой.
    """
    node, weight = np.polynomial.hermite_e.hermegauss(24)
    weight = weight / weight.sum()
    center = np.log1p(np.exp(params.ln_own + params.s_own * node))
    own = -0.5 * ((u[:, None] - center) / spread[:, None]) ** 2 + np.log(weight)
    return -0.5 * (u / spread) ** 2 - np.logaddexp.reduce(own, axis=1)


def _alternatives(peaks, exp, roots_mz, density, params: SeriesParams):
    """Веса альтернатив каждого пика: столбцы H/D, 13C, непрореагировавший корень."""
    profile = params.profile
    sigma = max(profile.sigma_ppm[exp], 0.2)
    out = np.full((len(peaks), 3), NEVER)

    def satellite(shift, expected, spread, prior):
        j, dev = peaks.nearest(peaks.mz - shift)
        excess = np.log(peaks.intensity / (expected * peaks.intensity[j])) / spread
        value = _log_mass(dev, sigma, density) + prior
        # Избыток над сателлитом — довод против альтернативы; недостаток
        # объясняется интерференцией и не штрафуется.
        value -= 0.5 * np.maximum(excess, 0) ** 2
        return np.where(np.abs(dev) <= 3 * sigma, value, NEVER)

    if params.use_hd:
        out[:, 0] = satellite(
            HD_SHIFT, profile.rho_hd[exp], profile.s_hd[exp], params.ln_hd
        )
    # 13C1/12C = 0.0108 * n_C; n_C оценено по m/z (4.5 атома на 100 Да).
    out[:, 1] = satellite(
        C13_SHIFT, 0.0108 * 0.045 * peaks.mz, params.s_c13, params.ln_c13
    )
    if params.use_sum:
        expected, spread = satellite_sum(peaks, exp, params)
        known_source = expected > 0
        ratio = np.zeros(len(peaks))
        ratio[known_source] = _excess_ratio(
            np.log(peaks.intensity[known_source] / expected[known_source]),
            spread[known_source],
            params,
        )
        for column, shift, prior in (
            (0, HD_SHIFT, params.ln_hd),
            (1, C13_SHIFT, params.ln_c13),
        ):
            _, dev = peaks.nearest(peaks.mz - shift)
            value = _log_mass(dev, sigma, density) + prior + ratio
            out[:, column] = np.where(out[:, column] > NEVER, value, NEVER)
    if len(roots_mz):
        known = np.sort(roots_mz)
        j = np.clip(np.searchsorted(known, peaks.mz), 0, len(known) - 1)
        i = np.maximum(j - 1, 0)
        j = np.where(np.abs(known[i] - peaks.mz) < np.abs(known[j] - peaks.mz), i, j)
        dev = (peaks.mz - known[j]) / known[j] * 1e6
        s = profile.sigma_ppm[exp]
        value = _log_mass(dev, s, density) + params.ln_root
        out[:, 2] = np.where(np.abs(dev) <= 3 * s, value, NEVER)
    return out


def _find(parent, i):
    while parent[i] != i:
        parent[i] = parent[parent[i]]
        i = parent[i]
    return i


def build_problems(peaks, roots_mz, oxygen, params, virtual=None, bias=None):
    """Собрать кандидатов и разбить задачу на независимые компоненты.

    Parameters
    ----------
    peaks : dict
        ``{"A": PeakList, "B": PeakList}`` после калибровки.
    roots_mz, oxygen : array-like
        Теоретическая m/z и число атомов O каждого корня.
    virtual : array-like of bool, optional
        Корни, которых нет в исходном спектре.
    bias : dict, optional
        ``{exp: array (n_roots, max_steps)}`` — добавки к весам ступеней.
    """
    roots_mz = np.asarray(roots_mz, dtype=float)
    oxygen = np.asarray(oxygen, dtype=int)
    n = len(roots_mz)
    virtual = np.zeros(n, bool) if virtual is None else np.asarray(virtual, bool)
    chains: dict = {}
    alternatives, capacity = {}, {}
    for exp in "AB":
        q = peaks[exp]
        if len(q) < 3 or not n:
            continue
        density = _density(q, q.mz)
        alt = _alternatives(q, exp, roots_mz, density, params)
        wide = broadening(q, params.profile.resolution_power)
        cap = np.where(
            (wide > params.profile.wide_fraction) & (np.nan_to_num(q.snr) > 10), 2, 1
        )
        weak = q.snr < 6
        floor = float(np.median(q.intensity[weak]) if weak.any() else q.intensity.min())
        limit = np.minimum(oxygen // 2 if exp == "A" else oxygen, params.max_steps[exp])
        sigma, ppm = params.profile.sigma_ppm[exp], params.profile.window_ppm
        for r in range(n):
            steps, missed = [], 0
            for k in range(1, limit[r] + 1):
                x = roots_mz[r] + k * SHIFT[exp]
                if x > q.mz[-1] * (1 + ppm * 1e-6):
                    break
                lo, hi = q.window(x, ppm)
                missed = 0 if hi > lo else missed + 1
                if missed > 1:
                    break
                dev = (q.mz[lo:hi] - x) / x * 1e6
                w = _log_mass(dev, sigma, density[lo:hi]) + params.ln_step
                steps.append([(int(p), float(v)) for p, v in zip(range(lo, hi), w)])
            while steps and not steps[-1]:
                steps.pop()
            if not steps:
                continue
            gaps = []
            for k in range(len(steps)):
                near = [
                    q.intensity[p]
                    for i in (k - 1, k + 1)
                    if 0 <= i < len(steps)
                    for p, _ in steps[i]
                ]
                # Чем слабее соседи, тем вероятнее, что ступень ниже порога.
                lack = np.log(np.mean(near) / floor) if near else 0.0
                gaps.append(float(params.gap_cost * np.clip(lack, 0.5, 1.5)))
            extra = [0.0] * len(steps)
            if bias is not None:
                extra = [float(v) for v in bias[exp][r][: len(steps)]]
            chains[(r, exp)] = Chain(r, exp, steps, gaps, extra)
            for step in steps:
                for p, _ in step:
                    alternatives[(exp, p)] = [float(v) for v in alt[p] if v > NEVER]
                    capacity[(exp, p)] = int(cap[p])

    parent = list(range(n))
    owner: dict = {}
    for (r, exp), chain in chains.items():
        for step in chain.steps:
            for p, _ in step:
                first = owner.setdefault((exp, p), r)
                parent[_find(parent, r)] = _find(parent, first)
    groups: dict = {}
    for key in chains:
        groups.setdefault(_find(parent, key[0]), []).append(key)
    problems = []
    for keys in groups.values():
        roots = sorted({r for r, _ in keys})
        used = {
            (exp, p) for r, exp in keys for s in chains[(r, exp)].steps for p, _ in s
        }
        problems.append(
            Problem(
                roots=roots,
                oxygen={
                    r: int(oxygen[r]) if params.use_oxygen else 10**6 for r in roots
                },
                root_cost={
                    r: params.virtual_cost if virtual[r] else 0.0 for r in roots
                },
                chains={key: chains[key] for key in keys},
                alternatives={key: alternatives[key] for key in used},
                capacity={key: capacity[key] for key in used},
            )
        )
    return problems
