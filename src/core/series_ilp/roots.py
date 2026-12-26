"""Опорные соединения исходного спектра для калибровки прибора.

Это не замена ``assign_formulas``: здесь нужны только надёжные формулы CHO
для калибровки и проверки модели, а не полный список соединений.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.core.spectrum import ATOMIC_MASS

from .peaks import C13_SHIFT, PeakList, calibrate

_MASS = {e: float(ATOMIC_MASS[e]) for e in "CHNOS"}
_PROTON = 1.007276466812


def reference_formulas(mz_min=240.0, mz_max=700.0) -> pd.DataFrame:
    """Формулы CHO, CHON1-2 и CHOS1 ионов [M-H]- в мягких границах состава NOM."""
    rows = []
    for s, n in ((0, 0), (0, 1), (0, 2), (1, 0)):
        for o in range(1, 26):
            for c in range(max(6, int(np.ceil(o / 1.1))), 51):
                heavy = c * _MASS["C"] + o * _MASS["O"]
                heavy += n * _MASS["N"] + s * _MASS["S"]
                if heavy > mz_max + _PROTON:
                    break
                h = np.arange(max(4, int(0.3 * c)), int(2.2 * c) + 3)
                h = h[(h + n) % 2 == 0]
                dbe = c - h / 2 + n / 2 + 1
                h = h[(dbe >= 0) & (dbe - o <= 10)]
                mz = heavy + h * _MASS["H"] - _PROTON
                ok = (mz > mz_min) & (mz < mz_max)
                rows += [(x, c, int(y), n, o, s) for x, y in zip(mz[ok], h[ok])]
    table = pd.DataFrame(rows, columns=["mz", "C", "H", "N", "O", "S"])
    return table.sort_values("mz", ignore_index=True)


def formula_text(row) -> str:
    """``{"C": 7, "H": 6, "O": 1}`` → ``C7H6O``."""
    return "".join(
        f"{e}{'' if row[e] == 1 else int(row[e])}" for e in "CHNOS" if row[e]
    )


def calibrate_source(peaks: PeakList, formulas: pd.DataFrame):
    """Калибровка исходного спектра по сильным пикам и ближайшим формулам CHO."""
    cho = formulas.loc[(formulas.N == 0) & (formulas.S == 0), "mz"].to_numpy()
    strong = peaks.mz[(np.nan_to_num(peaks.snr) > 30) & (peaks.mz < 600)]
    j = np.clip(np.searchsorted(cho, strong), 1, len(cho) - 1)
    j = np.where(np.abs(cho[j - 1] - strong) < np.abs(cho[j] - strong), j - 1, j)
    near = np.abs(cho[j] - strong) / strong * 1e6 < 3
    return calibrate(peaks, cho[j][near], window_ppm=3.0)


def assign_roots(peaks: PeakList, formulas, ppm=0.5, snr_min=6.0) -> pd.DataFrame:
    """Лучшая формула каждого пика.

    ``reliable`` — формула CHO, единственная CHO в окне, и изотоп 13C найден
    либо должен быть ниже порога обнаружения.
    """
    mass = formulas["mz"].to_numpy()
    hetero = (formulas["N"] + 2 * formulas["S"]).to_numpy()
    out = []
    for j in np.flatnonzero(np.nan_to_num(peaks.snr) >= snr_min):
        x = peaks.mz[j]
        lo, hi = np.searchsorted(mass, [x * (1 - ppm * 1e-6), x * (1 + ppm * 1e-6)])
        if lo == hi:
            continue
        parent, dev = peaks.nearest(x - C13_SHIFT)
        if abs(dev) < 1 and peaks.intensity[parent] > 4 * peaks.intensity[j]:
            continue
        dev = np.abs(x - mass[lo:hi]) / x * 1e6
        # Гетероатомная формула должна быть ближе на 0.4 ppm за атом N.
        row = formulas.iloc[lo + int(np.argmin(dev + 0.4 * hetero[lo:hi]))]
        iso, dev13 = peaks.nearest(x + C13_SHIFT)
        expected = peaks.intensity[j] * 0.0108 * row["C"]
        found = abs(dev13) < 1 and 0.4 < peaks.intensity[iso] / expected < 2.5
        weak = expected < 4 * peaks.noise[j]
        single = int((hetero[lo:hi] == 0).sum()) == 1
        reliable = row["N"] == 0 and row["S"] == 0 and single and (found or weak)
        out.append(
            dict(
                mz=row["mz"],
                intensity=peaks.intensity[j],
                snr=peaks.snr[j],
                formula=formula_text(row),
                reliable=bool(reliable),
                **{e: int(row[e]) for e in "CHNOS"},
            )
        )
    columns = ["mz", "intensity", "snr", "formula", "reliable", *"CHNOS"]
    table = pd.DataFrame(out, columns=columns)
    table = table.sort_values("intensity", ascending=False).drop_duplicates("formula")
    return table.sort_values("mz", ignore_index=True)
