import json
import math
import random
import unittest
from datetime import date, datetime, timezone, timedelta

from goratio.dataset import prepare_market_data
from goratio.episode_study import (
    _bootstrap_difference_ci,
    run_episode_evidence_bundle,
    run_episode_evidence_study,
)
from goratio.providers import RawMarketData, SINA_METADATA


def _raw_with_low_episodes() -> RawMarketData:
    start = date(2020, 1, 1)
    gold_records = []
    oil_records = []
    # More frequent low blocks give enough episodes to exercise split logic.
    low_blocks = [(300, 320), (500, 520), (700, 720), (900, 920)]
    for index in range(1100):
        ratio = 10 if any(a <= index < b for a, b in low_blocks) else 30
        gold = 1000 + index
        trading_date = (start + timedelta(days=index)).isoformat()
        gold_records.append({"date": trading_date, "close": gold})
        oil_records.append({"date": trading_date, "close": gold / ratio})
    return RawMarketData(
        source=SINA_METADATA,
        gold_records=tuple(gold_records),
        oil_records=tuple(oil_records),
        retrieved_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
    )


def _prepared():
    raw = _raw_with_low_episodes()
    return prepare_market_data(
        raw,
        period="10y",
        completed_before=date(2025, 1, 1),
        provenance="cache",
        cache_stale=False,
    )


def _counterexample_prepared():
    start = date(2023, 1, 1)
    gold_records = []
    oil_records = []
    for index in range(400):
        close = 1e-300 if index == 251 else 1e300 if index == 314 else 1.0
        trading_date = (start + timedelta(days=index)).isoformat()
        gold_records.append({"date": trading_date, "close": close})
        oil_records.append({"date": trading_date, "close": close})
    return prepare_market_data(
        RawMarketData(
            source=SINA_METADATA,
            gold_records=tuple(gold_records),
            oil_records=tuple(oil_records),
            retrieved_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
        ),
        period="10y",
        completed_before=date(2024, 3, 1),
        provenance="user_csv",
        cache_stale=False,
    )


class EpisodeStudyTests(unittest.TestCase):
    def test_iid_bootstrap_matches_reference_samples_and_seed(self) -> None:
        def reference(conditional, baseline, confidence, repetitions, seed):
            if not conditional or not baseline:
                return None
            rng = random.Random(seed)
            estimates = []
            for _ in range(repetitions):
                left = rng.choices(conditional, k=len(conditional))
                right = rng.choices(baseline, k=len(baseline))
                estimates.append(sum(left) / len(left) - sum(right) / len(right))
            estimates.sort()
            def quantile(probability):
                position = (len(estimates) - 1) * probability
                low, high = math.floor(position), math.ceil(position)
                if low == high:
                    return estimates[low]
                weight = position - low
                return estimates[low] * (1 - weight) + estimates[high] * weight
            alpha = 1 - confidence
            return [quantile(alpha / 2), quantile(1 - alpha / 2)]

        for seed in range(4):
            for length in (0, 1, 7, 40):
                conditional = tuple((i % 3 - 1) / 7 for i in range(length))
                baseline = tuple((i % 5 - 2) / 9 for i in range(length + 3))
                for repetitions in (1, 17, 99):
                    with self.subTest(seed=seed, length=length, repetitions=repetitions):
                        actual = _bootstrap_difference_ci(conditional, baseline, confidence=0.95,
                                                          repetitions=repetitions, seed=seed)
                        self.assertEqual(actual, reference(conditional, baseline, 0.95, repetitions, seed))

    def test_single_horizon_returns_episode_based_oos_split(self) -> None:
        data = _prepared()

        result = run_episode_evidence_study(data, horizon=10)

        self.assertEqual(result["horizon_trading_days"], 10)
        self.assertIn("split_date", result)
        self.assertGreater(result["episode_count"], 0)
        self.assertIn("out_of_sample", result)
        self.assertIn("evidence_status", result)
        json.dumps(result, ensure_ascii=False, allow_nan=False)

    def test_bundle_contains_three_horizons(self) -> None:
        data = _prepared()

        bundle = run_episode_evidence_bundle(data)

        self.assertEqual(set(bundle["horizons"]), {"63", "126", "252"})
        for horizon in bundle["horizons"].values():
            self.assertIn("evidence_status", horizon)

    def test_unrepresentable_baseline_is_unavailable_not_insufficient(self) -> None:
        result = run_episode_evidence_study(
            _counterexample_prepared(),
            horizon=63,
            bootstrap_repetitions=9,
        )

        baseline = result["all_sample"]["unconditional_daily_baseline"]
        self.assertEqual(result["evidence_status"], "unavailable")
        self.assertEqual(baseline["sample_count"], 86)
        self.assertEqual(baseline["unavailable_sample_count"], 1)
        self.assertIsNone(baseline["mean"])
        self.assertEqual(result["numeric_status"], "unavailable")
        self.assertEqual(result["unavailable_daily_event_count"], 1)
        json.dumps(result, ensure_ascii=False, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
