import json
import unittest
from datetime import date, datetime, timedelta, timezone

from goratio.backtest import run_episode_cost_backtest
from goratio.dataset import prepare_market_data
from goratio.evidence_gates import run_v2_horizon_gate
from goratio.providers import RawMarketData, SINA_METADATA
from goratio.protocol_v2 import (
    PROTOCOL_V2_ID,
    PROTOCOL_V2_SPEC,
    build_protocol_list,
    factor_snapshot,
    factor_snapshot_variant_b,
)


def _prepare_prices(gold, oil):
    start = date(2020, 1, 1)

    def records(closes):
        return tuple(
            {"date": (start + timedelta(days=index)).isoformat(), "close": close}
            for index, close in enumerate(closes)
        )

    raw = RawMarketData(
        source=SINA_METADATA,
        gold_records=records(gold),
        oil_records=records(oil),
        retrieved_at=datetime(2022, 1, 1, tzinfo=timezone.utc),
    )
    return prepare_market_data(
        raw,
        period="5y",
        completed_before=date(2022, 1, 1),
        provenance="user_csv",
        cache_stale=False,
    )


def _raw_with_low_current_ratio_and_positive_gold_momentum() -> RawMarketData:
    start = date(2020, 1, 1)
    gold_records = []
    oil_records = []
    for index in range(800):
        ratio = 10 if index >= 750 else 30
        gold = 1000 + index
        trading_date = (start + timedelta(days=index)).isoformat()
        gold_records.append({"date": trading_date, "close": gold})
        oil_records.append({"date": trading_date, "close": gold / ratio})
    return RawMarketData(
        source=SINA_METADATA,
        gold_records=tuple(gold_records),
        oil_records=tuple(oil_records),
        retrieved_at=datetime(2022, 6, 1, tzinfo=timezone.utc),
    )


class ProtocolV2Tests(unittest.TestCase):
    def test_spec_is_preregistered_draft_with_fixed_thresholds(self) -> None:
        self.assertEqual(PROTOCOL_V2_ID, "goratio-2a-v1")
        self.assertEqual(PROTOCOL_V2_SPEC["status"], "draft_preregistered")
        self.assertEqual(PROTOCOL_V2_SPEC["factors"][0]["low_threshold"], 0.2)
        self.assertEqual(
            PROTOCOL_V2_SPEC["factors"][0]["high_threshold"], 0.8
        )
        self.assertTrue(PROTOCOL_V2_SPEC["not_investment_advice"])

    def test_factor_snapshot_returns_low_value_positive_trend_trigger(self) -> None:
        raw = _raw_with_low_current_ratio_and_positive_gold_momentum()
        data = prepare_market_data(
            raw,
            period="10y",
            completed_before=date(2022, 12, 31),
            provenance="cache",
            cache_stale=False,
        )

        snapshot = factor_snapshot(data)

        self.assertTrue(snapshot["available"])
        self.assertNotIn("variant_b_not_implemented", snapshot["risk_flags"])
        self.assertEqual(snapshot["research_state"], "positive_research_trigger")
        self.assertLess(snapshot["factors"]["F1_valuation"]["percentile"], 0.2)
        self.assertGreater(
            snapshot["factors"]["F2_trend_confirmation"]["gold_252d_momentum"],
            0,
        )

    def test_gold_momentum_overflow_preserves_prices_ratio_and_valuation(self) -> None:
        closes = [1e-300] + [1.0] * 251 + [1e300]
        data = _prepare_prices(closes, closes)

        snapshot = factor_snapshot(data)

        self.assertEqual([point.gold_close for point in data.points], closes)
        self.assertEqual([point.ratio for point in data.points], [1.0] * 253)
        self.assertFalse(snapshot["available"])
        self.assertEqual(snapshot["reason"], "unrepresentable_gold_252d_momentum")
        self.assertEqual(snapshot["valuation"]["percentile"], 1.0)
        json.dumps(snapshot, allow_nan=False)

    def test_ratio_momentum_overflow_identifies_the_affected_factor(self) -> None:
        oil = [1e300] + [1.0] * 251 + [1e-300]
        snapshot = factor_snapshot(_prepare_prices([1.0] * 253, oil))

        self.assertFalse(snapshot["available"])
        self.assertEqual(snapshot["reason"], "unrepresentable_ratio_252d_momentum")
        json.dumps(snapshot, allow_nan=False)

    def test_large_finite_momentum_remains_available(self) -> None:
        closes = [1.0] * 252 + [1e300]
        snapshot = factor_snapshot(_prepare_prices(closes, closes))

        self.assertTrue(snapshot["available"])
        trend = snapshot["factors"]["F2_trend_confirmation"]
        self.assertEqual(trend["gold_252d_momentum"], 1e300)
        self.assertEqual(trend["ratio_252d_momentum"], 0.0)

    def test_variant_b_can_use_valuation_and_structure_with_unavailable_momentum(self) -> None:
        gold = [1.0] * 504
        gold[-253], gold[-1] = 1e-300, 1e300
        oil = [close / (2 ** (index % 4)) for index, close in enumerate(gold)]
        data = _prepare_prices(gold, oil)

        snapshot_a = factor_snapshot(data)
        snapshot_b = factor_snapshot_variant_b(data)

        self.assertEqual(snapshot_a["reason"], "unrepresentable_gold_252d_momentum")
        self.assertTrue(snapshot_b["available"])
        self.assertEqual(snapshot_b["valuation"], snapshot_a["valuation"])
        self.assertEqual(snapshot_b["stability"]["state"], "stable")

    def test_historical_momentum_overflow_marks_horizon_evidence_unavailable(self) -> None:
        gold = [1.0] * 317
        gold[0], gold[252] = 1e-300, 1e300
        oil = [close / 2 for close in gold]
        oil[252] = gold[252]  # Day 253 opens the only low-ratio episode.
        data = _prepare_prices(gold, oil)

        evidence = run_v2_horizon_gate(data, horizon=63)
        unfiltered = run_episode_cost_backtest(
            data, horizon=63, trend_confirmation=False, t1_close_execution=True
        )

        reason = "unrepresentable_gold_252d_momentum"
        self.assertEqual(evidence["study"]["episode_count"], 1)
        self.assertNotIn("numeric_status", evidence["study"])
        self.assertEqual(evidence["evidence_status"], "unavailable")
        self.assertEqual(evidence["numeric_status"], "unavailable")
        self.assertEqual(evidence["numeric_reason"], reason)
        self.assertEqual(evidence["gates"]["numeric_status"], "unavailable")
        self.assertFalse(evidence["gates"]["drawdown_passed"])

        backtest = evidence["backtest"]
        self.assertEqual(backtest["trade_count"], 1)
        self.assertEqual(backtest["unavailable_trade_count"], 1)
        self.assertEqual(backtest["numeric_reason"], reason)
        self.assertIsNone(backtest["risk_gates"]["minimum_trade_count_passed"])
        candidate = backtest["trades"][0]
        self.assertEqual(candidate["entry_date"], data.points[252].date.isoformat())
        self.assertEqual(candidate["trend_confirmation_status"], "unavailable")

        self.assertEqual(unfiltered["trade_count"], 1)
        self.assertNotIn("numeric_status", unfiltered)
        trade = unfiltered["trades"][0]
        self.assertIsNone(trade["momentum_252d"])
        self.assertEqual(trade["momentum_unavailable_reason"], reason)
        self.assertEqual(trade["gross_return"], 0.0)
        json.dumps((evidence, unfiltered), allow_nan=False)

    def test_factor_snapshot_marks_short_history_unavailable(self) -> None:
        raw = _raw_with_low_current_ratio_and_positive_gold_momentum()
        data = prepare_market_data(
            raw,
            period="5y",
            completed_before=date(2020, 5, 1),
            provenance="cache",
            cache_stale=False,
        )
        # completed_before truncates history below 252d momentum source.
        snapshot = factor_snapshot(data)
        self.assertFalse(snapshot["available"])

    def test_protocol_list_includes_frozen_and_draft_v2(self) -> None:
        protocols = build_protocol_list()
        self.assertEqual(protocols[0], {"id": "goratio-1a-v1", "status": "frozen"})
        self.assertEqual(protocols[1]["id"], PROTOCOL_V2_ID)
        self.assertEqual(protocols[1]["status"], "draft_preregistered")


if __name__ == "__main__":
    unittest.main()
