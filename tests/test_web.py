import json
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager

from goratio.cache import DataUnavailableError
from goratio.web import make_dashboard_server, render_dashboard_html


def snapshot(ratio=23.75):
    return {
        "source_id": "cn_public",
        "as_of": "2024-01-03",
        "ratio": {"as_of": "2024-01-03", "ratio": ratio},
        "series": [
            {"date": "2024-01-02", "ratio": 23.0},
            {"date": "2024-01-03", "ratio": ratio},
        ],
        "factor": {"available": False},
        "evidence": {"horizons": {"63": {"evidence_status": "insufficient_data"}}},
        "risk_flags": ["structural_instability"],
    }


@contextmanager
def running_server(**kwargs):
    with make_dashboard_server(**kwargs) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=3)


def get(url):
    with urllib.request.urlopen(url, timeout=3) as response:
        return response.read().decode()


class WebTests(unittest.TestCase):
    def test_export_is_self_contained_and_static(self):
        page = render_dashboard_html(snapshot())
        for text in ("<!doctype html>", "只读研究工作台", "23.75", "<svg", "polyline", "不构成投资建议"):
            self.assertIn(text, page)
        for text in ("http-equiv=\"refresh\"", "<script src=", "data-interval=", 'id="auto-refresh"', 'src="http', 'href="http'):
            self.assertNotIn(text, page)
        self.assertIn("connect-src 'none'", page)
        self.assertIn('id="plot-data"', page)
        self.assertIn('id="point-rows" data-update="points"><tr>', page)
        self.assertIn('name="period"', page)

    def test_live_shell_loads_without_waiting_for_data_and_health_is_independent(self):
        calls = []

        def factory():
            calls.append(True)
            return snapshot()

        with running_server(payload_factory=factory) as url:
            shell = get(url + "/")
            self.assertEqual(calls, [])
            self.assertIn('id="auto-refresh"', shell)
            self.assertIn('role="status"', shell)
            self.assertIn("connect-src 'self'", shell)
            self.assertIn('<a href="/snapshot">', shell)
            self.assertNotIn('http-equiv="refresh"', shell)
            self.assertEqual(json.loads(get(url + "/health")), {"status": "ok"})
            self.assertIn("23.75", get(url + "/snapshot"))
            self.assertIn("23.75", get(url + "/report"))
            self.assertEqual(len(calls), 2)

    def test_identical_report_returns_304_but_source_is_checked(self):
        with running_server(payload=snapshot()) as url:
            with urllib.request.urlopen(url + "/report", timeout=3) as first:
                tag = first.headers["ETag"]
            request = urllib.request.Request(url + "/report", headers={"If-None-Match": tag})
            with self.assertRaises(urllib.error.HTTPError) as response:
                urllib.request.urlopen(request, timeout=3)
            self.assertEqual(response.exception.code, 304)
            response.exception.close()

    def test_expected_failure_is_recoverable_and_escaped_in_static_view(self):
        responses = iter([DataUnavailableError("来源 <不可用>"), DataUnavailableError("来源 <不可用>"), snapshot()])

        def factory():
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        with running_server(payload_factory=factory) as url:
            for route in ("/report", "/snapshot"):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    get(url + route)
                with raised.exception as response:
                    self.assertEqual(response.code, 503)
                    body = response.read().decode()
                    if route == "/snapshot":
                        self.assertIn("&lt;不可用&gt;", body)
                        self.assertIn('href="/snapshot"', body)
                    else:
                        self.assertIn("来源 <不可用>", json.loads(body)["error"])
            self.assertIn("23.75", get(url + "/report"))

    def test_concurrent_reads_join_one_in_flight_source_request(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from goratio import web

        started = threading.Event()
        release = threading.Event()
        joined = threading.Event()
        calls = []

        def factory():
            calls.append(True)
            started.set()
            self.assertTrue(release.wait(3))
            return snapshot()

        class ObservedFuture(web.Future):
            def result(self, *args, **kwargs):
                if not self.done():
                    joined.set()
                return super().result(*args, **kwargs)

        with patch.object(web, "Future", ObservedFuture), running_server(payload_factory=factory) as url:
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(get, url + "/report")
                self.assertTrue(started.wait(3))
                second = pool.submit(get, url + "/report")
                try:
                    self.assertTrue(joined.wait(3))
                    self.assertEqual(json.loads(get(url + "/health")), {"status": "ok"})
                finally:
                    release.set()
                self.assertEqual(first.result(), second.result())
                self.assertEqual(len(calls), 1)
