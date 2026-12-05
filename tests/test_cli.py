import errno
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from goratio import __version__
from goratio.cache import CacheStore, DataLoader
from goratio.cli import _attach_cached_replication, _gate_text, _prepare_source, build_parser, main
from goratio.formal_v2 import generate_v2_overview
from goratio.providers import RawMarketData, SINA_METADATA, YAHOO_METADATA


class FixedProvider:
    metadata = SINA_METADATA

    def fetch(self, *, timeout: float = 10) -> RawMarketData:
        return RawMarketData(
            source=self.metadata,
            gold_records=(
                {"date": "2023-01-02", "close": 1800},
                {"date": "2024-01-02", "close": 1900},
            ),
            oil_records=(
                {"date": "2023-01-02", "close": 75},
                {"date": "2024-01-02", "close": 80},
            ),
            retrieved_at=datetime(2024, 1, 3, tzinfo=timezone.utc),
        )


class InteractiveStderr(io.StringIO):
    def isatty(self) -> bool:
        return True


class CLITests(unittest.TestCase):
    def make_loader(self, root: Path) -> DataLoader:
        return DataLoader(
            cache=CacheStore(root),
            providers={"cn_public": FixedProvider()},
        )

    def test_version_uses_package_version(self) -> None:
        output = io.StringIO()

        with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            build_parser().parse_args(["--version"])

        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(output.getvalue(), f"goratio {__version__}\n")

    def test_help_explains_cache_only_and_lists_command_defaults(self) -> None:
        output = io.StringIO()

        with redirect_stdout(output), self.assertRaises(SystemExit):
            build_parser().parse_args(["now", "--help"])

        help_text = output.getvalue()
        self.assertIn("--cache-only", help_text)
        self.assertIn("仅读取本地价格缓存", help_text)
        self.assertIn("默认 5y", help_text)
        self.assertIn("默认 cn_public", help_text)

    def test_online_progress_is_flushed_to_tty_stderr_before_loading(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            loader = self.make_loader(Path(directory))
            errors = InteractiveStderr()
            output = io.StringIO()

            def fetch(*, timeout):
                self.assertIn("正在获取", errors.getvalue())
                self.assertEqual(timeout, 2.0)
                flush.assert_called()
                return FixedProvider().fetch()

            with (
                patch.object(errors, "flush", wraps=errors.flush) as flush,
                patch.object(loader.providers["cn_public"], "fetch", side_effect=fetch),
            ):
                exit_code = main(
                    ["now", "--timeout", "2", "--json"],
                    loader=loader,
                    today=lambda: date(2024, 1, 4),
                    stdout=output,
                    stderr=errors,
                )

        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(output.getvalue())["ratio"]["ratio"], 23.75)
        self.assertNotIn("正在获取", output.getvalue())

    def test_now_human_labels_and_percentages_do_not_change_json_fractions(self) -> None:
        raw = FixedProvider().fetch()
        dates = [(date(2023, 1, 1) + timedelta(days=i)).isoformat() for i in range(252)]
        raw = replace(
            raw,
            gold_records=tuple(
                {"date": day, "close": 120 if day == dates[-1] else 100} for day in dates
            ),
            oil_records=tuple({"date": day, "close": 5} for day in dates),
        )
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory), clock=lambda: raw.retrieved_at)
            cache.write(raw)
            loader = DataLoader(cache=cache, providers={})
            outputs = []
            for flags in ([], ["--json"]):
                output = io.StringIO()
                self.assertEqual(main(
                    ["now", "--cache-only", *flags],
                    loader=loader,
                    today=lambda: date(2024, 1, 4),
                    stdout=output,
                    stderr=io.StringIO(),
                ), 0)
                outputs.append(output.getvalue())

        self.assertIn("历史不足", outputs[0])
        self.assertIn("20.00%", outputs[0])
        self.assertIn("100.00%", outputs[0])
        self.assertNotIn("insufficient_history", outputs[0])
        payload = json.loads(outputs[1])
        self.assertAlmostEqual(payload["ratio"]["deviation"], 0.2)
        self.assertEqual(payload["ratio"]["historical_percentile"], 1.0)

    def test_now_json_exposes_prices_coverage_and_no_evidence_conclusion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            errors = io.StringIO()
            exit_code = main(
                ["now", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=errors,
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(payload["ratio"]["ratio"], 23.75)
        self.assertEqual(payload["evidence_status"]["overall"], "not_evaluated")

    def test_analyze_short_history_returns_insufficient_not_directional_language(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["analyze", "--source", "cn_public", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertTrue(
            all(
                value == "insufficient_data"
                for value in payload["evidence_status"].values()
            )
        )
        self.assertNotIn("建议买入", output.getvalue())
        self.assertNotIn("建议卖出", output.getvalue())

    def test_update_imports_user_csv_into_selected_source_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            csv_path = root / "owned.csv"
            csv_path.write_text(
                "date,gold_close,oil_close\n"
                "2023-01-02,1800,75\n"
                "2024-01-02,1900,80\n",
                encoding="utf-8",
            )
            loader = self.make_loader(root / "cache")
            output = io.StringIO()

            exit_code = main(
                [
                    "update",
                    "--source",
                    "cn_public",
                    "--import-csv",
                    str(csv_path),
                    "--json",
                ],
                loader=loader,
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )
            cached = loader.cache.load("cn_public")

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["operation"], "cache_updated")
        self.assertEqual(payload["source"]["provenance"], "user_csv")
        self.assertEqual(cached.provenance, "user_csv")

    def test_update_and_import_confirm_success_with_cache_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            csv_path = root / "owned.csv"
            csv_path.write_text("date,gold_close,oil_close\n2024-01-02,1900,80\n", encoding="utf-8")
            loader = self.make_loader(root / "cache")
            for arguments, confirmation in (([], "已刷新在线数据"), (["--import-csv", str(csv_path)], "已导入自有 CSV")):
                with self.subTest(arguments=arguments):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    self.assertEqual(main(
                        ["update", *arguments], loader=loader,
                        today=lambda: date(2024, 1, 4), stdout=stdout, stderr=stderr,
                    ), 0)
                    self.assertTrue(stdout.getvalue().startswith(confirmation))
                    self.assertIn(str(loader.cache.path_for("cn_public")), stdout.getvalue())
                    self.assertEqual(stderr.getvalue(), "")

    def test_invalid_import_leaves_existing_cache_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            csv_path = root / "invalid.csv"
            csv_path.write_text(
                "date,gold_close,oil_close\nnot-a-date,1900,80\n", encoding="utf-8"
            )
            loader = self.make_loader(root / "cache")
            cache_path = loader.cache.write(FixedProvider().fetch())
            original = cache_path.read_bytes()
            output = io.StringIO()
            errors = io.StringIO()

            exit_code = main(
                ["update", "--import-csv", str(csv_path), "--json"],
                loader=loader,
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=errors,
            )

            self.assertEqual(cache_path.read_bytes(), original)
        self.assertEqual(exit_code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("共同有效价格", errors.getvalue())
        self.assertIn("原缓存未改变", errors.getvalue())

    def test_import_rejects_unrepresentable_summary_before_writing_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            csv_path = root / "extreme.csv"
            csv_path.write_text(
                "date,gold_close,oil_close\n2023-01-02,1e308,1\n2024-01-02,1e308,1\n",
                encoding="utf-8",
            )
            loader = self.make_loader(root / "cache")
            original = loader.cache.write(FixedProvider().fetch()).read_bytes()
            stdout, stderr = io.StringIO(), io.StringIO()
            self.assertEqual(main(
                ["update", "--import-csv", str(csv_path), "--json"], loader=loader,
                today=lambda: date(2024, 1, 4), stdout=stdout, stderr=stderr,
            ), 2)
            self.assertEqual(loader.cache.path_for("cn_public").read_bytes(), original)
            self.assertIn("原缓存未改变", stderr.getvalue())
            self.assertEqual(stdout.getvalue(), "")

    def test_unavailable_replication_and_gate_are_not_called_failures(self) -> None:
        self.assertEqual([_gate_text(value) for value in (True, False, None)], ["通过", "未通过", "无法评估"])
        raw = FixedProvider().fetch()
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory))
            cache.write(replace(raw, source=YAHOO_METADATA))
            loader = self.make_loader(Path(directory) / "primary")
            primary = loader.load("cn_public")
            loader.cache = cache
            research = {"replication": {}, "evidence_status": {}, "unpassed_hypotheses": [],
                        "risk_flags": ["cross_source_replication_not_assessed"]}
            with (patch("goratio.cli.run_research", return_value={}),
                  patch("goratio.cli.compare_source_results", return_value={"status": "unavailable"})):
                _attach_cached_replication(loader, primary, "5y", date(2025, 1, 1), research)
        self.assertEqual(research["replication"]["cross_source_status"], "unavailable")
        self.assertIn("cross_source_replication_unavailable", research["risk_flags"])
        self.assertIn("unrepresentable_numeric_result", research["risk_flags"])
        self.assertNotIn("cross_source_replication_not_reproduced", research["risk_flags"])

    def test_legacy_cache_with_unrepresentable_ratio_still_reports_prices(self) -> None:
        raw = FixedProvider().fetch()
        broken = replace(raw, gold_records=(*raw.gold_records[:-1], {"date": "2024-01-02", "close": 1e300}),
                         oil_records=(*raw.oil_records[:-1], {"date": "2024-01-02", "close": 1e-300}))
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory))
            path = cache.write(broken, provenance="user_csv")
            original = path.read_bytes()
            loader = DataLoader(cache=cache, providers={})
            for command in (["now"], ["web", "export"]):
                with self.subTest(command=command):
                    output, errors = io.StringIO(), io.StringIO()
                    code = main([*command, "--cache-only", "--json"], loader=loader,
                                today=lambda: date(2025, 1, 1), stdout=output, stderr=errors)
                    self.assertEqual(code, 0, errors.getvalue())
                    result = json.loads(output.getvalue(), parse_constant=lambda value: self.fail(value))
                    self.assertEqual(result["ratio"]["numeric_status"], "unavailable")
                    self.assertIsNone(result["ratio"]["ratio"])
                    self.assertEqual(result["ratio"]["gold_close"], 1e300)
                    self.assertIn("unrepresentable_numeric_result", result["risk_flags"])
                    if command[0] == "web":
                        self.assertIsNone(result["series"][-1]["ratio"])
            output, errors = io.StringIO(), io.StringIO()
            self.assertEqual(main(["now", "--cache-only"], loader=loader, today=lambda: date(2025, 1, 1),
                                  stdout=output, stderr=errors), 0)
            self.assertIn("金油比 无法评估（数值超限）", output.getvalue())
            self.assertEqual(path.read_bytes(), original)

    def test_analyze_does_not_use_imported_caches_as_independent_sources(self) -> None:
        raw = FixedProvider().fetch()
        with tempfile.TemporaryDirectory() as directory:
            loader = DataLoader(cache=CacheStore(Path(directory)), providers={})
            for primary_origin, secondary_origin in (
                ("user_csv", "user_csv"), ("online", "user_csv"), ("user_csv", "online")
            ):
                with self.subTest(primary_origin=primary_origin, secondary_origin=secondary_origin):
                    loader.cache.write(raw, provenance=primary_origin)
                    loader.cache.write(replace(raw, source=YAHOO_METADATA), provenance=secondary_origin)
                    output = io.StringIO()
                    with patch("goratio.cli.compare_source_results") as compare:
                        exit_code = main(
                            ["analyze", "--cache-only", "--json"],
                            loader=loader,
                            today=lambda: date(2024, 1, 4),
                            stdout=output,
                            stderr=io.StringIO(),
                        )
                    compare.assert_not_called()
                    payload = json.loads(output.getvalue())
                    self.assertEqual(exit_code, 0)
                    self.assertEqual(payload["replication"]["cross_source_status"], "insufficient_data")
                    self.assertIn("cross_source_replication_unverified_csv_origin", payload["risk_flags"])

    def test_plugin_list_json_lists_whitelist_without_loader(self) -> None:
        output = io.StringIO()
        exit_code = main(
            ["plugin", "list", "--json"],
            stdout=output,
            stderr=io.StringIO(),
        )
        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["api_version"], "goratio-plugin-v1")
        self.assertGreater(payload["count"], 0)
        for plugin in payload["plugins"]:
            self.assertIn("plugin_id", plugin)
            self.assertIn("read_only", plugin)

    def test_skill_render_contains_read_only_and_china_guidance(self) -> None:
        output = io.StringIO()
        exit_code = main(
            ["skill", "render"],
            stdout=output,
            stderr=io.StringIO(),
        )
        rendered = output.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("只读研究代理", rendered)
        self.assertIn("中国大陆用户", rendered)
        self.assertIn("不构成投资建议", rendered)

    def test_episode_command_returns_diagnostic_even_on_short_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["episode", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["schema_version"], "goratio-episode-v1")
        self.assertEqual(payload["episode_study"]["episode_count"], 0)
        self.assertEqual(payload["episode_study"]["daily_low_state_event_count"], 0)

    def test_tradability_command_reports_missing_execution_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["tradability", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["schema_version"], "goratio-tradability-v1")
        self.assertEqual(payload["contracts"]["gold"]["contract_multiplier"], 100)
        self.assertEqual(payload["contracts"]["oil"]["contract_multiplier"], 1000)
        self.assertIn("no_roll_calendar", payload["risk_flags"])
        self.assertIn("不构成投资建议", payload["disclaimer"])

    def test_factor_status_returns_v2_spec_and_unavailable_on_short_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["factor", "status", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["schema_version"], "goratio-factor-v1")
        self.assertEqual(payload["protocol"]["id"], "goratio-2a-v1")
        self.assertFalse(payload["snapshot"]["available"])
        self.assertEqual(payload["snapshot"]["reason"], "insufficient_history_for_252d_trend")

    def test_backtest_command_returns_empty_diagnostic_on_short_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["backtest", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["trade_count"], 0)
        self.assertIn("insufficient_trade_count", payload["risk_flags"])
        self.assertIn("不构成投资建议", payload["disclaimer"])

    def test_episode_study_command_returns_three_horizons(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["episode-study", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(set(payload["horizons"]), {"63", "126", "252"})
        self.assertTrue(
            all(
                value["evidence_status"] == "insufficient_data"
                for value in payload["horizons"].values()
            )
        )

    def test_contracts_inspect_reads_csv_and_detects_roll(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "contracts.csv"
            csv_path.write_text(
                "date,instrument,symbol,contract_month,close,volume,open_interest\n"
                "2024-01-02,gold,GC,2024-02,2000,100,50\n"
                "2024-01-03,gold,GC,2024-02,2010,80,40\n"
                "2024-01-03,gold,GC,2024-04,2020,200,300\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            exit_code = main(
                ["contracts", "inspect", "--csv", str(csv_path), "--json"],
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["record_count"], 3)
        self.assertEqual(payload["roll_event_count"], 1)
        self.assertEqual(
            payload["roll_events"][0]["new_contract"], "2024-04"
        )

    def test_stress_command_returns_no_events_on_positive_only_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["stress", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["non_positive_event_count"], 0)
        self.assertEqual(payload["events"], [])


    def test_evidence_command_returns_three_horizons(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["evidence", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["protocol"], "goratio-2a-v1")
        self.assertEqual(set(payload["horizons"]), {"63", "126", "252"})
        self.assertTrue(
            all(
                value["evidence_status"] == "insufficient_data"
                for value in payload["horizons"].values()
            )
        )


    def test_cache_only_read_commands_use_existing_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            loader = DataLoader(cache=CacheStore(Path(directory)), providers={})
            loader.cache.write(FixedProvider().fetch(), provenance="user_csv")
            commands = (
                ["now"], ["analyze"], ["episode"], ["episode-study"], ["tradability"],
                ["stress"], ["factor", "status"], ["backtest"], ["overview"],
                ["formal"], ["evidence"],
            )
            with patch.object(loader.cache, "write") as write:
                for command in commands:
                    with self.subTest(command=command):
                        stdout, stderr = io.StringIO(), io.StringIO()
                        self.assertEqual(main(
                            [*command, "--cache-only", "--json"],
                            loader=loader,
                            today=lambda: date(2024, 1, 4),
                            stdout=stdout,
                            stderr=stderr,
                        ), 0)
                        report = json.loads(stdout.getvalue())
                        self.assertEqual(stderr.getvalue(), "")
                        if command[0] in {"formal", "evidence", "overview"}:
                            self.assertEqual(report["source"]["provenance"], "cache")
                            self.assertEqual(report["data_quality"]["cache"]["origin"], "user_csv")
                            self.assertEqual(report["as_of"], "2024-01-02")
                            self.assertEqual(report["observation_count"], 2)
            write.assert_not_called()

    def test_web_export_json_without_output_skips_html_and_reuses_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory))
            cache.write(FixedProvider().fetch(), provenance="user_csv")
            loader = DataLoader(cache=cache, providers={})
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch("goratio.cli.generate_v2_overview", wraps=generate_v2_overview) as overview,
                patch("goratio.cli.render_dashboard_html") as render,
                patch.object(cache, "write") as write,
            ):
                exit_code = main(
                    ["web", "export", "--cache-only", "--json"],
                    loader=loader,
                    today=lambda: date(2024, 1, 4),
                    stdout=stdout,
                    stderr=stderr,
                )

        self.assertEqual(exit_code, 0)
        self.assertEqual(stderr.getvalue(), "")
        render.assert_not_called()
        write.assert_not_called()
        overview.assert_called_once()
        report = json.loads(stdout.getvalue())
        self.assertIsNone(report["html_path"])
        self.assertEqual(report["evidence"], report["overview"]["formal"]["evidence"])
        self.assertEqual(report["ratio"]["ratio"], 23.75)
        self.assertEqual(report["source"]["provenance"], "cache")
        self.assertEqual(report["data_quality"]["cache"]["origin"], "user_csv")
        self.assertEqual(report["actual_period"], ["2023-01-02", "2024-01-02"])
        self.assertIn("stale_cache", report["risk_flags"])

    def test_web_export_preserves_prices_when_research_return_overflows(self) -> None:
        from datetime import timedelta
        start = date(2022, 1, 1)
        records = tuple({"date": (start + timedelta(days=i)).isoformat(),
                         "close": 1e-300 if i == 251 else 1e300 if i == 314 else 1.0}
                        for i in range(400))
        raw = RawMarketData(SINA_METADATA, records, records, datetime(2024, 1, 1, tzinfo=timezone.utc))
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory))
            cache.write(raw, provenance="user_csv")
            output, errors = io.StringIO(), io.StringIO()
            code = main(["web", "export", "--cache-only", "--json"],
                        loader=DataLoader(cache=cache, providers={}), today=lambda: date(2025, 1, 1),
                        stdout=output, stderr=errors)
        self.assertEqual(code, 0, errors.getvalue())
        result = json.loads(output.getvalue(), parse_constant=lambda value: self.fail(value))
        self.assertEqual(result["ratio"]["ratio"], 1.0)
        self.assertEqual(result["overview"]["overview"]["overall_status"], "unavailable")
        horizons = result["evidence"]["horizons"]
        self.assertEqual(horizons["63"]["evidence_status"], "unavailable")
        self.assertEqual(horizons["126"]["evidence_status"], "insufficient_data")
        self.assertEqual(horizons["252"]["evidence_status"], "insufficient_data")
        self.assertEqual(horizons["63"]["numeric_reason"], "unrepresentable_forward_return")
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory))
            cache.write(raw, provenance="user_csv")
            output, errors = io.StringIO(), io.StringIO()
            code = main(["evidence", "--cache-only", "--json"],
                        loader=DataLoader(cache=cache, providers={}), today=lambda: date(2025, 1, 1),
                        stdout=output, stderr=errors)
        self.assertEqual((code, errors.getvalue()), (0, ""))
        self.assertEqual(json.loads(output.getvalue())["horizons"]["63"]["evidence_status"], "unavailable")

    def test_web_export_checks_path_before_loading_and_forces_only_on_request(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output_path = root / "dashboard.html"
            output_path.write_text("keep this", encoding="utf-8")
            loader = self.make_loader(root / "cache")
            with patch.object(loader, "load") as load:
                for invalid_path, hint in (
                    (output_path, "--force"), (root / "missing" / "dashboard.html", "目录"),
                    (root, "普通文件"),
                ):
                    with self.subTest(path=invalid_path):
                        stdout, stderr = io.StringIO(), io.StringIO()
                        self.assertEqual(main(
                            ["web", "export", "--json", "--output", str(invalid_path)],
                            loader=loader, stdout=stdout, stderr=stderr,
                        ), 2)
                        self.assertEqual(stdout.getvalue(), "")
                        self.assertIn(hint, stderr.getvalue())
                load.assert_not_called()
            self.assertEqual(output_path.read_text(encoding="utf-8"), "keep this")

            stdout, stderr = io.StringIO(), InteractiveStderr()
            self.assertEqual(main(
                ["web", "export", "--force", "--output", str(output_path), "--json"],
                loader=loader,
                today=lambda: date(2024, 1, 4),
                stdout=stdout,
                stderr=stderr,
            ), 0)
            self.assertIn("只读研究工作台", output_path.read_text(encoding="utf-8"))
            self.assertIn(str(output_path), stderr.getvalue())
            self.assertEqual(json.loads(stdout.getvalue())["html_path"], str(output_path))

    def test_web_export_does_not_overwrite_file_created_after_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output_path = root / "dashboard.html"
            loader = self.make_loader(root / "cache")

            def fetch(*, timeout):
                output_path.write_text("created by another process", encoding="utf-8")
                return FixedProvider().fetch()

            stdout, stderr = io.StringIO(), io.StringIO()
            with patch.object(loader.providers["cn_public"], "fetch", side_effect=fetch):
                exit_code = main(
                    ["web", "export", "--output", str(output_path)],
                    loader=loader,
                    today=lambda: date(2024, 1, 4),
                    stdout=stdout,
                    stderr=stderr,
                )

            self.assertEqual(output_path.read_text(encoding="utf-8"), "created by another process")
            self.assertEqual(set(root.iterdir()), {output_path, loader.cache.root})
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("--force", stderr.getvalue())

    def test_web_export_supports_filesystems_without_hard_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output_path = root / "dashboard.html"
            loader = self.make_loader(root / "cache")
            loader.cache.write(FixedProvider().fetch())
            options = ["web", "export", "--cache-only", "--output", str(output_path)]
            with patch("goratio.cli.os.link", side_effect=OSError(errno.ENOTSUP, "hard links unsupported")):
                self.assertEqual(main(
                    options, loader=loader, today=lambda: date(2024, 1, 4),
                    stdout=io.StringIO(), stderr=io.StringIO(),
                ), 0)
            self.assertIn("只读研究工作台", output_path.read_text(encoding="utf-8"))
            self.assertEqual(set(root.iterdir()), {output_path, loader.cache.root})

    def test_failed_forced_export_preserves_existing_html(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output_path = root / "dashboard.html"
            output_path.write_text("keep this", encoding="utf-8")
            loader = self.make_loader(root / "cache")
            loader.cache.write(FixedProvider().fetch())
            stdout, stderr = io.StringIO(), io.StringIO()

            with patch("goratio.cli.os.replace", side_effect=PermissionError("无法替换")):
                self.assertEqual(main(
                    ["web", "export", "--cache-only", "--json", "--force", "--output", str(output_path)],
                    loader=loader, today=lambda: date(2024, 1, 4), stdout=stdout, stderr=stderr,
                ), 2)

            self.assertEqual(output_path.read_text(encoding="utf-8"), "keep this")
            self.assertEqual(set(root.iterdir()), {output_path, loader.cache.root})
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("请检查路径和目录权限", stderr.getvalue())

    def test_web_serve_reuses_research_and_refreshes_metadata_until_prices_change(self) -> None:
        raw = FixedProvider().fetch()
        now = raw.retrieved_at
        with tempfile.TemporaryDirectory() as directory:
            cache = CacheStore(Path(directory), clock=lambda: now)
            cache.write(raw)
            loader = DataLoader(cache=cache, providers={})

            def serve(*, payload_factory, **kwargs):
                first = payload_factory()
                later = replace(raw, retrieved_at=now + timedelta(hours=1))
                cache.write(later, provenance="user_csv")
                second = payload_factory()
                self.assertIs(first["overview"], second["overview"])
                self.assertIs(second["evidence"], second["overview"]["formal"]["evidence"])
                self.assertEqual(second["data_quality"]["cache"]["origin"], "user_csv")
                self.assertNotEqual(first["snapshot_sha256"], second["snapshot_sha256"])

                revised_prices = (*later.gold_records[:-1], {"date": "2024-01-02", "close": 2000})
                cache.write(replace(later, gold_records=revised_prices))
                third = payload_factory()
                self.assertIsNot(second["overview"], third["overview"])
                self.assertEqual(third["ratio"]["ratio"], 25.0)

                now_plus_hour = later.retrieved_at + timedelta(hours=1)
                cache.clock = lambda: now_plus_hour
                fourth = payload_factory()
                self.assertIs(third["overview"], fourth["overview"])
                self.assertEqual(fourth["data_quality"]["cache"]["age_hours"], 1)
                self.assertEqual(third["data_quality"]["cache"]["age_hours"], 0)

                cache.clock = lambda: now_plus_hour + timedelta(hours=72)
                stale = payload_factory()
                self.assertIs(fourth["overview"], stale["overview"])
                self.assertTrue(stale["data_quality"]["cache"]["stale"])
                self.assertIn("stale_cache", stale["risk_flags"])

            with (
                patch("goratio.cli.serve_dashboard", side_effect=serve),
                patch("goratio.cli.generate_v2_overview", wraps=generate_v2_overview) as overview,
                patch("goratio.cli._prepare_source", wraps=_prepare_source) as prepare,
            ):
                self.assertEqual(main(
                    ["web", "serve", "--cache-only"], loader=loader,
                    today=lambda: date(2024, 1, 4), stdout=io.StringIO(), stderr=io.StringIO(),
                ), 0)
        self.assertEqual(overview.call_count, 2)
        self.assertEqual(prepare.call_count, 4)

    def test_web_serve_reports_bound_loopback_and_exits_cleanly_on_ctrl_c(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()

        def serve(*, payload_factory, host, port, source_id, period, cache_only, on_start):
            self.assertTrue(callable(payload_factory))
            self.assertEqual((host, port, source_id, period, cache_only), (
                "0.0.0.0", 0, "yahoo_futures", "3y", True,
            ))
            on_start("0.0.0.0", 49152)
            self.assertIn("http://127.0.0.1:49152/", stderr.getvalue())
            flush.assert_called()
            raise KeyboardInterrupt

        with (
            patch("goratio.cli.serve_dashboard", side_effect=serve),
            patch.object(stderr, "flush", wraps=stderr.flush) as flush,
        ):
            exit_code = main(
                ["web", "serve", "--host", "0.0.0.0", "--port", "0",
                 "--source", "yahoo_futures", "--period", "3y", "--cache-only"],
                stdout=stdout, stderr=stderr,
            )

        self.assertEqual(exit_code, 130)
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_web_export_writes_readonly_html(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "dashboard.html"
            errors = io.StringIO()
            exit_code = main(
                [
                    "web", "export", "--source", "cn_public", "--period", "5y",
                    "--output", str(output_path),
                ],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=io.StringIO(),
                stderr=errors,
            )
            rendered = output_path.read_text(encoding="utf-8")

        self.assertEqual(exit_code, 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertIn("只读研究工作台", rendered)
        self.assertIn("不构成投资建议", rendered)

    def test_contracts_backtest_runs_from_contract_csv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "contracts.csv"
            csv_path.write_text(
                "date,instrument,symbol,contract_month,close,volume,open_interest\n"
                "2024-01-02,gold,GC,2024-02,2000,100,50\n"
                "2024-01-03,gold,GC,2024-02,2010,80,40\n"
                "2024-01-02,oil,CL,2024-03,75,1000,500\n"
                "2024-01-03,oil,CL,2024-03,80,900,400\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            exit_code = main(
                [
                    "contracts", "backtest", "--csv", str(csv_path),
                    "--horizon", "63", "--json",
                ],
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["trade_count"], 0)
        self.assertEqual(payload["source_id"], "contract_csv")
        self.assertIn("不构成投资建议", payload["disclaimer"])

    def test_formal_command_returns_v2_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["formal", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["protocol"], "goratio-2a-v1")
        self.assertEqual(payload["overall_status"], "insufficient_data")

    def test_contracts_portfolio_runs_from_contract_csv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "contracts.csv"
            csv_path.write_text(
                "date,instrument,symbol,contract_month,close,volume,open_interest\n"
                "2024-01-02,gold,GC,2024-02,2000,100,50\n"
                "2024-01-03,gold,GC,2024-02,2010,80,40\n"
                "2024-01-02,oil,CL,2024-03,75,1000,500\n"
                "2024-01-03,oil,CL,2024-03,80,900,400\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            exit_code = main(
                [
                    "contracts", "portfolio", "--csv", str(csv_path),
                    "--horizon", "63", "--json",
                ],
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["simulation"]["episode_count"], 0)

    def test_contracts_net_backtest_runs_from_contract_csv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "contracts.csv"
            csv_path.write_text(
                "date,instrument,symbol,contract_month,close,volume,open_interest\n"
                "2024-01-02,gold,GC,2024-02,2000,100,50\n"
                "2024-01-03,gold,GC,2024-02,2010,80,40\n"
                "2024-01-02,oil,CL,2024-03,75,1000,500\n"
                "2024-01-03,oil,CL,2024-03,80,900,400\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            exit_code = main(
                [
                    "contracts", "net-backtest", "--csv", str(csv_path),
                    "--horizon", "63", "--json",
                ],
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["execution"], "open")
        self.assertEqual(payload["episode_count"], 0)

    def test_contracts_roll_cost_runs_from_contract_csv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            csv_path = Path(directory) / "contracts.csv"
            csv_path.write_text(
                "date,instrument,symbol,contract_month,close,volume,open_interest\n"
                "2024-01-02,gold,GC,2024-02,2000,100,50\n"
                "2024-01-03,gold,GC,2024-02,2010,80,40\n"
                "2024-01-03,gold,GC,2024-04,2020,200,300\n",
                encoding="utf-8",
            )
            output = io.StringIO()
            exit_code = main(
                ["contracts", "roll-cost", "--csv", str(csv_path), "--json"],
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["roll_event_count"], 1)

    def test_overview_command_returns_v2_overview(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            exit_code = main(
                ["overview", "--source", "cn_public", "--period", "5y", "--json"],
                loader=self.make_loader(Path(directory)),
                today=lambda: date(2024, 1, 4),
                stdout=output,
                stderr=io.StringIO(),
            )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["protocol"], "goratio-2a-v1")
        self.assertEqual(payload["overview"]["overall_status"], "insufficient_data")

    def test_governance_command_returns_freeze_checklist(self) -> None:
        output = io.StringIO()
        exit_code = main(
            ["governance", "--json"],
            stdout=output,
            stderr=io.StringIO(),
        )

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(payload["protocol_id"], "goratio-2a-v1")
        self.assertFalse(payload["external_review"])

if __name__ == "__main__":
    unittest.main()