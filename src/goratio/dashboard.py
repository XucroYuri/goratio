"""Render the report shared by the local export and the live worksheet."""

from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal
from html import escape
from itertools import groupby

from .dashboard_plot import day as _day, months_before, number as _number, plot_model, positive, ratio_text, render_plot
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
    if value == "unknown":
        return "未知（unknown）"
    return _text(status_label(value), missing) if isinstance(value, str) and value else _text(value, missing)


def _percent(value, digits=1, signed=False):
    number = _number(value)
    if number is None:
        return "未提供"
    # Multiplying a large, finite float by 100 can overflow even for display.
    percent = Decimal(str(number)) * 100
    sign = "+" if signed else ""
    spec = f"{sign}.{digits}f" if abs(percent) < 10**10 else f"{sign}.5E"
    return (format(percent, spec) + "%").replace("-", "−")


def _close(value):
    value = positive(value)
    if value is None:
        return "未提供"
    if not 1e-6 <= value < 1e10:
        return str(value)
    price = Decimal(str(value))
    return format(price, f",.{max(2, -price.as_tuple().exponent)}f")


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
    number = positive(value)
    if number is None:
        return '<span class="ratio-missing">暂无有效比值</span>'
    return f'<data value="{number}">{ratio_text(number)}</data>'


def _origin(payload):
    source = _mapping(payload.get("source"))
    quality = _mapping(payload.get("data_quality"))
    cache = _mapping(quality.get("cache"))
    stale = (cache.get("stale") is True or quality.get("status") == "stale_cache"
             or "stale_cache" in _sequence(payload.get("risk_flags")))
    cached = source.get("provenance") == "cache" or cache.get("used") is True or stale
    provenance = source.get("provenance") or ("cache" if cached else None)
    csv_origin = str(cache.get("origin") if cached else provenance)
    name = _CSV_SOURCES.get(csv_origin) or source.get("name") or source.get("id") or payload.get("source_id")
    origin = _text(_PROVENANCE.get(str(provenance), provenance))
    return _text(name), origin, cached, stale, csv_origin


def render_stamp(payload):
    payload = _mapping(payload)
    if not payload:
        return '<div class="stamp" data-update="stamp"><span>等待读取研究数据</span></div>'
    as_of = _mapping(payload.get("ratio")).get("as_of") or payload.get("as_of")
    name = _origin(payload)[0]
    return f'<div class="stamp" data-update="stamp"><span>{name}</span><span>数据截至 {_date_html(as_of)}</span></div>'


def _study_sample(payload):
    period = _sequence(payload.get("actual_period"))
    parts = []
    if len(period) == 2 and all(period):
        parts.append(f"{_date_html(period[0])} 至 {_date_html(period[1])}")
    count = payload.get("observation_count")
    if type(count) is int and count >= 0:
        parts.append(f"{count:,} 个共同交易日")
    return "，".join(parts) or "未提供"


def _verdict(value):
    tone = ""
    if value == "supported":
        tone = " is-supported"
    elif value in ("insufficient_data", "unavailable"):
        tone = " is-caution"
    return f'<strong class="verdict-value{tone}">{_label(value, "未评估")}</strong>'


def _horizon_rows(evidence, overview, formal):
    horizons = _mapping(evidence.get("horizons"))
    fallback_status = {**_mapping(formal.get("horizon_status")), **_mapping(overview.get("horizon_status"))}
    horizons = {str(h): v for h, v in horizons.items()}
    fallback_status = {str(h): v for h, v in fallback_status.items()}
    standard = ["63", "126", "252"]
    rows = []
    for horizon in [*standard, *sorted((horizons.keys() | fallback_status.keys()) - set(standard))]:
        report = _mapping(horizons.get(horizon))
        gates = _mapping(report.get("gates"))
        count, minimum = (gates.get(k) for k in ("out_of_sample_episode_count", "minimum_out_of_sample_episodes"))
        count, minimum = (str(n) if type(n) is int and n >= 0 else "未提供" for n in (count, minimum))
        state = report.get("evidence_status") or fallback_status.get(horizon)
        reason = report.get("numeric_reason") or gates.get("numeric_reason")
        detail = f'<small>{_label(reason)}</small>' if state == "unavailable" and reason else ""
        label = _text(horizon) + (" 个交易日" if horizon.isascii() and horizon.isdecimal() else "")
        rows.append(f'''<div data-horizon="{_text(horizon)}"><dt>{label}<span class="counts" title="样本外事件 {count} / {minimum}（门槛）">{count} / {minimum} 次<span class="sr-only">（样本外独立事件实际数 / 最低要求）</span></span></dt><dd class="evidence-state">{_label(state, "未评估")}{detail}</dd></div>''')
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


def _basis(payload, quality, csv_origin):
    raw = payload.get("price_basis")
    basis = _text(raw)
    if csv_origin in _CSV_SOURCES:
        note = "文件的实际价格口径由导入者确认"
        basis = f"{basis}（约定口径，{note}）" if raw else note
    alignment = _mapping(quality.get("alignment"))
    method = alignment.get("method")
    if method == "same_completed_trading_day_inner_join":
        method = "仅配对同一已完成交易日的收盘价"
    text = "黄金收盘价 ÷ 原油收盘价。"
    if method:
        text += _text(method) + "。"
    if alignment.get("forward_fill") is False:
        text += "缺值留空。"
    return _row("价格口径", basis) + _row("计算方法", text)


def _cache_rows(payload, cache, cached, stale, csv_origin):
    source = _mapping(payload.get("source"))
    requested = payload.get("requested_period")
    rows = [
        _row("缓存槽" if cached and csv_origin in _CSV_SOURCES else "来源标识", _text(source.get("id") or payload.get("source_id"))),
        _row("请求周期", _text(_PERIODS.get(str(requested), requested))),
        _row("实际研究样本", _study_sample(payload)),
    ]
    if cache.get("retrieved_at"):
        rows.append(_row("快照取得时间", _timestamp_html(cache["retrieved_at"])))
    if cached:
        state = "已陈旧" if stale else ("未超过陈旧阈值" if cache.get("stale") is False else "未提供")
        threshold = _number(cache.get("stale_after_hours"))
        if threshold is not None:
            state += f"（阈值 {threshold:g} 小时）"
        rows.append(_row("缓存状态", state))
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
    for month, points in groupby(reversed(valid), key=lambda point: point["date"][:7]):
        rows = ''.join(
            f'<tr><th scope="row">{_date_html(p["date"])}</th><td>{p["value"]}</td></tr>' for p in points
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
      <caption>价格校验记录数（条）</caption>
      <thead><tr><th scope="col">项目</th><th scope="col">黄金</th><th scope="col">原油</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>"""


def _audit_meta(payload, quality):
    meta = []
    fingerprint = payload.get("snapshot_sha256")
    if fingerprint:
        meta.append(_row("快照 SHA-256", f'<code>{_text(fingerprint)}</code>'))
    alignment = _mapping(quality.get("alignment"))
    for label, key in (("黄金未对齐", "gold_unmatched"), ("原油未对齐", "oil_unmatched")):
        if alignment.get(key) is not None:
            meta.append(_row(label, f"{_text(alignment[key])} 条"))
    if quality.get("removed_record_count") is not None:
        meta.append(_row("校验剔除", f'{_text(quality["removed_record_count"])} 条'))
    if quality.get("minimum_evidence_observations") and quality.get("minimum_evidence_span_days"):
        minimum = _text(quality["minimum_evidence_observations"])
        span = _text(quality["minimum_evidence_span_days"])
        meta.append(_row("证据样本门槛", f"至少 {minimum} 个共同交易日，跨度至少 {span} 个日历日"))
    return "".join(meta)


def _quality_summary(quality, stale):
    status = quality.get("status")
    labels = {"degraded": "数据质量需核查", "good": "数据质量良好"}
    title = labels.get(str(status), "数据质量 · " + _label(status))
    counts = [_mapping(quality.get(key)).get("outlier_candidates") for key in ("gold_audit", "oil_audit")]
    flagged = any(type(n) is int and n > 0 for n in counts)
    tone = ' is-caution' if stale or str(status) in _DATA_ISSUES or flagged else ''
    if stale and status != "stale_cache":
        title += " · 缓存陈旧"
    counts = [f"{n} 条" if type(n) is int and n >= 0 else "未提供" for n in counts]
    return (f'<strong class="notice-heading{tone}">{title}</strong>'
            f'<span class="audit-intro">疑似异常记录，黄金 {counts[0]}、原油 {counts[1]}。</span>')


def _rolling(ratio, as_of):
    count = ratio.get("rolling_observation_count")
    known_count = type(count) is int and count >= 0
    end = _day(as_of)
    window = ratio.get("rolling_window")
    ready = window == "5y" and end is not None and known_count and count >= 252
    center = positive(ratio.get("rolling_center")) if ready else None
    rank = _number(ratio.get("historical_percentile")) if ready else None
    if rank is not None and not 0 <= rank <= 1:
        rank = None
    deviation = _number(ratio.get("deviation")) if ready else None
    if window == "5y" and end:
        coverage = f'{_date_html(months_before(end, 60))} 至 {_date_html(end)}'
        if known_count:
            coverage += f'，共 {count:,} 个共同交易日'
    else:
        coverage = '快照未提供可识别的五年窗口。'
    rank_html = f'<div class="rank-reading"><span>最新比值的历史分位</span><b id="rank-value">{_percent(rank, 2)}</b></div>'
    if rank is not None:
        rank_html += f'''<div class="percent-scale" aria-hidden="true" style="--rank:{rank:.8%}"><div class="track"><i class="mid-tick"></i><i class="rank-mark"></i></div><div class="scale-labels"><span>0%</span><span>50%</span><span>100%</span></div></div>'''
    stats = _row("5 年滚动中位数", f'<b id="median-value">{ratio_text(center) if center is not None else "未提供"}</b><small>桶 / 金衡盎司</small>')
    stats += _row("相对中位数偏离", f'<b id="deviation-value">{_percent(deviation, 2, signed=True)}</b>')
    if window == '5y' and known_count and count < 252:
        coverage += '。窗口内不足 252 个共同交易日，滚动统计不可用。'
    return center, coverage, rank_html, stats


def _attribution_window(months, window):
    count = window.get('count')
    hidden = '' if months == 12 else ' hidden'
    opening = f'<div data-factor-months="{months}"{hidden}>'
    if type(count) is not int or count < 0:
        return opening + '<p>当前快照未提供配对价格变化。</p></div>'
    rows = []
    for key, title in (("gold", "黄金收盘价"), ("oil", "原油收盘价")):
        item = _mapping(_mapping(window.get('factors')).get(key))
        r = _number(item.get('r'))
        if r is None or not -1 <= r <= 1:
            correlation = {'insufficient_samples': '不足 3 组', 'constant_target': '比值变化无方差',
                           'constant_factor': '价格变化无方差'}.get(item.get('r_reason'), '无法估计')
            scale = ''
        else:
            correlation = f'{r:+.3f}'
            scale = (f'<span class="correlation-track" aria-hidden="true">'
                     f'<i style="left:{50 + min(r, 0) * 50:.3f}%;width:{abs(r) * 50:.3f}%"></i></span>')
        contribution = _number(item.get('contribution'))
        change = '未提供' if contribution is None else f'{contribution:+.3f}'
        rows.append(f'<tr><th scope="row">{title}</th><td>{correlation}{scale}</td><td>{change}</td></tr>')
    total = _number(window.get('total'))
    period = ''
    if window.get('previous_date') and window.get('as_of'):
        period = f"{_date_html(window['previous_date'])} 至 {_date_html(window['as_of'])}"
    missing = {'no_observations': '没有配对观测', 'no_previous_observation': '缺少前一个配对日',
               'known_gap': '期间存在价格缺口', 'invalid_prices': '价格无效'}
    combined = missing.get(window.get('contribution_reason'), '未提供') if total is None else f'{total:+.3f} 对数百分点'
    coverage = ''
    if window.get('sample_start') and window.get('sample_end'):
        coverage = f"<br>{_date_html(window['sample_start'])} 至 {_date_html(window['sample_end'])}"
    return (opening + f'<p class="factor-scope">近 {months} 个日历月 · {count} 组配对变化{coverage}</p>'
            '<table class="factor-table"><caption class="sr-only">金油比变动影响因子</caption>'
            '<thead><tr><th scope="col">价格因子</th><th scope="col">区间相关系数 r</th>'
            '<th scope="col">末次贡献<br>（对数百分点）</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table><p class="factor-total">'
            f'{period} 金油比变动 <strong>{combined}</strong></p></div>')


def render_report(payload: Mapping | None) -> str:
    """Render the complete static worksheet. Interactive controls live outside data slots."""
    payload = _mapping(payload)
    ratio = _mapping(payload.get("ratio"))
    quality = _mapping(payload.get("data_quality"))
    cache = _mapping(quality.get("cache"))
    flags = _sequence(payload.get("risk_flags"))
    name, provenance, cached, stale, csv_origin = _origin(payload)
    as_of = ratio.get("as_of") or payload.get("as_of")
    observation = _row("数据来源", f'<strong>{name}</strong><br><small>{provenance}{"（已陈旧）" if stale else ""}</small>')
    observation += _row("最后配对日期", _date_html(as_of))
    v2 = _mapping(payload.get("overview"))
    overview, formal = _mapping(v2.get("overview")), _mapping(v2.get("formal"))
    evidence = _mapping(payload.get("evidence") or formal.get("evidence"))
    protocol = evidence.get("protocol") or formal.get("protocol")
    limits = "".join(f"<li>{_text(limit)}</li>" for limit in _sequence(payload.get("method_limitations")) if limit)
    center, window, rank, stats = _rolling(ratio, as_of)
    plot = plot_model(payload.get("series"), payload.get("series_break_dates"), as_of, center)
    windows = _mapping(_mapping(payload.get('attribution')).get('windows'))
    attribution = ''.join(_attribution_window(m, _mapping(windows.get(str(m)))) for m in (3, 6, 12))
    return f'''
    <section class="hero" aria-labelledby="title">
      <div class="hero-copy"><h1 id="title">黄金与原油的历史比值</h1><p>一金衡盎司黄金的价格，相当于多少桶原油？</p></div>
      <div class="equation" role="group" aria-label="同一交易日的黄金与原油收盘价及比值">
        <div class="latest"><span class="latest-label" id="ratio-heading">最新金油比</span>
          <strong id="latest-ratio" data-update="ratio" data-motion>{_latest_value(ratio.get('ratio'))}</strong><span class="latest-unit">桶原油 / 金衡盎司黄金</span></div>
        <span class="equals" aria-hidden="true">=</span><dl class="fraction">
          <div class="price-row"><dt>黄金收盘价</dt><dd><strong id="gold-close" data-update="gold">{_close(ratio.get('gold_close'))}</strong><small>美元 / 金衡盎司</small></dd></div>
          <div class="price-row"><dt>原油收盘价</dt><dd><strong id="oil-close" data-update="oil">{_close(ratio.get('oil_close'))}</strong><small>美元 / 桶</small></dd></div></dl>
      </div>
    </section>
    <section class="plate" aria-labelledby="plot-title"><div class="figure-layout">{render_plot(plot)}
      <aside class="source-rail" aria-labelledby="source-title"><h3 id="source-title">来源与口径</h3>
        <dl class="source-entries" data-update="observation">{observation}</dl>
        <dl class="source-entries" data-update="basis">{_basis(payload, quality, csv_origin)}</dl></aside></div>
      <details class="quality worksheet-details" id="quality-audit"><summary class="quality-summary">
        <span class="quality-reading" data-update="quality">{_quality_summary(quality, stale)}</span><span class="disclosure-action">质量审计</span></summary>
        <div class="audit-panel"><div data-update="audit">{_audit_table(quality) or '<p>快照未提供价格校验记录。</p>'}</div>
          <div class="audit-info"><h3>研究样本与缓存</h3><dl class="details-list" data-update="cache">{_cache_rows(payload, cache, cached, stale, csv_origin)}</dl>
            <dl class="details-list" data-update="method">{_audit_meta(payload, quality)}</dl><h3>数据质量与风险</h3>
            <div data-update="risks">{_risk_content(quality, flags, stale, cached, csv_origin)}</div></div></div>
      </details>
    </section>
    <section class="attribution" aria-labelledby="factor-title">
      <h2 id="factor-title">影响因子分析</h2>
      <p class="factor-equation factor-formula" aria-label="金油比的对数变化等于黄金的对数变化减去原油的对数变化">Δln(金油比) = Δln(黄金) − Δln(原油)</p>
      <div data-update="attribution">{attribution}</div>
      <p class="factor-note">相关系数 r 的范围为 −1 至 +1，衡量两项价格各自与金油比变化的同步程度。末次贡献按上式分解最近一对收盘价，油价上涨对应负贡献。</p>
    </section>
    <section class="history" aria-labelledby="history-title"><div class="section-head"><h2 id="history-title">近 5 年的历史位置</h2><p data-update="window">{window}</p></div>
      <div class="context-row"><div data-update="rank">{rank}</div><dl class="context-stats" data-update="rolling">{stats}</dl></div>
      <p class="history-foot">分位表示窗口内金油比不高于最新值的观测占比，偏离按最新比值除以中位数后减一计算。</p></section>
    <section class="research" aria-labelledby="research-title"><div class="research-copy">
      <div class="status-title"><h2 id="research-title">分期限研究证据</h2><span class="draft">v2 预注册草案</span></div>
      <p>研究样本 <span data-update="research-sample">{_study_sample(payload)}</span>。</p>
      <p>每段低分位状态只计首次触发，按研究期限分别检验。</p>
      <p>总体证据 <span data-update="verdict" data-motion>{_verdict(overview.get('overall_status') or formal.get('overall_status'))}</span></p></div>
      <div class="research-data"><div class="evidence-columns" aria-hidden="true"><span>研究期限</span><span>证据状态</span><span>样本外事件<br>实际 / 最低要求</span></div>
        <dl class="horizons" aria-label="各期限的证据状态与样本外独立事件数" data-update="horizons">{_horizon_rows(evidence, overview, formal)}</dl>
        <details class="methods worksheet-details" id="method-details"><summary class="method-summary">研究方法与限制</summary>
          <div class="method-panel"><h3>协议与冻结验收</h3><dl class="details-list" data-update="acceptance">{_row('v2 协议', _text(protocol))}{_acceptance_rows(formal)}</dl>
            <h3>当前因子</h3><div data-update="factors">{_factor_content(_mapping(payload.get('factor')))}</div>
            <h3>方法限制</h3><p>v2 组合证据按往返成本计算净收益。诊断回测按 T+1 收盘执行，另按配置计入换月成本。</p>
            <ul data-update="limits">{limits}</ul></div></details>
        <details class="methods worksheet-details" id="history-details"><summary class="method-summary">近期逐日比值（最多 252 个共同交易日）</summary>
          <div class="history-body" data-update="history">{_history_rows(plot['points'])}</div></details>
      </div></section>'''
