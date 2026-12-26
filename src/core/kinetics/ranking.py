"""Ранжирование изомеров по огибающим серий опытов А и Б.

Изомеры с одинаковым набором центров дают одинаковые огибающие, поэтому
вероятность присваивается классу, а не отдельной структуре.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .envelope import envelope
from .sites import SITE_TYPES, site_matrix


def observed_envelopes(links: pd.DataFrame, root: int, root_intensity=None) -> dict:
    """Интенсивности ступеней корня из ``DecodeResult.links``.

    ``root_intensity`` — ``{exp: интенсивность k = 0}``, если корень виден в
    спектре опыта. Вклад обмена H/D уже вычтен (``net_intensity``).
    """
    out = {}
    for exp in "AB":
        part = links[(links["root"] == root) & (links["exp"] == exp)]
        size = int(part["k"].max()) if len(part) else 0
        values = np.full(size + 1, np.nan)
        for k, y in zip(part["k"], part["net_intensity"]):
            values[int(k)] = y if y > 0 else np.nan
        if root_intensity and root_intensity.get(exp, 0) > 0:
            values[0] = root_intensity[exp]
        out[exp] = values
    return out


def _log_likelihood(observed, predicted, sigma):
    k = np.flatnonzero(np.isfinite(observed) & (observed > 0))
    if len(k) and k[-1] >= len(predicted):
        return -np.inf
    if len(k) < 2:
        return 0.0
    # Общий масштаб неизвестен: сравниваются только отношения ступеней.
    residual = np.log(observed[k]) - np.log(np.maximum(predicted[k], 1e-300))
    residual -= residual.mean()
    return float(-0.5 * np.sum(residual**2) / sigma**2)


def rank_isomers(
    molecules,
    observed: dict,
    theta=None,
    theta_sd=None,
    *,
    sigma=0.3,
    draws=2000,
    seed=0,
) -> pd.DataFrame:
    """Вероятности классов неразличимых изомеров.

    Параметры ``theta`` усредняются по нормальному распределению. Если
    калибровки по стандартам нет, все типы получают одинаковое широкое
    распределение: тогда вероятности отражают только форму огибающей.

    Returns
    -------
    pandas.DataFrame
        Строка на класс: ``probability`` (равные доли у всех структур),
        ``share`` — вероятность до учёта спектра (доля структур класса),
        ``data_ratio`` — их отношение: около 1 значит, что спектр ничего не
        добавил. Ещё ``size``, ``members`` (номера молекул), ``signature``,
        ``calibrated`` и стандартная ошибка ``mc_error`` интегрирования.
    """
    columns = [
        "probability",
        "share",
        "data_ratio",
        "size",
        "signature",
        "members",
        "calibrated",
        "mc_error",
    ]
    counts = site_matrix(molecules)
    if not len(counts):
        return pd.DataFrame(columns=columns)
    n = len(SITE_TYPES)
    calibrated = theta is not None
    center = np.zeros(n) if theta is None else np.asarray(theta, float)
    spread = np.full(n, 1.5) if theta_sd is None else np.asarray(theta_sd, float)
    sample = center + spread * np.random.default_rng(seed).normal(size=(draws, n))
    groups: dict = {}
    for i, row in enumerate(counts):
        groups.setdefault(tuple(int(v) for v in row), []).append(i)
    cache: dict = {}

    def integral(signature, exp):
        key = (exp, *(v for v, t in zip(signature, SITE_TYPES) if t[1] == exp))
        if key not in cache:
            data = np.asarray(observed.get(exp, []), float)
            cache[key] = np.array(
                [
                    _log_likelihood(data, envelope(signature, t, exp), sigma)
                    for t in (sample if np.isfinite(data).sum() > 1 else sample[:1])
                ]
            )
        return cache[key]

    rows, logs = [], []
    for signature, members in groups.items():
        value, error = np.log(len(members)), 0.0
        for exp in "AB":
            parts = integral(signature, exp)
            total = np.logaddexp.reduce(parts) - np.log(len(parts))
            if np.isfinite(total):
                error += np.var(np.exp(parts - total)) / len(parts)
            value += total
        logs.append(value)
        names = [f"{v}×{t[0]}" for v, t in zip(signature, SITE_TYPES) if v]
        rows.append(
            dict(
                size=len(members),
                signature=" + ".join(names) or "нет групп",
                members=members,
                calibrated=calibrated,
                mc_error=float(np.sqrt(error)),
            )
        )
    logs = np.array(logs)
    top = np.logaddexp.reduce(logs)
    # Ни один изомер не вмещает наблюдаемую серию: вероятностей нет.
    probability = np.exp(logs - top) if np.isfinite(top) else np.full(len(logs), np.nan)
    table = pd.DataFrame(rows)
    table["probability"] = probability
    table["share"] = table["size"] / table["size"].sum()
    table["data_ratio"] = table["probability"] / table["share"]
    table = table[columns].sort_values("probability", ascending=False)
    return table.reset_index(drop=True)
