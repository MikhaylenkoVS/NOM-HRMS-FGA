"""Априорное распределение длин серий по составу соединения.

Лёгкая замена GNN для малого числа наборов: мультиномиальная регрессия
``P(L | O/C, H/C, m/z, O)``, обученная без разметки алгоритмом EM. Блок только
добавляет веса ступеням; решение принимает модель серий.

Блок исследовательский и в пайплайн не включён: на отложенных наборах он
повышает обоснованность (:func:`evidence`), но на полусинтетике с известным
ответом снижает точность длин (``validate_series_ilp.py synth``).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd

from .model import SeriesParams, build_problems
from .posterior import StateLimit, exact_posterior, loopy_bp


def composition_features(roots: pd.DataFrame, constant=False) -> np.ndarray:
    """Признаки корня; ``constant`` оставляет только свободный член."""
    one = np.ones((len(roots), 1))
    if constant:
        return one
    c = np.maximum(roots["C"].to_numpy(float), 1)
    oc = roots["O"].to_numpy(float) / c - 0.5
    hc = roots["H"].to_numpy(float) / c - 1.1
    mz = roots["mz"].to_numpy(float) / 100 - 4.0
    return np.column_stack([one, 4 * oc, 2 * hc, mz])


@dataclass
class LengthPrior:
    """``coef[exp]`` — матрица (признаки × длины 0..K); длина 0 — опорная."""

    coef: dict
    constant: bool = False
    history: list = field(default_factory=list)

    def log_prob(self, roots: pd.DataFrame, exp: str) -> np.ndarray:
        """``ln P(L)``, усечённая кислородным лимитом одного опыта."""
        logits = composition_features(roots, self.constant) @ self.coef[exp]
        length = np.arange(logits.shape[1]) * (2 if exp == "A" else 1)
        logits[length[None, :] > roots["O"].to_numpy()[:, None]] = -np.inf
        return logits - np.logaddexp.reduce(logits, axis=1, keepdims=True)

    def bias(self, roots: pd.DataFrame, params: SeriesParams) -> dict:
        """Добавки ступеням; заменяют постоянный вес ``ln_step``."""
        out = {}
        for exp in "AB":
            logs = np.maximum(self.log_prob(roots, exp), -50.0)
            out[exp] = np.diff(logs, axis=1) - params.ln_step
        return out

    def log_empty(self, roots: pd.DataFrame) -> float:
        """Сумма ``ln P(0, 0)`` с нормировкой на общий лимит кислорода."""
        a, b = np.exp(self.log_prob(roots, "A")), np.exp(self.log_prob(roots, "B"))
        la, lb = np.arange(a.shape[1]), np.arange(b.shape[1])
        cost = (2 * la[:, None] + lb[None, :])[None]
        allowed = cost <= roots["O"].to_numpy()[:, None, None]
        norm = (a[:, :, None] * b[:, None, :] * allowed).sum(axis=(1, 2))
        return float(np.sum(np.log(a[:, 0]) + np.log(b[:, 0]) - np.log(norm)))


def _posteriors(problems):
    lengths, log_z, exact = {}, 0.0, True
    for problem in problems:
        try:
            post = exact_posterior(problem)
            log_z += post.log_z
        except StateLimit:
            post, exact = loopy_bp(problem), False
        lengths.update(post.lengths)
    return lengths, log_z, exact


def evidence(peaks, roots, params, prior) -> tuple[float, dict, bool]:
    """Логарифм обоснованности набора, вероятности длин, признак точности."""
    problems = build_problems(
        peaks, roots["mz"], roots["O"], params, bias=prior.bias(roots, params)
    )
    lengths, log_z, exact = _posteriors(problems)
    return log_z + prior.log_empty(roots), lengths, exact


def _fit_softmax(x, target, penalty):
    # Нужен только обучению блока; в зависимости приложения scipy не входит.
    from scipy.optimize import minimize

    width = target.shape[1]

    def loss(flat):
        w = np.column_stack([np.zeros(x.shape[1]), flat.reshape(x.shape[1], -1)])
        logits = x @ w
        logs = logits - np.logaddexp.reduce(logits, axis=1, keepdims=True)
        grad = x.T @ (np.exp(logs) * target.sum(1, keepdims=True) - target)
        value = -np.sum(target * logs) + 0.5 * penalty * np.sum(w**2)
        return value, (grad + penalty * w)[:, 1:].ravel()

    start = np.zeros(x.shape[1] * (width - 1))
    flat = minimize(loss, start, jac=True, method="L-BFGS-B").x
    return np.column_stack([np.zeros(x.shape[1]), flat.reshape(x.shape[1], -1)])


def fit_prior(datasets, constant=False, iterations=8, penalty=1.0) -> LengthPrior:
    """Обучить распределение по наборам ``(peaks, roots, params)`` методом EM."""
    size = SeriesParams().max_steps
    width = {e: composition_features(datasets[0][1], constant).shape[1] for e in "AB"}
    coef = {}
    for e in "AB":
        coef[e] = np.zeros((width[e], size[e] + 1))
        coef[e][0] = -np.arange(size[e] + 1, dtype=float)
    prior = LengthPrior(coef, constant)
    for _ in range(iterations):
        total, target = 0.0, {"A": [], "B": []}
        for peaks, roots, params in datasets:
            value, lengths, _ = evidence(peaks, roots, params, prior)
            total += value
            for e in "AB":
                block = np.zeros((len(roots), size[e] + 1))
                block[:, 0] = 1.0
                for (r, exp), p in lengths.items():
                    if exp == e:
                        block[r] = 0.0
                        block[r, : len(p)] = p
                target[e].append(block)
        x = np.vstack([composition_features(d[1], constant) for d in datasets])
        fitted = {e: _fit_softmax(x, np.vstack(target[e]), penalty) for e in "AB"}
        prior = replace(prior, coef=fitted, history=[*prior.history, total])
    return prior
