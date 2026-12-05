import io
import json
import math
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from goratio.cache import CacheStore, DataLoader
from goratio.cli import main
from goratio.dataset import prepare_market_data
from goratio.labels import status_label
from goratio.protocol_v2 import factor_snapshot, factor_snapshot_variant_b
from goratio.providers import RawMarketData, SINA_METADATA


REASON = "unrepresentable_valuation_ratio"
START = date(2020, 1, 1)
CUTOFF = date(2022, 1, 1)
VARIANTS = (factor_snapshot, factor_snapshot_variant_b)


def prices_with_observation(index=-1, *, gold=1.0, oil=0.125):
    # Four equally frequent ratios give variant B a stable, nonzero MAD.
    closes = [(1.0, 1.0 / 2 ** (i % 4)) for i in range(504)]
    closes[index] = (gold, oil)
    dates = [(START + timedelta(days=i)).isoformat() for i in range(len(closes))]
    return RawMarketData(
        source=SINA_METADATA,
        gold_records=tuple({"date": day, "close": pair[0]} for day, pair in zip(dates, closes)),
        oil_records=tuple({"date": day, "close": pair[1]} for day, pair in zip(dates, closes)),
        retrieved_at=datetime(2022, 1, 1, tzinfo=timezone.utc),
    )


def prepare(raw):
    return prepare_market_data(raw, period="5y", completed_before=CUTOFF,
                               provenance="cache", cache_stale=False)


class ValuationRatioTests(unittest.TestCase):
    def assert_unavailable_valuation(self, snapshot):
        self.assertFalse(snapshot["available"])
        self.assertEqual(snapshot["reason"], REASON)
        for key in ("valuation", "factors", "research_state"):
            self.assertNotIn(key, snapshot)
        json.dumps(snapshot, allow_nan=False)

    def test_real_price_overflow_and_underflow_at_current_or_inside_window(self):
        for index in (-1, 130):
            for gold, oil, ratio in ((1e300, 1e-300, math.inf), (1e-300, 1e300, 0.0)):
                data = prepare(prices_with_observation(index, gold=gold, oil=oil))
                point = data.history.points[index]
                self.assertEqual((point.gold_close, point.oil_close, point.ratio), (gold, oil, ratio))
                for variant in VARIANTS:
                    with self.subTest(index=index, ratio=ratio, variant=variant.__name__):
                        self.assert_unavailable_valuation(variant(data))

    def test_direct_call_checks_selected_value_and_each_window_member(self):
        data = prepare(prices_with_observation())
        bad_ratios = (None, True, "bad", complex(1, 1), math.nan, -math.inf, -2, 0,
                      10**400, Decimal("sNaN"), Decimal("1e-1000"))
        for role, index in (("selected", -1), ("history", 100)):
            series = getattr(data, role)
            for bad in bad_ratios:
                points = list(series.points)
                points[index] = replace(points[index], ratio=bad)
                sample = replace(data, **{role: replace(series, points=tuple(points))})
                for variant in VARIANTS:
                    with self.subTest(role=role, bad=bad, variant=variant.__name__):
                        self.assert_unavailable_valuation(variant(sample))

    def test_five_year_boundary_is_inclusive_and_ignores_other_dates(self):
        data = prepare(prices_with_observation())
        end = data.points[-1].date
        start = end.replace(year=end.year - 5)

        def with_extra_observation(day, ratio):
            extra = replace(data.points[0], date=day, ratio=ratio)
            points = tuple(sorted((*data.history.points, extra), key=lambda point: point.date))
            return replace(data, history=replace(data.history, points=points))

        for variant in VARIANTS:
            self.assert_unavailable_valuation(variant(with_extra_observation(start, None)))
            for outside in (start - timedelta(days=1), end + timedelta(days=1)):
                with self.subTest(day=outside, variant=variant.__name__):
                    self.assertEqual(variant(with_extra_observation(outside, None)),
                                     variant(with_extra_observation(outside, 1.0)))

    def test_numeric_callers_keep_the_same_factors_as_floats(self):
        data = prepare(prices_with_observation())
        for number_type in (int, Decimal, Fraction):
            points = tuple(replace(point, ratio=number_type(point.ratio)) for point in data.points)
            converted = replace(data, history=replace(data.history, points=points),
                                selected=replace(data.selected, points=points))
            for variant in VARIANTS:
                with self.subTest(number_type=number_type, variant=variant.__name__):
                    snapshot = variant(converted)
                    self.assertEqual(snapshot, variant(data))
                    json.dumps(snapshot, allow_nan=False)

    def test_finite_window_preserves_exact_ranks_including_ties(self):
        for current, expected, zone in ((0.5, 1 / 504, "low"), (2, 253 / 504, "middle"),
                                        (8, 1.0, "high")):
            data = prepare(prices_with_observation(oil=1 / current))
            valuation = {"percentile": expected, "zone": zone,
                         "thresholds": {"low": 0.2, "high": 0.8}}
            with self.subTest(current=current):
                self.assertEqual(factor_snapshot(data)["factors"]["F1_valuation"], valuation)
                self.assertEqual(factor_snapshot_variant_b(data)["valuation"], valuation)

    def test_representable_numeric_input_keeps_its_rank_before_rounding(self):
        data = prepare(prices_with_observation())
        below_two = Fraction(2) - Fraction(1, 10**30)
        self.assertEqual(float(below_two), 2.0)
        points = (*data.points[:-1], replace(data.points[-1], ratio=below_two))
        data = replace(data, selected=replace(data.selected, points=points),
                       history=replace(data.history, points=points))
        expected = 127 / 504  # 126 ones and the current observation.
        self.assertEqual(factor_snapshot(data)["factors"]["F1_valuation"]["percentile"], expected)
        self.assertEqual(factor_snapshot_variant_b(data)["valuation"]["percentile"], expected)

    def test_cached_overflow_propagates_through_cli_and_web(self):
        raw = prices_with_observation(gold=1e300, oil=1e-300)
        label = status_label(REASON)
        self.assertNotEqual(label, REASON)
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory), clock=lambda: raw.retrieved_at)
            cache.write(raw)
            loader = DataLoader(cache=cache, providers={})

            def run(*args):
                output, errors = io.StringIO(), io.StringIO()
                code = main([*args, "--cache-only"], loader=loader, today=lambda: CUTOFF,
                            stdout=output, stderr=errors)
                self.assertEqual(code, 0, errors.getvalue())
                return output.getvalue()

            for variant in ("a", "b"):
                with self.subTest(variant=variant):
                    command = ("factor", "status", "--variant", variant)
                    snapshot = json.loads(run(*command, "--json"), parse_constant=self.fail)["snapshot"]
                    self.assert_unavailable_valuation(snapshot)
                    human = run(*command)
                    self.assertIn(label, human)
                    self.assertNotIn("F1 估值分位", human)
                    self.assertNotIn("研究状态", human)
            web = json.loads(run("web", "export", "--json"), parse_constant=self.fail)
            self.assert_unavailable_valuation(web["factor"])
            self.assertFalse(web["overview"]["overview"]["factor_available"])
            self.assertIsNone(web["overview"]["overview"]["factor_state"])
            page = run("web", "export")
            self.assertIn(f'<p class="factor-note">{label}</p>', page)
            self.assertNotIn("F1 五年估值分位", page)
