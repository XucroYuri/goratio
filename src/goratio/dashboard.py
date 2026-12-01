"""Render the report shared by the local export and the live worksheet."""

from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from html import escape
from itertools import groupby
from math import isfinite

from .labels import status_label


_PROVENANCE = {
    "online": "在线获取",
    "cache": "本地缓存",
    "user_csv": "导入 CSV",
    "user_contract_csv": "导入合约 CSV",
}
_CSV_SOURCES = {"user_csv": "用户导入的 CSV", "user_contract_csv": "用户导入的合约 CSV"}
_PERIODS = {"3y": "3 年", "5y": "5 年", "10y": "10 年"}
_FACTOR_REASONS = {
    "no_selected_points": "所选周期内没有有效的共同交易日。",
    "insufficient_history_for_252d_trend": "历史不足。计算黄金 252 日动量至少需要 253 个共同交易日。",
    "insufficient_rolling_valuation_history": "五年滚动窗口内的估值观测不足。",
}
_RISK_MESSAGES = {
    "insufficient_history": "历史不足，未达到证据评估所需的样本量或历史跨度。",
    "stale_cache": "本地缓存已陈旧，数据截至日期可能落后。",
    "data_quality_findings": "价格校验或对齐发现异常，详见数据审计。",
    "provider_continuous_contract_rolls": "连续期货换月或历史修订可能造成价格跳跃。",
}
_DATA_ISSUES = {"insufficient_history", "stale_cache", "data_quality_findings", "degraded"}
_AUDIT_ITEMS = (
    ("input_records", "输入记录"),
    ("invalid_date", "日期无效"),
    ("future_or_incomplete", "未来或尚未收盘"),
    ("missing_close", "缺少收盘价"),
    ("non_finite", "非有限价格"),
    ("non_positive", "非正价格"),
    ("duplicate_identical", "重复记录"),
    ("duplicate_conflict", "冲突记录"),
    ("outlier_candidates", "疑似异常波动"),
)


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _sequence(value):
    return value if isinstance(value, (list, tuple)) else ()


def _text(value, missing="未提供"):
    return escape(str(value)) if value is not None and value != "" else missing


def _label(value, missing="未提供"):
    return _text(status_label(value), missing) if isinstance(value, str) and value else _text(value, missing)


def _number(value):
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def _ratio_number(value):
    number = _number(value)
    return number if number is not None and number > 0 else None


def _ratio_text(number):
    return f"{number:.2f}" if 0.01 <= number < 1e7 else f"{number:.4g}"


def _percent(value):
    number = _number(value)
    return f"{number:.1%}" if number is not None else "—"


def _day(value):
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _date_html(value):
    parsed = _day(value)
    if parsed is None:
        return _text(value)
    iso = parsed.isoformat()
    return f'<time datetime="{iso}">{iso}</time>'


def _timestamp_html(value):
    try:
        timestamp = datetime.fromisoformat(str(value))
        if timestamp.tzinfo is None:
            return _text(value)
        utc = timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return _text(value)
    display = utc.isoformat(sep=" ", timespec="minutes").replace("+00:00", " UTC")
    return f'<time datetime="{_text(value)}">{display}</time>'


def _row(label, value):
    return f"<div><dt>{label}</dt><dd>{value}</dd></div>"


def _latest_value(value):
    number = _ratio_number(value)
    if number is None:
        return '<span class="ratio-missing">暂无有效比值</span>'
    return f'<data value="{number}">{_ratio_text(number)}</data>'


def _observations(series):
    """Keep known dates with missing prices so the plot can break at them."""
    by_day = {}
    breaks = set()
    previous = None
    undated_gap = False
    for point in _sequence(series):
        row = _mapping(point)
        day = _day(row.get("date"))
        if day is None:
            undated_gap = True
            continue
        if undated_gap and previous is not None:
            breaks.add(max(previous, day))
        undated_gap = False
        previous = day
        value = _ratio_number(row.get("ratio"))
        if day in by_day and by_day[day] != value:
            value = None
        by_day[day] = value
    return sorted(by_day.items()), breaks


def _source_rows(payload, ratio, source, cache, stale, csv_origin):
    source_id = source.get("id") or payload.get("source_id")
    as_of = ratio.get("as_of") or payload.get("as_of")
    provenance = source.get("provenance")
    if not provenance and (cache.get("used") is True or stale):
        provenance = "cache"
    provenance_text = _text(_PROVENANCE.get(str(provenance), provenance))
    tone = " is-caution" if stale else ""
    if stale:
        provenance_text += "（已陈旧）"
    source_name = _CSV_SOURCES.get(csv_origin) or source.get("name") or source_id
    rows = [
        _row("数据截至", _date_html(as_of)),
        _row("来源", _text(source_name)),
        _row("获取方式", f'<span class="provenance{tone}">{provenance_text}</span>'),
    ]
    period = _sequence(payload.get("actual_period"))
    count = payload.get("observation_count")
    coverage = []
    if len(period) == 2 and period[0] and period[1]:
        first, last = period
        coverage.append(_date_html(first) if first == last else f"{_date_html(first)} 至 {_date_html(last)}")
    if count is not None:
        coverage.append(f"{_text(count)} 个共同交易日")
    if coverage:
        coverage_html = "".join(f"<span>{part}</span>" for part in coverage)
        rows.append(_row("研究样本", coverage_html))
    return "".join(rows)


def _chart_segments(observations, breaks, x, y):
    segments = [[]]
    for day, value in observations:
        if (day in breaks or value is None) and segments[-1]:
            segments.append([])
        if value is not None:
            segments[-1].append(f"{x(day):.2f},{y(value):.2f}")

    lines = []
    for segment in segments:
        if len(segment) == 1:
            # The round cap makes an isolated sample a dot of constant screen size.
            lines.append(f'<path class="chart-dot" d="M {segment[0]} h 0"/>')
        elif segment:
            lines.append(f'<polyline class="chart-line" points="{" ".join(segment)}"/>')
    return "".join(lines)


def _axis_values(low, high):
    if low == high:
        return [(low, f"{low:.6g}")]
    ticks = sorted({low, high, *(low + (high - low) * fraction for fraction in (0.25, 0.5, 0.75))})
    for precision in (4, 6, 10, 17):
        labels = [f"{value:.{precision}g}" for value in ticks]
        if len(set(labels)) == len(ticks):
            break
    return list(zip(ticks, labels))


def _render_chart(observations, valid, breaks):
    if not valid:
        return '<p class="chart-empty">没有可绘制的有效金油比观测。</p>'

    values = [value for _, value in valid]
    low, high = min(values), max(values)
    first, last = observations[0][0], observations[-1][0]
    latest_day, latest_value = valid[-1]
    days = (last - first).days
    width, height = 600, 220

    def x(day):
        return width * (day - first).days / days if days else width / 2

    def y(value):
        # Keep the extremes clear of the plot edges, including the latest marker.
        return 12 + (height - 24) * ((high - value) / (high - low) if high != low else 0.5)

    gridlines = []
    scale = []
    for value, label in _axis_values(low, high):
        position = y(value)
        gridlines.append(f'<path d="M 0 {position:.2f} H {width}"/>')
        scale.append(f'<span style="--y:{position / height:.3%}">{label}</span>')

    if days == 0:
        time_marks = [(first, "center")]
    else:
        time_marks = [(first, "start"), (last, "end")]
        if days > 3:
            time_marks.insert(1, (first + timedelta(days=days // 2), "middle"))
    dates = "".join(
        f'<span class="chart-date-{placement}" style="--x:{x(day) / width:.3%}">{_date_html(day)}</span>'
        for day, placement in time_marks
    )
    if len(valid) == 1:
        summary = f"仅有一个有效观测日。{_date_html(latest_day)}，金油比 {_ratio_text(latest_value)}。"
    else:
        first_day, first_value = valid[0]
        summary = (
            f"{len(valid)} 个有效观测日。首个观测值 {_ratio_text(first_value)}（{_date_html(first_day)}），"
            f"末次观测值 {_ratio_text(latest_value)}（{_date_html(latest_day)}）。"
            f"最小值 {_ratio_text(low)}，最大值 {_ratio_text(high)}。"
        )
    note = "日期间距按日历计算。"
    if breaks or len(valid) != len(observations):
        note += "折线在缺失或无效记录处断开。"
    return f"""
    <figure class="chart-figure">
      <div class="chart-frame" role="img" aria-label="金油比按日历日期的走势" aria-describedby="chart-summary">
        <div class="chart-unit">桶／金衡盎司</div>
        <div class="chart-scale">{''.join(scale)}</div>
        <div class="chart-plot">
          <svg class="chart-svg" viewBox="0 0 {width} {height}" preserveAspectRatio="none" aria-hidden="true" focusable="false">
            <g class="chart-gridlines">{''.join(gridlines)}</g>
            {_chart_segments(observations, breaks, x, y)}
          </svg>
          <span class="chart-latest" style="--x:{x(latest_day) / width:.3%};--y:{y(latest_value) / height:.3%}"></span>
        </div>
        <div class="chart-dates">{dates}</div>
      </div>
      <figcaption id="chart-summary" class="chart-summary">{summary} {note}</figcaption>
    </figure>"""


def _verdict(value):
    tone = ""
    if value == "supported":
        tone = " is-supported"
    elif value == "insufficient_data":
        tone = " is-caution"
    return f'<strong class="verdict-value{tone}">{_label(value, "未评估")}</strong>'


def _horizon_rows(evidence, overview):
    horizons = _mapping(evidence.get("horizons"))
    fallback_status = _mapping(overview.get("horizon_status"))
    if not horizons and not fallback_status:
        return _row("分期限证据", "未评估")

    rows = []
    for horizon in sorted(horizons.keys() | fallback_status.keys(), key=lambda value: (len(str(value)), str(value))):
        report = _mapping(horizons.get(horizon))
        label = str(horizon)
        if label.isascii() and label.isdecimal():
            label += " 个交易日"
        title = _text(label)
        gates = _mapping(report.get("gates"))
        count = gates.get("out_of_sample_episode_count")
        minimum = gates.get("minimum_out_of_sample_episodes")
        if type(count) is int and type(minimum) is int:
            title += f'<span class="horizon-samples">样本外事件 {count} / {minimum}（门槛）</span>'
        state = report.get("evidence_status") or fallback_status.get(horizon)
        rows.append(_row(title, _label(state, "未评估")))
    return "".join(rows)


def _acceptance_rows(formal):
    checklist = _mapping(formal.get("freeze_checklist"))
    checks = []
    for name, field in (("外部评审", "external_review"), ("签名日期戳", "date_stamp_signed")):
        result = checklist.get(field)
        if result is True:
            state = "已完成"
        elif result is False:
            state = "待完成"
        else:
            state = _label(result)
        checks.append(_row(name, state))
    return "".join(checks)


def _factor_content(factor):
    factors = _mapping(factor.get("factors"))
    valuation = _mapping(factor.get("valuation") or factors.get("F1_valuation"))
    trend = _mapping(factors.get("F2_trend_confirmation"))
    stability = _mapping(factor.get("stability"))
    rows = []
    if valuation:
        value = _percent(valuation.get("percentile"))
        if valuation.get("zone"):
            value += f' <span class="factor-zone">{_label(valuation["zone"])}</span>'
        rows.append(_row("F1 五年估值分位", value))
    if trend:
        rows.append(_row("F2 黄金 252 日动量", _percent(trend.get("gold_252d_momentum"))))
    if stability.get("state"):
        rows.append(_row("结构稳定性", _label(stability["state"])))
    if factor.get("research_state"):
        rows.append(_row("研究状态", _label(factor["research_state"])))
    content = f'<dl class="factor-readings">{"".join(rows)}</dl>' if rows else ""
    if not factor.get("available"):
        reason = factor.get("reason")
        text = _FACTOR_REASONS.get(str(reason), _label(reason, "当前因子暂不可用。"))
        content += f'<p class="factor-note">{text}</p>'
    elif not rows:
        content = '<p class="factor-note">当前因子数值未提供。</p>'
    return content


def _basis_rows(payload, source, cache, cached, csv_origin):
    requested = payload.get("requested_period")
    is_csv = csv_origin in _CSV_SOURCES
    raw_basis = payload.get("price_basis")
    basis = _text(raw_basis)
    if is_csv:
        file_basis = "文件的实际价格口径由导入者确认"
        basis = f"{basis}（约定口径，{file_basis}）" if raw_basis else file_basis
    id_label = "缓存槽" if is_csv and cached else "来源标识"
    rows = [
        _row(id_label, _text(source.get("id") or payload.get("source_id"))),
        _row("价格口径", basis),
        _row("请求周期", _text(_PERIODS.get(str(requested), requested))),
    ]
    if cache.get("retrieved_at"):
        rows.append(_row("快照取得时间", _timestamp_html(cache["retrieved_at"])))
    age = _number(cache.get("age_hours"))
    if cached and age is not None:
        rows.append(_row("缓存时长", f"{age:.1f} 小时"))
    return "".join(rows)


def _is_csv_notice(warning):
    return isinstance(warning, str) and (
        warning == "数据来自用户自有 CSV，来源权利与口径由用户确认"
        or (warning.startswith("缓存来自自有 CSV，") and warning.endswith(" 是导入时选择的来源标识"))
    )


def _risk_content(quality, flags, stale, cached, csv_origin):
    status = quality.get("status")
    issues = dict.fromkeys(flag for flag in flags if isinstance(flag, str) and flag)
    if stale:
        issues.setdefault("stale_cache", None)
    if status == "insufficient_history" or quality.get("evidence_eligible") is False:
        issues.setdefault("insufficient_history", None)
    if status == "degraded":
        issues.setdefault("data_quality_findings", None)

    warnings = [warning for warning in _sequence(quality.get("warnings")) if warning]
    if cached:
        warnings = [warning for warning in warnings if warning != "已按 --cache-only 仅读取本地价格缓存"]
    if csv_origin in _CSV_SOURCES:
        warnings = [warning for warning in warnings if not _is_csv_notice(warning)]
    if any(isinstance(warning, str) and warning.startswith("缓存已陈旧（") for warning in warnings):
        issues.pop("stale_cache", None)
    tone = " is-caution" if str(status) in _DATA_ISSUES or stale else ""
    items = []
    for flag in issues:
        issue_tone = ' class="is-caution"' if flag in _DATA_ISSUES else ""
        items.append(f'<li{issue_tone}>{_RISK_MESSAGES.get(flag, _label(flag))}</li>')
    items.extend(f'<li class="is-caution">{_text(warning)}</li>' for warning in warnings)
    risks = f'<ul class="risk-list">{"".join(items)}</ul>' if items else '<p>未报告风险标记。</p>'
    return f'<p class="quality-reading{tone}">质量状态 <strong>{_label(status)}</strong></p>{risks}'


def _history_rows(valid):
    if not valid:
        return '<p>暂无有效观测值。</p>'
    months = []
    for month, points in groupby(reversed(valid), key=lambda point: point[0].isoformat()[:7]):
        rows = ''.join(
            f'<tr><th scope="row">{_date_html(day)}</th><td>{value}</td></tr>' for day, value in points
        )
        label = f'{month[:4]} 年 {int(month[5:])} 月'
        expanded = ' open' if not months else ''
        months.append(f'''<details class="history-month" data-month="{month}"{expanded}>
<summary>{label}</summary><table class="history-table" aria-label="{label}逐日金油比">
<thead><tr><th scope="col">观测日期</th><th scope="col">桶原油／金衡盎司黄金</th></tr></thead>
<tbody>{rows}</tbody></table></details>''')
    return ''.join(months)


def _audit_table(quality):
    gold = _mapping(quality.get("gold_audit"))
    oil = _mapping(quality.get("oil_audit"))
    if not gold and not oil:
        return ""
    rows = "".join(
        f'<tr><th scope="row">{label}</th><td>{_text(gold.get(name), "—")}</td><td>{_text(oil.get(name), "—")}</td></tr>'
        for name, label in _AUDIT_ITEMS
    )
    return f"""
    <table class="audit-table">
      <caption>价格校验记录数</caption>
      <thead><tr><th scope="col">项目</th><th scope="col">黄金</th><th scope="col">原油</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>"""


def _method_content(payload, quality, evidence, formal):
    protocol = evidence.get("protocol") or formal.get("protocol")
    meta = []
    if protocol:
        meta.append(_row("v2 协议", _text(protocol)))
    fingerprint = payload.get("snapshot_sha256")
    if fingerprint:
        meta.append(_row("快照 SHA-256", f'<code class="snapshot-hash">{_text(fingerprint)}</code>'))
    alignment = _mapping(quality.get("alignment"))
    if alignment.get("method"):
        method = alignment["method"]
        if method == "same_completed_trading_day_inner_join":
            method = "仅保留黄金和原油均有收盘价的已完成交易日"
        meta.append(_row("交易日对齐", _text(method)))
    if alignment.get("forward_fill") is False:
        meta.append(_row("缺失值处理", "保留空缺"))
    for label, key in (("黄金未对齐", "gold_unmatched"), ("原油未对齐", "oil_unmatched")):
        if alignment.get(key) is not None:
            meta.append(_row(label, f"{_text(alignment[key])} 条"))
    if quality.get("removed_record_count") is not None:
        meta.append(_row("校验剔除", f'{_text(quality["removed_record_count"])} 条'))
    if quality.get("minimum_evidence_observations") and quality.get("minimum_evidence_span_days"):
        minimum = _text(quality["minimum_evidence_observations"])
        span = _text(quality["minimum_evidence_span_days"])
        meta.append(_row("证据样本门槛", f"至少 {minimum} 个共同交易日，跨度至少 {span} 个日历日"))

    metadata = f'<dl class="method-readings">{"".join(meta)}</dl>' if meta else ""
    limits = "".join(f"<li>{_text(limit)}</li>" for limit in _sequence(payload.get("method_limitations")) if limit)
    caveats = f'<h3>方法限制</h3><ul class="method-limits">{limits}</ul>' if limits else ""
    return f"""
    {metadata}
    {_audit_table(quality)}
    <p>v2 组合证据按往返成本计算净收益。诊断回测按 T+1 收盘执行，另按配置计入换月成本。</p>
    {caveats}"""


def render_report(payload: Mapping | None) -> str:
    """Return persistent report markup with replaceable, non-nested data slots."""
    payload = _mapping(payload)
    ratio = _mapping(payload.get("ratio"))
    source = _mapping(payload.get("source"))
    quality = _mapping(payload.get("data_quality"))
    cache = _mapping(quality.get("cache"))
    flags = _sequence(payload.get("risk_flags"))
    stale = cache.get("stale") is True or quality.get("status") == "stale_cache" or "stale_cache" in flags
    cached = source.get("provenance") == "cache" or cache.get("used") is True or stale
    csv_origin = str(cache.get("origin") if cached else source.get("provenance"))
    evidence = _mapping(payload.get("evidence"))
    v2 = _mapping(payload.get("overview"))
    overview = _mapping(v2.get("overview"))
    formal = _mapping(v2.get("formal"))
    observations, breaks = _observations(payload.get("series"))
    valid = [(day, value) for day, value in observations if value is not None]
    source_rows = _source_rows(payload, ratio, source, cache, stale, csv_origin)
    chart = _render_chart(observations, valid, breaks)
    basis = _basis_rows(payload, source, cache, cached, csv_origin)
    risks = _risk_content(quality, flags, stale, cached, csv_origin)

    return f"""
    <div class="worksheet">
      <section class="ratio-sheet" aria-labelledby="ratio-heading">
        <div class="observation-head">
          <div class="ratio-reading">
            <h2 id="ratio-heading">最新金油比</h2>
            <div class="ratio-value" data-update="ratio" data-motion>{_latest_value(ratio.get('ratio'))}</div>
            <p class="ratio-unit">桶原油／金衡盎司黄金</p>
          </div>
          <dl class="observation" data-update="observation">{source_rows}</dl>
        </div>
        <section class="timeline" aria-labelledby="chart-heading">
          <h3 id="chart-heading">近期走势</h3>
          <div class="chart-content" data-update="chart" data-motion>{chart}</div>
        </section>
      </section>
      <aside class="evidence-sheet" aria-labelledby="evidence-heading">
        <div class="evidence-title">
          <h2 id="evidence-heading">v2 组合证据</h2>
          <span class="protocol-stage">预注册草案</span>
        </div>
        <dl class="verdict">
          <div><dt>总体证据</dt><dd data-update="verdict" data-motion>{_verdict(overview.get('overall_status') or formal.get('overall_status'))}</dd></div>
        </dl>
        <dl class="horizons" data-update="horizons">{_horizon_rows(evidence, overview)}</dl>
        <h3 class="acceptance-heading">冻结验收</h3>
        <dl class="acceptance" data-update="acceptance">{_acceptance_rows(formal)}</dl>
        <section class="factor-sheet" aria-labelledby="factors-heading">
          <h3 id="factors-heading">当前因子</h3>
          <div data-update="factors">{_factor_content(_mapping(payload.get('factor')))}</div>
        </section>
      </aside>
    </div>
    <div class="data-sheet">
      <div class="data-grid">
        <section class="basis-sheet" aria-labelledby="basis-heading">
          <h2 id="basis-heading">数据口径</h2>
          <dl class="basis" data-update="basis">{basis}</dl>
        </section>
        <section class="risk-sheet" aria-labelledby="risks-heading">
          <h2 id="risks-heading">数据质量与风险</h2>
          <div class="risks" data-update="risks">{risks}</div>
        </section>
      </div>
      <details class="worksheet-details" id="method-details">
        <summary>数据审计与方法限制</summary>
        <div class="method-body" data-update="method">{_method_content(payload, quality, evidence, formal)}</div>
      </details>
      <details class="worksheet-details" id="history-details">
        <summary>近期逐日比值（最多 252 个共同交易日）</summary>
        <div class="history-body" data-update="history">{_history_rows(valid)}</div>
      </details>
    </div>"""
