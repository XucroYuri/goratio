import json
import unittest
from datetime import date, datetime, timezone, timedelta

from goratio.backtest import run_episode_cost_backtest
from goratio.dataset import prepare_market_data
from goratio.providers import RawMarketData, SINA_METADATA


def _raw_with_low_episodes_and_positive_gold_trend() -> RawMarketData:
    start = date(2020, 1, 1)
    gold_records = []
    oil_records = []
    blocks = [(300, 320), (600, 620), (900, 920)]
    for index in range(1100):
        ratio = 10 if any(a <= index < b for a, b in blocks) else 30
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
    raw = _raw_with_low_episodes_and_positive_gold_trend()
    return prepare_market_data(
        raw,
        period="10y",
        completed_before=date(2025, 1, 1),
        provenance="cache",
        cache_stale=False,
    )


def _prepared_with_unrepresentable_episode_return():
    start = date(2023, 1, 1)
    gold_records = []
    oil_records = []
    for index in range(400):
        gold = 1e-300 if index == 251 else 1e300 if index == 314 else 1.0
        oil = 10.0 if index <= 48 else 1.0
        trading_date = (start + timedelta(days=index)).isoformat()
        gold_records.append({"date": trading_date, "close": gold})
        oil_records.append({"date": trading_date, "close": oil})
    raw = RawMarketData(
        source=SINA_METADATA,
        gold_records=tuple(gold_records),
        oil_records=tuple(oil_records),
        retrieved_at=datetime(2024, 3, 1, tzinfo=timezone.utc),
    )
    return prepare_market_data(
        raw,
        period="10y",
        completed_before=date(2024, 3, 1),
        provenance="user_csv",
        cache_stale=False,
    )


def _prepared_at_trade_threshold(*, past_close=100.0, first_entry=252):
    start = date(2020, 1, 1)
    # Thirty isolated lows. Only the first entry can use day zero for momentum.
    low_days = {first_entry, *range(254, 312, 2)}
    gold_records = []
    oil_records = []
    for index in range(313):
        day = (start + timedelta(days=index)).isoformat()
        gold = past_close if index == 0 else 100.0 + index
        oil = gold if index in low_days else gold / 2
        gold_records.append({"date": day, "close": gold})
        oil_records.append({"date": day, "close": oil})
    return prepare_market_data(
        RawMarketData(
            source=SINA_METADATA,
            gold_records=tuple(gold_records),
            oil_records=tuple(oil_records),
            retrieved_at=datetime(2021, 1, 1, tzinfo=timezone.utc),
        ),
        period="5y",
        completed_before=date(2021, 1, 1),
        provenance="user_csv",
        cache_stale=False,
    )


class EpisodeCostBacktestTests(unittest.TestCase):
    def test_backtest_returns_net_trade_level_metrics(self) -> None:
        data = _prepared()

        report = run_episode_cost_backtest(
            data,
            horizon=10,
            round_trip_cost_bps=20.0,
        )

        self.assertGreater(report["trade_count"], 0)
        self.assertIn("metrics", report)
        self.assertIsNotNone(report["metrics"]["mean_net_return"])
        self.assertIn("trades", report)
        self.assertEqual(report["risk_gates"]["cost_adjusted_positive_passed"], True)
        self.assertIn("不构成投资建议", report["disclaimer"])

    def test_large_round_trip_cost_flips_risk_gate(self) -> None:
        data = _prepared()

        report = run_episode_cost_backtest(
            data,
            horizon=10,
            round_trip_cost_bps=10000.0,
        )

        self.assertFalse(report["risk_gates"]["cost_adjusted_positive_passed"])
        self.assertIn("negative_cost_adjusted_mean", report["risk_flags"])

    def test_short_history_returns_insufficient_trade_gate(self) -> None:
        raw = _raw_with_low_episodes_and_positive_gold_trend()
        data = prepare_market_data(
            raw,
            period="5y",
            completed_before=date(2020, 5, 1),
            provenance="cache",
            cache_stale=False,
        )

        report = run_episode_cost_backtest(data, horizon=10)

        self.assertEqual(report["trade_count"], 0)
        self.assertIn("insufficient_trade_count", report["risk_flags"])


    def test_t1_close_execution_uses_next_common_day_fill(self) -> None:
        data = _prepared()

        report = run_episode_cost_backtest(
            data,
            horizon=10,
            round_trip_cost_bps=20.0,
            t1_close_execution=True,
        )

        self.assertTrue(report["t1_close_execution"])
        self.assertGreaterEqual(report["trade_count"], 0)
        self.assertIn(
            "T+1 模式使用信号后一个共同交易日收盘价执行",
            report["limitations"][1],
        )


    def test_roll_cost_bps_is_included_in_net_return(self) -> None:
        data = _prepared()

        report = run_episode_cost_backtest(
            data,
            horizon=10,
            round_trip_cost_bps=20.0,
            roll_cost_bps=10.0,
        )

        self.assertEqual(report["roll_cost_bps"], 10.0)
        self.assertIsNotNone(report["metrics"]["mean_net_return"])

    def test_momentum_overflow_at_thirty_trade_threshold(self) -> None:
        control = run_episode_cost_backtest(_prepared_at_trade_threshold(), horizon=1)
        data = _prepared_at_trade_threshold(past_close=1e-307)
        filtered = run_episode_cost_backtest(data, horizon=1, trend_confirmation=True)
        unfiltered = run_episode_cost_backtest(data, horizon=1, trend_confirmation=False)

        self.assertEqual(control["trade_count"], 30)
        self.assertIs(control["risk_gates"]["minimum_trade_count_passed"], True)
        reason = "unrepresentable_gold_252d_momentum"
        expected_dates = [data.points[i].date.isoformat() for i in range(252, 312, 2)]
        for report in (filtered, unfiltered):
            self.assertEqual(report["trade_count"], 30)
            dates = [trade["entry_date"] for trade in report["trades"]]
            self.assertEqual(dates, expected_dates)
            trade = report["trades"][0]
            self.assertIsNone(trade["momentum_252d"])
            self.assertEqual(trade["momentum_status"], "unavailable")
            self.assertEqual(trade["momentum_unavailable_reason"], reason)
            self.assertAlmostEqual(trade["gross_return"], 353 / 352 - 1)
            self.assertAlmostEqual(trade["net_return"], 353 / 352 - 1 - 0.002)

        self.assertNotIn("numeric_status", unfiltered)
        self.assertEqual(unfiltered["risk_gates"], control["risk_gates"])
        self.assertEqual(unfiltered["metrics"], control["metrics"])
        self.assertEqual(filtered["numeric_status"], "unavailable")
        self.assertEqual(filtered["numeric_reason"], reason)
        self.assertEqual(filtered["available_trade_count"], 29)
        self.assertEqual(filtered["unavailable_trade_count"], 1)
        self.assertEqual(
            filtered["trades"][0]["trend_confirmation_status"], "unavailable"
        )
        self.assertIn(reason, filtered["risk_flags"])
        self.assertNotIn("insufficient_trade_count", filtered["risk_flags"])
        self.assertNotIn("unrepresentable_return", filtered["risk_flags"])
        for gate in (
            "minimum_trade_count_passed",
            "cost_adjusted_positive_passed",
            "max_trade_level_drawdown_passed",
        ):
            self.assertIsNone(filtered["risk_gates"][gate])
        self.assertTrue(all(value is None for value in filtered["metrics"].values()))
        json.dumps((control, filtered, unfiltered), allow_nan=False)

    def test_short_history_and_nonpositive_momentum_leave_29_trades(self) -> None:
        for first_entry, past_close, momentum, reason in (
            (251, 100.0, None, "insufficient_history_for_252d_trend"),
            (252, 704.0, -0.5, None),
            (252, 352.0, 0.0, None),
        ):
            with self.subTest(first_entry=first_entry, past_close=past_close):
                data = _prepared_at_trade_threshold(
                    first_entry=first_entry, past_close=past_close
                )
                filtered = run_episode_cost_backtest(data, horizon=1)
                unfiltered = run_episode_cost_backtest(
                    data, horizon=1, trend_confirmation=False
                )

                self.assertEqual(filtered["trade_count"], 29)
                self.assertIs(
                    filtered["risk_gates"]["minimum_trade_count_passed"], False
                )
                self.assertIn("insufficient_trade_count", filtered["risk_flags"])
                self.assertNotIn("numeric_status", filtered)
                self.assertEqual(unfiltered["trade_count"], 30)
                self.assertIs(
                    unfiltered["risk_gates"]["minimum_trade_count_passed"], True
                )
                self.assertNotIn("numeric_status", unfiltered)
                first = unfiltered["trades"][0]
                self.assertEqual(first["momentum_252d"], momentum)
                self.assertEqual(first.get("momentum_unavailable_reason"), reason)
                json.dumps((filtered, unfiltered), allow_nan=False)

    def test_unrepresentable_trade_return_is_kept_without_metrics(self) -> None:
        report = run_episode_cost_backtest(
            _prepared_with_unrepresentable_episode_return(),
            horizon=63,
            trend_confirmation=False,
        )

        self.assertEqual(report["numeric_status"], "unavailable")
        self.assertEqual(report["trade_count"], 1)
        self.assertEqual(report["unavailable_trade_count"], 1)
        self.assertEqual(report["available_trade_count"], 0)
        self.assertIsNone(report["trades"][0]["gross_return"])
        self.assertIsNone(report["trades"][0]["net_return"])
        self.assertEqual(report["trades"][0]["return_status"], "unavailable")
        self.assertFalse(report["risk_gates"]["cost_adjusted_positive_passed"])
        self.assertIsNone(report["metrics"]["mean_net_return"])
        self.assertIn("unrepresentable_return", report["risk_flags"])
        json.dumps(report, ensure_ascii=False, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
