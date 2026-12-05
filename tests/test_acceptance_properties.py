"""Deterministic acceptance properties for the rc2 cache and dashboard contracts."""

import csv
import io
import json
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from itertools import groupby, product
from pathlib import Path
from unittest.mock import Mock
from xml.etree.ElementTree import TreeBuilder, tostring

from goratio.agent import invoke_tool
from goratio.cache import CacheStore, DataLoader
from goratio.cli import main
from goratio.dashboard import render_report
from goratio.dataset import prepare_market_data
from goratio.providers import RawMarketData, SINA_METADATA, YAHOO_METADATA, YahooProvider
from goratio.web import render_dashboard_html


NOW = datetime(2025, 1, 2, 12, tzinfo=timezone.utc)
SOURCES = (SINA_METADATA, YAHOO_METADATA)


def prices(source, rows, retrieved_at=NOW):
    return RawMarketData(
        source, tuple({"date": day, "close": gold} for day, gold, oil in rows),
        tuple({"date": day, "close": oil} for day, gold, oil in rows), retrieved_at,
    )


def cli(loader, *args):
    out, err = io.StringIO(), io.StringIO()
    code = main(args, loader=loader, today=NOW.date, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def update(store, source, rows, origin, csv_path):
    provider = Mock(metadata=source)
    provider.fetch.return_value = prices(source, rows)
    loader = DataLoader(cache=store, providers={source.source_id: provider})
    args = ["update", "--source", source.source_id, "--json"]
    if origin == "user_csv":
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            csv.writer(handle).writerows([("date", "gold_close", "oil_close"), *rows])
        args.extend(("--import-csv", str(csv_path)))
    return cli(loader, *args)


class Fragment(HTMLParser):
    """Parse a report fragment so assertions use DOM relationships and values."""

    void = set("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self, markup):
        super().__init__()
        self.tree = TreeBuilder()
        self.tree.start("fragment", {})
        self.feed(markup)
        self.close()
        self.tree.end("fragment")
        self.root = self.tree.close()

    def handle_starttag(self, tag, attrs):
        self.tree.start(tag, {key: value or "" for key, value in attrs})
        if tag in self.void:
            self.tree.end(tag)

    def handle_endtag(self, tag):
        if tag not in self.void:
            self.tree.end(tag)

    def handle_data(self, text):
        self.tree.data(text)


def shell(root):
    for slot in root.findall(".//*[@data-update]"):
        del slot[:]
        slot.text = None
    return tostring(root)


def chart_runs(root):
    runs = []
    for element in root.iter():
        if element.get("class") == "chart-line":
            runs.append([float(point.split(",")[0]) for point in element.get("points").split()])
        elif element.get("class") == "chart-dot":
            runs.append([float(element.get("d").split()[1].split(",")[0])])
    return runs


class AcceptanceProperties(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_report_preserves_shell_history_and_calendar_coordinates(self):
        empty = Fragment(render_report(None)).root
        slots = [slot.get("data-update") for slot in empty.findall(".//*[@data-update]")]
        baseline = shell(empty)
        labels = {"insufficient_data": "数据不足", "not_supported": "未获支持", "supported": "获得支持"}
        for seed in range(96):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                offsets = sorted(rng.sample(range(150), rng.randrange(3, 25)))
                start = date(2024, 1, 1)
                rows, expected = [], {}
                for i, offset in enumerate(offsets):
                    day = (start + timedelta(days=offset)).isoformat()
                    value = rng.randrange(1, 5000) / 8
                    kind = rng.choice(("value", "identical", "conflict", "invalid"))
                    if i in (0, len(offsets) - 1):
                        kind = "value"
                    if kind == "invalid":
                        expected[day] = None
                        rows.append({"date": day, "ratio": rng.choice((None, "NaN", -1, 0, True))})
                    else:
                        expected[day] = None if kind == "conflict" else value
                        rows.append({"date": day, "ratio": str(value)})
                        if kind in ("identical", "conflict"):
                            rows.append({"date": day, "ratio": value + int(kind == "conflict")})
                rng.shuffle(rows)
                label = f"<em>Sample {seed}</em> & notes"
                horizons = {}
                for horizon, status in zip(("63", "126", "252"), rng.sample(list(labels), len(labels)), strict=True):
                    horizons[horizon] = {"evidence_status": status, "gates": {
                        "out_of_sample_episode_count": rng.randrange(20, 41),
                        "minimum_out_of_sample_episodes": 30,
                    }}
                latest = next(reversed(expected))
                root = Fragment(render_report({
                    "series": rows,
                    "risk_flags": [label],
                    "source": {"name": label},
                    "factor": {"available": bool(seed % 2)},
                    "ratio": {"ratio": expected[latest], "as_of": latest},
                    "evidence": {"horizons": horizons},
                })).root
                self.assertEqual([node.get("data-update") for node in root.findall(".//*[@data-update]")], slots)
                ids = [element.get("id") for element in root.findall(".//*[@id]")]
                self.assertEqual(len(ids), len(set(ids)))
                for key in ("aria-labelledby", "aria-describedby"):
                    for element in root.findall(f".//*[@{key}]"):
                        self.assertTrue(set(element.get(key).split()) <= set(ids))
                self.assertIn(label, "".join(root.itertext()))
                status_rows = root.findall(".//*[@data-update='horizons']/div")
                for row, (days, horizon) in zip(status_rows, horizons.items(), strict=True):
                    self.assertTrue(row.findtext("dt").startswith(f"{days} 个交易日"))
                    count = horizon["gates"]["out_of_sample_episode_count"]
                    self.assertIn(f"{count} / 30", row.findtext("dt/span"))
                    self.assertEqual(row.findtext("dd"), labels[horizon["evidence_status"]])
                history = root.findall(".//*[@data-update='history']//tbody/tr")
                visible = [(row.find("th/time").get("datetime"), float(row.findtext("td"))) for row in history]
                valid = [(day, value) for day, value in expected.items() if value is not None]
                self.assertEqual(visible, list(reversed(valid)))
                opened = root.findall(".//*[@data-month][@open]")
                self.assertEqual([month.get("data-month") for month in opened], [valid[-1][0][:7]])
                runs = chart_runs(root)
                groups = groupby(expected.values(), lambda value: value is not None)
                self.assertEqual([len(run) for run in runs], [len(list(days)) for good, days in groups if good])
                left, right = runs[0][0], runs[-1][-1]
                self.assertGreater(right, left)
                for x, (day, _) in zip((x for run in runs for x in run), valid, strict=True):
                    offset = (date.fromisoformat(day) - start).days
                    fraction = (offset - offsets[0]) / (offsets[-1] - offsets[0])
                    self.assertAlmostEqual((x - left) / (right - left), fraction, places=4)
                self.assertEqual(shell(root), baseline)

    def test_rejected_updates_preserve_both_cache_slots(self):
        first, last = "2024-01-02", "2024-01-03"
        valid = [(first, 1900, 75)]
        cases = {
            "invalid date": [("undated", 1900, 75)], "future": [("9999-12-31", 1900, 75)],
            "unpaired": [(first, 1900, ""), (last, "", 76)],
            "conflict": [*valid, (first, 1901, 75)], "nonpositive": [(first, 1900, 0)],
            "nonfinite": [(first, "NaN", 75), (last, 1901, "Infinity")],
            "overflow": [(first, "1e308", "1e-308")], "underflow": [(first, "1e-308", "1e308")],
            "nonfinite summary": [(first, "1e308", 1), (last, "1e308", 1)],
            "usable": [*valid, (last, "", 76)],
        }
        modes = product(range(2), ("online", "user_csv"), (False, True), cases.items())
        for index, (side, origin, present, (name, rows)) in enumerate(modes):
            source, other = SOURCES[side], SOURCES[1 - side]
            with self.subTest(source=source.source_id, origin=origin, present=present, case=name):
                store = CacheStore(self.work / str(index), clock=lambda: NOW)
                other_path = store.write(prices(other, valid), provenance="online")
                other_bytes = other_path.read_bytes()
                path = store.path_for(source.source_id)
                before = store.write(prices(source, valid), provenance="user_csv").read_bytes() if present else None
                code, out, err = update(store, source, rows, origin, self.work / "input.csv")
                self.assertEqual(other_path.read_bytes(), other_bytes)
                if name == "usable":
                    self.assertEqual(code, 0, err)
                    cached = store.load(source.source_id)
                    self.assertEqual(cached.provenance, origin)
                    self.assertEqual(json.loads(out)["snapshot_sha256"], cached.snapshot_sha256)
                else:
                    self.assertEqual((code, out), (2, ""), err)
                    self.assertEqual(path.read_bytes() if path.exists() else None, before)

    def test_offline_reports_keep_source_origin_age_and_replication_independence(self):
        origins = ("online", "user_csv")
        for i, (side, primary, secondary, hours) in enumerate(product(range(2), origins, origins, (0, 72, 73))):
            source, other = SOURCES[side], SOURCES[1 - side]
            with self.subTest(source=source.source_id, primary=primary, secondary=secondary, hours=hours):
                store = CacheStore(self.work / str(i), clock=lambda: NOW)
                day = f"2024-02-{20 + side}"
                store.write(prices(source, [(day, 2000 + 100 * side, 80)], NOW - timedelta(hours=hours)), provenance=primary)
                store.write(prices(other, [("2023-05-02", 1900, 75)]), provenance=secondary)
                before = {p: p.read_bytes() for p in store.root.iterdir()}
                loader = DataLoader(cache=store, providers={})
                args = ("--cache-only", "--source", source.source_id, "--json")
                code, out, err = cli(loader, "web", "export", *args)
                self.assertEqual((code, err), (0, ""))
                report = json.loads(out)
                cache = report["data_quality"]["cache"]
                self.assertEqual((cache["used"], cache["origin"], cache["age_hours"], cache["stale"]),
                                 (True, primary, hours, hours > 72))
                self.assertEqual((report["source"]["id"], report["source"]["provenance"], report["as_of"]),
                                 (source.source_id, "cache", day))
                self.assertEqual(report["series"], [{"date": day, "ratio": (2000 + 100 * side) / 80}])
                root = Fragment(render_report(report)).root
                observed = "".join(root.find(".//*[@data-update='observation']").itertext())
                self.assertIn("用户导入的 CSV" if primary == "user_csv" else source.name, observed)
                self.assertEqual(source.name in observed, primary == "online")
                code, out, err = cli(loader, "analyze", *args)
                self.assertEqual((code, err), (0, ""))
                result = json.loads(out)
                imported = "user_csv" in (primary, secondary)
                comparison = result["replication"].get("cross_source_comparison")
                self.assertEqual("cross_source_replication_unverified_csv_origin" in result["risk_flags"], imported)
                if imported:
                    self.assertIsNone(comparison)
                    self.assertEqual(result["replication"]["cross_source_status"], "insufficient_data")
                else:
                    self.assertEqual(comparison["sources"], [source.source_id, other.source_id])
                self.assertEqual({p: p.read_bytes() for p in store.root.iterdir()}, before)

    def test_export_writes_only_with_usable_data_and_overwrite_consent(self):
        for i, (available, exists, force) in enumerate(product((False, True), repeat=3)):
            with self.subTest(available=available, exists=exists, force=force):
                store = CacheStore(self.work / "prices" / str(i), clock=lambda: NOW)
                if available:
                    store.write(prices(SINA_METADATA, [("2024-01-02", 1975, 79)]))
                destination = self.work / f"离线 报告 {i}.html"
                original = bytes([0, 255, i])
                if exists:
                    destination.write_bytes(original)
                args = ["web", "export", "--cache-only", "--output", str(destination), "--json"]
                if force:
                    args.append("--force")
                code, out, err = cli(DataLoader(cache=store, providers={}), *args)
                if available and (force or not exists):
                    self.assertEqual(code, 0, err)
                    self.assertEqual(destination.read_text(encoding="utf-8"), render_dashboard_html(json.loads(out)))
                else:
                    self.assertEqual((code, out), (2, ""), err)
                    self.assertEqual(destination.read_bytes() if destination.exists() else None, original if exists else None)

    def test_invalid_provider_envelopes_fall_back_to_the_requested_cache(self):
        client = Mock()
        store = CacheStore(self.work, clock=lambda: NOW)
        rows = [("2024-01-02", 2000, 80)]
        path = store.write(prices(YAHOO_METADATA, rows), provenance="user_csv")
        before = path.read_bytes()
        loader = DataLoader(cache=store, providers={"yahoo_futures": YahooProvider(client=client)})
        charts = [None, [], "unavailable", {}, {"result": []}, {"error": {"code": "Unavailable"}}]
        charts += [{"result": [{"timestamp": [value], "indicators": {"quote": [{"close": [2000]}]}}]}
                   for value in (-10**20, 10**20)]
        for chart in charts:
            with self.subTest(chart=chart):
                client.get.return_value = json.dumps({"chart": chart})
                loaded = loader.load("yahoo_futures")
                self.assertEqual((loaded.provenance, loaded.cache_origin), ("cache", "user_csv"))
                self.assertEqual(loaded.raw.source.source_id, "yahoo_futures")
                self.assertEqual(path.read_bytes(), before)

    def test_leap_day_windows_and_both_coverage_thresholds(self):
        # 2024-02-29 is 1827 days after its five-year fallback (2019-02-28).
        latest = date(2024, 2, 29)
        starts = {"3y": date(2021, 2, 28), "5y": date(2019, 2, 28), "10y": date(2014, 2, 28)}
        for period, boundary in starts.items():
            with self.subTest(period=period, boundary=boundary):
                dates = [boundary - timedelta(days=1), boundary, latest]
                prepared = prepare_market_data(
                    prices(SINA_METADATA, [(day.isoformat(), 1900, 75) for day in dates]),
                    period=period, completed_before=latest + timedelta(days=1),
                    provenance="cache", cache_stale=False,
                )
                self.assertEqual([point.date for point in prepared.points], dates[1:])
        for count, span, period in product((999, 1000, 1001), (1824, 1825, 1826), starts):
            with self.subTest(count=count, span=span, period=period):
                first = latest - timedelta(days=span)
                dates = [first, *(latest - timedelta(days=i) for i in range(count - 1))]
                # A sample just before the 5y cutoff remains in total history.
                dates.extend((starts["5y"] - timedelta(days=1), latest + timedelta(days=1)))
                prepared = prepare_market_data(
                    prices(SINA_METADATA, [(day.isoformat(), 1900, 75) for day in dates]),
                    period=period, completed_before=latest + timedelta(days=1),
                    provenance="cache", cache_stale=False,
                )
                expected = sorted(day for day in dates if starts[period] <= day <= latest)
                self.assertEqual([point.date for point in prepared.points], expected)
                self.assertEqual(prepared.actual_period, (expected[0].isoformat(), latest.isoformat()))
                self.assertEqual(prepared.total_period, (min(dates).isoformat(), latest.isoformat()))
                self.assertEqual(prepared.observation_count, len(expected))
                self.assertEqual(prepared.span_days, (latest - expected[0]).days)
                self.assertEqual(prepared.evidence_eligible, period == "10y" or (
                    period == "5y" and count >= 1000 and span >= 1825
                ))

    def test_dashboard_breaks_at_explicit_bad_prices_and_counts_only_valid_days(self):
        for n, bad in product((3, 251, 252, 253, 310), ("", "0", "NaN")):
            with self.subTest(valid_days=n, invalid_oil=bad):
                rows = [((date(2023, 1, 1) + timedelta(days=i)).isoformat(), 2000 + i, 80) for i in range(n + 1)]
                gap = n - 2
                rows[gap] = (*rows[gap][:2], bad)
                store = CacheStore(self.work, clock=lambda: NOW)
                store.write(prices(SINA_METADATA, rows), provenance="user_csv")
                code, out, err = cli(DataLoader(cache=store, providers={}), "web", "export", "--cache-only", "--json")
                self.assertEqual(code, 0, err)
                report = json.loads(out)
                self.assertEqual(report["observation_count"], n)
                self.assertEqual(report["actual_period"], [rows[0][0], rows[-1][0]])
                root = Fragment(render_report(report)).root
                expected_days = [row[0] for i, row in enumerate(rows) if i != gap][-252:]
                history = root.findall(".//*[@data-update='history']//tbody/tr/th/time")
                self.assertEqual([e.get("datetime") for e in history], list(reversed(expected_days)))
                self.assertEqual([len(run) for run in chart_runs(root)], [len(expected_days) - 2, 2])

    def test_mcp_protocol_list_keeps_legacy_default_and_discloses_both_variants(self):
        loader = DataLoader(cache=CacheStore(self.work / "unused"), providers={})
        response = invoke_tool(loader, "list_protocols")
        self.assertFalse(response["isError"])
        protocols = json.loads(response["content"][0]["text"])["protocols"]
        v2 = next(protocol for protocol in protocols if protocol["id"] == "goratio-2a-v1")
        variants = ["A_value_plus_trend", "B_opportunity_plus_structure"]
        self.assertEqual(v2["implemented_variants"], variants)
        self.assertEqual(v2["implemented_variant"], v2["default_variant"])
        self.assertEqual(v2["default_variant"], variants[0])
        self.assertFalse(loader.cache.root.exists())

    def test_accepted_extreme_prices_still_produce_strict_dashboard_json(self):
        for source, origin, exponent in product(SOURCES, ("online", "user_csv"), (155, 200, 300)):
            with self.subTest(source=source.source_id, origin=origin, exponent=exponent):
                series = [f"1e-{exponent}", *(["1"] * 251), f"1e{exponent}"]
                rows = [((date(2023, 1, 1) + timedelta(days=i)).isoformat(), v, v) for i, v in enumerate(series)]
                store = CacheStore(self.work, clock=lambda: NOW)
                path = store.write(prices(source, [("2022-01-01", 1900, 75)]))
                before = path.read_bytes()
                code, _, err = update(store, source, rows, origin, self.work / "extreme.csv")
                if code == 0:
                    loader = DataLoader(cache=store, providers={})
                    code, out, err = cli(loader, "web", "export", "--source", source.source_id, "--cache-only", "--json")
                    self.assertEqual(code, 0, err)
                    report = json.loads(out)
                    json.dumps(report, allow_nan=False)
                    self.assertEqual((report["as_of"], report["ratio"]["ratio"]), (rows[-1][0], 1.0))
                else:
                    self.assertEqual(code, 2, err)
                    self.assertEqual(path.read_bytes(), before)
