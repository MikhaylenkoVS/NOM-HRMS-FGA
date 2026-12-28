"""Нижняя граница числа групп: калиброванная доказанность каждой ступени.

Для ступени ``k`` оценивается ``Q`` — вероятность, что собственный сигнал
производного с ``k`` группами или длиннее действительно есть в спектре. Модель
аддитивна: ``logit Q = c + сумма f_j(x_j)``, где ``f_j`` — таблицы ступенчатых
функций одного признака. Любое решение раскладывается на вклады
(:func:`explain`). Таблицы получены ``tools/research/train_series_support.py``.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from .instrument import broadening
from .model import SeriesParams, _density, satellite_sum
from .peaks import C13_SHIFT, HD_SHIFT, SHIFT

MODEL_PATH = Path(__file__).with_name("support_model.json")

#: Признак → смысл; порядок задаёт порядок столбцов при обучении.
FEATURES = {
    "p": "P(N>=k) точного расчёта",
    "p_prev": "P(N>=k-1)",
    "p_next": "P(N>=k+1)",
    "mass": "отклонение массы в сигмах",
    "snr": "ln интенсивности к уровню слабых пиков",
    "density": "ln числа пиков на 1 ppm",
    "wide": "уширение пика",
    "excess": "ln превышения над суммой H/D и 13C",
    "excess_local": "ln превышения над лестницей самого соединения",
    "hd1": "пик на -1D",
    "hd2": "пик на -2D",
    "hd3": "пик на -3D (предыдущий гомолог)",
    "own_d1": "собственный спутник +1D",
    "own_d2": "собственный спутник +2D",
    "own_c13": "собственный спутник 13C",
    "from_c13": "пик, чьим спутником 13C может быть ступень",
    "prev1": "интенсивность ступени k-1",
    "prev1_excess": "превышение ступени k-1 над H/D",
    "prev2": "интенсивность ступени k-2",
    "next1": "интенсивность ступени k+1",
    "next1_excess": "превышение ступени k+1 над H/D",
    "next2": "интенсивность ступени k+2",
    "root": "непрореагировавшее соединение в том же спектре",
    "rate": "доля соединений с пиком на месте первой ступени",
}
#: Признаки, рост которых не может уменьшить доказанность.
INCREASING = ("p", "p_prev", "p_next", "excess")


def step_features(peaks, roots_mz, posterior, params: SeriesParams) -> pd.DataFrame:
    """Признаки всех ступеней; ``posterior[(root, exp)]`` — вероятности длин."""
    roots_mz = np.asarray(roots_mz, dtype=float)
    parts = []
    for exp in "AB":
        q = peaks[exp]
        keys = [r for r, e in posterior if e == exp and len(posterior[(r, e)]) > 1]
        if len(q) < 3 or not keys:
            continue
        tails = {r: np.cumsum(posterior[(r, exp)][::-1])[::-1] for r in keys}
        root = np.concatenate([np.full(len(tails[r]) - 1, r) for r in keys])
        k = np.concatenate([np.arange(1, len(tails[r])) for r in keys])
        tail = np.concatenate([np.r_[1.0, t[1:], 0.0] for t in tails.values()])
        start = np.cumsum([0] + [len(t) + 1 for t in tails.values()])[:-1]
        at = np.repeat(start, [len(t) - 1 for t in tails.values()]) + k
        sigma, rho = params.profile.sigma_ppm[exp], params.profile.rho_hd[exp]
        weak = q.snr < 6
        floor = float(np.median(q.intensity[weak]) if weak.any() else q.intensity.min())

        def near(x):
            j, dev = q.nearest(x)
            hit = np.abs(dev) <= max(3 * sigma, 0.7)
            return np.where(hit, q.intensity[j], 0.0), j, np.where(hit, dev, np.nan)

        def level(y):
            return np.log(y / floor + 0.1)

        def ratio(y, z):
            return np.log((y + 0.3 * floor) / (z + 0.5 * floor))

        x0 = roots_mz[root]
        own, j, dev = near(x0 + k * SHIFT[exp])
        mz = q.mz[j]
        hd = [near(mz - i * HD_SHIFT)[0] for i in (1, 2, 3)]
        expected = satellite_sum(q, exp, params)[0][j]
        local = np.where(hd[1] > 0, hd[0] ** 2 / np.maximum(hd[1], 1e-300), rho * hd[0])
        f = dict(
            p=tail[at],
            p_prev=tail[at - 1],
            p_next=tail[at + 1],
            mass=np.nan_to_num(np.abs(dev) / sigma, nan=9.0),
            snr=level(own),
            density=np.log(_density(q, q.mz)[j]),
            wide=broadening(q, params.profile.resolution_power)[j],
            excess=ratio(own, expected),
            excess_local=np.clip(ratio(own, local), -5, 8),
            hd1=level(hd[0]),
            hd2=level(hd[1]),
            hd3=level(hd[2]),
            own_d1=ratio(near(mz + HD_SHIFT)[0], own),
            own_d2=ratio(near(mz + 2 * HD_SHIFT)[0], own),
            own_c13=ratio(near(mz + C13_SHIFT)[0], own * 0.0108 * 0.045 * mz),
            from_c13=level(near(mz - C13_SHIFT)[0]),
        )
        for name, d in (("prev1", -1), ("prev2", -2), ("next1", 1), ("next2", 2)):
            x = x0 + (k + d) * SHIFT[exp]
            exists = k + d >= 0
            y = np.where(exists, near(x)[0], 0.0)
            f[name] = np.where(exists, level(y), -3.0)
            if abs(d) == 1:
                f[f"{name}_excess"] = ratio(y, rho * near(x - HD_SHIFT)[0])
        f["root"] = level(near(x0)[0])
        f["rate"] = np.full(len(k), np.mean(near(roots_mz + SHIFT[exp])[0] > 0))
        part = pd.DataFrame(f)[list(FEATURES)]
        # Пустое место в середине серии доказательством быть не может.
        part.insert(0, "seen", own > 0)
        part.insert(0, "k", k)
        part.insert(0, "exp", exp)
        part.insert(0, "root_id", root)
        parts.append(part)
    if parts:
        return pd.concat(parts, ignore_index=True)
    return pd.DataFrame(columns=["root_id", "exp", "k", "seen", *FEATURES])


@lru_cache(maxsize=1)
def load_model() -> dict:
    model = json.loads(MODEL_PATH.read_text(encoding="utf-8"))
    if set(model["tables"]) - set(FEATURES):
        raise ValueError("Модель доказанности не соответствует списку признаков")
    return model


def explain(features: pd.DataFrame, model: dict | None = None) -> pd.DataFrame:
    """Вклад каждого признака в ``logit Q``; сумма строки плюс ``intercept``."""
    model = model or load_model()
    out = {}
    for name, (edges, values) in model["tables"].items():
        x = features[name].to_numpy(dtype=float)
        out[name] = np.asarray(values)[np.searchsorted(edges, x, side="left")]
    return pd.DataFrame(out, index=features.index)


def step_support(features: pd.DataFrame, model: dict | None = None) -> np.ndarray:
    """``Q`` каждой ступени; внутри серии не возрастает с ``k``."""
    model = model or load_model()
    if not len(features):
        return np.zeros(0)
    logit = model["intercept"] + explain(features, model).to_numpy().sum(axis=1)
    q = 1 / (1 + np.exp(-logit))
    frame = features[["root_id", "exp", "k"]].assign(q=q).sort_values("k")
    return frame.groupby(["root_id", "exp"]).q.cummin().sort_index().to_numpy()


def accepted(features: pd.DataFrame, q, model: dict | None = None) -> np.ndarray:
    """Правило приёма ступени.

    Достаточно ``Q >= level``. При ``soft_level <= Q < level`` ступень
    принимается, если точный расчёт независимо даёт ``P(N>=k) >= p_level``.
    Ступень без пика не принимается никогда.
    """
    model = model or load_model()
    q = np.asarray(q)
    both = (q >= model["soft_level"]) & (features.p.to_numpy() >= model["p_level"])
    return ((q >= model["level"]) | both) & features.seen.to_numpy(bool)


def certified(features: pd.DataFrame, q, model: dict | None = None) -> dict:
    """``{(root, exp): k}`` — наибольшая доказанная ступень."""
    ok = features[accepted(features, q, model)]
    return {
        (int(r), e): int(k)
        for (r, e), k in ok.groupby(["root_id", "exp"]).k.max().items()
    }
