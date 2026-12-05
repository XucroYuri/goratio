"""Calendar windows and the progressively enhanced plot for the local worksheet."""

import calendar
import json
from collections.abc import Mapping
from datetime import date
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from itertools import groupby
from math import isfinite


WIDTH, HEIGHT = 1000, 200


def number(value):
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def positive(value):
    value = number(value)
    return value if value is not None and value > 0 else None


def ratio_text(value):
    return f"{value:.2f}" if 0.01 <= value < 1e7 else f"{value:.4g}"


def day(value):
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def months_before(end, months):
    year, month = divmod(end.year * 12 + end.month - 1 - months, 12)
    if year < 1:
        return date.min
    return date(year, month + 1, min(end.day, calendar.monthrange(year, month + 1)[1]))


def _records(series, break_dates, as_of):
    by_day = {}
    breaks = set()
    previous = None
    undated_gap = False
    for row in series if isinstance(series, (tuple, list)) else ():
        row = row if isinstance(row, Mapping) else {}
        current = day(row.get("date"))
        if current is None:
            undated_gap = True
            continue
        if as_of and current > as_of:
            continue
        if undated_gap and previous is not None:
            breaks.add(max(previous, current))
        previous, undated_gap = current, False
        value = positive(row.get("ratio"))
        if current in by_day and by_day[current] != value:
            value = None
        by_day[current] = value
    if by_day and isinstance(break_dates, (list, tuple)):
        first, last = min(by_day), max(by_day)
        for raw in break_dates:
            current = day(raw)
            if current and first < current < last:
                # A rejected record does not displace a surviving valid observation.
                by_day.setdefault(current, None)
    run = 0
    records = []
    for current, value in sorted(by_day.items()):
        if value is None or current in breaks:
            run += 1
        if value is not None:
            records.append((current, value, run))
    return records[-252:]


def _scale(values):
    """A shared linear axis, including representable subnormal and near-limit prices."""
    low, high = (Decimal(str(bound(values))) for bound in (min, max))
    if low == high:
        return [(HEIGHT / 2, ratio_text(float(low)))], lambda value: HEIGHT / 2
    raw = (high - low) / 4
    power = Decimal(10) ** raw.adjusted()
    step = next(n * power for n in (1, 2, Decimal('2.5'), 5, 10) if n * power >= raw)
    bottom = (low / step).to_integral_value(rounding=ROUND_FLOOR) * step
    top = (high / step).to_integral_value(rounding=ROUND_CEILING) * step

    def y(value):
        fraction = (top - Decimal(str(value))) / (top - bottom)
        return round(4 + (HEIGHT - 8) * float(fraction), 6)

    ticks = []
    for i in range(int((top - bottom) / step) + 1):
        tick = (bottom + step * i).normalize()
        label = format(tick, 'f') if tick.is_zero() or -3 <= tick.adjusted() < 7 else str(tick)
        ticks.append((y(tick), label))
    return ticks, y


def _window(points, start, end):
    first = next((i for i, point in enumerate(points) if point['date'] >= start.isoformat()), len(points))
    visible = points[first:]
    count = len(visible)
    coverage = '所选时间区间内没有配对观测。'
    summary = '没有可绘制的有效金油比观测。'
    if visible:
        head, tail = visible[0], visible[-1]
        coverage = f"实际观测 {head['date']} 至 {tail['date']}"
        if count == 1:
            summary = f"仅有一个有效观测日。{tail['date']}，金油比 {tail['display']}。"
        else:
            values = [float(p['value']) for p in visible]
            summary = (f"{count} 个有效观测日。首个观测值 {head['display']}（{head['date']}），"
                       f"末次观测值 {tail['display']}（{tail['date']}）。"
                       f"最小值 {ratio_text(min(values))}，最大值 {ratio_text(max(values))}。")
        summary += '日期间距按日历计算，各区间共用线性纵轴。'
        if head['run'] != tail['run']:
            summary += '折线在缺失或无效记录处断开。'
    span = (end - start).days
    # Axis month labels are thinned to fit the available width by the client.
    labels = []
    for n in range(1, 13):
        mark = months_before(end.replace(day=1), n - 1)
        if start < mark < end:
            labels.append([round(100 * (mark - start).days / span, 6), f'{mark.month}月'])
    return {'start': start.isoformat(), 'ordinal': start.toordinal(), 'days': span,
            'first': first, 'coverage': coverage, 'summary': summary, 'ticks': list(reversed(labels))}


def plot_model(series, break_dates, as_of, center):
    end = day(as_of)
    records = _records(series, break_dates, end)
    values = [value for _, value, _ in records]
    points, ticks, windows = [], [], {}
    reference = None
    if records:
        ticks, y = _scale(values + ([center] if center is not None else []))
        points = [{'date': d.isoformat(), 'ordinal': d.toordinal(), 'value': str(v),
                   'display': ratio_text(v), 'y': y(v), 'run': run} for d, v, run in records]
        reference = y(center) if center is not None else None
        end = end or records[-1][0]
    if end:
        windows = {str(m): _window(points, months_before(end, m), end) for m in (3, 6, 12)}
    return {'end': end.isoformat() if end else None, 'points': points, 'windows': windows,
            'ticks': ticks, 'reference': reference, 'width': WIDTH, 'height': HEIGHT}


def _x(point, window):
    return WIDTH * (point['ordinal'] - window['ordinal']) / window['days'] if window['days'] else WIDTH / 2


def _trace(points, window):
    lines = []
    for _, run in groupby(points, key=lambda p: p['run']):
        xy = [f"{_x(p, window):.6f},{p['y']}" for p in run]
        if len(xy) == 1:
            lines.append(f'<path class="chart-dot" d="M {xy[0]} h 0"/>')
        else:
            lines.append(f'<polyline class="chart-line" points="{" ".join(xy)}"/>')
    return ''.join(lines)


def _time(iso):
    return f'<time datetime="{iso}">{iso}</time>'


def _chart(model, window, points):
    # The JSON contains only validated dates, numbers and locally generated labels.
    data = json.dumps(model, ensure_ascii=False, allow_nan=False, separators=(',', ':')).replace('<', '\\u003c')
    chart = f'<script type="application/json" id="plot-data">{data}</script>'
    if not points:
        return chart + '<p class="chart-empty">没有可绘制的有效金油比观测。</p>'
    scale = ''.join(f'<span style="--y:{y / HEIGHT:.6%}">{label}</span>' for y, label in model['ticks'])
    grid = ''.join(f'<path d="M 0 {y} H {WIDTH}"/>' for y, _ in model['ticks'])
    y = model['reference']
    reference = f'<path class="chart-reference" d="M 0 {y} H {WIDTH}"/>' if y is not None else ''
    tail = points[-1]
    return chart + f'''
    <div class="chart-frame" role="img" aria-label="按日历日期绘制的金油比" aria-describedby="chart-summary">
      <div class="chart-scale">{scale}</div><div class="plot-area" id="plot-area">
        <svg id="plot-svg" viewBox="0 0 {WIDTH} {HEIGHT}" preserveAspectRatio="none" aria-hidden="true" focusable="false">
          <g class="chart-grid">{grid}</g>{reference}<g id="curves">{_trace(points, window)}</g>
        </svg><span id="cursor" style="--x:{_x(tail, window) / WIDTH:.6%};--y:{tail['y'] / HEIGHT:.6%}"><i></i></span>
      </div><div class="chart-dates" id="chart-dates">{_time(window['start'])}{_time(model['end'])}</div>
    </div><p class="chart-empty" hidden>此区间没有可用的配对观测。</p>'''


def _table_rows(points):
    return ''.join(f'<tr><th scope="row">{_time(p["date"])}</th><td>{p["value"]}</td></tr>' for p in reversed(points))


def render_plot(model):
    window = model['windows'].get('12', {})
    points = model['points'][window.get('first', 0):]
    tail = points[-1] if points else None
    count = len(points)
    center = '<span><i class="center-key"></i>截至末日的 5 年滚动中位数（静态水平线）</span>' if model['reference'] is not None else ''
    periods = ''.join(f'<label><input type="radio" name="period" value="{m}"{" checked" if m == 12 else ""}><span>近 {m} 月</span></label>' for m in (3, 6, 12))
    return f'''
    <div class="plot-column">
      <div class="plot-head"><h2 id="plot-title">金油比走势</h2>
        <div class="view-tabs" role="tablist" aria-label="逐日观测的展示方式" hidden>
          <button id="chart-tab" type="button" role="tab" aria-controls="chart-panel" aria-selected="true"><svg aria-hidden="true" viewBox="0 0 18 18"><path d="M2.5 2v13h13M4.7 11.1l3.4-3.7 2.4 1.8 4.7-5"/></svg>图表</button>
          <button id="table-tab" type="button" role="tab" aria-controls="table-panel" aria-selected="false" tabindex="-1"><svg aria-hidden="true" viewBox="0 0 18 18"><rect x="2.5" y="3" width="13" height="12" rx="1"/><path d="M3 7h12M3 11h12M7 7v8"/></svg>表格</button>
        </div></div>
      <div class="plot-tools"><fieldset class="periods" hidden><legend class="sr-only">按最近几个日历月筛选走势</legend>{periods}</fieldset>
        <span class="count-note" id="period-count" data-update="count">近 12 个日历月 · {count} 个观测日</span></div>
      <div id="chart-panel"><figure>
        <div class="legend"><span><i></i>日收盘比值</span><span data-update="legend">{center}</span><span class="units">桶 / 金衡盎司</span></div>
        <div id="plot"><div data-update="chart" data-motion>{_chart(model, window, points)}</div></div>
        <figcaption class="chart-data-line"><span class="readout" data-update="readout"><span>末次观测</span> {_time(tail['date']) + ' <b>' + tail['display'] + '</b>' if tail else '未提供'}</span>
          <span id="chart-help" hidden>点按图表或用 ← → 逐日查看</span></figcaption>
        <p class="sr-only" id="chart-summary" data-update="summary">{window.get('summary', '没有可绘制的有效金油比观测。')}</p>
      </figure></div>
      <div id="table-panel"><div class="table-region" id="table-scroll" role="region" tabindex="0" aria-label="逐日比值表，可上下滚动">
        <table class="data-table"><caption id="table-caption" data-update="caption">近 12 个日历月的逐日金油比，共 {count} 个观测日</caption>
          <thead><tr><th scope="col">观测日期</th><th scope="col">比值（桶 / 金衡盎司）</th></tr></thead>
          <tbody id="point-rows" data-update="points">{_table_rows(points) or '<tr><td colspan="2">此区间没有可用的配对观测。</td></tr>'}</tbody>
        </table></div><p class="table-note">最新日期在前，比值保留快照精度。</p></div>
      <p class="range-summary" id="coverage" data-update="coverage">{window.get('coverage', '没有配对观测。')}</p>
      <p class="range-summary">图区取最近最多 252 个共同交易日。</p><p class="sr-only" id="change-status" aria-live="polite" aria-atomic="true"></p>
    </div>'''
