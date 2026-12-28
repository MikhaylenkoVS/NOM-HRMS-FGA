"""Калибровка весов штрафов по ложным сериям самого исходного спектра.

Ложный фон — тот же поиск с настоящим сдвигом метки, но в спектре до
дериватизации: меченых соединений там нет, а дробные части масс и плотность
пиков те же. Случайные сдвиги 0,05-0,9 Да попадают между сгустками пиков и
занижают фон, поэтому не используются.

Для каждой серии считаются две длины:

* полная — последняя найденная ступень; от весов не зависит;
* подтверждённая — последняя ступень с доверием ``100 - сумма штрафов`` не
  ниже порога.

Штраф за наложение на пик исходного спектра этим контролем не калибруется: в
контроле он есть у каждой ступени по построению. При подсчёте ложной доли он
не учитывается с обеих сторон; его вес требует стандартов.

В рабочем режиме ``overlap_only`` веса на длину не влияют: ступень снимает сам
факт наложения. Веса начнут действовать только вместе с порогом доверия.

Запуск:
    python tools/diagnostics/penalty_calibration_f16.py \\
        --src source.json --dmet cd3.json --dacet acetyl.json --samples 100
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

import numpy as np
import pandas as pd

from src.configs import CHEM
from src.core.spectrum._penalty import PenaltyWeights
from src.core.spectrum._series import find_series

CONTROL_SKIP = ("source_overlap",)
THRESHOLDS = (95.0, 85.0, 75.0, 65.0)


def _step_penalty(d: dict, o_limit: int, w: PenaltyWeights, skip=()) -> float:
    """Сумма штрафов ступени при весах ``w``."""
    if d.get("status") == "gap":
        return w.gap(1)
    pen: dict[str, float] = {}
    n = int(d.get("n", 0))
    if d.get("n_src", 0) > 0 and not d.get("profile_resolved"):
        pen["source_overlap"] = w.source_overlap(int(d["n_src"]))
    if n > o_limit:
        pen["o_excess"] = w.o_excess(n - o_limit)
    if d.get("iso_status") == "inconsistent":
        pen["isotope"] = w.isotope(float(d.get("iso_dev", float("nan"))))
    if d.get("conflict_overlap"):
        pen["conflict_overlap"] = w.conflict_overlap
    if d.get("conflict_no_prev"):
        pen["conflict_no_prev"] = w.conflict_no_prev
    if d.get("persistence") is not None:
        pen["persistence"] = w.persistence(float(d["persistence"]))
    if d.get("shape_ok") is False:
        pen["peak_profile"] = w.peak_profile
    if d.get("multi") is True:
        pen["poor_resolution"] = w.multi_resolution
    return min(100.0, float(sum(v for k, v in pen.items() if k not in skip)))


def _reweight(
    df: pd.DataFrame,
    w: PenaltyWeights,
    min_confidence: float = 85.0,
    skip: tuple[str, ...] = (),
) -> pd.DataFrame:
    """Подтверждённая и полная длина каждой серии при весах ``w``."""
    rows = []
    for _, row in df.iterrows():
        o_limit = int(row.get("o_limit", 0))
        confirmed = full = 0
        for d in row.get("step_details", []):
            if d.get("status") == "gap":
                continue
            n = int(d["n"])
            full = max(full, n)
            if 100.0 - _step_penalty(d, o_limit, w, skip) >= min_confidence:
                confirmed = max(confirmed, n)
        rows.append((confirmed, full))
    return pd.DataFrame(rows, index=df.index, columns=["confirmed", "full"], dtype=int)


def _fdr(target, control, min_len: int = 2) -> float:
    """Ложная доля серий длиной не меньше ``min_len``."""
    n_target = int((np.asarray(target) >= min_len).sum())
    if not n_target:
        return float("nan")
    return min(1.0, int((np.asarray(control) >= min_len).sum()) / n_target)


def evaluate(target: dict, control: dict, w: PenaltyWeights, threshold: float) -> dict:
    """Ложная доля и число серий отдельно для двух длин."""
    out: dict = {}
    for group in target:
        used = _reweight(target[group], w, threshold)
        t = _reweight(target[group], w, threshold, CONTROL_SKIP)
        c = _reweight(control[group], w, threshold, CONTROL_SKIP)
        for kind in ("confirmed", "full"):
            out[f"{group}_{kind}_ge2"] = int((t[kind] >= 2).sum())
            for k in (1, 2, 3):
                out[f"{group}_{kind}_fdr{k}"] = _fdr(t[kind], c[kind], k)
        out[f"{group}_confirmed_mean"] = float(used["confirmed"].mean())
    return out


def load_spectra(src: str, dmet: str, dacet: str) -> dict:
    """Загрузить, очистить и назначить формулы так же, как пайплайн."""
    from src.core.spectrum import assign_formulas, denoise, load_spectrum
    from src.core.spectrum._formula_source import open_formula_db

    spectra = {
        key: denoise(load_spectrum(path))
        for key, path in (("src", src), ("dmet", dmet), ("dacet", dacet))
    }
    spectra["src"] = assign_formulas(
        spectra["src"], rel_error_ppm=0.5, formula_db=open_formula_db()
    )
    return spectra


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cache", help="готовый pickle со спектрами src, dmet, dacet")
    ap.add_argument("--src", help="исходный спектр")
    ap.add_argument("--dmet", help="спектр CD3-производного")
    ap.add_argument("--dacet", help="спектр ацетильного производного")
    ap.add_argument("--samples", type=int, default=80)
    ap.add_argument("--max-fdr", type=float, default=0.05)
    ap.add_argument("--out-dir", default="penalty_calibration")
    args = ap.parse_args()

    if args.cache:
        spectra = pd.read_pickle(args.cache)
    elif args.src and args.dmet and args.dacet:
        spectra = load_spectra(args.src, args.dmet, args.dacet)
    else:
        ap.error("нужен --cache или все три спектра: --src, --dmet, --dacet")

    shifts = CHEM.derivatization_shifts
    base = dict(max_groups=10, max_gaps=0, require_first_step=False)
    target, control = {}, {}
    for group, key, name in (
        ("cd3", "dmet", "delta_cd3"),
        ("cd3co", "dacet", "delta_cd3co"),
    ):
        delta = float(shifts[name])
        target[group] = find_series(spectra["src"], spectra[key], delta, **base)
        control[group] = find_series(spectra["src"], spectra["src"], delta, **base)

    rng = random.Random(20261022)
    factors = [0.5, 1.0, 2.0, 3.0]
    rows = []
    for sample in range(args.samples + 1):
        scale = (lambda: 1.0) if sample == 0 else (lambda: rng.choice(factors))
        w = PenaltyWeights(
            source_overlap_max=30.0 * scale(),
            o_excess_max=40.0 * scale(),
            isotope_max=30.0 * scale(),
            conflict_overlap=10.0 * scale(),
            conflict_no_prev=30.0 * scale(),
        )
        for threshold in THRESHOLDS:
            rec = {"sample": sample, "min_confidence": threshold, **w.__dict__}
            rec.update(evaluate(target, control, w, threshold))
            rec["pass"] = all(
                rec[f"{g}_confirmed_fdr2"] <= args.max_fdr for g in target
            )
            rec["confirmed_total"] = sum(rec[f"{g}_confirmed_ge2"] for g in target)
            rows.append(rec)

    grid = pd.DataFrame(rows).sort_values(
        ["pass", "confirmed_total"], ascending=[False, False]
    )
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    grid.to_csv(out / "grid.csv", index=False)
    summary = {
        "samples": args.samples,
        "passed": int(grid["pass"].sum()),
        "default_weights": [r for r in rows if r["sample"] == 0],
        "best": grid.head(5).to_dict("records"),
    }
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    (out / "summary.json").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
