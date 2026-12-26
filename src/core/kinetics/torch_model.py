"""Дифференцируемая огибающая на PyTorch и подгонка общих параметров.

Вход — :func:`~src.core.kinetics.sites.site_matrix`, то есть RDKit-графы,
сведённые к числу центров каждого типа. Параметры общие для всех молекул.
"""

from __future__ import annotations

import math

import numpy as np

from .sites import SITE_TYPES


def log_envelope(counts, theta, exp: str):
    """``ln`` огибающих: ``(молекулы, Nmax + 1)``; вне серии ``-inf``."""
    import torch

    counts = torch.as_tensor(np.asarray(counts), dtype=torch.long)
    keep = [i for i, (_, e, _) in enumerate(SITE_TYPES) if e == exp]
    counts, theta = counts[:, keep], theta[..., keep]
    size = int(counts.sum(1).max()) + 1 if len(counts) else 1
    # Свёртка в обычном масштабе; max(theta, 0) вынесен, чтобы не переполнить.
    peak = torch.clamp(theta, min=0)
    stay, step = torch.exp(-peak), torch.exp(theta - peak)
    poly = torch.zeros(len(counts), size, dtype=theta.dtype)
    poly = torch.cat([torch.ones_like(poly[:, :1]), poly[:, 1:]], 1)
    for j in range(len(keep)):
        for i in range(int(counts[:, j].max()) if len(counts) else 0):
            moved = torch.cat([torch.zeros_like(poly[:, :1]), poly[:, :-1]], 1)
            new = poly * stay[j] + moved * step[j]
            poly = torch.where((counts[:, j] > i)[:, None], new, poly)
    inside = torch.arange(size)[None, :] <= counts.sum(1, keepdim=True)
    safe = torch.where(inside, poly, torch.ones_like(poly))
    logs = torch.where(inside, torch.log(safe), torch.full_like(poly, -math.inf))
    return logs - torch.logsumexp(logs, 1, keepdim=True)


def fit_log_odds(counts, observed, exp: str, prior_sd=1.5, steps=200):
    """Подогнать общие ``theta`` по веществам известного строения.

    ``observed`` — массив ``(молекулы, ступени)``, NaN для ненаблюдаемых
    ступеней. Возвращает ``theta`` и стандартные ошибки в приближении Лапласа
    (для типов, которых нет в данных, — априорные 0 и ``prior_sd``).
    """
    import torch

    observed = torch.as_tensor(np.asarray(observed, float))
    theta = torch.zeros(len(SITE_TYPES), dtype=torch.float64, requires_grad=True)
    size = int(np.asarray(counts)[:, [e == exp for _, e, _ in SITE_TYPES]].sum(1).max())
    observed = observed[:, : size + 1]
    if observed.shape[1] < size + 1:
        raise ValueError("в observed меньше ступеней, чем групп в молекулах")
    seen = torch.isfinite(observed) & (observed > 0)

    def loss(value):
        logs = log_envelope(counts, value, exp)
        use = seen & torch.isfinite(logs)
        residual = torch.where(use, torch.log(torch.where(use, observed, 1.0)), 0.0)
        residual = residual - torch.where(use, logs, 0.0)
        n = use.sum(1, keepdim=True).clamp(min=1)
        residual = torch.where(use, residual - residual.sum(1, keepdim=True) / n, 0.0)
        return (
            0.5 * (residual**2).sum() / 0.25**2 + 0.5 * (value**2).sum() / prior_sd**2
        )

    optimizer = torch.optim.LBFGS(
        [theta], max_iter=steps, line_search_fn="strong_wolfe"
    )

    def closure():
        optimizer.zero_grad()
        value = loss(theta)
        value.backward()
        return value

    optimizer.step(closure)
    hessian = torch.autograd.functional.hessian(loss, theta.detach())
    error = torch.sqrt(torch.diagonal(torch.linalg.inv(hessian)))
    return theta.detach().numpy(), error.numpy()
