import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from goratio.cache import CacheStore, DataLoader, DataUnavailableError
from goratio.providers import (
    HTTPClientError,
    ProviderError,
    RawMarketData,
    SINA_METADATA,
    SinaProvider,
    UrllibHTTPClient,
    YAHOO_METADATA,
    YahooProvider,
)


def _yahoo_chart():
    return {
        "chart": {
            "result": [
                {
                    "timestamp": [1704153600, 1704240000],
                    "indicators": {"quote": [{"close": [2040.5, None]}]},
                }
            ],
            "error": None,
        }
    }


class FakeHTTPClient:
    def __init__(self, responses):
        self.responses = responses
        self.timeouts = []

    def get(self, url: str, timeout: float) -> str:
        self.timeouts.append(timeout)
        for marker, response in self.responses.items():
            if marker in url:
                return response
        raise AssertionError(f"unexpected URL: {url}")


class FakeURLResponse:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.read_limit = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self, limit: int) -> bytes:
        self.read_limit = limit
        return self.payload[:limit]


class ProviderTests(unittest.TestCase):
    def test_http_client_rejects_response_larger_than_configured_limit(self) -> None:
        response = FakeURLResponse(b"abcde")

        with patch("goratio.providers.MAX_RESPONSE_BYTES", 4), patch(
            "goratio.providers.urlopen", return_value=response
        ):
            with self.assertRaisesRegex(HTTPClientError, "响应超过.*字节"):
                UrllibHTTPClient().get("https://example.test/data", 1)

        self.assertEqual(response.read_limit, 5)

    def test_http_client_wraps_invalid_utf8_response(self) -> None:
        response = FakeURLResponse(b"\xff")

        with patch("goratio.providers.urlopen", return_value=response):
            with self.assertRaisesRegex(HTTPClientError, "UTF-8"):
                UrllibHTTPClient().get("https://example.test/data", 1)

    def test_sina_parses_both_continuous_futures_from_jsonp(self) -> None:
        client = FakeHTTPClient(
            {
                "symbol=GC": (
                    "/*redirect guard*/\nvar _GC=(["
                    '{"date":"2024-01-02","close":"2040.50"}'
                    "]);"
                ),
                "symbol=CL": (
                    "var _CL=(["
                    '{"date":"2024-01-02","close":"72.25"}'
                    "]);"
                ),
            }
        )

        result = SinaProvider(client=client).fetch(timeout=2.5)

        self.assertEqual(result.source.source_id, "cn_public")
        self.assertEqual(result.gold_records[0]["date"], "2024-01-02")
        self.assertEqual(result.gold_records[0]["close"], "2040.50")
        self.assertEqual(result.oil_records[0]["close"], "72.25")
        self.assertEqual(client.timeouts, [2.5, 2.5])

    def test_yahoo_parses_utc_dates_and_preserves_missing_values_for_audit(self) -> None:
        response = json.dumps(_yahoo_chart())
        client = FakeHTTPClient({"GC%3DF": response, "CL%3DF": response})

        result = YahooProvider(client=client).fetch(timeout=3)

        self.assertEqual(result.source.source_id, "yahoo_futures")
        self.assertEqual(
            result.gold_records,
            (
                {"date": "2024-01-02", "close": 2040.5},
                {"date": "2024-01-03", "close": None},
            ),
        )

    def test_providers_report_non_text_responses(self) -> None:
        providers = ((SinaProvider, "symbol=GC"), (YahooProvider, "GC%3DF"))
        for provider, symbol in providers:
            with self.subTest(provider=provider.__name__):
                client = FakeHTTPClient({symbol: None})
                with self.assertRaisesRegex(ProviderError, "响应必须是文本"):
                    provider(client=client).fetch()

    def test_sina_rejects_malformed_containers_instead_of_accepting_partial_rows(self) -> None:
        valid = {"date": "2024-01-02", "close": "2040"}
        for rows in (
            None, {}, "text", [], [valid, []], [None],
            [{**valid, "close": {}}], [{**valid, "date": []}],
        ):
            with self.subTest(rows=rows):
                response = f"var _GC=({json.dumps(rows)});"
                client = FakeHTTPClient({"symbol=GC": response})
                with self.assertRaisesRegex(ProviderError, "国内公开源 GC"):
                    SinaProvider(client=client).fetch()

    def test_yahoo_rejects_malformed_chart_containers_and_timestamps(self) -> None:
        result = ("chart", "result", 0)
        quote = result + ("indicators", "quote")
        close = quote + (0, "close")
        for path, value in (
            ((), []),
            (("chart",), None),
            (("chart",), "text"),
            (("chart", "result"), {}),
            (result, []),
            (result + ("timestamp",), "12"),
            (result + ("timestamp", 0), True),
            (result + ("timestamp", 0), 10**100),
            (result + ("indicators",), []),
            (quote, []),
            (quote + (0,), None),
            (close, "12"),
            (close, [2040.5]),
            (close + (0,), {}),
        ):
            with self.subTest(path=path, value=value):
                chart = _yahoo_chart()
                if path:
                    container = chart
                    for field in path[:-1]:
                        container = container[field]
                    container[path[-1]] = value
                else:
                    chart = value
                client = FakeHTTPClient({"GC%3DF": json.dumps(chart)})
                with self.assertRaisesRegex(ProviderError, "Yahoo GC=F"):
                    YahooProvider(client=client).fetch()

    def test_malformed_yahoo_chart_falls_back_only_to_its_own_cache(self) -> None:
        records = ({"date": "2024-01-02", "close": 100},)
        now = datetime(2024, 1, 3, tzinfo=timezone.utc)
        client = FakeHTTPClient({"GC%3DF": '{"chart":null}'})
        with tempfile.TemporaryDirectory() as directory:
            store = CacheStore(Path(directory), clock=lambda: now)
            loader = DataLoader(
                cache=store, providers={"yahoo_futures": YahooProvider(client=client)}
            )
            store.write(RawMarketData(SINA_METADATA, records, records, now))
            with self.assertRaisesRegex(DataUnavailableError, "未找到 yahoo_futures 本地缓存"):
                loader.load("yahoo_futures")

            raw = RawMarketData(YAHOO_METADATA, records, records, now)
            path = store.write(raw, provenance="user_csv")
            original = path.read_bytes()
            loaded = loader.load("yahoo_futures")
            self.assertEqual(path.read_bytes(), original)

        self.assertEqual(loaded.raw, raw)
        self.assertEqual(loaded.provenance, "cache")
        self.assertEqual(loaded.cache_origin, "user_csv")
        self.assertIn("Yahoo GC=F", loaded.warnings[0])

    def test_yahoo_empty_response_has_network_troubleshooting_message(self) -> None:
        client = FakeHTTPClient({"GC%3DF": '{"chart":{"result":null,"error":null}}'})

        with self.assertRaisesRegex(
            ProviderError, "海外网络.*代理.*稍后重试"
        ):
            YahooProvider(client=client).fetch(timeout=1)


if __name__ == "__main__":
    unittest.main()
