"""本地工作台的描述性同日相关和金油比对数变化分解。"""

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from datetime import date
from itertools import pairwise
import math
from statistics import correlation
from sys import float_info
from typing import NamedTuple

from .dashboard_plot import months_before, positive
from .data import AlignedPoint


DASHBOARD_POINT_LIMIT = 252


class _Sample(NamedTuple):
    previous_date: date
    current_date: date
    gold: float
    oil: float
    target: float


def _log_change(previous: float, current: float) -> float | None:
    previous, current = positive(previous), positive(current)
    if previous is None or current is None:
        return None
    quotient = current / previous
    if 0.5 <= quotient <= 2:
        # The price difference retains tiny moves even when division rounds to one.
        return math.log1p((current - previous) / previous)
    if float_info.min <= quotient < math.inf:
        return math.log(quotient)
    # Keep the quotient in mantissa/exponent form when it overflows or becomes
    # subnormal. Identical growth factors must still cancel across instruments.
    numerator, current_exp = math.frexp(current)
    denominator, previous_exp = math.frexp(previous)
    mantissa, adjustment = math.frexp(numerator / denominator)
    return math.log(mantissa) + (current_exp - previous_exp + adjustment) * math.log(2)


def _pearson(target: list[float], factor: list[float]) -> tuple[float | None, str | None]:
    if len(target) < 3:
        return None, "insufficient_samples"
    if min(target) == max(target):
        return None, "constant_target"
    if min(factor) == max(factor):
        return None, "constant_factor"
    return max(-1.0, min(1.0, correlation(target, factor))), None


def _window(
    points: Sequence[AlignedPoint], samples: list[_Sample], latest_reason: str | None, months: int,
) -> dict:
    end = points[-1].date if points else None
    start = months_before(end, months) if end else None
    eligible = [sample for sample in samples if sample.previous_date >= start] if start else []
    previous_date = points[-2].date if len(points) >= 2 else None
    if previous_date is not None and previous_date < start:
        previous_date = None
        latest_reason = "no_previous_observation"

    target = [sample.target for sample in eligible]
    factors = {}
    for name, weight, changes in (
        ("gold", 1, [sample.gold for sample in eligible]),
        ("oil", -1, [sample.oil for sample in eligible]),
    ):
        r, reason = _pearson(target, changes)
        contribution = None
        if latest_reason is None:
            contribution = weight * (100 * changes[-1]) if changes[-1] else 0.0
        factors[name] = {
            "weight": weight, "r": r, "r_reason": reason, "contribution": contribution,
        }
    total = None
    if latest_reason is None:
        total = factors["gold"]["contribution"] + factors["oil"]["contribution"]
    return {
        "start": start.isoformat() if start else None,
        "as_of": end.isoformat() if end else None,
        "previous_date": previous_date.isoformat() if previous_date else None,
        "count": len(eligible),
        "sample_start": eligible[0].previous_date.isoformat() if eligible else None,
        "sample_end": eligible[-1].current_date.isoformat() if eligible else None,
        "total": total,
        "contribution_reason": latest_reason,
        "factors": factors,
    }


def build_attribution(points: Sequence[AlignedPoint], break_dates: Iterable[date] = ()) -> dict:
    """Use completed, date-ordered common observations and the chart's explicit gaps."""
    points = points[-DASHBOARD_POINT_LIMIT:]
    breaks = sorted(break_dates)
    samples = []
    latest_reason = "no_previous_observation" if points else "no_observations"
    for previous, current in pairwise(points):
        next_break = bisect_right(breaks, previous.date)
        if next_break < len(breaks) and breaks[next_break] < current.date:
            latest_reason = "known_gap"
            continue

        gold = _log_change(previous.gold_close, current.gold_close)
        oil = _log_change(previous.oil_close, current.oil_close)
        target = _log_change(previous.ratio, current.ratio)
        if gold is None or oil is None or target is None:
            latest_reason = "invalid_prices"
            continue
        samples.append(_Sample(previous.date, current.date, gold, oil, target))
        latest_reason = None

    return {
        "unit": "log_percentage_points",
        "correlation_method": "pearson_r_same_day_log_returns",
        "windows": {str(m): _window(points, samples, latest_reason, m) for m in (3, 6, 12)},
    }
