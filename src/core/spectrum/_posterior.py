"""Назначение формул по апостериорной вероятности с учётом заряда иона.

Каждый пик объясняется одной из гипотез: формула CHO/CHON/CHOS как
``[M-H]-`` или ``[M-2H]2-`` либо «нет формулы». Вероятность складывается из

* доли класса формул среди пиков такой же силы и массы (оценивается по
  самому спектру EM-алгоритмом, а не задаётся);
* числа формул класса на 1 Да: чем гуще решётка, тем дешевле совпадение;
* отклонения массы с погрешностью, зависящей от S/N;
* положения пика 13C: +1.00335 Да при z = 1 и +0.50168 Да при z = 2.
  Если место 13C закрыто более сильным соседом, его отсутствие не штрафуется.

``[M-H]-`` состава X и ``[M-2H]2-`` состава 2X имеют одинаковое m/z. Когда
изотопы их не различают, состав записывается в ``formula_family`` без выбора
заряда; в серии такие пики не идут.

P, F, Cl, Br, I не рассматриваются: масса с точностью 0.1-0.3 ppm их не
доказывает, а перебор даёт десятки случайных совпадений на пик.
Нужны приборный шум и отрицательный режим ``[M-H]-``.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

import numpy as np
import pandas as pd

from src.configs import FORMULA_SEARCH_CFG

from ._chem import _counts_to_str
from ._constants import ATOMIC_MASS

CFG = FORMULA_SEARCH_CFG["posterior"]
PROTON = 1.00727646688
C13_STEP = 1.0033548
C13_RATIO = 0.0108
_DEGREE = 3
# Коды классов [M-H]- CHO, CHON, CHOS и шаги рядов CH2, O, H2, CO2, CO.
_SERIES_CODES = (100, 110, 101)
_SERIES_STEPS = (14.01565006, 15.99491462, 2.01565006, 43.98982924, 27.99491462)


@dataclass(frozen=True)
class Lattice:
    """Все допустимые ионы, отсортированные по m/z."""

    mz: np.ndarray
    counts: np.ndarray  # столбцы C, H, O, N, S
    charge: np.ndarray
    code: np.ndarray
    per_class: dict


@lru_cache(maxsize=4)
def build_lattice(mz_max: float, ranges: tuple, max_hc: float, max_oc: float):
    """Перечислить ионы. Пределы числа атомов для z = 2 удваиваются."""
    limits = {el: (int(lo), int(hi)) for el, lo, hi in ranges}
    c_max = min(2 * limits["C"][1], 100)
    o_max = min(2 * limits["O"][1], 50)
    c, h, o = np.meshgrid(
        np.arange(max(4, limits["C"][0]), c_max + 1),
        np.arange(2, 2 * c_max + 5),
        np.arange(limits["O"][0], o_max + 1),
        indexing="ij",
    )
    c, h, o = c.ravel(), h.ravel(), o.ravel()
    keep = (h <= np.minimum(2 * c + 4, max_hc * c)) & (o <= max_oc * c)
    keep &= h >= CFG["min_hc"] * c
    c, h, o = c[keep], h[keep], o[keep]
    base = c * ATOMIC_MASS["C"] + h * ATOMIC_MASS["H"] + o * ATOMIC_MASS["O"]

    parts = []
    n_top = min(CFG["max_n"], limits.get("N", (0, 0))[1])
    s_top = min(CFG["max_s"], limits.get("S", (0, 0))[1])
    for n in range(n_top + 1):
        for s in range(s_top + 1):
            mass = base + n * ATOMIC_MASS["N"] + s * ATOMIC_MASS["S"]
            dbe2 = 2 * c + 2 + n - h
            ok = (dbe2 >= 0) & (dbe2 % 2 == 0)
            for z in (1, 2):
                mz = (mass - z * PROTON) / z
                fit = ok & (mz > 100) & (mz < mz_max) & (c <= z * limits["C"][1])
                fit &= (h <= z * limits["H"][1]) & (o <= z * limits["O"][1])
                if z == 2:
                    fit &= mz > CFG["dianion_min_mz"]
                k = np.flatnonzero(fit)
                block = np.column_stack(
                    [c[k], h[k], o[k], np.full(len(k), n), np.full(len(k), s)]
                )
                parts.append((mz[k], block, np.full(len(k), z)))
    mz = np.concatenate([p[0] for p in parts])
    counts = np.vstack([p[1] for p in parts]).astype(np.int16)
    charge = np.concatenate([p[2] for p in parts])
    order = np.argsort(mz, kind="stable")
    mz, counts, charge = mz[order], counts[order], charge[order]
    code = 100 * charge + 10 * counts[:, 3] + counts[:, 4]
    per_class = {int(k): mz[code == k] for k in np.unique(code)}
    return Lattice(mz, counts, charge, code, per_class)


def _peak_at(mz, intensity, target, ppm):
    """Индекс самого сильного из двух ближайших пиков в окне, иначе -1."""
    j = np.searchsorted(mz, target)
    best = np.full(len(target), -1)
    for k in (j - 1, j):
        k = np.clip(k, 0, len(mz) - 1)
        hit = np.abs(mz[k] - target) <= target * ppm * 1e-6
        better = hit & ((best < 0) | (intensity[k] > intensity[best]))
        best = np.where(better, k, best)
    return best


def _isotope_ratio(mz, intensity, step):
    j = _peak_at(mz, intensity, mz + step, CFG["isotope_ppm"])
    return np.where(j >= 0, intensity[j] / intensity, 0.0)


def _isotope_masked(mz, intensity, z):
    """Место 13C закрыто соседом сильнее ожидаемого спутника.

    Ближе ~2.3 ширин пика Orbitrap (2.2 мДа при m/z 400, рост как m^1.5)
    слабый пик сливается с сильным и в списке отсутствует; до 3.5 мДа рядом с
    соседом сильнее втрое он ещё виден, но занижен.
    """
    target = mz + C13_STEP / z
    reach = CFG["isotope_mask_mda"] * 1e-3 * (target / 400.0) ** 1.5
    wide = 1.6 * reach
    own = target * CFG["isotope_ppm"] * 1e-6
    expected = intensity * C13_RATIO * mz * z / 20
    lo = np.searchsorted(mz, target - wide)
    hi = np.searchsorted(mz, target + wide)
    masked = np.zeros(len(mz), dtype=bool)
    for step in range(int((hi - lo).max(initial=0))):
        k = np.minimum(lo + step, len(mz) - 1)
        gap = np.abs(mz[k] - target)
        need = np.where(gap < reach, expected, 3 * expected)
        masked |= (lo + step < hi) & (gap > own) & (intensity[k] > need)
    return masked


def _nearest(grid, x):
    j = np.clip(np.searchsorted(grid, x), 1, len(grid) - 1)
    return np.where(x - grid[j - 1] < grid[j] - x, j - 1, j)


def local_offset(mz, intensity, snr, lattice):
    """Остаточный сдвиг масс (ppm) вдоль спектра по надёжным ``[M-H]-`` CHO.

    Общая калибровка — гладкий полином, а у склеенных спектров есть скачки на
    границах сегментов и уход на краях. Опоры: пики S/N > 10 с 13C нужной силы
    и без пика на полушаге (не z = 2); ниже m/z 260, где 13C слаб, — все пики
    S/N > 10. Сдвиг прослеживается окнами от m/z 430 к краям, затем берётся
    скользящая медиана по 21 опоре.
    """
    grid = lattice.per_class.get(100, np.empty(0))
    zero = np.zeros(len(mz))
    if len(grid) < 2:
        return zero
    carbon = mz / 20.0
    first = _isotope_ratio(mz, intensity, C13_STEP) / (C13_RATIO * carbon)
    half = _isotope_ratio(mz, intensity, C13_STEP / 2)
    good = (first > 0.6) & (first < 1.8) & (half < 0.03)
    ref = (snr > 10) & (good | (mz < 260))
    x = mz[ref]
    if len(x) < 30:
        return zero

    def deviation(shift):
        y = x * (1 + shift * 1e-6)
        return (grid[_nearest(grid, y)] - x) / x * 1e6

    centers, track = [], []
    for step in (15.0, -15.0):
        last, center = 0.0, 430.0
        while x[0] - 15 < center < x[-1] + 15:
            dev = deviation(last)
            z = (np.abs(x - center) < 15) & (np.abs(dev - last) < 0.8)
            if z.sum() >= 6:
                core = np.median(dev[z])
                close = z & (np.abs(dev - core) < 0.4)
                if close.sum() >= 5:
                    last = float(np.median(dev[close]))
            centers.append(center)
            track.append(last)
            center += step
    order = np.argsort(centers)
    rough = np.interp(x, np.array(centers)[order], np.array(track)[order])
    dev = (grid[_nearest(grid, x * (1 + rough * 1e-6))] - x) / x * 1e6
    keep = np.abs(dev - rough) < 0.5
    x, dev = x[keep], dev[keep]
    if len(x) < 30:
        return zero
    half_window = 10
    local = np.array(
        [
            np.median(dev[max(0, i - half_window) : i + half_window + 1])
            for i in range(len(x))
        ]
    )
    return np.interp(mz, x, local)


def weak_offset(mz, snr, lattice):
    """Сдвиг масс (ppm) слабых пиков относительно сильных того же m/z.

    Калибровка держится на сильных пиках, а у слабых центр систематически
    смещён: на краю диапазона до 0.3-0.5 ppm. Опоры: однозарядные CHO, CHON и
    CHOS в пределах 1.2 ppm, у которых на местах не меньше шести из десяти
    соседей по рядам CH2, O, H2, CO2 и CO. Сдвиг сглаживается по m/z и ln(S/N)
    и стягивается к нулю там, где опор мало.
    """
    zero = np.zeros(len(mz))
    if len(mz) < 100:
        return zero
    refs, devs = [], []
    for code in _SERIES_CODES:
        grid = lattice.per_class.get(code, np.empty(0))
        if len(grid) < 2:
            continue
        target = grid[_nearest(grid, mz)]
        dev = (target - mz) / mz * 1e6
        near = np.flatnonzero(np.abs(dev) < 1.2)
        count = np.zeros(len(near), dtype=int)
        for step in _SERIES_STEPS:
            for sign in (1, -1):
                q = target[near] + sign * step
                count += np.abs(mz[_nearest(mz, q)] - q) / q * 1e6 < 1.0
        refs.append(near[count >= 6])
        devs.append(dev[near[count >= 6]])
    if sum(map(len, refs)) < 100:
        return zero
    ref, dev = np.concatenate(refs), np.concatenate(devs)
    level = np.log(np.maximum(snr, 1.0))
    a, b, value = mz[ref], level[ref], dev

    def smooth(x, y, weight):
        out = np.empty(len(x))
        for i in range(0, len(x), 1000):
            u = (x[i : i + 1000, None] - a) / 40.0
            v = (y[i : i + 1000, None] - b) / 0.35
            w = np.exp(-0.5 * (u * u + v * v)) * weight
            out[i : i + 1000] = (w @ value) / (w.sum(axis=1) + 5.0)
        return out

    weight = np.ones(len(ref))
    for _ in range(3):
        resid = value - smooth(a, b, weight)
        # Вес Тьюки: чужие ряды далеко от общей линии не учитываются.
        weight = np.clip(1 - (resid / 0.7) ** 2, 0, None) ** 2
    return smooth(mz, level, weight)


def _crowded(mz, intensity):
    """Рядом сосед впятеро сильнее: центр слабого пика сдвинут интерференцией."""
    reach = 2 * CFG["isotope_mask_mda"] * 1e-3 * (mz / 400.0) ** 1.5
    lo, hi = np.searchsorted(mz, mz - reach), np.searchsorted(mz, mz + reach)
    out = np.zeros(len(mz), dtype=bool)
    for step in range(int((hi - lo).max(initial=0))):
        k = np.minimum(lo + step, len(mz) - 1)
        out |= (lo + step < hi) & (intensity[k] > 5 * intensity)
    return out


def find_c13(mz, intensity):
    """Для каждого пика: индекс родителя, если это его сателлит 13C, и заряд."""
    parent = np.full(len(mz), -1)
    charge = np.zeros(len(mz), dtype=int)
    for z in (1, 2):
        j = _peak_at(mz, intensity, mz - C13_STEP / z, CFG["isotope_ppm"])
        ratio = intensity / intensity[j]
        mass = mz * z
        ok = (j >= 0) & (parent < 0)
        # Число атомов C в органическом ионе — от m/20 до m/14.
        ok &= ratio > 0.35 * C13_RATIO * mass / 20
        ok &= ratio < 1.8 * C13_RATIO * mass / 14
        parent[ok], charge[ok] = j[ok], z
    return parent, charge


def _local_density(mz):
    """Плотность пиков на Да при таком же дефекте массы (±10 мДа, ±7 Да).

    Фон сравнивается с населённостью своей полосы дефектов, а не со всей
    шкалой: иначе любое попадание в органическую полосу выглядит значимым.
    """
    near = np.zeros(len(mz))
    for i in range(-7, 8):
        near += np.searchsorted(mz, mz + i + 0.01) - np.searchsorted(mz, mz + i - 0.01)
    total = np.searchsorted(mz, mz + 7.5) - np.searchsorted(mz, mz - 7.5)
    return 0.1 + 0.9 * (near - 1) / np.maximum(total, 1) / 0.02


def minor_satellites(mz, intensity, free, parents, counts, charge):
    """Спутники 13C2, 34S и 18O известных ионов среди пиков ``free``.

    Состав родителя известен, поэтому сила спутника предсказана; допуск
    0.5-1.8 от неё и 0.6 ppm. Возвращает ``{пик: (родитель, метка)}``.
    """
    c, o, s = (counts[:, i].astype(float) for i in (0, 2, 4))
    kinds = (
        ("13C2", 2 * C13_STEP, (C13_RATIO * c) ** 2 / 2),
        ("34S", 1.9957959, 0.0447 * s),
        ("18O", 2.0042449, 0.00205 * o),
    )
    found = {}
    for label, step, expected in kinds:
        target = mz[parents] + step / charge
        j = _peak_at(mz, intensity, target, 0.6)
        with np.errstate(divide="ignore", invalid="ignore"):
            ratio = intensity[j] / intensity[parents] / expected
        ok = (j >= 0) & (expected > 0) & free[j] & (ratio > 0.5) & (ratio < 1.8)
        for k in np.flatnonzero(ok):
            found.setdefault(int(j[k]), (int(parents[k]), label))
    return found


def hidden_dianions(mz, intensity, free, parents):
    """Пики 13C от 2X2-, чей основной пик совпал с сильным X-.

    Такой спутник стоит на +0.50168 Да от однозарядного пика и слабее, чем
    требовал бы чистый дианион, поэтому ``find_c13`` его не признаёт. У
    однозарядных ионов дробная часть массы 0.4-0.8 здесь не встречается.
    """
    j = _peak_at(mz, intensity, mz[parents] + C13_STEP / 2, 0.6)
    part = mz[j] % 1
    ok = (j >= 0) & free[j] & (part > 0.45) & (part < 0.75) & (mz[j] < 600)
    ok &= intensity[j] < intensity[parents]
    return {int(a): int(b) for a, b in zip(j[ok], parents[ok])}


def _design(mz, lo, hi):
    return np.vander((np.clip(mz, lo, hi) - 500.0) / 300.0, _DEGREE + 1)


def posterior(mz, snr, iso1, iso2, lattice: Lattice, masked=None, crowded=None):
    """Лучшая гипотеза каждого пика: ``P``, ``index`` в решётке, ``ppm``.

    ``P_family`` — сумма по гипотезам с тем же m/z (X- и 2X2-).
    ``crowded`` — пики с сильным соседом, для них погрешность массы больше.
    ``masked`` — пара масок «место 13C закрыто» для z = 1 и z = 2.
    """
    window = CFG["window_ppm"]
    lo = np.searchsorted(lattice.mz, mz * (1 - window * 1e-6))
    hi = np.searchsorted(lattice.mz, mz * (1 + window * 1e-6))
    size = hi - lo
    row = np.repeat(np.arange(len(mz)), size)
    idx = np.arange(size.sum()) - np.repeat(np.cumsum(size) - size, size)
    idx += np.repeat(lo, size)
    out = pd.DataFrame(
        {"P": 0.0, "index": -1, "ppm": np.nan, "P_family": 0.0}, index=range(len(mz))
    )
    if not len(row):
        return out
    ppm = (lattice.mz[idx] - mz[row]) / mz[row] * 1e6
    counts, charge = lattice.counts[idx], lattice.charge[idx]
    codes, cls = np.unique(lattice.code[idx], return_inverse=True)

    prior = np.empty(len(row))
    for k, code in enumerate(codes):
        z = cls == k
        x, grid = mz[row[z]], lattice.per_class[int(code)]
        n = np.searchsorted(grid, x + 0.5) - np.searchsorted(grid, x - 0.5)
        prior[z] = np.log(1e6 / x) - np.log(np.maximum(n, 1))
    noise = _local_density(mz)

    expected = C13_RATIO * counts[:, 0]
    seen = np.where(charge == 1, iso1[row], iso2[row]) / expected
    visible = expected * snr[row] > CFG["isotope_min_snr"]
    agree = (seen > 0.4) & (seen < 1.8)
    if masked is not None:
        hidden = np.where(charge == 1, masked[0][row], masked[1][row])
        visible &= agree | ~hidden
    isotope = np.where(visible, np.where(agree, 1.5, -3.0), 0.0)

    level = np.digitize(np.log2(snr), [1.5, 2.5, 3.5, 5.0, 7.0])
    group = level + 6 * (mz > 420)
    share = np.full((12, len(codes)), 0.5 / len(codes))
    none = np.full(12, 0.5)
    sigma = np.array([0.40, 0.30, 0.25, 0.20, 0.15, 0.15])
    cho = (counts[:, 3] + counts[:, 4]) == 0
    x_lo, x_hi = np.quantile(mz, [0.01, 0.99])
    design = _design(mz, x_lo, x_hi)
    drift = np.zeros(_DEGREE + 1)

    tail = np.where(visible & agree, CFG["mass_error_tail"], 0.0)
    extra = np.zeros(len(row))
    if crowded is not None:
        extra = CFG["crowded_ppm"] ** 2 * crowded[row]
    for _ in range(CFG["iterations"]):
        s = np.sqrt(sigma[level[row]] ** 2 + extra)
        dev = ppm - (design @ drift)[row]
        with np.errstate(divide="ignore"):
            log_p = np.log(share[group[row], cls])
        # Ошибки масс Orbitrap имеют тяжёлый хвост (доля tail втрое шире).
        # Он допускается, только если формулу подтверждает видимый пик 13C.
        core = (1 - tail) * np.exp(-0.5 * (dev / s) ** 2)
        core += tail / 3 * np.exp(-0.5 * (dev / (3 * s)) ** 2)
        with np.errstate(divide="ignore"):
            log_p = log_p + prior + isotope + np.log(core / (s * 2.5066))
        p = np.exp(log_p)
        total = np.bincount(row, p, len(mz)) + none[group] * noise
        p = p / total[row]
        rest = none[group] * noise / total
        pooled = np.bincount(cls, p, len(codes))
        pooled = pooled / (pooled.sum() + rest.sum())
        for g in range(12):
            z = group[row] == g
            # Класс без хотя бы одного ожидаемого пика исключается.
            # Один псевдопик по составу всего спектра: класс, редкий среди
            # самых сильных пиков, не получает нулевой вес.
            n = np.maximum(np.bincount(cls[z], p[z], len(codes)) - 1.0, 0.0) + pooled
            n_none = rest[group == g].sum()
            share[g] = (n + 1e-9) / (n.sum() + n_none + 1e-9)
            none[g] = (n_none + 1e-9) / (n.sum() + n_none + 1e-9)
        z = cho & (p > 1e-3)
        w, a = p[z] / s[z] ** 2, design[row[z]]
        drift = np.linalg.solve(
            (a * w[:, None]).T @ a + 3.0 * np.eye(_DEGREE + 1),
            (a * w[:, None]).T @ ppm[z],
        )
        resid = (ppm - (design @ drift)[row]) ** 2
        for g in range(6):
            z = cho & (level[row] == g) & (extra == 0)
            spread = ((p[z] * resid[z]).sum() + 5 * 0.04) / (p[z].sum() + 5)
            sigma[g] = np.clip(np.sqrt(spread), 0.06, 0.6)

    order = np.lexsort((-p, row))
    first = order[np.r_[True, np.diff(row[order]) > 0]]
    out.loc[row[first], "P"] = p[first]
    out.loc[row[first], "index"] = idx[first]
    out.loc[row[first], "ppm"] = (ppm - (design @ drift)[row])[first]
    best_ppm = np.full(len(mz), np.nan)
    best_ppm[row[first]] = ppm[first]
    same = np.abs(ppm - best_ppm[row]) < 1e-3
    out["P_family"] = np.bincount(row, p * same, len(mz))
    status = np.where(visible, np.where(agree, "confirmed", "inconsistent"), "")
    out["iso"] = "uninformative"
    out.loc[row[first], "iso"] = np.where(
        status[first] == "", "uninformative", status[first]
    )
    return out


def accept(p: np.ndarray, fdr: float) -> np.ndarray:
    """Наибольший список с ожидаемой долей ошибок не выше ``fdr`` и P > 0.5."""
    order = np.argsort(-p)
    errors = np.cumsum(1 - p[order]) / np.arange(1, len(p) + 1)
    good = np.flatnonzero((errors <= fdr) & (p[order] > 0.5))
    mask = np.zeros(len(p), dtype=bool)
    if len(good):
        mask[order[: good[-1] + 1]] = True
    return mask


def is_applicable(table: pd.DataFrame, ion_mode: str) -> bool:
    """Нужны приборный шум у всех пиков, [M-H]- и достаточная статистика."""
    if str(ion_mode).lower() != "[m-h]-" or "noise" not in table:
        return False
    noise = table["noise"].to_numpy(dtype=float)
    return len(noise) >= CFG["min_peaks"] and bool(
        np.isfinite(noise).all() and (noise > 0).all()
    )


def assign_posterior(src, search_config, mass_min=None, mass_max=None):
    """Аннотировать ``src.table`` формулами; вернуть ``(src, сводка)``.

    ``brutto`` получают только однозарядные ионы: от них строятся серии.
    Формула двухзарядного иона записывается в ``dianion_brutto``.
    """
    table = src.table
    order = np.argsort(table["mass"].to_numpy(dtype=float), kind="stable")
    mz = table["mass"].to_numpy(dtype=float)[order]
    intensity = table["intensity"].to_numpy(dtype=float)[order]
    snr = intensity / table["noise"].to_numpy(dtype=float)[order]
    parent, parent_z = find_c13(mz, intensity)

    use = parent < 0
    if mass_min is not None:
        use &= mz >= float(mass_min)
    if mass_max is not None:
        use &= mz <= float(mass_max)
    ranges = tuple((el, *search_config.ranges[el]) for el in "CHONS")
    lattice = build_lattice(
        float(np.ceil(mz.max() / 50) * 50 + 1),
        ranges,
        float(search_config.max_hc),
        float(search_config.max_oc),
    )
    pick = np.flatnonzero(use)
    offset = local_offset(mz, intensity, snr, lattice)
    if CFG["weak_peak_shift"]:
        offset = offset + weak_offset(mz * (1 + offset * 1e-6), snr, lattice)
    best = posterior(
        (mz * (1 + offset * 1e-6))[pick],
        snr[pick],
        _isotope_ratio(mz, intensity, C13_STEP)[pick],
        _isotope_ratio(mz, intensity, C13_STEP / 2)[pick],
        lattice,
        [_isotope_masked(mz, intensity, z)[pick] for z in (1, 2)],
        _crowded(mz, intensity)[pick],
    )
    chosen = accept(best["P"].to_numpy(), CFG["fdr"])
    # Ниже m/z 200 доли зарядов перенесены с больших масс, поэтому 2X2- без
    # видимого 13C на полушаге не отличается от X-: заряд не выбирается.
    atoms = lattice.counts[best["index"].to_numpy()]
    twin = (atoms % 2 == 0).all(axis=1) & ((atoms[:, 1] + atoms[:, 3]) % 4 == 0)
    twin &= lattice.charge[best["index"].to_numpy()] == 2
    chosen &= ~(twin & (mz[pick] < 200) & (best["iso"] != "confirmed").to_numpy())
    family = accept(best["P_family"].to_numpy(), CFG["fdr"]) & ~chosen

    n = len(mz)
    col = {
        "brutto": np.full(n, None, dtype=object),
        "assign": np.zeros(n, dtype=bool),
        "formula_P": np.full(n, np.nan),
        "formula_ppm": np.full(n, np.nan),
        "ion_charge": np.zeros(n, dtype=int),
        "dianion_brutto": np.full(n, None, dtype=object),
        "formula_family": np.full(n, None, dtype=object),
        "dianion_share": np.full(n, np.nan),
        "iso_status": np.full(n, "", dtype=object),
        "iso_satellite_of": np.full(n, None, dtype=object),
        "iso_satellite_label": np.full(n, None, dtype=object),
    }
    for i, k in enumerate(pick):
        if family[i]:
            j = int(best["index"].iat[i])
            atoms = lattice.counts[j] * (2 // lattice.charge[j])
            text = _counts_to_str(*atoms.tolist(), element_order=tuple("CHONS"))
            col["formula_family"][k] = text
            col["formula_P"][k] = best["P_family"].iat[i]
            col["formula_ppm"][k] = best["ppm"].iat[i]
        if not chosen[i]:
            continue
        j = int(best["index"].iat[i])
        text = _counts_to_str(*lattice.counts[j].tolist(), element_order=tuple("CHONS"))
        z = int(lattice.charge[j])
        col["brutto" if z == 1 else "dianion_brutto"][k] = text
        col["assign"][k] = z == 1
        col["ion_charge"][k] = z
        col["formula_P"][k] = best["P"].iat[i]
        col["formula_ppm"][k] = best["ppm"].iat[i]
        col["iso_status"][k] = best["iso"].iat[i]
    for k in np.flatnonzero(parent >= 0):
        col["iso_satellite_of"][k] = float(mz[parent[k]])
        col["iso_satellite_label"][k] = "13C"
        col["ion_charge"][k] = parent_z[k]
    named = np.flatnonzero(chosen)
    rows = best["index"].to_numpy()[named]
    free = np.zeros(n, dtype=bool)
    free[pick[~chosen & ~family]] = True
    minor = minor_satellites(
        mz, intensity, free, pick[named], lattice.counts[rows], lattice.charge[rows]
    )
    for k, (source, label) in minor.items():
        col["iso_satellite_of"][k] = float(mz[source])
        col["iso_satellite_label"][k] = label
        col["ion_charge"][k] = col["ion_charge"][source]
    free[list(minor)] = False
    single = np.concatenate(
        [pick[named][lattice.charge[rows] == 1], pick[np.flatnonzero(family)]]
    )
    hidden = hidden_dianions(mz, intensity, free, single)
    carbon = np.zeros(n)
    carbon[pick] = lattice.counts[best["index"].to_numpy(), 0]
    carbon[pick] *= 2 / lattice.charge[best["index"].to_numpy()]
    for k, source in hidden.items():
        col["iso_satellite_of"][k] = float(mz[source])
        col["iso_satellite_label"][k] = "13C"
        col["ion_charge"][k] = 2
        share = intensity[k] / intensity[source] / (C13_RATIO * carbon[source])
        col["dianion_share"][source] = min(1.0, share)

    back = np.empty(n, dtype=int)
    back[order] = np.arange(n)
    for name, values in col.items():
        table[name] = values[back]
    table["iso_dev"] = np.nan
    table["iso_halogen_unconfirmed"] = False
    table["all_candidates"] = [
        [b] if isinstance(b, str) else [] for b in table["brutto"]
    ]
    p = best["P"].to_numpy()[chosen]
    info = {
        "peaks": n,
        "satellites": int((parent >= 0).sum()),
        "minor_satellites": len(minor),
        "hidden_dianions": len(hidden),
        "singly": int(col["assign"].sum()),
        "doubly": sum(text is not None for text in col["dianion_brutto"]),
        "charge_unknown": int(family.sum()),
        "min_p": float(p.min()) if len(p) else float("nan"),
        "expected_wrong": float((1 - p).sum()),
    }
    return src, info


def dianion_rows(table: pd.DataFrame, known) -> pd.DataFrame:
    """Формулы, найденные только как ``[M-2H]2-``: по строке на соединение."""
    if "dianion_brutto" not in table:
        return pd.DataFrame()
    rows = table[table["dianion_brutto"].notna()].copy()
    rows["brutto"] = rows["dianion_brutto"]
    rows = rows[~rows["brutto"].isin(set(known))]
    rows = rows.sort_values("intensity", ascending=False).drop_duplicates("brutto")
    keep = ["mass", "intensity", "brutto", "formula_P", "ion_charge", "iso_status"]
    return rows[keep].sort_values("mass").reset_index(drop=True)
