r"""Огибающая серии при независимых группах.

Группа типа :math:`j` прореагировала с вероятностью
:math:`q_j = 1 - e^{-v_j t}`; свободная группа умножает отклик ESI(-) на
:math:`e^{w_j}`. Интенсивность ступени ``k`` — коэффициент при :math:`z^k` в

.. math:: \prod_j \bigl((1 - q_j) e^{w_j} + q_j z\bigr)^{n_j}
          \propto \prod_j (1 + z e^{\theta_j})^{n_j},\qquad
          \theta_j = \ln\frac{q_j}{1 - q_j} - w_j .

Отсюда два следствия. Прямой перебор :math:`2^N` состояний не нужен. При одном
времени реакции определяется только :math:`\theta_j`: скорость и отклик по
отдельности требуют второго времени или стандарта.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .sites import SITE_TYPES


@dataclass
class SiteParameters:
    """``v`` (1/время) и ``w`` (вклад в ln отклика) по типам ``SITE_TYPES``."""

    v: np.ndarray
    w: np.ndarray

    def __post_init__(self):
        self.v = np.asarray(self.v, dtype=float)
        self.w = np.asarray(self.w, dtype=float)
        if self.v.shape != (len(SITE_TYPES),) or self.w.shape != self.v.shape:
            raise ValueError(f"нужно по {len(SITE_TYPES)} значений v и w")
        if (self.v <= 0).any():
            raise ValueError("константы скорости должны быть положительны")


def log_odds(params: SiteParameters, time: float) -> np.ndarray:
    """``theta`` каждого типа для времени реакции ``time``."""
    x = params.v * time
    # ln(q / (1 - q)) = ln(e^x - 1) без переполнения при больших x.
    return x + np.log(-np.expm1(-x)) - params.w


def _polynomial(counts, theta):
    out = np.zeros(1)
    for n, value in zip(counts, theta):
        for _ in range(int(n)):
            out = np.logaddexp(np.r_[out, -np.inf], np.r_[-np.inf, out + value])
    return out


def envelope(counts, theta, exp: str) -> np.ndarray:
    """Нормированная огибающая ``k = 0..N`` опыта ``exp`` ("A" или "B")."""
    keep = [i for i, (_, e, _) in enumerate(SITE_TYPES) if e == exp]
    logs = _polynomial(np.asarray(counts)[keep], np.asarray(theta, float)[keep])
    return np.exp(logs - np.logaddexp.reduce(logs))
