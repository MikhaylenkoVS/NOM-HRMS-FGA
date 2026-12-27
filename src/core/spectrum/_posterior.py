"""Назначение формул по апостериорной вероятности с учётом заряда иона.

Каждый пик объясняется одной из гипотез: формула CHO/CHON/CHOS как
``[M-H]-`` или ``[M-2H]2-`` либо «нет формулы». Вероятность складывается из

* доли класса формул среди пиков такой же силы и массы (оценивается по
  самому спектру EM-алгоритмом, а не задаётся);
* числа формул класса на 1 Да: чем гуще решётка, тем дешевле совпадение;
* отклонения массы с погрешностью, зависящей от S/N;
* положения пика 13C: +1.00335 Да при z = 1 и +0.50168 Да при z = 2.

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


def _design(mz, lo, hi):
    return np.vander((np.clip(mz, lo, hi) - 500.0) / 300.0, _DEGREE + 1)


def posterior(mz, snr, iso1, iso2, lattice: Lattice) -> pd.DataFrame:
    """Лучшая гипотеза каждого пика: ``P``, ``index`` в решётке, ``ppm``."""
    window = CFG["window_ppm"]
    lo = np.searchsorted(lattice.mz, mz * (1 - window * 1e-6))
    hi = np.searchsorted(lattice.mz, mz * (1 + window * 1e-6))
    size = hi - lo
    row = np.repeat(np.arange(len(mz)), size)
    idx = np.arange(size.sum()) - np.repeat(np.cumsum(size) - size, size)
    idx += np.repeat(lo, size)
    out = pd.DataFrame({"P": 0.0, "index": -1, "ppm": np.nan}, index=range(len(mz)))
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

    for _ in range(CFG["iterations"]):
        s = sigma[level[row]]
        dev = ppm - (design @ drift)[row]
        with np.errstate(divide="ignore"):
            log_p = np.log(share[group[row], cls])
        log_p = log_p + prior + isotope - 0.5 * (dev / s) ** 2 - np.log(s * 2.5066)
        p = np.exp(log_p)
        total = np.bincount(row, p, len(mz)) + none[group] * noise
        p = p / total[row]
        rest = none[group] * noise / total
        for g in range(12):
            z = group[row] == g
            # Класс без хотя бы одного ожидаемого пика исключается.
            n = np.maximum(np.bincount(cls[z], p[z], len(codes)) - 1.0, 0.0)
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
            z = cho & (level[row] == g)
            spread = ((p[z] * resid[z]).sum() + 5 * 0.04) / (p[z].sum() + 5)
            sigma[g] = np.clip(np.sqrt(spread), 0.06, 0.6)

    order = np.lexsort((-p, row))
    first = order[np.r_[True, np.diff(row[order]) > 0]]
    out.loc[row[first], "P"] = p[first]
    out.loc[row[first], "index"] = idx[first]
    out.loc[row[first], "ppm"] = (ppm - (design @ drift)[row])[first]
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
    best = posterior(
        mz[pick],
        snr[pick],
        _isotope_ratio(mz, intensity, C13_STEP)[pick],
        _isotope_ratio(mz, intensity, C13_STEP / 2)[pick],
        lattice,
    )
    chosen = accept(best["P"].to_numpy(), CFG["fdr"])

    n = len(mz)
    col = {
        "brutto": np.full(n, None, dtype=object),
        "assign": np.zeros(n, dtype=bool),
        "formula_P": np.full(n, np.nan),
        "formula_ppm": np.full(n, np.nan),
        "ion_charge": np.zeros(n, dtype=int),
        "dianion_brutto": np.full(n, None, dtype=object),
        "iso_status": np.full(n, "", dtype=object),
        "iso_satellite_of": np.full(n, None, dtype=object),
        "iso_satellite_label": np.full(n, None, dtype=object),
    }
    for i, k in enumerate(pick):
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
        "singly": int(col["assign"].sum()),
        "doubly": int((col["ion_charge"][pick] == 2).sum()),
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
