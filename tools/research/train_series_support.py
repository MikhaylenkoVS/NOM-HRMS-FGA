"""Обучение и проверка модели доказанности ступеней (``support_model.json``).

    python tools/research/train_series_support.py check --config sets.json
    python tools/research/train_series_support.py train --config sets.json

``check`` откладывает мир целиком вместе с зерном и третью формул. Метка
строгая: у ступени есть собственный ион не слабее 2 шумов (порог отбора пиков — 3). Поэтому модель не
получает награды за догадку по распределению длин. Нужен scikit-learn.
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.core.series_ilp import peaks as pk  # noqa: E402
from src.core.series_ilp import support  # noqa: E402
from src.core.series_ilp.model import build_problems  # noqa: E402
from src.core.series_ilp.posterior import exact_posterior  # noqa: E402
from tools.research.validate_series_ilp import (  # noqa: E402
    load,
    params_for,
    pooled_formulas,
    synthesize,
)

#: Миры, где свойства данных намеренно расходятся с допущениями модели.
WORLDS = {
    "base": {},
    "hd_strong": dict(first=0.95, decay=0.92),
    "hd_weak": dict(first=0.35, decay=0.55),
    "hd_none": dict(first=0.0),
    "hd_var": dict(first_s=0.6, decay_s=0.4),
    "noisy": dict(noise_peaks=4000),
    "sigma": dict(sigma=0.33),
    "sharp": dict(sigma=0.1),
    "lowconv": dict(conversion=0.6),
    "poor": dict(groups=0.4),
    "intvar": dict(spread=0.6),
    "rich": dict(n_max=10),
    "flat": dict(flat=0.8),
    "combo": dict(
        groups=0.5, first=0.9, decay=0.88, noise_peaks=3000, sigma=0.3, spread=0.5
    ),
}
GROUP = ["world", "seed", "exp", "root_id"]


def simulate(job):
    """Признаки и истинные длины одного мира."""
    formulas, world, seed = job
    peaks, t = synthesize(formulas, np.random.default_rng(seed), **WORLDS[world])
    lists, info = {}, {}
    for e in "AB":
        refs = np.concatenate([t.mz + k * pk.SHIFT[e] for k in (0, 1, 2)])
        lists[e], info[e] = pk.calibrate(pk.PeakList.from_frame(peaks[e]), refs)
    params = params_for(
        dict(name=world, roots=t.mz.to_numpy(), peaks=lists, calibration=info)
    )
    post = {}
    for problem in build_problems(lists, t.mz, t.O, params):
        post.update(exact_posterior(problem).lengths)
    f = support.step_features(lists, t.mz, post, params)
    for name in ("true", "obs", "own"):
        table = t[[f"{name}_A", f"{name}_B"]].to_numpy()
        f[name] = table[f.root_id, (f.exp == "B").astype(int)]
    f["total"] = int(t[["obs_A", "obs_B"]].to_numpy().sum())
    return f.assign(world=world, seed=seed)


def dataset(formulas, seeds, workers=2):
    jobs = [(formulas, w, s) for w in WORLDS for s in seeds]
    with ProcessPoolExecutor(workers) as pool:
        return pd.concat(pool.map(simulate, jobs), ignore_index=True)


def fit(frame) -> dict:
    """Сумма деревьев с одним разбиением → таблица на каждый признак."""
    from sklearn.ensemble import HistGradientBoostingClassifier

    names = list(support.FEATURES)
    model = HistGradientBoostingClassifier(
        max_leaf_nodes=2,
        max_iter=400,
        learning_rate=0.15,
        min_samples_leaf=150,
        l2_regularization=5,
        early_stopping=False,
        monotonic_cst=[int(n in support.INCREASING) for n in names],
        random_state=0,
    ).fit(frame[names], frame.k <= frame.own)
    cuts: dict = {n: {} for n in names}
    intercept = float(np.ravel(model._baseline_prediction)[0])
    for (tree,) in model._predictors:
        head = tree.nodes[0]
        if head["is_leaf"]:
            intercept += float(head["value"])
            continue
        left, right = (float(tree.nodes[head[s]]["value"]) for s in ("left", "right"))
        name, cut = names[head["feature_idx"]], float(head["num_threshold"])
        intercept += left
        cuts[name][cut] = cuts[name].get(cut, 0.0) + right - left
    tables = {}
    for name, steps in cuts.items():
        edges = sorted(steps)
        values = np.r_[0.0, np.cumsum([steps[c] for c in edges])]
        tables[name] = [edges, [round(float(v), 5) for v in values]]
    result = dict(
        intercept=intercept, tables=tables, level=0.9, soft_level=0.7, p_level=0.95
    )
    x = frame.iloc[:2000]
    ours = intercept + support.explain(x, result).to_numpy().sum(axis=1)
    if not np.allclose(ours, model.decision_function(x[names]), atol=2e-3):
        raise RuntimeError("таблицы не воспроизводят обученную модель")
    return result


def score(frame, ok) -> dict:
    """Точность утверждения «групп не меньше k» и число доказанных ступеней."""
    s = frame[np.asarray(ok) & frame.seen]
    b = s.groupby(GROUP).agg(
        k=("k", "max"), true=("true", "first"), own=("own", "first")
    )
    return dict(
        claims=len(b),
        right=int((b.k <= b.true).sum()),
        own=int((b.k <= b.own).sum()),
        steps=int(np.minimum(b.k, b.own).sum()),
    )


def check(frame, levels=(0.95, 0.9, 0.85, 0.8)):
    fold = np.random.default_rng(7).integers(0, 3, frame.root_id.max() + 1)
    fold = fold[frame.root_id]
    seeds = sorted(frame.seed.unique())
    rows = []
    for world in WORLDS:
        for i, seed in enumerate(seeds):
            here, now, part = frame.world == world, frame.seed == seed, fold == i % 3
            test = frame[here & now & part]
            model = fit(frame[~here & ~now & ~part])
            q = support_by_group(test, model)
            rows.append(
                dict(world=world, rule="P>=0.95", **score(test, test.p >= 0.95))
            )
            ok = support.accepted(test, q, model)
            rows.append(dict(world=world, rule="правило", **score(test, ok)))
            for level in levels:
                rows.append(
                    dict(world=world, rule=f"Q>={level}", **score(test, q >= level))
                )
    return summary(rows)


def support_by_group(frame, model):
    """:func:`support.step_support` для нескольких миров сразу."""
    q = pd.Series(0.0, index=frame.index)
    for _, part in frame.groupby(["world", "seed"]):
        q[part.index] = support.step_support(part, model)
    return q


def summary(rows):
    t = pd.DataFrame(rows).groupby(["world", "rule"], sort=False).sum()
    t["precision"], t["own_signal"] = t.right / t.claims, t.own / t.claims
    return t[["claims", "precision", "own_signal", "steps"]].round(3)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("mode", choices=["check", "train"])
    parser.add_argument("--config", required=True)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    formulas = pooled_formulas(load(args.config))
    frame = dataset(formulas, range(1000, 1003), args.workers)
    if args.mode == "check":
        print(check(frame).to_string())
        return
    model = fit(frame)
    support.MODEL_PATH.write_text(
        json.dumps(model, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    fresh = dataset(formulas, range(2000, 2003), args.workers)
    q = support_by_group(fresh, model)
    rows = []
    for world, part in fresh.groupby("world", sort=False):
        rows.append(dict(world=world, rule="P>=0.95", **score(part, part.p >= 0.95)))
        ok = support.accepted(part, q[part.index], model)
        rows.append(dict(world=world, rule="правило", **score(part, ok)))
        for level in (0.9, 0.85, 0.8):
            rows.append(
                dict(
                    world=world,
                    rule=f"Q>={level}",
                    **score(part, q[part.index] >= level),
                )
            )
    print(summary(rows).to_string())


if __name__ == "__main__":
    main()
