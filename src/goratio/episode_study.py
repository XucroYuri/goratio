"""Episode 级样本外事件研究（协议 v2 前置证据层）。

相对 1A 的日频重叠事件研究，本模块以“episode = 一次低分位信号”为样本，
对 63/126/252 日远期收益做时间顺序切分与边界清除，并对比 episode 与全样本
基线的平均收益。当前使用 trade-level iid bootstrap 给出差值的 95% 与 98.33%
区间；后续仍需在真实合约数据上补充换月、成本与更复杂的依赖结构。
"""

import math
import random
from typing import Optional, Sequence

from .data import AlignedPoint
from .dataset import PreparedMarketData
from .episodes import Episode, chronological_split_date, collapse_low_state_episodes
from .research import (
    UNAVAILABLE_STATUS,
    UNREPRESENTABLE_FORWARD_RETURN,
    UNREPRESENTABLE_RETURN_STATISTIC,
    build_forward_events,
)

MIN_OUT_OF_SAMPLE_EPISODES = 30


class _UnrepresentableNumber(ArithmeticError):
    """有限输入在重抽样统计中仍超出浮点范围。"""


def _is_finite_number(value) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (TypeError, OverflowError):
        return False


def _require_finite(value):
    if not _is_finite_number(value):
        raise _UnrepresentableNumber
    return value


def _finite_mean(values: Sequence[float]) -> float:
    total = sum(values)
    _require_finite(total)
    return _require_finite(total / len(values))


def _quantile(values: Sequence[float], probability: float) -> float:
    if not values:
        return None
    for value in values:
        _require_finite(value)
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return _require_finite(ordered[lower])
    weight = position - lower
    return _require_finite(
        ordered[lower] * (1 - weight) + ordered[upper] * weight
    )


def _bootstrap_difference_ci(
    episode_returns: Sequence[float],
    baseline_returns: Sequence[float],
    *,
    confidence: float,
    repetitions: int = 999,
    seed: int = 20260902,
) -> Optional[list]:
    if not episode_returns or not baseline_returns:
        return None
    for value in (*episode_returns, *baseline_returns):
        _require_finite(value)
    generator = random.Random(seed)
    differences = []
    for _ in range(repetitions):
        episode_sample = generator.choices(
            episode_returns, k=len(episode_returns)
        )
        baseline_sample = generator.choices(
            baseline_returns, k=len(baseline_returns)
        )
        differences.append(
            _finite_mean(episode_sample) - _finite_mean(baseline_sample)
        )
    alpha = 1 - confidence
    return [
        _quantile(differences, alpha / 2),
        _quantile(differences, 1 - alpha / 2),
    ]


def _summarize_returns(returns: Sequence[float]) -> dict:
    if not returns:
        return {
            "sample_count": 0,
            "mean": None,
            "positive_rate": None,
        }
    unavailable_count = sum(not _is_finite_number(value) for value in returns)
    if unavailable_count:
        return {
            "sample_count": len(returns),
            "available_sample_count": len(returns) - unavailable_count,
            "unavailable_sample_count": unavailable_count,
            "mean": None,
            "positive_rate": None,
            "status": UNAVAILABLE_STATUS,
            "reason": UNREPRESENTABLE_FORWARD_RETURN,
        }
    try:
        mean = _finite_mean(returns)
        positive_rate = sum(value > 0 for value in returns) / len(returns)
    except _UnrepresentableNumber:
        return {
            "sample_count": len(returns),
            "available_sample_count": len(returns),
            "unavailable_sample_count": 0,
            "mean": None,
            "positive_rate": None,
            "status": UNAVAILABLE_STATUS,
            "reason": UNREPRESENTABLE_RETURN_STATISTIC,
        }
    return {
        "sample_count": len(returns),
        "mean": mean,
        "positive_rate": positive_rate,
    }


def _unavailable_segment(
    episode_returns: Sequence[Optional[float]],
    baseline_returns: Sequence[Optional[float]],
    *,
    reason: str,
) -> dict:
    def summary(values):
        unavailable_count = sum(
            not _is_finite_number(value) for value in values
        )
        return {
            "sample_count": len(values),
            "available_sample_count": len(values) - unavailable_count,
            "unavailable_sample_count": unavailable_count,
            "mean": None,
            "positive_rate": None,
            "status": UNAVAILABLE_STATUS,
            "reason": reason,
        }

    return {
        "conditional_episodes": summary(episode_returns),
        "unconditional_daily_baseline": summary(baseline_returns),
        "difference_mean": None,
        "difference_ci_95": None,
        "difference_ci_98_33": None,
        "numeric_status": UNAVAILABLE_STATUS,
        "numeric_reason": reason,
    }


def _segment_study(
    episodes: Sequence[Episode],
    baseline: Sequence,
    *,
    seed: int,
    repetitions: int = 999,
) -> dict:
    episode_returns = [episode.forward_return for episode in episodes]
    baseline_returns = [event.forward_return for event in baseline]
    if any(
        not _is_finite_number(value)
        for value in (*episode_returns, *baseline_returns)
    ):
        return _unavailable_segment(
            episode_returns,
            baseline_returns,
            reason=UNREPRESENTABLE_FORWARD_RETURN,
        )
    try:
        conditional = _summarize_returns(episode_returns)
        unconditional = _summarize_returns(baseline_returns)
        difference = (
            _require_finite(conditional["mean"] - unconditional["mean"])
            if conditional["mean"] is not None
            and unconditional["mean"] is not None
            else None
        )
        difference_ci_95 = _bootstrap_difference_ci(
            episode_returns,
            baseline_returns,
            confidence=0.95,
            repetitions=repetitions,
            seed=seed,
        )
        difference_ci_98_33 = _bootstrap_difference_ci(
            episode_returns,
            baseline_returns,
            confidence=1 - 0.05 / 3,
            repetitions=repetitions,
            seed=seed + 1,
        )
    except _UnrepresentableNumber:
        return _unavailable_segment(
            episode_returns,
            baseline_returns,
            reason=UNREPRESENTABLE_RETURN_STATISTIC,
        )
    return {
        "conditional_episodes": conditional,
        "unconditional_daily_baseline": unconditional,
        "difference_mean": difference,
        "difference_ci_95": difference_ci_95,
        "difference_ci_98_33": difference_ci_98_33,
    }


def run_episode_evidence_study(
    data: PreparedMarketData,
    *,
    horizon: int,
    bootstrap_repetitions: int = 999,
) -> dict:
    """对单个 horizon 运行 episode 级 OOS 证据诊断。"""
    history = data.history.points
    selected = data.selected.points
    daily_events = build_forward_events(history, selected, horizon=horizon)
    episodes = collapse_low_state_episodes(daily_events)
    split_date = chronological_split_date(selected)

    in_sample_episodes = []
    purged_episodes = []
    out_of_sample_episodes = []
    for episode in episodes:
        if episode.date < split_date:
            if episode.outcome_date < split_date:
                in_sample_episodes.append(episode)
            else:
                purged_episodes.append(episode)
        else:
            out_of_sample_episodes.append(episode)

    in_sample_baseline = [
        event
        for event in daily_events
        if event.date < split_date and event.outcome_date < split_date
    ]
    out_of_sample_baseline = [
        event for event in daily_events if event.date >= split_date
    ]

    seed = 20260902 + horizon
    all_sample = _segment_study(
        episodes, daily_events, seed=seed
    )
    in_sample = _segment_study(
        in_sample_episodes,
        in_sample_baseline,
        seed=seed + 1000,
    )
    out_of_sample = _segment_study(
        out_of_sample_episodes,
        out_of_sample_baseline,
        seed=seed + 2000,
    )

    oos_count = out_of_sample["conditional_episodes"]["sample_count"]
    familywise_interval = out_of_sample["difference_ci_98_33"]
    segments = (all_sample, in_sample, out_of_sample)
    numeric_unavailable = any(
        segment.get("numeric_status") == UNAVAILABLE_STATUS
        for segment in segments
    )
    if numeric_unavailable:
        evidence_status = UNAVAILABLE_STATUS
    elif not data.evidence_eligible or oos_count < MIN_OUT_OF_SAMPLE_EPISODES:
        evidence_status = "insufficient_data"
    elif familywise_interval and familywise_interval[0] > 0:
        evidence_status = "supported"
    else:
        evidence_status = "not_supported"

    result = {
        "method": "episode_oos_bootstrap_diagnostic_v2",
        "horizon_trading_days": horizon,
        "minimum_out_of_sample_episodes": MIN_OUT_OF_SAMPLE_EPISODES,
        "bootstrap": {
            "method": "iid_trade_level_resample",
            "repetitions": bootstrap_repetitions,
            "block_length": 1,
            "seed_base": seed,
            "limitation": "episode 已压缩为独立交易近似；仍未建模真实换月/成本/重叠组合",
        },
        "split_date": split_date.isoformat(),
        "episode_count": len(episodes),
        "split": {
            "in_sample_episodes": len(in_sample_episodes),
            "purged_boundary_episodes": len(purged_episodes),
            "out_of_sample_episodes": len(out_of_sample_episodes),
        },
        "all_sample": all_sample,
        "in_sample": in_sample,
        "out_of_sample": out_of_sample,
        "evidence_status": evidence_status,
        "limitations": [
            "episode 为低分位首次触发，忽略同一状态内的重复入场",
            "bootstrap 使用 trade-level iid 近似，尚未处理复杂时间依赖",
            "仍使用相邻收盘价代理执行，未包含真实换月和 T+1 open/settle",
        ],
    }
    if numeric_unavailable:
        unavailable_segment = next(
            segment
            for segment in segments
            if segment.get("numeric_status") == UNAVAILABLE_STATUS
        )
        result.update(
            {
                "numeric_status": UNAVAILABLE_STATUS,
                "numeric_reason": unavailable_segment["numeric_reason"],
                "unavailable_episode_count": sum(
                    not _is_finite_number(episode.forward_return)
                    for episode in episodes
                ),
                "unavailable_daily_event_count": sum(
                    not _is_finite_number(event.forward_return)
                    for event in daily_events
                ),
            }
        )
    return result


def run_episode_evidence_bundle(
    data: PreparedMarketData,
    *,
    bootstrap_repetitions: int = 999,
) -> dict:
    """对 63/126/252 三个期限运行 episode 级证据诊断。"""
    horizons = {}
    for horizon in (63, 126, 252):
        horizons[str(horizon)] = run_episode_evidence_study(
            data,
            horizon=horizon,
            bootstrap_repetitions=bootstrap_repetitions,
        )
    return {
        "method": "episode_oos_bootstrap_diagnostic_bundle_v2",
        "horizons": horizons,
    }
