"""Проверка отдельных сканов перед усреднением.

Усреднение предполагает, что шкала масс у всех сканов общая. Если это не так,
скан со сдвигом даёт у каждого сильного пика плечо, а скан без сигнала только
добавляет шум. Модуль измеряет сдвиг каждого скана по сильным общим пикам и
решает, что с ним делать:

* ``keep``  — оставить как есть;
* ``align`` — умножить массы на :attr:`ScanVerdict.factor` и усреднять;
* ``drop``  — не усреднять.

Эталон — медиана масс по самим сканам, поэтому общий сдвиг файла здесь не
виден и не исправляется: это задача калибровки. Скан, у которого мало общих
пиков с остальными, остаётся: на хроматографическом градиенте это норма.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

#: Окно поиска опорного пика в скане, ppm.
WINDOW_PPM = 10.0
#: Опорный пик: S/N не ниже этого значения.
ANCHOR_SNR = 10.0
#: Сколько самых сильных опорных пиков брать.
MAX_ANCHORS = 1000
#: Меньше общих пиков — сдвиг не оценивается.
MIN_ANCHORS = 20
#: Сдвиг меньше этого не исправляется, ppm.
MIN_SHIFT_PPM = 0.2
#: Сдвиг должен превышать свою стандартную ошибку во столько раз.
SHIFT_SIGMA = 5.0
#: Разброс остатка, при котором у скана нет одного общего сдвига, ppm.
MAX_SPREAD_PPM = 0.2
#: То же относительно типичного разброса в этом файле.
SPREAD_RATIO = 2.0
#: Доля медианного TIC: ниже — сигнала нет.
NO_SIGNAL = 0.05
#: Доля медианного TIC: ниже сдвинутый скан не выравнивается, а исключается.
WEAK_SIGNAL = 0.5


@dataclass(frozen=True)
class ScanVerdict:
    """Решение по одному скану и числа, на которых оно основано."""

    scan: int
    action: str
    reason: str
    tic_ratio: float
    n_anchors: int
    shift_ppm: float
    spread_ppm: float

    @property
    def factor(self) -> float:
        """Множитель масс; 1.0, если скан не выравнивается."""
        return 1.0 / (1.0 + self.shift_ppm * 1e-6) if self.action == "align" else 1.0

    def __str__(self) -> str:
        return (
            f"скан {self.scan}: {self.action} — {self.reason} "
            f"(TIC {self.tic_ratio:.2f}, опорных {self.n_anchors}, "
            f"сдвиг {self.shift_ppm:+.2f} ppm, разброс {self.spread_ppm:.2f})"
        )


def _deviations(peaks: Sequence[np.ndarray], tic: np.ndarray) -> np.ndarray:
    """Отклонения опорных пиков от медианы по сканам, ppm (сканы × пики)."""
    strong = []
    for table in peaks:
        table = np.asarray(table, dtype=float).reshape(3, -1)
        table = table[:, table[1] >= ANCHOR_SNR * table[2]]
        strong.append(table[:, np.argsort(table[0])])

    reference = strong[int(np.argmax(tic))]
    top = np.argsort(reference[1])[-MAX_ANCHORS:]
    anchors = np.sort(reference[0][top])

    found = np.full((len(peaks), anchors.size), np.nan)
    for row, table in zip(found, strong):
        mass = table[0]
        if mass.size == 0 or anchors.size == 0:
            continue
        right = np.clip(np.searchsorted(mass, anchors), 0, mass.size - 1)
        left = np.maximum(right - 1, 0)
        nearest = np.where(
            np.abs(mass[left] - anchors) < np.abs(mass[right] - anchors), left, right
        )
        delta = (mass[nearest] / anchors - 1.0) * 1e6
        row[:] = np.where(np.abs(delta) <= WINDOW_PPM, delta, np.nan)

    common = np.isfinite(found).sum(axis=0) > len(peaks) / 2
    found = found[:, common]
    return found - np.nanmedian(found, axis=0) if found.size else found


def check_scans(
    numbers: Sequence[int], peaks: Sequence[np.ndarray], tic: Sequence[float]
) -> list[ScanVerdict]:
    """Проверить сканы одного усреднения.

    ``peaks[i]`` — массив ``3 × n``: масса, интенсивность, шум центроидов.
    Меньше трёх сканов сравнивать не с чем: все остаются.
    """
    if not len(numbers) == len(peaks) == len(tic):
        raise ValueError("numbers, peaks и tic должны быть одной длины")
    tic = np.asarray(tic, dtype=float)
    if len(numbers) < 3:
        return [
            ScanVerdict(int(n), "keep", "мало сканов", 1.0, 0, 0.0, 0.0)
            for n in numbers
        ]

    middle = float(np.median(tic))
    ratio = tic / middle if middle > 0 else np.ones(len(tic))

    shifts, spreads, counts = [], [], []
    for row in _deviations(peaks, tic):
        row = row[np.isfinite(row)]
        counts.append(row.size)
        shift = float(np.median(row)) if row.size else 0.0
        shifts.append(shift)
        spreads.append(
            1.4826 * float(np.median(np.abs(row - shift))) if row.size else 0
        )
    typical = float(np.median(spreads)) if spreads else 0.0

    verdicts = []
    for number, rel, n, shift, spread in zip(numbers, ratio, counts, shifts, spreads):
        if rel < NO_SIGNAL:
            action, reason = "drop", "нет сигнала"
        elif n < MIN_ANCHORS:
            action, reason = "keep", "мало общих пиков, сдвиг не оценён"
        elif spread > max(MAX_SPREAD_PPM, SPREAD_RATIO * typical):
            action, reason = "drop", "нет единого сдвига масс"
        elif abs(shift) < max(MIN_SHIFT_PPM, SHIFT_SIGMA * spread / np.sqrt(n)):
            action, reason = "keep", "в норме"
        elif rel < WEAK_SIGNAL:
            action, reason = "drop", "сдвиг при потере сигнала"
        else:
            action, reason = "align", "единый сдвиг масс"
        verdicts.append(
            ScanVerdict(int(number), action, reason, float(rel), n, shift, spread)
        )
    return verdicts
