import io
import json
import math
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from goratio.attribution import build_attribution
from goratio.cache import CacheStore, DataLoader
from goratio.cli import main
from goratio.data import AlignedPoint
from goratio.providers import RawMarketData, SINA_METADATA


def paired(gold, oil, days=None):
    if days is None:
        days = [date(2024, 1, 1) + timedelta(days=i) for i in range(len(gold))]
    return tuple(AlignedPoint(day, g, o, g / o) for day, g, o in zip(days, gold, oil, strict=True))


class AttributionTests(unittest.TestCase):
    def test_hand_calculated_pearson_and_signed_additive_changes(self):
        # In units of ln(2), gold changes [1, 0, 2], oil [0, 2, 1], ratio [1, -2, 1].
        report = build_attribution(paired([64, 128, 128, 512], [8, 8, 32, 64]))
        self.assertEqual(report["unit"], "log_percentage_points")
        self.assertEqual(set(report["windows"]), {"3", "6", "12"})
        for window in report["windows"].values():
            self.assertEqual(window["count"], 3)
            self.assertEqual((window["previous_date"], window["as_of"]), ("2024-01-03", "2024-01-04"))
            self.assertEqual((window["sample_start"], window["sample_end"]), ("2024-01-01", "2024-01-04"))
            gold, oil = window["factors"]["gold"], window["factors"]["oil"]
            self.assertEqual((gold["weight"], oil["weight"]), (1, -1))
            self.assertAlmostEqual(gold["r"], math.sqrt(3) / 2)
            self.assertAlmostEqual(oil["r"], -math.sqrt(3) / 2)
            self.assertAlmostEqual(gold["contribution"], 200 * math.log(2))
            self.assertAlmostEqual(oil["contribution"], -100 * math.log(2))
            self.assertAlmostEqual(window["total"], 100 * math.log(2))
            self.assertEqual(window["total"], gold["contribution"] + oil["contribution"])
            self.assertIsNone(window["contribution_reason"])
            self.assertIsNone(gold["r_reason"])
            self.assertIsNone(oil["r_reason"])

    def test_oil_correlation_can_be_positive_even_with_negative_contribution(self):
        window = build_attribution(paired([1, 4, 4, 16], [1, 2, 2, 4]))["windows"]["3"]
        self.assertAlmostEqual(window["factors"]["oil"]["r"], 1.0)
        self.assertLess(window["factors"]["oil"]["contribution"], 0)

    def test_short_samples_keep_available_contributions_and_numeric_zero(self):
        for n in range(4):
            with self.subTest(observations=n):
                points = paired([1] * n, [1] * n)
                window = build_attribution(points)["windows"]["3"]
                self.assertEqual(window["count"], max(0, n - 1))
                expected_reason = ("no_observations", "no_previous_observation", None, None)[n]
                self.assertEqual(window["contribution_reason"], expected_reason)
                self.assertEqual(window["total"], 0.0 if n >= 2 else None)
                for factor in window["factors"].values():
                    self.assertIsNone(factor["r"])
                    self.assertEqual(factor["r_reason"], "insufficient_samples")
                    self.assertEqual(factor["contribution"], 0.0 if n >= 2 else None)
                    if n >= 2:
                        self.assertEqual(math.copysign(1.0, factor["contribution"]), 1.0)

    def test_constant_return_with_changing_price_and_constant_ratio_return(self):
        window = build_attribution(paired([10, 20, 40, 80], [10, 5, 20, 20]))["windows"]["3"]
        self.assertIsNone(window["factors"]["gold"]["r"])
        self.assertEqual(window["factors"]["gold"]["r_reason"], "constant_factor")
        self.assertAlmostEqual(window["factors"]["oil"]["r"], -1.0)
        self.assertEqual(window["factors"]["oil"]["contribution"], 0)

        for points, total in ((paired([3, 18, 36, 72], [3, 9, 9, 9]), 100 * math.log(2)),
                              (paired([6, 18, 9, 36], [2, 6, 3, 12]), 0.0)):
            with self.subTest(total=total):
                window = build_attribution(points)["windows"]["3"]
                self.assertAlmostEqual(window["total"], total)
                for factor in window["factors"].values():
                    self.assertIsNone(factor["r"])
                    self.assertEqual(factor["r_reason"], "constant_target")

    def test_only_pairs_wholly_inside_clamped_calendar_months_and_visible_days_count(self):
        days = [date.fromisoformat(s) for s in ("2023-05-30", "2023-05-31", "2023-11-29", "2023-11-30",
                                                "2024-02-28", "2024-02-29", "2024-03-01", "2024-05-31")]
        windows = build_attribution(paired(range(1, 9), [1] * 8, days))["windows"]
        for months, start, count in (("3", "2024-02-29", 2), ("6", "2023-11-30", 4), ("12", "2023-05-31", 6)):
            with self.subTest(months=months):
                self.assertEqual(windows[months]["start"], start)
                self.assertEqual(windows[months]["sample_start"], start)
                self.assertEqual(windows[months]["count"], count)

        points = paired(range(1, 261), [1] * 260)
        year = build_attribution(points)["windows"]["12"]
        self.assertEqual(year["count"], 251)
        self.assertEqual(year["sample_start"], points[-252].date.isoformat())

        windows = build_attribution(paired([1, 2], [1, 1], [days[4], days[-1]]))["windows"]
        self.assertEqual(windows["3"]["count"], 0)
        self.assertIsNone(windows["3"]["previous_date"])
        self.assertIsNone(windows["3"]["total"])
        self.assertEqual(windows["3"]["contribution_reason"], "no_previous_observation")
        self.assertEqual(windows["6"]["count"], 1)

    def test_explicit_gaps_remove_only_crossing_pairs_and_never_reuse_stale_contributions(self):
        days = [date(2024, 1, i) for i in (1, 2, 3, 6, 7, 9, 12)]
        points = paired([2, 4, 4, 1, 3, 6, 9], [1, 1, 2, 2, 1, 2, 4], days)
        window = build_attribution(points, [date(2024, 1, 4), date(2024, 1, 10)])["windows"]["3"]
        self.assertEqual(window["count"], 4)
        self.assertEqual((window["previous_date"], window["as_of"]), ("2024-01-09", "2024-01-12"))
        self.assertEqual(window["sample_end"], "2024-01-09")
        self.assertEqual(window["contribution_reason"], "known_gap")
        self.assertIsNone(window["total"])
        for factor in window["factors"].values():
            self.assertIsNone(factor["contribution"])
            self.assertTrue(math.isfinite(factor["r"]))

    def test_missing_or_invalid_endpoint_excludes_both_adjacent_pairs(self):
        points = paired([1, 2, 3, 4, 5, 6], [1] * 6)
        for field, bad in (("gold_close", None), ("oil_close", 0), ("ratio", math.inf), ("ratio", math.nan)):
            with self.subTest(field=field, bad=bad):
                broken = (*points[:2], replace(points[2], **{field: bad}), *points[3:])
                window = build_attribution(broken)["windows"]["3"]
                self.assertEqual(window["count"], 3)
                self.assertAlmostEqual(window["total"], 100 * math.log(6 / 5))
                broken = (*points[:-1], replace(points[-1], **{field: bad}))
                window = build_attribution(broken)["windows"]["3"]
                self.assertEqual(window["count"], 4)
                self.assertIsNone(window["total"])
                self.assertEqual(window["contribution_reason"], "invalid_prices")
                json.dumps(window, allow_nan=False)

    def test_extreme_and_adjacent_representable_closes_produce_finite_changes(self):
        tiny, huge = math.ulp(0.0), sys.float_info.max
        points = paired([tiny, huge, 1, tiny, huge], [1] * 5)
        for sequence, direction in ((points, 1), (paired([huge, tiny, 1, huge, tiny], [1] * 5), -1)):
            with self.subTest(direction=direction):
                report = build_attribution(sequence)
                json.dumps(report, allow_nan=False)
                window = report["windows"]["12"]
                self.assertEqual(window["count"], 4)
                self.assertAlmostEqual(window["total"], direction * 100 * (math.log(huge) - math.log(tiny)))
                self.assertAlmostEqual(window["factors"]["gold"]["r"], 1.0)
                self.assertEqual(window["factors"]["oil"]["r_reason"], "constant_factor")

        # Proportional movement leaves the ratio flat even when both quotients overflow.
        oil = [1e-195, 1e280]
        gold = [16 * price for price in oil]
        window = build_attribution(paired(gold, oil))["windows"]["3"]
        self.assertEqual(window["total"], 0.0)
        self.assertGreater(window["factors"]["gold"]["contribution"], 0.0)
        self.assertLess(window["factors"]["oil"]["contribution"], 0.0)

        previous = 1e300
        current = math.nextafter(previous, math.inf)
        window = build_attribution(paired([previous, current], [1, 1]))["windows"]["3"]
        self.assertGreater(window["total"], 0.0)
        self.assertEqual(window["total"], 100 * math.log1p((current - previous) / previous))


class DashboardAttributionTests(unittest.TestCase):
    def test_serve_export_refresh_cached_prices_gaps_and_completed_day_together(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        timestamp = datetime(2024, 1, 10, tzinfo=timezone.utc)
        store = CacheStore(root, clock=lambda: timestamp)
        loader = DataLoader(cache=store, providers={})
        cutoff = date(2024, 1, 9)
        days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-08", "2024-01-09"]
        raw = RawMarketData(
            source=SINA_METADATA,
            gold_records=tuple({"date": d, "close": g} for d, g in zip(days, [64, 128, 128, 512, 300]))
                         + ({"date": "2024-01-05", "close": 200},),
            oil_records=tuple({"date": d, "close": o} for d, o in zip(days, [8, 8, 32, 64, 40])),
            retrieved_at=timestamp,
        )
        store.write(raw)

        def web(*args):
            output, errors = io.StringIO(), io.StringIO()
            code = main(["web", *args, "--cache-only"], loader=loader, today=lambda: cutoff,
                        stdout=output, stderr=errors)
            self.assertEqual(code, 0, errors.getvalue())
            return output.getvalue()

        with patch("goratio.cli.serve_dashboard") as serve:
            web("serve")
        load = serve.call_args.kwargs["payload_factory"]
        first = load()
        self.assertIs(load()["attribution"], first["attribution"])
        self.assertEqual(first["attribution"], json.loads(web("export", "--json"))["attribution"])
        initial = first["attribution"]["windows"]["3"]
        self.assertEqual((initial["count"], initial["as_of"]), (3, "2024-01-08"))

        store.write(replace(raw, oil_records=(*raw.oil_records, {"date": "2024-01-05", "close": None})))
        gap = load()
        self.assertEqual(gap["series"], first["series"])
        self.assertIs(gap["overview"], first["overview"])
        self.assertEqual(gap["series_break_dates"], ["2024-01-05"])
        latest = gap["attribution"]["windows"]["3"]
        self.assertEqual((latest["count"], latest["contribution_reason"]), (2, "known_gap"))
        self.assertIsNone(latest["total"])
        self.assertEqual(gap["attribution"], json.loads(web("export", "--json"))["attribution"])

        # Revise both legs at equal scale. The plotted ratios stay the same.
        def revise(records):
            return tuple({**row, "close": 2 * row["close"]} if row["date"] == "2024-01-08" else row
                         for row in records)

        store.write(replace(raw, gold_records=revise(raw.gold_records), oil_records=revise(raw.oil_records)))
        revised = load()
        self.assertEqual(revised["series"], first["series"])
        self.assertEqual(revised["attribution"], json.loads(web("export", "--json"))["attribution"])
        revised_window = revised["attribution"]["windows"]["3"]
        self.assertGreater(revised_window["factors"]["gold"]["contribution"], initial["factors"]["gold"]["contribution"])
        self.assertAlmostEqual(revised_window["total"], initial["total"])

        cutoff += timedelta(days=1)
        next_day = load()["attribution"]
        self.assertEqual(next_day, json.loads(web("export", "--json"))["attribution"])
        window = next_day["windows"]["3"]
        self.assertEqual((window["count"], window["as_of"], window["previous_date"]),
                         (4, "2024-01-09", "2024-01-08"))
