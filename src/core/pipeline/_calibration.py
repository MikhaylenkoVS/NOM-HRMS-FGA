"""Этап пайплайна: внутренняя калибровка масс до назначения формул.

Окно назначения формул (±1 ppm по умолчанию) уже систематической ошибки
некоторых спектров, и тогда верная формула в него не попадает. Поправка
считается по сильным пикам исходного спектра и ближайшим формулам CHO.
"""

from __future__ import annotations

import numpy as np

from src.core.series_ilp.decoder import calibrate_derivatives
from src.core.series_ilp.peaks import CalibrationInfo, PeakList
from src.core.series_ilp.roots import (
    assign_roots,
    calibrate_source,
    reference_formulas,
)

#: Смещение, при котором без калибровки выводится предупреждение.
WARN_PPM = 0.5
NAMES = {"src": "исходный", "A": "CD3", "B": "CD3CO"}


def _shifted(spectrum, peaks: PeakList) -> object:
    """Копия спектра с поправкой, перенесённой на все пики, включая слабые."""
    out = spectrum.copy()
    table = out.table.copy()
    raw = peaks.mz_raw
    order = np.argsort(raw)
    ppm = (peaks.mz - raw)[order] / raw[order] * 1e6
    mass = table["mass"].to_numpy(dtype=float)
    table["mass"] = mass * (1 + np.interp(mass, raw[order], ppm) * 1e-6)
    out.table = table
    return out


def _source_calibration(src, ion_mode):
    if str(ion_mode).lower() != "[m-h]-":
        return None, None, CalibrationInfo(False, 0, reason="только режим [M-H]-")
    if "noise" not in src.table.columns:
        return None, None, CalibrationInfo(False, 0, reason="нет колонки noise")
    formulas = reference_formulas()
    peaks, info = calibrate_source(PeakList.from_frame(src.table), formulas)
    return formulas, peaks, info


def calibrate_triple(src, dmet, dacet, ion_mode):
    """Вернуть ``(src, dmet, dacet, сообщения)`` с исправленными массами.

    Спектр, для которого опор мало, возвращается без изменений.
    """
    formulas, peaks, info = _source_calibration(src, ion_mode)
    if not info.applied:
        return src, dmet, dacet, [f"Калибровка масс не выполнена: {info.reason}"]
    roots = assign_roots(peaks, formulas)
    strong = roots.loc[roots["snr"] > 15, "mz"].to_numpy()
    derived = {"A": dmet, "B": dacet}
    fixed, infos = calibrate_derivatives(
        {e: PeakList.from_frame(s.table) for e, s in derived.items()}, strong
    )
    out = {"src": _shifted(src, peaks)}
    for exp, spectrum in derived.items():
        done = infos[exp].applied
        out[exp] = _shifted(spectrum, fixed[exp]) if done else spectrum
    messages = []
    for key, item in {"src": info, **infos}.items():
        if item.applied:
            text = (
                f"смещение {item.offset_ppm:+.2f} ppm исправлено, "
                f"остаточная ошибка {item.sigma:.2f} ppm, опор {item.n_refs}"
            )
        else:
            text = f"не выполнена ({item.reason})"
        messages.append(f"Калибровка масс, {NAMES[key]} спектр: {text}")
    return out["src"], out["A"], out["B"], messages


def offset_warning(src, ion_mode, tolerance_ppm) -> str | None:
    """Предупреждение, если спектр заметно смещён, а калибровка выключена."""
    _, _, info = _source_calibration(src, ion_mode)
    if not info.applied or abs(info.offset_ppm) < WARN_PPM:
        return None
    return (
        f"ВНИМАНИЕ: массы исходного спектра смещены на {info.offset_ppm:+.2f} ppm "
        f"при окне назначения ±{tolerance_ppm:g} ppm, часть формул будет неверной; "
        "включите --calibrate-masses"
    )
