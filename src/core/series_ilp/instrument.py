"""Профиль прибора: всё, что зависит от масс-спектрометра и пробоподготовки."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from .peaks import HD_SHIFT, SHIFT, PeakList, robust_sigma

SCHEMA_VERSION = 1


@dataclass
class InstrumentProfile:
    """Параметры, оценённые по данным; ключи ``A`` и ``B`` — опыты.

    Attributes
    ----------
    sigma_ppm : dict
        Ошибка масс после калибровки.
    rho_hd, s_hd : dict
        Отношение соседних ступеней лестницы H/D ``I(+2D)/I(+1D)`` и разброс
        его логарифма.
    r400 : float
        Медианное разрешение, приведённое к m/z 400.
    resolution_power : float
        Показатель ``R ∝ (m/z)^-p``: 0.5 для Orbitrap, 1 для FT-ICR, 0 для TOF.
    wide_fraction : float
        Уширение, при котором пик может принадлежать двум ионам.
    """

    name: str = "orbitrap-elite-default"
    sigma_ppm: dict = field(default_factory=lambda: {"A": 0.33, "B": 0.33})
    rho_hd: dict = field(default_factory=lambda: {"A": 0.80, "B": 0.83})
    s_hd: dict = field(default_factory=lambda: {"A": 0.35, "B": 0.35})
    r400: float = 410_000.0
    resolution_power: float = 0.5
    wide_fraction: float = 0.25
    n_hd: dict = field(default_factory=lambda: {"A": 0, "B": 0})
    datasets: list = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION

    @property
    def window_ppm(self) -> float:
        """Полуширина окна поиска: 3 сигмы, но не уже 0.5 ppm."""
        return max(0.5, 3 * max(self.sigma_ppm.values()))

    def save(self, path) -> None:
        Path(path).write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path) -> "InstrumentProfile":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        version = data.get("schema_version")
        if version != SCHEMA_VERSION:
            raise ValueError(f"Профиль прибора: неизвестная версия схемы {version!r}")
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Профиль прибора: неизвестные поля {sorted(unknown)}")
        profile = cls(**data)
        for key in ("sigma_ppm", "rho_hd", "s_hd"):
            values = getattr(profile, key)
            if set(values) != {"A", "B"} or min(values.values()) <= 0:
                raise ValueError(f"Профиль прибора: некорректное поле {key}")
        return profile


def hd_ladder(peaks: PeakList, roots_mz, exp: str, tol_ppm=0.7, snr_min=5.0):
    """Логарифмы ``I(+2D)/I(+1D)`` у корня и первой ступени.

    Берутся только +1 и +2: добавление группы даёт ровно три D, поэтому новая
    ступень попасть в эти позиции не может. Позиция +3 с ней совпадает.
    """
    out = []
    if len(peaks) < 3:
        return np.array([])
    for k in (0, 1):
        x = np.asarray(roots_mz, dtype=float) + k * SHIFT[exp]
        a, da = peaks.nearest(x + HD_SHIFT)
        b, db = peaks.nearest(x + 2 * HD_SHIFT)
        ok = (np.abs(da) < tol_ppm) & (np.abs(db) < tol_ppm)
        ok &= np.nan_to_num(peaks.snr[b]) > snr_min
        out.append(np.log(peaks.intensity[b] / peaks.intensity[a])[ok])
    return np.concatenate(out)


def resolution_at_400(peaks: PeakList, power=0.5) -> np.ndarray:
    return peaks.resolution * (peaks.mz / 400.0) ** power


def broadening(peaks: PeakList, power=0.5) -> np.ndarray:
    """Относительное уширение пика против тренда ``R(m/z)`` того же спектра."""
    r400 = resolution_at_400(peaks, power)
    ok = np.isfinite(r400) & (np.nan_to_num(peaks.snr) > 20)
    if ok.sum() < 50 or np.ptp(r400[ok]) < 1:
        return np.zeros(len(peaks))
    x = (peaks.mz - 400.0) / 100.0
    coef = np.polyfit(x[ok], r400[ok], 1)
    limit = 0.1 * np.median(r400[ok])
    for _ in range(4):
        near = ok & (np.abs(r400 - np.polyval(coef, x)) < limit)
        if near.sum() < 20:
            return np.zeros(len(peaks))
        coef = np.polyfit(x[near], r400[near], 1)
    return np.nan_to_num(np.polyval(coef, x) / r400 - 1)


def estimate_profile(samples, name="custom", base=None, min_hd=30):
    """Оценить профиль по нескольким образцам.

    ``samples`` — последовательность словарей с ключами ``name``, ``roots``
    (m/z корней), ``peaks`` (``{"A": PeakList, "B": PeakList}`` после
    калибровки) и ``calibration`` (``{"A": CalibrationInfo, ...}``). Величина,
    для которой данных мало, берётся из ``base``.
    """
    base = base or InstrumentProfile()
    out = InstrumentProfile(
        name=name,
        r400=base.r400,
        resolution_power=base.resolution_power,
        wide_fraction=base.wide_fraction,
    )
    r400 = []
    for exp in "AB":
        sigma = [
            s["calibration"][exp].sigma
            for s in samples
            if s["calibration"][exp].applied
        ]
        # Нулевая ошибка (синтетика, округление) сделала бы веса бесконечными.
        out.sigma_ppm[exp] = max(0.05, *sigma) if sigma else base.sigma_ppm[exp]
        ladders = [hd_ladder(s["peaks"][exp], s["roots"], exp) for s in samples]
        ladder = np.concatenate(ladders) if ladders else np.array([])
        out.n_hd[exp] = int(len(ladder))
        if len(ladder) >= min_hd:
            out.rho_hd[exp] = float(np.exp(np.median(ladder)))
            # Разброс оценён по сильным пикам; ступени серии слабее.
            out.s_hd[exp] = max(0.2, 1.5 * robust_sigma(ladder))
        else:
            out.rho_hd[exp], out.s_hd[exp] = base.rho_hd[exp], base.s_hd[exp]
        for s in samples:
            peaks = s["peaks"][exp]
            good = np.isfinite(peaks.resolution) & (np.nan_to_num(peaks.snr) > 20)
            r400.append(resolution_at_400(peaks, base.resolution_power)[good])
    r400 = np.concatenate(r400) if r400 else np.array([])
    if len(r400) >= 50:
        out.r400 = float(np.median(r400))
    out.datasets = [s["name"] for s in samples]
    return out
