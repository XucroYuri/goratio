import json
import re
import unittest
from html.parser import HTMLParser

from goratio.dashboard import render_report


class ReportStructure(HTMLParser):
    """Inspect persistent markup while ignoring the receivers' inner HTML."""

    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.structure = []
        self.slots = []
        self.motion = []
        self.slot = None
        self.depth = 0
        self.nested_slots = []
        self.focusable_in_slots = []
        self.feed(markup)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if self.slot is not None:
            if tag == self.slot:
                self.depth += 1
            if "data-update" in attrs:
                self.nested_slots.append(attrs["data-update"])
            if tag in {"a", "button", "details", "input", "select", "summary", "textarea"} or "tabindex" in attrs:
                self.focusable_in_slots.append(tag)
            return
        self.structure.append((tag, tuple(attributes)))
        if "data-update" in attrs:
            self.slots.append(attrs["data-update"])
            if "data-motion" in attrs:
                self.motion.append(attrs["data-update"])
            self.slot = tag
            self.depth = 1

    def handle_endtag(self, tag):
        if self.slot is not None:
            if tag != self.slot:
                return
            self.depth -= 1
            if self.depth:
                return
            self.slot = None
        self.structure.append((f"/{tag}", ()))

    def handle_data(self, text):
        if self.slot is None and text.strip():
            self.structure.append((text.strip(), ()))


class DashboardTests(unittest.TestCase):
    def test_update_targets_and_native_disclosures_stay_in_place(self):
        absent = ReportStructure(render_report(None))
        short = ReportStructure(render_report({"ratio": {"ratio": 25}}))
        full = ReportStructure(render_report({
            "ratio": {"ratio": 24.75, "as_of": "2024-04-04"},
            "series": [
                {"date": "2024-04-03", "ratio": 25.0},
                {"date": "2024-04-04", "ratio": 24.75},
            ],
            "factor": {"available": True},
            "evidence": {"horizons": {"63": {"evidence_status": "not_supported"}}},
        }))
        self.assertEqual(short.structure, absent.structure)
        self.assertEqual(full.structure, absent.structure)
        self.assertCountEqual(absent.slots, [
            "ratio", "observation", "chart", "verdict", "horizons", "acceptance",
            "factors", "basis", "risks", "history", "method", "gold", "oil", "count", "legend",
            "readout", "summary", "caption", "points", "coverage", "quality", "audit", "cache",
            "window", "rank", "rolling", "limits", "research-sample", "attribution",
        ])
        self.assertCountEqual(absent.motion, ["ratio", "chart", "verdict"])
        for report in (absent, short, full):
            self.assertEqual(report.nested_slots, [])
            self.assertTrue(set(report.focusable_in_slots) <= {"details", "summary"})
            self.assertEqual(sum(tag == "summary" for tag, _ in report.structure), 3)

    def test_history_opens_only_the_latest_calendar_month(self):
        markup = render_report({"series": [
            {"date": "2024-01-31", "ratio": 25}, {"date": "2024-02-01", "ratio": 26},
        ]})
        self.assertIn('data-month="2024-02" open', markup)
        self.assertIn('data-month="2024-01">', markup)
        self.assertEqual(markup.count('class="history-table"'), 2)

    def test_short_imported_cache_keeps_stale_risk_and_draft_context(self):
        markup = render_report({
            "source": {"id": "cn_public", "name": "新浪财经全球期货日线", "provenance": "cache"},
            "price_basis": "示例收盘价",
            "requested_period": "5y",
            "actual_period": ["2024-04-04", "2024-04-04"],
            "observation_count": 1,
            "ratio": {"ratio": 24.75, "as_of": "2024-04-04"},
            "series": [{"date": "2024-04-04", "ratio": 24.75}],
            "factor": {"available": False, "reason": "insufficient_history_for_252d_trend"},
            "evidence": {"horizons": {"63": {"evidence_status": "insufficient_data"}}},
            "overview": {
                "overview": {"overall_status": "insufficient_data"},
                "formal": {"freeze_checklist": {"external_review": False, "date_stamp_signed": False}},
            },
            "risk_flags": ["insufficient_history", "provider_continuous_contract_rolls"],
            "data_quality": {
                "status": "insufficient_history",
                "evidence_eligible": False,
                "cache": {"used": True, "origin": "user_csv", "stale": True, "age_hours": 73.2},
                "warnings": ["在线来源不可用"],
            },
        })
        for text in (
            "24.75", "用户导入的 CSV", "缓存槽", "cn_public", "由导入者确认", "本地缓存", "已陈旧", "73.2 小时",
            "在线来源不可用", "示例收盘价", "5 年", "2024-04-04", "1 个共同交易日",
            "历史不足", "253", "仅有一个有效观测日", "预注册草案", "外部评审", "签名日期戳",
        ):
            self.assertIn(text, markup)
        self.assertNotIn("新浪财经全球期货日线", markup)
        self.assertNotIn("<polyline", markup)

    def test_horizon_out_of_sample_counts_are_separate_from_verdicts(self):
        markup = render_report({"evidence": {"horizons": {
            "63": {"evidence_status": "insufficient_data", "gates": {
                "out_of_sample_episode_count": 4, "minimum_out_of_sample_episodes": 30,
            }},
            "126": {"evidence_status": "not_supported", "gates": {
                "out_of_sample_episode_count": 31, "minimum_out_of_sample_episodes": 30,
            }},
        }}})
        self.assertIn("样本外事件 4 / 30", markup)
        self.assertIn("样本外事件 31 / 30", markup)
        self.assertIn("数据不足", markup)
        self.assertIn("未获支持", markup)

    def test_snapshot_hash_and_utc_timestamp_keep_their_audit_context(self):
        fingerprint = "0123456789abcdef" * 4
        markup = render_report({
            "snapshot_sha256": fingerprint,
            "data_quality": {"cache": {"retrieved_at": "2024-04-04T03:10:57.123456Z"}},
        })
        self.assertIn('<time datetime="2024-04-04T03:10:57.123456Z">2024-04-04 03:10 UTC</time>', markup)
        self.assertNotIn(fingerprint, markup.split('data-update="method"', 1)[0])
        self.assertEqual(markup.count(fingerprint), 1)
        self.assertNotIn("快照 SHA-256", render_report({}))

    def test_cache_warnings_show_material_issues_beside_provenance(self):
        warning = "提供方报告异常"
        markup = render_report({
            "source": {"id": "cn_public", "provenance": "cache"},
            "data_quality": {"status": "good", "cache": {"origin": "user_csv", "used": True}, "warnings": [
                "已按 --cache-only 仅读取本地价格缓存",
                "缓存来自自有 CSV，cn_public 是导入时选择的来源标识",
                warning,
            ]},
        })
        self.assertNotIn("--cache-only", markup)
        self.assertNotIn("导入时选择的来源标识", markup)
        self.assertIn("用户导入的 CSV", markup)
        self.assertIn(warning, markup)

    def test_chart_uses_calendar_spacing_and_leaves_missing_dates_unconnected(self):
        markup = render_report({"series": [
            {"date": "2024-01-09", "ratio": "27.125"},
            {"date": "2024-01-02", "ratio": 20.0},
            {"date": "2024-01-03", "ratio": 22.0},
            {"date": "2024-01-04", "ratio": None},
            {"date": "2024-01-05", "ratio": float("inf")},
            {"date": "2024-01-08", "ratio": 25.0},
        ]})
        paths = re.findall(r'<polyline\b[^>]*points="([^"]+)"', markup)
        self.assertEqual(len(paths), 2)
        first, second = [
            [float(point.split(",")[0]) for point in points.split()] for points in paths
        ]
        self.assertEqual((len(first), len(second)), (2, 2))
        x_start, x_end = first[0], second[-1]
        self.assertAlmostEqual((first[1] - x_start) / (x_end - x_start), 1 / 7, places=4)
        self.assertAlmostEqual((second[0] - x_start) / (x_end - x_start), 6 / 7, places=4)
        self.assertIn('aria-describedby="chart-summary"', markup)
        self.assertIn("日期间距按日历计算", markup)
        self.assertIn("缺失或无效记录处断开", markup)
        self.assertIn("最小值", markup)
        self.assertIn("最大值", markup)
        history = markup.split('data-update="history">', 1)[1].split("</tbody>", 1)[0]
        self.assertIn("27.125", history)
        self.assertIn("2024-01-09", history)
        self.assertNotIn("2024-01-04", history)
        self.assertNotIn("2024-01-05", history)

    def test_supplemental_breaks_cannot_extend_chart_or_displace_valid_observations(self):
        series = [{"date": f"2024-01-0{i}", "ratio": 25} for i in (2, 3, 4)]
        original = render_report({"series": series})
        self.assertEqual(render_report({
            "series": series,
            "series_break_dates": ["2024-01-01", "2024-01-03", "2024-01-05", "unknown", None],
        }), original)

    def test_record_without_a_date_does_not_join_surrounding_samples(self):
        markup = render_report({"series": [
            {"date": "2024-01-02", "ratio": 21},
            {"date": None, "ratio": 22},
            {"date": "2024-01-04", "ratio": 23},
        ]})
        self.assertNotIn("<polyline", markup)
        self.assertEqual(markup.count('class="chart-dot"'), 2)

    def test_adjacent_records_can_span_a_weekend_and_flat_values_are_centered(self):
        markup = render_report({"series": [
            {"date": "2024-01-05", "ratio": 25.0},
            {"date": "2024-01-08", "ratio": 25.0},
            {"date": "2024-01-09", "ratio": 25.0},
        ]})
        paths = re.findall(r'<polyline\b[^>]*points="([^"]+)"', markup)
        self.assertEqual(len(paths), 1)
        first, second, last = [tuple(map(float, point.split(","))) for point in paths[0].split()]
        self.assertAlmostEqual((second[0] - first[0]) / (last[0] - first[0]), 3 / 4, places=4)
        height = float(re.search(r'<svg id="plot-svg" viewBox="0 0 [\d.]+ ([\d.]+)"', markup).group(1))
        self.assertEqual([first[1], second[1], last[1]], [height / 2] * 3)
        self.assertIn("首个观测值", markup)
        self.assertNotIn("缺失或无效记录处断开", markup)

    def test_missing_values_and_unrecognized_statuses_render_as_safe_text(self):
        attack = '<img src="bad" onerror="alert(1)">'
        markup = render_report({
            "source": {"name": attack, "provenance": attack},
            "ratio": {"ratio": float("nan"), "as_of": attack},
            "series": [{"date": attack, "ratio": 25.0}],
            "price_basis": attack,
            "risk_flags": [attack],
            "factor": {"available": True, "research_state": attack},
            "evidence": {"horizons": {attack: {"evidence_status": attack}}},
            "overview": {"overview": {"overall_status": attack}},
            "data_quality": {"status": attack, "warnings": [attack]},
        })
        self.assertNotIn("<img", markup)
        self.assertIn("&lt;img", markup)
        self.assertNotRegex(markup, r'(?i)\bnan\b')
        self.assertIn("暂无有效比值", markup)
        self.assertIn("没有可绘制的有效金油比观测", markup)

    def model(self, markup):
        return json.loads(re.search(r'<script type="application/json" id="plot-data">(.*?)</script>', markup).group(1))

    def test_calendar_windows_clamp_to_month_end_and_share_one_linear_scale(self):
        dates = ["2023-05-30", "2023-05-31", "2023-11-29", "2023-11-30", "2024-02-28", "2024-02-29", "2024-05-31", "2024-06-01"]
        markup = render_report({
            "series": [{"date": d, "ratio": i + 21} for i, d in enumerate(dates)],
            "series_break_dates": ["2024-03-01"],
            "actual_period": ["2014-05-31", "2024-05-31"], "observation_count": 2180,
            "ratio": {"as_of": "2024-05-31", "gold_close": 2123.45678, "oil_close": 83.1,
                      "rolling_window": "5y", "rolling_observation_count": 1000,
                      "rolling_center": 40, "historical_percentile": 0.425, "deviation": -0.325},
        })
        model = self.model(markup)
        for months, start, count in ((3, dates[5], 2), (6, dates[3], 4), (12, dates[1], 6)):
            window = model["windows"][str(months)]
            self.assertEqual(window["start"], start)
            selected = model["points"][window["first"]:]
            self.assertEqual(len(selected), count)
            self.assertEqual([p["date"] for p in selected], dates[dates.index(start):-1])
            self.assertNotEqual(selected[-2]["run"], selected[-1]["run"])
            self.assertLess(model["reference"], min(p["y"] for p in selected))
        self.assertIn('id="gold-close" data-update="gold">2,123.45678', markup)
        self.assertIn('id="oil-close" data-update="oil">83.10', markup)
        for text in ("42.50%", "−32.50%", "40.00", "2,180 个共同交易日", "1,000 个共同交易日", "静态水平线"):
            self.assertIn(text, markup)
        rows = markup.split('id="point-rows" data-update="points">', 1)[1].split('</tbody>', 1)[0]
        self.assertEqual(re.findall(r'<time datetime="([^"]+)"', rows), dates[-2:0:-1])

    def test_short_unknown_and_overflow_results_remain_distinct(self):
        report = {"ratio": {"as_of": "2024-02-29", "rolling_window": "5y", "rolling_observation_count": 2,
                            "full_period_reference": {"center": 999, "percentile": 0.9}},
                  "series": [{"date": "2024-02-28", "ratio": 1e-308}, {"date": "2024-02-29", "ratio": 1.7e308}],
                  "evidence": {"horizons": {"63": {"evidence_status": "unavailable", "numeric_reason": "unrepresentable_return_statistic"},
                                           "126": {"evidence_status": "unknown", "gates": {"out_of_sample_episode_count": 0}},
                                           "252": {"evidence_status": "insufficient_data"}}}}
        markup = render_report(report)
        model = self.model(markup)
        self.assertIsNone(model["reference"])
        self.assertNotIn('class="chart-reference"', markup)
        self.assertNotIn('class="percent-scale"', markup)
        self.assertNotIn('999', markup.split('id="median-value"', 1)[1].split('</b>', 1)[0])
        self.assertEqual([p["value"] for p in model["points"]], ['1e-308', '1.7e+308'])
        self.assertNotRegex(markup, r'(?i)\b(?:nan|inf(?:inity)?)\b')
        for text in ("窗口内不足 252", "不可评估（数值超出可表示范围）", "收益统计中间量超出可表示范围", "未知（unknown）", "0 / 未提供", "数据不足"):
            self.assertIn(text, markup)
        self.assertEqual(len(self.model(render_report({"series": [None, {"date": "?"}]}))["points"]), 0)

    def test_fresh_provenance_is_distinguished_from_exported_source_id(self):
        for provenance, text in (("online", "在线获取"), ("user_csv", "导入 CSV")):
            with self.subTest(provenance=provenance):
                markup = render_report({"source": {"id": "cn_public", "provenance": provenance}})
                self.assertIn(text, markup)
                self.assertNotIn("已陈旧", markup)
        self.assertIn("cn_public", render_report({"source_id": "cn_public"}))


if __name__ == "__main__":
    unittest.main()
