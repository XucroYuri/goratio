import json
import unittest
from datetime import date, datetime, timedelta, timezone

from goratio.dataset import prepare_market_data
from goratio.formal_v2 import (
    freeze_checklist,
    generate_v2_formal_report,
    generate_v2_overview,
)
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


class FormalV2Tests(unittest.TestCase):
    def test_generate_v2_formal_report_returns_statuses(self) -> None:
        raw = _short_raw()
        data = prepare_market_data(
            raw,
            period="5y",
            completed_before=date(2024, 1, 4),
            provenance="cache",
            cache_stale=False,
        )

        report = generate_v2_formal_report(data)

        self.assertEqual(report["protocol"], "goratio-2a-v1")
        self.assertEqual(report["overall_status"], "insufficient_data")
        self.assertIn("generated_at", report)
        self.assertEqual(report["as_of"], "2024-01-03")
        self.assertIn("freeze_checklist", report)
        self.assertEqual(len(report["horizon_status"]), 3)


    def test_generate_v2_overview_returns_summary(self) -> None:
        raw = _short_raw()
        data = prepare_market_data(
            raw,
            period="5y",
            completed_before=date(2024, 1, 4),
            provenance="cache",
            cache_stale=False,
        )

        overview = generate_v2_overview(data)

        self.assertIn("overview", overview)
        self.assertIn("formal", overview)
        self.assertEqual(overview["overview"]["as_of"], "2024-01-03")
        self.assertEqual(overview["overview"]["overall_status"], "insufficient_data")


    def test_freeze_checklist_has_external_review_pending(self) -> None:
        checklist = freeze_checklist()

        self.assertTrue(checklist["pre_registered"])
        self.assertTrue(checklist["overview_cli"])
        self.assertFalse(checklist["external_review"])
        self.assertIn("review_url", checklist)
        self.assertIn("reviewed_by", checklist)
        self.assertFalse(checklist["date_stamp_signed"])

    def test_formal_report_preserves_numeric_unavailability(self) -> None:
        report = generate_v2_formal_report(_counterexample_prepared())

        self.assertEqual(report["overall_status"], "unavailable")
        self.assertEqual(report["horizon_status"]["63"], "unavailable")
        self.assertEqual(report["horizon_status"]["126"], "insufficient_data")
        self.assertEqual(report["horizon_status"]["252"], "insufficient_data")
        json.dumps(report, ensure_ascii=False, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
