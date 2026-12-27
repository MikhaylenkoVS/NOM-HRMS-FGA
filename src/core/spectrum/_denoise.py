"""Denoising + GMM noise threshold."""

import logging
import numpy as np
from dataclasses import dataclass
from src.configs.loader import NOISE_CFG

logger = logging.getLogger(__name__)

# Значения по умолчанию для GMM — единый источник: configs/constants/noise.json.
# Литералов в сигнатурах быть не должно: любое изменение параметров шумоподавления
# выполняется правкой JSON, а не кода.
_GMM_MAX_COMPONENTS: int = NOISE_CFG.max_components
_GMM_MAX_ITER: int = NOISE_CFG.max_iter
_GMM_TOL: float = NOISE_CFG.tol
_GMM_BINS: int = NOISE_CFG.histogram_bins
_GMM_MIN_GAIN: float = NOISE_CFG.bic_min_gain
_GMM_WIDTH_RATIO: float = NOISE_CFG.noise_width_ratio
_GMM_TRUNCATED: float = NOISE_CFG.truncated_left_mass


def denoise(
    spec,
    *,
    force=NOISE_CFG.force,
    intensity=None,
    quantile=None,
    intensity_relative=False,
    max_removed_ratio=None,
):
    """Remove noise peaks from a spectrum.

    Thin wrapper around ``Spectrum.noise_filter()``.

    Parameters
    ----------
    spec : Spectrum
        Input spectrum.
    force : float, keyword-only, optional
        Multiplier applied to the auto-detected noise level. Default 1.0
        (ровно граница шум/сигнал).
    intensity : float, keyword-only, optional
        Intensity threshold. Takes priority when given.
    quantile : float, keyword-only, optional
        Lower intensity quantile in [0, 1]. Used if ``intensity`` is None.
    intensity_relative : bool, keyword-only, optional
        If True, ``intensity`` is a fraction of the base peak (max
        intensity = 1); must be in ``(0, 1]``. If False (default),
        ``intensity`` is an absolute threshold.
    max_removed_ratio : float or None, keyword-only, optional
        Override the safety guard: if the threshold removes more than this
        fraction of peaks, the filter is skipped. ``1.0`` disables the guard;
        ``None`` (default) uses ``NOISE_CFG.max_removed_ratio`` for explicit
        thresholds; в режиме GMM предохранитель не нужен: полный пиклист
        Orbitrap на 90–97 % состоит из шума.

    Returns
    -------
    Spectrum
        Denoised spectrum.

    Notes
    -----
    Parameter priority is ``intensity`` > ``quantile`` > ``force``.
    """
    return spec.noise_filter(
        force=force,
        intensity=intensity,
        quantile=quantile,
        intensity_relative=intensity_relative,
        max_removed_ratio=max_removed_ratio,
    )


# ===========================================================================
# ЭТАП 2b: Назначение брутто-формул
# ===========================================================================


# GMM noise threshold (from noise.py)
def _log_gaussian_pdf(x: np.ndarray, mean: float, var: float) -> np.ndarray:
    """Log-probability density of a 1-D normal distribution."""
    return -0.5 * (np.log(2 * np.pi * var) + (x - mean) ** 2 / var)


def fit_gmm_1d(
    x: np.ndarray,
    n_components: int,
    *,
    counts: np.ndarray | None = None,
    min_var: float | None = None,
    max_iter: int = _GMM_MAX_ITER,
    tol: float = _GMM_TOL,
    random_state: int = 42,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    """Fit a 1-D Gaussian mixture model via EM.

    Parameters
    ----------
    x : np.ndarray, shape (n,)
        Логарифмы интенсивностей либо центры столбцов гистограммы.
    n_components : int
        Number of Gaussians in the mixture.
    counts : np.ndarray or None
        Число пиков в каждой точке ``x``. С гистограммой время не зависит от
        длины пиклиста, поэтому подвыборка не нужна.
    min_var : float or None
        Нижняя граница дисперсии. По умолчанию ``1e-6 * var(x)``.
    max_iter : int
        Maximum EM iterations.
    tol : float
        Порог относительного изменения log-правдоподобия.
    random_state : int
        Seed kept for API compatibility: инициализация по квантилям
        детерминирована.

    Returns
    -------
    weights, means, vars : np.ndarray, shape (K,)
        Параметры компонент.
    log_likelihood : float
        Final log-likelihood of the data under the fitted model.
    """
    x = np.asarray(x, dtype=float)
    w = np.ones(len(x)) if counts is None else np.asarray(counts, dtype=float)
    order = np.argsort(x, kind="stable")
    x, w = x[order], w[order]
    n, K = w.sum(), n_components

    centre = (w * x).sum() / n
    spread = max((w * (x - centre) ** 2).sum() / n, NOISE_CFG.eps)
    floor = 1e-6 * spread if min_var is None else min_var
    quantiles = np.searchsorted(np.cumsum(w) / n, (np.arange(K) + 0.5) / K)
    means = x[np.clip(quantiles, 0, len(x) - 1)].copy()
    if len(np.unique(means)) < K:
        # Совпавшие центры EM не разводит: расставляем их по всей шкале.
        means = np.linspace(x[0], x[-1], K)
    vars = np.full(K, max(spread / K, floor))
    weights = np.full(K, 1.0 / K)

    log_likelihood = -np.inf
    for _ in range(max_iter):
        logs = np.log(weights + NOISE_CFG.eps) + _log_gaussian_pdf(
            x[:, None], means, vars
        )
        top = logs.max(axis=1, keepdims=True)
        resp = np.exp(logs - top)
        total = resp.sum(axis=1, keepdims=True)
        log_lik = float((w * (top + np.log(total))[:, 0]).sum())
        if abs(log_lik - log_likelihood) <= tol * max(1.0, abs(log_lik)):
            log_likelihood = log_lik
            break
        log_likelihood = log_lik

        resp *= w[:, None] / total
        size = np.maximum(resp.sum(axis=0), NOISE_CFG.eps)
        weights = size / n
        means = (resp * x[:, None]).sum(axis=0) / size
        vars = (resp * (x[:, None] - means) ** 2).sum(axis=0) / size
        vars = np.maximum(vars, floor)

    return weights, means, vars, log_likelihood


# ===========================================================================
# BIC model selection
# ===========================================================================


def bic(log_likelihood: float, n_params: int, n_samples: int) -> float:
    """Bayesian Information Criterion.

    BIC = -2·log(L) + m·log(n)

    Lower is better.
    """
    return -2.0 * log_likelihood + n_params * np.log(n_samples)


# ===========================================================================
# Gaussian intersection
# ===========================================================================


def gaussian_intersection(
    mu1: float,
    sigma1: float,
    pi1: float,
    mu2: float,
    sigma2: float,
    pi2: float,
) -> float:
    """Find x where two weighted 1-D Gaussians intersect.

    Solves:

        π₁·N(x|μ₁,σ₁²) = π₂·N(x|μ₂,σ₂²)

    which reduces to the quadratic A·x² + B·x + C = 0, with:

        A = 1/(2σ₁²) - 1/(2σ₂²)
        B = μ₂/σ₂² - μ₁/σ₁²
        C = μ₁²/(2σ₁²) - μ₂²/(2σ₂²) - ln(σ₂/σ₁) - ln(π₁/π₂)

    Returns the root that lies between μ₁ and μ₂.
    """
    v1, v2 = sigma1**2, sigma2**2

    A = 1.0 / (2.0 * v1) - 1.0 / (2.0 * v2)
    B = mu2 / v2 - mu1 / v1
    C = (
        (mu1**2) / (2.0 * v1)
        - (mu2**2) / (2.0 * v2)
        - np.log(sigma2 / sigma1)
        - np.log(pi1 / pi2)
    )

    if abs(A) < NOISE_CFG.eps:
        # Degenerate: equal variances → linear equation
        if abs(B) > NOISE_CFG.eps:
            return -C / B
        # Otherwise fall back to midpoint
        return (mu1 + mu2) / 2.0

    disc = B**2 - 4.0 * A * C
    if disc < 0:
        # No real intersection -- return midpoint
        return (mu1 + mu2) / 2.0

    sqrt_disc = np.sqrt(disc)
    x1 = (-B + sqrt_disc) / (2.0 * A)
    x2 = (-B - sqrt_disc) / (2.0 * A)

    # Pick the root between μ₁ and μ₂
    lo, hi = (mu1, mu2) if mu1 < mu2 else (mu2, mu1)
    for xc in (x1, x2):
        if lo <= xc <= hi:
            return xc

    # Neither is between; return the one closer to the midpoint
    mid = (mu1 + mu2) / 2.0
    return x1 if abs(x1 - mid) < abs(x2 - mid) else x2


# ===========================================================================
# Noise threshold result
# ===========================================================================


@dataclass
class NoiseThresholdResult:
    """Result of GMM-based noise threshold detection."""

    threshold: float
    """Intensity threshold in the original (non-log) scale."""

    threshold_log: float
    """Threshold in log10(intensity) space."""

    n_components: int
    """Selected number of Gaussian components (K*)."""

    bic_values: list[float]
    """BIC value for each K = 1 .. max_components."""

    status: str = "ok"
    """``ok``; ``truncated`` — шум уже срезан; ``no_split`` — сигнал не отделён."""


# ===========================================================================
# Public API
# ===========================================================================


def _select_components(bics: list[float]) -> int:
    """Изгиб BIC: последнее K, которое ещё даёт заметную долю общего падения.

    На сотнях тысяч пиков минимум BIC уходит к предельному K: лишние гауссианы
    подгоняют форму шума. Поэтому берём изгиб, а не минимум.
    """
    best = int(np.argmin(bics))
    total = bics[0] - bics[best]
    if best == 0 or total <= 0:
        return 1
    K = 1
    while K <= best and bics[K - 1] - bics[K] >= _GMM_MIN_GAIN * total:
        K += 1
    return K


def _noise_boundary(weights, means, sigmas, peak: float, lo: float, hi: float):
    """Самая правая точка, где плотность шума ещё не ниже плотности сигнала.

    Шум — компонента, образующая главный максимум гистограммы ``peak``, вместе со всеми
    узкими компонентами рядом и левее. Сигнал — компоненты заметно шире неё
    или сдвинутые далеко вправо. Для двух гауссиан это их пересечение.
    """
    grid = np.linspace(lo, hi, 4001)
    # Логарифмы: вдали от узких компонент сами плотности обращаются в ноль.
    dens = np.log(weights + NOISE_CFG.eps) + _log_gaussian_pdf(
        grid[:, None], means, sigmas**2
    )
    mode = int(dens[int(np.abs(grid - peak).argmin())].argmax())
    signal = (sigmas >= _GMM_WIDTH_RATIO * sigmas[mode]) | (
        means >= means[mode] + _GMM_WIDTH_RATIO * sigmas[mode]
    )
    if not signal.any():
        # Популяции одной ширины и близко: сигнал — та, что правит справа.
        right = int(dens[-1].argmax())
        if means[right] <= means[mode]:
            return None
        signal[right] = True
    noise = ~signal
    above = np.logaddexp.reduce(dens[:, noise], axis=1) >= np.logaddexp.reduce(
        dens[:, signal], axis=1
    )
    above &= grid >= means[mode]
    if not above.any() or above[-1]:
        return None
    return float(grid[np.flatnonzero(above)[-1]])


def compute_noise_threshold(
    intensities: np.ndarray,
    *,
    max_components: int = _GMM_MAX_COMPONENTS,
    random_state: int = 42,
) -> NoiseThresholdResult:
    """Граница шум/сигнал по смеси гауссиан на lg I (или lg S/N).

    Независимая реализация подхода Potemkin, Proskurnin, Volkov
    (Anal. Chem. 2024, 96, 5455, doi:10.1021/acs.analchem.3c05453).

    1. ``x = lg I`` по всем пикам, без подвыборки (гистограмма).
    2. GMM для ``K = 1 .. max_components``; K выбирается по изгибу BIC.
    3. Компоненты делятся на шумовые и сигнальные (:func:`_noise_boundary`).
    4. Порог — пересечение суммарных плотностей шума и сигнала.

    Если главный максимум плотности стоит на левом краю и провала между шумом
    и сигналом нет, список уже обрезан и шум не наблюдается: порог 0, ``status="truncated"``.
    """
    values = np.asarray(intensities, dtype=float)
    values = values[np.isfinite(values) & (values > 0)]

    def keep_all(status: str, K: int = 1, bics=()) -> NoiseThresholdResult:
        return NoiseThresholdResult(0.0, -np.inf, K, list(bics), status)

    if len(values) == 0:
        return keep_all("no_split")
    x = np.log10(values)
    if np.ptp(x) <= NOISE_CFG.eps:
        return keep_all("no_split")

    counts, edges = np.histogram(x, _GMM_BINS)
    centres = (edges[1:] + edges[:-1]) / 2
    step = edges[1] - edges[0]

    models, bics = [], []
    for K in range(1, min(max_components, len(np.unique(x))) + 1):
        model = fit_gmm_1d(
            centres, K, counts=counts, min_var=step**2, random_state=random_state
        )
        models.append(model)
        bics.append(float(bic(model[3], K * 3 - 1, len(x))))

    best_K = _select_components(bics)
    if best_K == 1:
        return keep_all("no_split", 1, bics)
    weights, means, vars_arr, _ = models[best_K - 1]

    coarse, c_edges = np.histogram(x, min(60, max(10, int(len(x) ** 0.5))))
    top = int(coarse.argmax())
    peak = c_edges[top]
    x_thr = _noise_boundary(
        weights,
        means,
        np.sqrt(vars_arr),
        (peak + c_edges[top + 1]) / 2,
        x.min(),
        x.max(),
    )
    if np.mean(x < peak) < _GMM_TRUNCATED:
        # Слева от максимума пусто: либо шум уже срезан, либо он очень узкий.
        # Во втором случае порог попадает в провал между двумя группами пиков.
        valley = False
        if x_thr is not None:
            k = int(np.clip(np.searchsorted(c_edges, x_thr) - 1, 0, len(coarse) - 1))
            valley = coarse[k] < 0.5 * coarse[k:].max()
        if not valley:
            return keep_all("truncated", best_K, bics)

    if x_thr is None:
        return keep_all("no_split", best_K, bics)
    return NoiseThresholdResult(float(10.0**x_thr), x_thr, best_K, bics)
