"""
Forecast Module for WiFi Tracker
Small self-selecting models that predict daily usage. Pure functions, stdlib only.
"""

from collections.abc import Callable, Sequence
from datetime import date

DEFAULT_MODEL = "weighted"
HORIZON = 14  # days predicted at each backtest step
MIN_TRAIN = 28  # days a model sees before its first backtest step
MIN_STEPS = 14  # backtest steps needed before the result means anything
SWITCH_RATIO = 0.9  # switch only when another model's error is at least 10% lower

Model = Callable[[Sequence[date], Sequence[float], Sequence[date]], list[float]]


def _weighted(days: Sequence[date], values: Sequence[float], future: Sequence[date]) -> list[float]:
    """Exponentially weighted average: recent days count more."""
    head = values[:7]
    level = sum(head) / len(head)
    for value in values[7:]:
        level += 0.1 * (value - level)
    return [level] * len(future)


def _average(days: Sequence[date], values: Sequence[float], future: Sequence[date]) -> list[float]:
    """Plain average of the last four weeks."""
    recent = values[-28:]
    return [sum(recent) / len(recent)] * len(future)


def _weekday(days: Sequence[date], values: Sequence[float], future: Sequence[date]) -> list[float]:
    """Weighted average scaled by how each weekday usually compares."""
    mean = sum(values) / len(values)
    base = _weighted(days, values, future)
    if mean <= 0:
        return base
    factors = []
    for weekday in range(7):
        seen = [v / mean for d, v in zip(days, values, strict=True) if d.weekday() == weekday]
        # Shrink towards 1 so a couple of odd days don't look like a pattern.
        factors.append((sum(seen) + 2) / (len(seen) + 2))
    return [p * factors[d.weekday()] for p, d in zip(base, future, strict=True)]


MODELS: dict[str, Model] = {"weighted": _weighted, "average": _average, "weekday": _weekday}


def predict(
    model: str, days: Sequence[date], values: Sequence[float], future: Sequence[date]
) -> list[float]:
    """Predict usage for each future day (zeros without history)."""
    if not values:
        return [0.0] * len(future)
    return MODELS.get(model, _weighted)(days, values, future)


def backtest(
    model: str, days: Sequence[date], values: Sequence[float]
) -> tuple[float, float] | None:
    """Replay history and return (path error, relative error of the 14-day total).

    The path error compares running totals day by day, since a run-out date
    depends on when data is used and not only on how much. Returns None when
    there is too little history.
    """
    steps = range(MIN_TRAIN, len(values) - HORIZON + 1)
    if len(steps) < MIN_STEPS:
        return None
    path = final = actual_total = 0.0
    for t in steps:
        predicted = predict(model, days[:t], values[:t], days[t : t + HORIZON])
        gap = 0.0
        for p, actual in zip(predicted, values[t : t + HORIZON], strict=True):
            gap += p - actual
            path += abs(gap)
            actual_total += actual
        final += abs(gap)
    if actual_total <= 0:
        return None
    return path / actual_total, final / actual_total


def choose_model(days: Sequence[date], values: Sequence[float], current: str) -> str:
    """Return the model to use: the current one unless another is clearly better."""
    errors = {name: result[0] for name in MODELS if (result := backtest(name, days, values))}
    if current not in errors:
        return current if current in MODELS else DEFAULT_MODEL
    best = min(errors, key=lambda name: errors[name])
    return best if errors[best] < SWITCH_RATIO * errors[current] else current
