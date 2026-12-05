import json
import unittest
from datetime import date, datetime, timedelta, timezone

from goratio.dataset import prepare_market_data
from goratio.evidence_gates import run_v2_evidence_bundle, run_v2_horizon_gate
from goratio.providers import RawMarketData, SINA_METADATA


def _short_raw():
    return RawMarketData(
        source=SINA_METADATA,
        gold_records=(
            {"date": "2024-01-02", "close": 2000},
            {"date": "2024-01-03", "close": 2010},
        ),
        oil_records=(
            {"date": "2024-01-02", "close": 100},
            {"date": "2024-01-03", "close": 101},
        ),
        retrieved_at=datetime(2024, 1, 4, tzinfo=timezone.utc),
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


class EvidenceGateTests(unittest.TestCase):
    def test_short_history_returns_insufficient_for_horizon_gate(self) -> None:
        raw = _short_raw()
        data = prepare_market_data(
            raw,
            period="5y",
            completed_before=date(2024, 1, 4),
            provenance="cache",
            cache_stale=False,
        )

        result = run_v2_horizon_gate(data, horizon=63)

        self.assertEqual(result["protocol"], "goratio-2a-v1")
        self.assertEqual(result["evidence_status"], "insufficient_data")
        self.assertIn("gates", result)

    def test_bundle_has_three_horizons(self) -> None:
        raw = _short_raw()
        data = prepare_market_data(
            raw,
            period="5y",
            completed_before=date(2024, 1, 4),
            provenance="cache",
            cache_stale=False,
        )

        bundle = run_v2_evidence_bundle(data)

        self.assertEqual(set(bundle["horizons"]), {"63", "126", "252"})

    def test_unrepresentable_horizon_is_unavailable_before_insufficient_data(self) -> None:
        result = run_v2_horizon_gate(_counterexample_prepared(), horizon=63)

        self.assertEqual(result["evidence_status"], "unavailable")
        self.assertEqual(result["numeric_status"], "unavailable")
        self.assertEqual(result["gates"]["numeric_status"], "unavailable")
        self.assertFalse(result["gates"]["drawdown_passed"])
        self.assertIsNone(result["gates"]["out_of_sample_mean_net_return"])
        json.dumps(result, ensure_ascii=False, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
