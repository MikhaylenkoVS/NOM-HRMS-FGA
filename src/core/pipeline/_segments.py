"""Segmented chromatogram pipeline.

Averages each input file inside RT segments and runs the regular pipeline for
every source segment. Derivatized segments are merged first: the derivatized
retention time is not kept or matched. All settings go to ``run_pipeline``
unchanged, so both modes always use the same algorithms.
"""

from __future__ import annotations

import logging
import os
import tempfile

import numpy as np
import pandas as pd

from src.core.domain.spectrum import Spectrum, peak_columns
from src.core.io.segmented import average_segments, build_rt_segments
from src.core.pipeline._helpers import _debug, raw_for
from src.core.pipeline._run import run_pipeline
from src.core.pipeline._stats import PipelineRunResult, PipelineStats

logger = logging.getLogger(__name__)

#: Счётчики, которые суммируются по отрезкам исходного спектра.
_SUMMED = ("src_loaded", "src_denoised", "assigned_count")


def _merge_spectra(specs: list[Spectrum]) -> Spectrum:
    """Merge several denoised segment spectra into one, summing intensities."""
    frames = [s.table for s in specs if s is not None and len(s.table)]
    if not frames:
        return Spectrum(
            table=pd.DataFrame({"mass": [], "intensity": []}),
            metadata={"name": "deriv_all"},
        )
    full = pd.concat(frames, ignore_index=True)
    full["_mz"] = full["mass"].round(5)
    groups = full.groupby("_mz", sort=True)
    agg = groups["intensity"].sum().rename_axis("mass").reset_index()
    # Интенсивности отрезков складываются, независимый шум — квадратично;
    # разрешение берётся от самого сильного из слитых пиков.
    if "noise" in full.columns:
        noise = groups["noise"].agg(
            lambda v: float(np.sqrt((v**2).sum())) if v.notna().all() else np.nan
        )
        agg["noise"] = noise.to_numpy(dtype=float)
    if "resolution" in full.columns:
        strongest = full.loc[groups["intensity"].idxmax()]
        agg["resolution"] = strongest["resolution"].to_numpy(dtype=float)
    return Spectrum(table=agg, metadata={"name": "deriv_all"})


def _write(table: pd.DataFrame, folder: str, name: str) -> str:
    path = os.path.join(folder, f"{name}.csv")
    table[peak_columns(table)].to_csv(path, index=False)
    return path


def _merged_file(path, segments, sep, folder, name):
    """Все отрезки производного спектра одним файлом."""
    specs = [
        Spectrum(table=seg["df"][peak_columns(seg["df"])].copy(), metadata={})
        for seg in average_segments(path, segments, sep=sep)
        if len(seg["df"])
    ]
    table = specs[0].table if len(specs) == 1 else _merge_spectra(specs).table
    return _write(table, folder, name)


def _combined_stats(parts: list[PipelineStats]) -> PipelineStats:
    out = parts[0]
    for part in parts[1:]:
        for name in _SUMMED:
            setattr(out, name, getattr(out, name) + getattr(part, name))
        for name in ("dmet", "dacet"):
            mine, other = getattr(out, name), getattr(part, name)
            mine.rows += other.rows
            mine.max_groups = max(mine.max_groups, other.max_groups)
            mine.missing_total += other.missing_total
    out.assigned_ratio = (
        out.assigned_count / out.src_denoised if out.src_denoised else 0
    )
    return out


def run_pipeline_segmented(
    src_path=None,
    dmet_path=None,
    dacet_path=None,
    *,
    segment_width: float = 2.0,
    rt_min: float = 0.0,
    rt_max: float = 20.0,
    sep: str = ",",
    output_csv=None,
    progress_callback=None,
    **options,
):
    """Run the -COOH/-OH pipeline over RT-segmented chromatograms.

    Source peaks keep the RT of their segment (``rt_start`` / ``rt_end``).
    Series search uses all derivatized segments combined. CSV / XLSX / JSON
    inputs are treated as one segment with ``rt_start=None`` / ``rt_end=None``.

    Parameters
    ----------
    segment_width, rt_min, rt_max : float
        Ширина отрезков и границы времени удерживания, мин.
    **options
        Любые параметры :func:`run_pipeline`; значения по умолчанию общие.

    Returns
    -------
    PipelineRunResult
        Таблица обычного расчёта с колонками ``rt_start`` и ``rt_end``.
    """
    paths = {"src": src_path, "dmet": dmet_path, "dacet": dacet_path}
    errors = [
        (
            f"[PIPELINE] ОШИБКА: путь '{label}' не задан"
            if path is None
            else f"[PIPELINE] ОШИБКА: файл не найден: {path}"
        )
        for label, path in paths.items()
        if path is None or not os.path.exists(path)
    ]
    if errors:
        return PipelineRunResult(
            table=pd.DataFrame(),
            stats=PipelineStats(),
            messages=list(errors),
            errors=errors,
        )

    segments = build_rt_segments(rt_min, rt_max, segment_width)
    _debug(f"segments: {segments}")
    if progress_callback:
        progress_callback("Усреднение сегментов…", 5)
    # Проверки по RAW выполняются по исходным файлам, а не по усреднённым.
    for name, path in (("raw_dmet_path", dmet_path), ("raw_dacet_path", dacet_path)):
        options[name] = raw_for(options.get(name), path)
    options.update(visualize=False, use_cache=False)

    messages, frames, stats, dianions = [], [], [], []
    with tempfile.TemporaryDirectory(prefix="nom_segments_") as folder:
        parts = [
            seg
            for seg in average_segments(src_path, segments, sep=sep)
            if len(seg["df"])
        ]
        try:
            derived = [
                _merged_file(path, segments, sep, folder, name)
                for name, path in (("dmet", dmet_path), ("dacet", dacet_path))
            ]
        except (IndexError, ValueError) as exc:
            errors.append(f"[PIPELINE] ОШИБКА: производный спектр пуст: {exc}")
            parts = []
        for number, seg in enumerate(parts, 1):
            label = f"отрезок {number}/{len(parts)}"

            def progress(text, percent, start=number - 1):
                share = (start + percent / 100) / len(parts)
                progress_callback(f"{label}: {text}", 10 + int(88 * share))

            res = run_pipeline(
                src_path=_write(seg["df"], folder, f"src_{number}"),
                dmet_path=derived[0],
                dacet_path=derived[1],
                progress_callback=progress if progress_callback else None,
                **options,
            )
            prefix = f"{label}: " if len(parts) > 1 else ""
            messages += [prefix + text for text in res.messages]
            errors += [prefix + text for text in res.errors]
            stats.append(res.stats)
            for table, store in ((res.table, frames), (res.dianions, dianions)):
                if table is not None and not table.empty:
                    store.append(
                        table.assign(rt_start=seg["rt_start"], rt_end=seg["rt_end"])
                    )

    if not parts and not errors:
        errors.append("[PIPELINE] ОШИБКА: в отрезках нет исходных пиков")
    messages += [text for text in errors if text not in messages]
    total = _combined_stats(stats) if stats else PipelineStats()
    result = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    total.result_rows = len(result)
    for column, name in (("N_COOH", "result_n_cooh_gt0"), ("N_OH", "result_n_oh_gt0")):
        if column in result:
            setattr(total, name, int((result[column] > 0).sum()))
    if output_csv and not result.empty:
        from src.core.pipeline._export import export_result_table

        export_result_table(result, output_csv, metadata={"params": dict(options)})
    if progress_callback:
        progress_callback("Готово", 100)
    return PipelineRunResult(
        table=result,
        stats=total,
        messages=messages,
        errors=errors,
        **({"dianions": pd.concat(dianions, ignore_index=True)} if dianions else {}),
    )
