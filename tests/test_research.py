import json
import unittest
from datetime import date, timedelta
from datetime import datetime, timezone
import math
import random

from goratio.data import AlignedPoint
from goratio.dataset import prepare_market_data
from goratio.providers import RawMarketData, SINA_METADATA
from goratio.research import (
    ForwardEvent,
    _moving_block_sample,
    adf_mean_reversion,
    build_forward_events,
    compare_source_results,
    structural_break_diagnostic,
    summarize_event_records,
    summarize_current,
    run_research,
)


def point(day: date, ratio: float, gold: float = 2000.0) -> AlignedPoint:
    return AlignedPoint(
        date=day,
        gold_close=gold,
        oil_close=gold / ratio,
        ratio=ratio,
    )


def _counterexample_raw() -> RawMarketData:
    start = date(2023, 1, 1)
    gold_records = []
    oil_records = []
    for index in range(400):
        close = 1e-300 if index == 251 else 1e300 if index == 314 else 1.0
        trading_date = (start + timedelta(days=index)).isoformat()
        gold_records.append({"date": trading_date, "close": close})
        oil_records.append({"date": trading_date, "close": close})
    return RawMarketData(
        source=SINA_METADATA,
        gold_records=tuple(gold_records),
        oil_records=tuple(oil_records),
        retrieved_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
    )


def _counterexample_prepared():
    return prepare_market_data(
        _counterexample_raw(),
        period="10y",
        completed_before=date(2024, 3, 1),
        provenance="user_csv",
        cache_stale=False,
    )


class CurrentStatisticsTests(unittest.TestCase):
    def test_current_state_uses_trailing_five_year_median_and_empirical_rank(self) -> None:
        start = date(2023, 1, 1)
        history = tuple(
            point(start + timedelta(days=index), 10.0) for index in range(251)
        ) + (point(start + timedelta(days=251), 20.0),)

        result = summarize_current(history, history)

        self.assertEqual(result["as_of"], "2023-09-09")
        self.assertEqual(result["ratio"], 20.0)
        self.assertEqual(result["rolling_center"], 10.0)
        self.assertEqual(result["deviation"], 1.0)
        self.assertEqual(result["historical_percentile"], 1.0)
        self.assertEqual(result["rolling_observation_count"], 252)


class MeanReversionTests(unittest.TestCase):
    def test_adf_marks_strong_stationary_log_ratio_as_supported(self) -> None:
        generator = random.Random(7)
        level = 0.0
        points = []
        start = date(2020, 1, 1)
        for index in range(600):
            level = 0.45 * level + generator.gauss(0, 0.05)
            ratio = math.exp(3 + level)
            points.append(point(start + timedelta(days=index), ratio))

        result = adf_mean_reversion(points)

        self.assertEqual(result["method"], "ADF(1)_with_intercept")
        self.assertLessEqual(result["t_statistic"], -2.86)
        self.assertEqual(result["status"], "supported")


class StructuralBreakTests(unittest.TestCase):
    def test_moving_block_sample_rejects_non_positive_block_length(self) -> None:
        for block_length in (0, -1):
            with self.subTest(block_length=block_length), self.assertRaisesRegex(
                ValueError, "block_length.*正整数"
            ):
                _moving_block_sample([], block_length, random.Random(7))

    def test_sup_f_flags_a_large_persistent_level_shift(self) -> None:
        start = date(2018, 1, 1)
        points = tuple(
            point(
                start + timedelta(days=index),
                (20.0 if index < 600 else 40.0) + (index % 7) / 100,
            )
            for index in range(1200)
        )

        result = structural_break_diagnostic(points, bootstrap_repetitions=99)

        self.assertEqual(result["method"], "single_mean_shift_sup_f")
        self.assertEqual(result["break_date"], (start + timedelta(days=600)).isoformat())
        self.assertLess(result["bootstrap_p_value"], 0.05)
        self.assertEqual(result["status"], "unstable")


class EventConstructionTests(unittest.TestCase):
    def test_state_uses_only_trailing_values_and_return_uses_exact_future_index(self) -> None:
        start = date(2024, 1, 1)
        points = tuple(
            point(
                start + timedelta(days=index),
                1.0 if index == 251 else 10.0,
                gold=100.0 + index,
            )
            for index in range(260)
        )

        events = build_forward_events(points, points, horizon=2)

        first = events[0]
        self.assertEqual(first.date, start + timedelta(days=251))
        self.assertTrue(first.low_state)
        self.assertAlmostEqual(first.forward_return, 353 / 351 - 1)
        self.assertEqual(first.history_count, 252)

    def test_rolling_rank_matches_reference_across_boundaries_and_ties(self) -> None:
        # Reference definition evaluates the entire inclusive five-year window.
        start = date(2016, 2, 20)
        for seed in range(4):
            generator = random.Random(seed)
            points = tuple(
                point(start + timedelta(days=index), generator.choice((3.0, 3.0, 5.0, 9.0)), 2000.0 + index)
                for index in range(2300)
            )
            for offset, horizon in ((0, 1), (700, 63), (1600, 126)):
                selected = points[offset:]
                actual = build_forward_events(points, selected, horizon=horizon)
                expected_dates = []
                for index in range(offset, len(points) - horizon):
                    try:
                        cutoff = points[index].date.replace(year=points[index].date.year - 5)
                    except ValueError:
                        cutoff = points[index].date.replace(year=points[index].date.year - 5, day=28)
                    if sum(p.date >= cutoff for p in points[:index + 1]) >= 252:
                        expected_dates.append(points[index].date)
                self.assertEqual([event.date for event in actual], expected_dates)
                for event in actual:
                    index = (event.date - start).days
                    try:
                        cutoff = event.date.replace(year=event.date.year - 5)
                    except ValueError:
                        cutoff = event.date.replace(year=event.date.year - 5, day=28)
                    window = [p.ratio for p in points[:index + 1] if p.date >= cutoff]
                    expected = sum(value <= points[index].ratio for value in window) / len(window)
                    self.assertEqual(event.percentile, expected)
                    self.assertEqual(event.history_count, len(window))
                    self.assertEqual(event.low_state, expected <= 0.2)
                    self.assertEqual(event.outcome_date, points[index + horizon].date)
                    self.assertEqual(event.forward_return, points[index + horizon].gold_close / points[index].gold_close - 1)

    def test_oos_evidence_uses_fixed_split_and_familywise_interval(self) -> None:
        start = date(2020, 1, 1)
        events = tuple(
            ForwardEvent(
                date=start + timedelta(days=index),
                forward_return=0.2 if index % 2 == 0 else 0.0,
                low_state=index % 2 == 0,
                percentile=0.1 if index % 2 == 0 else 0.8,
                history_count=300,
                outcome_date=start + timedelta(days=index + 1),
            )
            for index in range(400)
        )

        result = summarize_event_records(
            events,
            split_date=start + timedelta(days=280),
            horizon=63,
            evidence_eligible=True,
            bootstrap_repetitions=99,
        )

        self.assertEqual(result["split"]["rule"], "chronological_70_30")
        self.assertEqual(result["out_of_sample"]["conditional"]["sample_count"], 60)
        self.assertAlmostEqual(
            result["out_of_sample"]["difference"]["mean"], 0.1
        )
        self.assertGreater(
            result["out_of_sample"]["difference"]["familywise_ci_98_33"][0],
            0,
        )
        self.assertEqual(result["evidence_status"], "supported")

    def test_chronological_split_purges_labels_that_cross_boundary(self) -> None:
        start = date(2024, 1, 1)
        events = (
            ForwardEvent(start, 0.1, True, 0.1, 300, start + timedelta(days=2)),
            ForwardEvent(
                start + timedelta(days=1),
                0.2,
                True,
                0.1,
                300,
                start + timedelta(days=4),
            ),
            ForwardEvent(
                start + timedelta(days=3),
                0.3,
                True,
                0.1,
                300,
                start + timedelta(days=5),
            ),
        )

        result = summarize_event_records(
            events,
            split_date=start + timedelta(days=3),
            horizon=2,
            evidence_eligible=True,
            bootstrap_repetitions=9,
        )

        self.assertEqual(result["split"]["in_sample_event_observations"], 1)
        self.assertEqual(result["split"]["purged_boundary_events"], 1)
        self.assertEqual(result["split"]["out_of_sample_event_observations"], 1)

    def test_finite_returns_that_overflow_summary_are_marked_unavailable(self) -> None:
        start = date(2020, 1, 1)
        events = tuple(
            ForwardEvent(
                date=start + timedelta(days=index),
                forward_return=1e308 if index % 2 == 0 else 0.0,
                low_state=index % 2 == 0,
                percentile=0.1 if index % 2 == 0 else 0.8,
                history_count=300,
                outcome_date=start + timedelta(days=index + 1),
            )
            for index in range(40)
        )

        result = summarize_event_records(
            events,
            split_date=start + timedelta(days=30),
            horizon=63,
            evidence_eligible=True,
            bootstrap_repetitions=9,
        )

        summary = result["all_sample"]["unconditional"]
        self.assertEqual(result["evidence_status"], "unavailable")
        self.assertEqual(result["numeric_reason"], "unrepresentable_return_statistic")
        self.assertEqual(summary["sample_count"], 40)
        self.assertEqual(summary["unavailable_sample_count"], 0)
        self.assertIsNone(summary["mean"])
        json.dumps(result, ensure_ascii=False, allow_nan=False)


class ResearchProtocolTests(unittest.TestCase):
    def test_unrepresentable_forward_return_is_explicit_and_horizon_scoped(self) -> None:
        prepared = _counterexample_prepared()
        start = date(2023, 1, 1)

        events = build_forward_events(
            prepared.history.points,
            prepared.selected.points,
            horizon=63,
        )
        affected = next(event for event in events if event.date == start + timedelta(days=251))

        self.assertEqual(len(prepared.selected.points), 400)
        self.assertEqual(
            [point.ratio for point in prepared.selected.points],
            [1.0] * 400,
        )
        self.assertEqual(affected.forward_return, None)
        self.assertEqual(
            affected.forward_return_unavailable_reason,
            "unrepresentable_forward_return",
        )

        result = run_research(
            prepared,
            event_bootstrap_repetitions=9,
            structural_bootstrap_repetitions=9,
        )

        self.assertEqual(
            result["evidence_status"]["H3a_low_quantile_3m"],
            "unavailable",
        )
        self.assertEqual(
            result["event_study"]["horizons"]["63"]["unavailable_event_count"],
            1,
        )
        self.assertEqual(
            result["event_study"]["horizons"]["126"]["evidence_status"],
            "insufficient_data",
        )
        self.assertEqual(
            result["event_study"]["horizons"]["252"]["evidence_status"],
            "insufficient_data",
        )
        self.assertIn("unrepresentable_numeric_result", result["risk_flags"])
        json.dumps(result, ensure_ascii=False, allow_nan=False)

    def test_short_history_forces_every_hypothesis_to_insufficient_data(self) -> None:
        raw = RawMarketData(
            source=SINA_METADATA,
            gold_records=tuple(
                {"date": f"2024-01-{day:02d}", "close": 2000 + day}
                for day in range(1, 21)
            ),
            oil_records=tuple(
                {"date": f"2024-01-{day:02d}", "close": 80 + day / 10}
                for day in range(1, 21)
            ),
            retrieved_at=datetime(2024, 2, 1, tzinfo=timezone.utc),
        )
        prepared = prepare_market_data(
            raw,
            period="5y",
            completed_before=date(2024, 2, 1),
            provenance="online",
            cache_stale=False,
        )

        result = run_research(
            prepared,
            event_bootstrap_repetitions=9,
            structural_bootstrap_repetitions=9,
        )

        self.assertEqual(result["protocol_version"], "goratio-1a-v1")
        self.assertEqual(result["trial_count"], 6)
        self.assertTrue(
            all(
                status == "insufficient_data"
                for status in result["evidence_status"].values()
            )
        )
        self.assertIn("insufficient_history", result["risk_flags"])

    def test_cross_source_replication_requires_matching_status_and_direction(self) -> None:
        def result(direction: float):
            return {
                "mean_reversion": {"status": "not_supported"},
                "stability_diagnostic": {"status": "stable"},
                "replication": {"cross_time_status": "supported"},
                "event_study": {
                    "horizons": {
                        str(horizon): {
                            "evidence_status": "not_supported",
                            "out_of_sample": {
                                "difference": {"mean": direction}
                            },
                        }
                        for horizon in (63, 126, 252)
                    }
                },
            }

        matched = compare_source_results(
            result(0.1), result(0.2), "cn_public", "yahoo_futures"
        )
        reversed_result = compare_source_results(
            result(0.1), result(-0.2), "cn_public", "yahoo_futures"
        )

        self.assertEqual(matched["status"], "supported")
        self.assertEqual(reversed_result["status"], "not_supported")


if __name__ == "__main__":
    unittest.main()
