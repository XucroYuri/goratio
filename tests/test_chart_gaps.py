import io
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from goratio.cache import CacheStore, DataLoader, import_standard_csv
from goratio.cli import main
from goratio.dashboard import render_report
from goratio.providers import RawMarketData, SINA_METADATA


class ChartGapTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.loader = DataLoader(cache=CacheStore(self.root), providers={})

    def web(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        code = main(
            ["web", *args, "--cache-only"], loader=self.loader, today=lambda: date(2025, 1, 1),
            stdout=output, stderr=errors,
        )
        self.assertEqual(code, 0, errors.getvalue())
        return output.getvalue()

    def test_csv_blank_breaks_exported_chart_between_two_common_observations(self):
        csv_path = self.root / "prices.csv"
        csv_path.write_text(
            "date,gold_close,oil_close\n"
            "2024-01-04,,4\n2024-01-05,100,4\n2024-01-08,104,\n2024-01-09,108,4\n2024-01-10,110,\n",
            encoding="utf-8",
        )
        self.loader.cache.write(import_standard_csv(csv_path, SINA_METADATA), provenance="user_csv")
        html_path = self.root / "chart.html"
        payload = json.loads(self.web("export", "--json", "--output", str(html_path)))
        self.assertEqual(payload["series"], [
            {"date": "2024-01-05", "ratio": 25.0}, {"date": "2024-01-09", "ratio": 27.0},
        ])
        self.assertEqual(payload["observation_count"], 2)
        self.assertEqual(payload["actual_period"], ["2024-01-05", "2024-01-09"])
        self.assertEqual(payload["ratio"]["as_of"], "2024-01-09")
        markup = html_path.read_text(encoding="utf-8")
        self.assertEqual(markup.count('class="chart-dot"'), 2)
        self.assertNotIn('<polyline', markup)
        self.assertIn("2 个有效观测日", markup)
        self.assertIn("缺失或无效记录处断开", markup)
        self.assertEqual(payload["series_break_dates"], ["2024-01-08"])

    def test_live_refresh_distinguishes_calendar_mismatch_and_rejected_duplicates(self):
        common = ("2023-12-29", "2024-01-02", "2024-01-04", "2024-01-05", "2024-01-08", "2024-01-10")
        raw = RawMarketData(
            source=SINA_METADATA,
            gold_records=tuple({"date": day, "close": 100} for day in common) + (
                {"date": "2024-01-03", "close": 100},  # Gold-only trading day.
                {"date": "2024-01-04", "close": None},  # A valid duplicate survives.
                {"date": "2024-01-08", "close": 100},  # Identical duplicates survive.
                {"date": "unknown", "close": None},
            ),
            oil_records=tuple({"date": day, "close": 4} for day in (*common, "2024-01-09")),
            retrieved_at=datetime(2024, 1, 12, tzinfo=timezone.utc),
        )
        self.loader.cache.write(raw)
        with patch("goratio.cli.serve_dashboard") as serve:
            self.web("serve")
        load = serve.call_args.kwargs["payload_factory"]
        before = load()
        self.assertEqual(before["series_break_dates"], [])
        self.assertEqual(render_report(before).count('<polyline'), 1)

        self.loader.cache.write(replace(raw, gold_records=raw.gold_records + (
            {"date": "2024-01-09", "close": 100}, {"date": "2024-01-09", "close": 101},
        )))
        after = load()
        self.assertEqual(after["series_break_dates"], ["2024-01-09"])
        for key in ("series", "actual_period", "observation_count", "ratio", "overview", "factor"):
            self.assertEqual(after[key], before[key], key)
        refreshed = render_report(after)
        self.assertEqual(refreshed.count('<polyline'), 1)
        self.assertEqual(refreshed.count('class="chart-dot"'), 1)

    def test_breaks_are_bounded_by_the_last_252_common_observations(self):
        start = date(2023, 1, 1)
        dates = [(start + timedelta(days=i)).isoformat() for i in range(260)]
        rejected = {1: "", 30: "NaN", 50: 0, 259: "invalid"}
        raw = RawMarketData(
            source=SINA_METADATA,
            gold_records=tuple({"date": day, "close": 100} for day in dates),
            oil_records=tuple({"date": day, "close": rejected.get(i, 4)} for i, day in enumerate(dates)),
            retrieved_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        )
        self.loader.cache.write(raw)
        payload = json.loads(self.web("export", "--json"))
        common = [day for i, day in enumerate(dates) if i not in rejected]
        self.assertEqual(payload["actual_period"], [common[0], common[-1]])
        self.assertEqual(payload["observation_count"], len(common))
        self.assertEqual([point["date"] for point in payload["series"]], common[-252:])
        self.assertEqual(payload["series_break_dates"], [dates[30], dates[50]])
        markup = render_report(payload)
        self.assertIn("252 个有效观测日", markup)
        self.assertEqual(markup.count('<polyline'), 3)
