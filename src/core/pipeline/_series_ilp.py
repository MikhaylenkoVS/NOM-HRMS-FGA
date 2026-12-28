"""Этап пайплайна: совместный разбор серий поверх готовой таблицы.

Добавляет колонки ``ILP_*``; колонки ``N_COOH``/``N_OH`` не меняются.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from src.core.domain.molecule import parse_formula
from src.core.series_ilp import InstrumentProfile, SeriesParams, decode_series
from src.core.spectrum._chem import exact_mass_from_counts
from src.core.spectrum._generate import _neutral_to_ion_mass
from src.core.spectrum._shape import shape_check

#: Относительная погрешность вклада H/D в пик.
HD_SPREAD = 0.3


def _shapes(links: pd.DataFrame, exp: str, n: int) -> list[str]:
    """Форма распределения серии после вычитания H/D (с его погрешностью)."""
    steps: dict = {}
    for row in links[links["exp"] == exp].itertuples():
        hd = row.intensity * row.hd_part
        noise = row.intensity / row.snr
        if row.net_intensity > 0:
            error = np.hypot(noise, HD_SPREAD * hd) / row.net_intensity
            steps.setdefault(row.root, {})[row.k] = (row.net_intensity, error)
    return [shape_check(steps.get(r, {}))["status"] for r in range(n)]


GROUPS = {"A": "N_COOH", "B": "N_OH"}


def _roots(result: pd.DataFrame, ion_mode: str) -> pd.DataFrame:
    rows = []
    for index, brutto in result["brutto"].items():
        if not isinstance(brutto, str) or not brutto:
            continue
        counts = parse_formula(brutto)
        mz = _neutral_to_ion_mass(exact_mass_from_counts(counts), ion_mode)
        rows.append(dict(index=index, brutto=brutto, mz=mz, O=counts.get("O", 0)))
    table = pd.DataFrame(rows, columns=["index", "brutto", "mz", "O"])
    return table.drop_duplicates("brutto").reset_index(drop=True)


def add_series_ilp(result, dmet, dacet, ion_mode, profile_path=None):
    """Вернуть ``(таблица с колонками ILP_*, сообщения)``.

    ``dmet``/``dacet`` — спектры до шумоподавления. Формула, назначенная
    нескольким пикам, образует один корень, и её строки получают одни числа.
    """
    messages = []
    if profile_path:
        profile = InstrumentProfile.load(profile_path)
    else:
        profile = InstrumentProfile()
        messages.append(
            "ILP: профиль прибора не задан, использован профиль Orbitrap Elite"
        )
    if any("noise" not in s.table.columns for s in (dmet, dacet)):
        messages.append(
            "ILP: в спектре нет колонки noise, порог S/N не применён; "
            "вероятности не калиброваны для таких данных"
        )
    roots = _roots(result, ion_mode)
    if roots.empty:
        return result, [*messages, "ILP: нет соединений с формулой"]
    decoded = decode_series(roots, dmet.table, dacet.table, SeriesParams(profile))
    for exp, info in decoded.stats["calibration"].items():
        if not info.applied:
            messages.append(f"ILP: опыт {exp} не калиброван ({info.reason})")
    table = decoded.table.set_index(roots["brutto"])
    out = result.copy()
    for exp, name in GROUPS.items():
        for source, suffix in (
            (f"L_{exp}", ""),
            (f"Lmin_{exp}", "_min"),
            (f"Lmax_{exp}", "_max"),
            (f"M_{exp}", "_likely"),
            (f"PM_{exp}", "_P"),
            (f"P1_{exp}", "_P_any"),
            (f"N95_{exp}", "_at_least"),
        ):
            values = out["brutto"].map(table[source])
            if suffix in ("", "_min", "_max", "_likely", "_at_least"):
                values = values.astype("Int64")
            else:
                # Нет ни одного кандидата: вероятность длины не определена.
                seen = out["brutto"].map(table[f"evidence_{exp}"])
                values = values.where(seen.eq(True), np.nan)
            out[f"ILP_{name}{suffix}"] = values
        shapes = pd.Series(
            _shapes(decoded.links, exp, len(roots)), index=roots["brutto"]
        )
        out[f"ILP_{name}_shape"] = out["brutto"].map(shapes)
    stats = decoded.stats
    messages.append(
        f"ILP: корней {len(roots)}, компонент {stats['components']}, "
        f"без доказанного оптимума {stats['unproven']}, "
        f"границ снижено из-за спора за пик {stats['bounds_lowered']}, "
        f"расхождений с независимым расчётом {stats['mismatch']}, "
        f"решатель {stats['solver']}, {stats['seconds']} с"
    )
    return out, messages
