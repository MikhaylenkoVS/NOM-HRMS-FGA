"""Таблица пиков и внутренняя калибровка масс."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.configs import CHEM

#: Сдвиг m/z на одну группу: опыт А — COOH → COOCD3, опыт Б — OH → OCOCD3.
SHIFT = {
    "A": float(CHEM.derivatization_shifts["delta_cd3"]),
    "B": float(CHEM.derivatization_shifts["delta_cd3co"]),
}
C13_SHIFT = 1.00335484
HD_SHIFT = 1.00627675


@dataclass
class PeakList:
    """Пики, отсортированные по m/z. ``noise`` и ``resolution`` могут быть NaN."""

    mz: np.ndarray
    intensity: np.ndarray
    noise: np.ndarray
    resolution: np.ndarray
    mz_raw: np.ndarray

    def __len__(self) -> int:
        return len(self.mz)

    @property
    def snr(self) -> np.ndarray:
        return self.intensity / self.noise

    @classmethod
    def from_frame(cls, table: pd.DataFrame, snr_min: float = 3.0) -> "PeakList":
        """Построить из таблицы ``mass``, ``intensity`` [, ``noise``, ``resolution``].

        Без приборного шума он оценивается 5-м перцентилем интенсивностей:
        это нижняя граница, поэтому порог ``snr_min`` тогда не применяется.
        """
        table = table.sort_values("mass")
        mz = table["mass"].to_numpy(dtype=float)
        intensity = table["intensity"].to_numpy(dtype=float)
        nan = np.full(len(mz), np.nan)
        resolution = (
            table["resolution"].to_numpy(dtype=float)
            if "resolution" in table
            else nan.copy()
        )
        noise = table["noise"].to_numpy(dtype=float) if "noise" in table else nan
        ok = (intensity > 0) & np.isfinite(mz)
        if np.isfinite(noise).any():
            ok &= (noise > 0) & (intensity >= snr_min * noise)
        elif ok.any():
            noise = np.full(len(mz), float(np.percentile(intensity[ok], 5)))
        return cls(mz[ok].copy(), intensity[ok], noise[ok], resolution[ok], mz[ok])

    def window(self, x, ppm):
        """Границы индексов пиков в окне ``x ± ppm``."""
        half = x * ppm * 1e-6
        return (
            np.searchsorted(self.mz, x - half),
            np.searchsorted(self.mz, x + half, side="right"),
        )

    def nearest(self, x):
        """Индекс ближайшего пика и отклонение в ppm."""
        x = np.asarray(x, dtype=float)
        if len(self) < 2:
            j = np.zeros(x.shape, dtype=int)
        else:
            j = np.clip(np.searchsorted(self.mz, x), 1, len(self) - 1)
            left = np.abs(self.mz[j - 1] - x) < np.abs(self.mz[j] - x)
            j = np.where(left, j - 1, j)
        return j, (self.mz[j] - x) / x * 1e6


def robust_sigma(values) -> float:
    """Стандартное отклонение по медианному отклонению."""
    values = np.asarray(values, dtype=float)
    return float(1.4826 * np.median(np.abs(values - np.median(values))))


def _mode(values, half_width=0.4) -> float:
    grid = np.linspace(-4, 4, 321)
    return float(
        grid[np.argmax([(np.abs(values - c) < half_width).sum() for c in grid])]
    )


@dataclass
class CalibrationInfo:
    """Итог калибровки. ``sigma`` оценена по отложенной половине опор."""

    applied: bool
    n_refs: int
    sigma: float = float("nan")
    offset_ppm: float = float("nan")
    reason: str = ""


def calibrate(peaks: PeakList, refs, window_ppm=4.0, min_refs=80):
    """Исправить ошибку масс полиномом второй степени ``ppm(m/z)``.

    Опоры ``refs`` — теоретические m/z. Полином подбирается по чётным опорам,
    ``sigma`` считается по нечётным. Если опор мало, возвращаются исходные
    массы и ``applied=False``.
    """
    refs = np.unique(np.asarray(refs, dtype=float))
    if len(peaks) < 3:
        return peaks, CalibrationInfo(False, 0, reason="пустой спектр")
    refs = refs[(refs > peaks.mz[0]) & (refs < peaks.mz[-1])]
    j, dev = peaks.nearest(refs)
    strong = np.nan_to_num(peaks.snr[j]) > 8
    ok = (np.abs(dev) < window_ppm) & strong
    x, y = refs[ok], dev[ok]
    if len(x) < min_refs:
        return peaks, CalibrationInfo(
            False, len(x), reason=f"опор {len(x)}, нужно не меньше {min_refs}"
        )
    train = np.arange(len(x)) % 2 == 0
    # Начальное приближение: мода отклонений в перекрывающихся окнах по m/z.
    edges = np.quantile(x, np.linspace(0, 1, 9))
    centers, modes = [], []
    for lo, hi in zip(edges[:-2], edges[2:]):
        s = train & (x >= lo) & (x <= hi)
        if s.any():
            centers.append(x[s].mean())
            modes.append(_mode(y[s]))
    # Полином в сдвинутой и сжатой переменной: иначе матрица плохо обусловлена.
    mid, scale = float(x.mean()), float(np.ptp(x) / 2 or 1.0)

    def t(v):
        return (np.asarray(v) - mid) / scale

    coef = np.polyfit(t(centers), modes, 1)
    for width in (1.2, 0.9, 0.7, 0.6, 0.6):
        s = train & (np.abs(y - np.polyval(coef, t(x))) < width)
        if s.sum() < 10:
            return peaks, CalibrationInfo(False, len(x), reason="опоры не согласованы")
        coef = np.polyfit(t(x[s]), y[s], 2)
    rest = (y - np.polyval(coef, t(x)))[~train]
    core = rest[np.abs(rest) < 1]
    # Вне диапазона опор полином не экстраполируется.
    # Поправка измерена по текущим массам и применяется к ним же, поэтому
    # повторная калибровка безопасна.
    grid = np.clip(peaks.mz, x.min(), x.max())
    mz = peaks.mz / (1 + np.polyval(coef, t(grid)) * 1e-6)
    order = np.argsort(mz)
    out = PeakList(
        *(
            v[order]
            for v in (
                mz,
                peaks.intensity,
                peaks.noise,
                peaks.resolution,
                peaks.mz_raw,
            )
        )
    )
    return out, CalibrationInfo(
        True, len(x), robust_sigma(core), float(np.median(y[~train]))
    )
