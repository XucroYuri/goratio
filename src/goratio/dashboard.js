(() => {
  'use strict';
  const interval = Number(document.currentScript.dataset.interval);
  const main = document.getElementById('main');
  const byId = id => document.getElementById(id);
  const slots = interval ? [...document.querySelectorAll('[data-update]')] : [];
  // Compare incoming markup with its last server version, not with a user's active view.
  const originals = new Map(slots.map(node => [node.dataset.update, node.cloneNode(true)]));
  const storageKey = 'goratio/worksheet/1/' + location.pathname;
  let saved;
  try { saved = JSON.parse(sessionStorage.getItem(storageKey)); } catch { /* Files may deny storage. */ }
  if (!saved || typeof saved !== 'object') saved = {};
  const savedMap = key => saved[key] && typeof saved[key] === 'object' ? saved[key] : {};
  const dates = savedMap('dates');
  const offsets = savedMap('offsets');
  const disclosures = savedMap('disclosures');
  let months = [3, 6, 12].includes(saved.months) ? saved.months : 12;
  let view = saved.view === 'table' ? 'table' : 'chart';
  const tabs = [byId('chart-tab'), byId('table-tab')];
  const radios = [...main.querySelectorAll('input[name="period"]')];
  const slider = byId('plot');
  const table = byId('table-scroll');
  const readout = main.querySelector('[data-update="readout"]');
  let model, range, points, active;

  function persist() {
    try { sessionStorage.setItem(storageKey, JSON.stringify({ months, view, dates, offsets, disclosures })); }
    catch { /* In-memory choices still work in private or offline contexts. */ }
  }

  function saveOffset() {
    if (view === 'table' && !byId('table-panel').hidden && main.dataset.ready === 'true') {
      offsets[months] = table.scrollTop;
    }
  }

  function x(point) {
    return range.days ? model.width * (point.ordinal - range.ordinal) / range.days : model.width / 2;
  }

  function nearest(target, distance) {
    let best = 0;
    for (let i = 1; i < points.length; i++) {
      if (distance(points[i], target) < distance(points[best], target)) best = i;
    }
    return best;
  }

  function timeNode(date) {
    const time = document.createElement('time');
    time.dateTime = time.textContent = date;
    return time;
  }

  function selectPoint(index, remember = true) {
    if (!points.length) return;
    active = Math.min(Math.max(index, 0), points.length - 1);
    const point = points[active];
    if (remember) { dates[months] = point.date; persist(); }
    const value = document.createElement('b');
    value.id = 'point-ratio';
    value.textContent = point.display;
    const time = timeNode(point.date);
    time.id = 'point-date';
    readout.replaceChildren('选中观测 ', time, ' ', value);
    slider.setAttribute('aria-valuenow', String(active + 1));
    slider.setAttribute('aria-valuetext', `${point.date}，${point.value} 桶原油每金衡盎司黄金`);
    const cursor = byId('cursor');
    cursor.style.setProperty('--x', `${100 * x(point) / model.width}%`);
    cursor.style.setProperty('--y', `${100 * point.y / model.height}%`);
  }

  function drawDates() {
    const axis = byId('chart-dates');
    if (!axis || !range || !points.length || view !== 'chart') return;
    const width = axis.clientWidth;
    const padding = Math.max(90, parseFloat(getComputedStyle(axis).fontSize) * 8);
    let last = 0;
    const labels = [timeNode(range.start)];
    for (const [percent, label] of range.ticks) {
      const px = percent * width / 100;
      if (px - last < padding || width - px < padding) continue;
      const tick = document.createElement('span');
      tick.textContent = label;
      tick.style.setProperty('--x', `${percent}%`);
      labels.push(tick);
      last = px;
    }
    axis.replaceChildren(...labels, timeNode(model.end));
  }

  function drawTrace() {
    slider.closest('figure').querySelector('.legend').hidden = !points.length;
    const frame = slider.querySelector('.chart-frame');
    const empty = slider.querySelector('.chart-empty');
    if (frame) frame.hidden = !points.length;
    empty.hidden = Boolean(points.length);
    readout.hidden = byId('chart-help').hidden = !points.length;
    if (!points.length) {
      if (document.activeElement === slider) slider.tabIndex = -1;
      else slider.removeAttribute('tabindex');
      for (const name of ['role', 'aria-valuemin', 'aria-valuemax', 'aria-valuenow', 'aria-valuetext', 'aria-label', 'aria-describedby']) slider.removeAttribute(name);
      return;
    }
    slider.tabIndex = 0;
    slider.setAttribute('role', 'slider');
    slider.setAttribute('aria-label', '选择逐日金油比观测');
    slider.setAttribute('aria-describedby', 'chart-help chart-summary');
    slider.setAttribute('aria-valuemin', '1');
    slider.setAttribute('aria-valuemax', points.length);
    const runs = [];
    for (const [i, point] of points.entries()) {
      if (!i || point.run !== points[i - 1].run) runs.push([]);
      runs.at(-1).push(`${x(point).toFixed(6)},${point.y}`);
    }
    const svg = byId('plot-svg');
    const curves = runs.map(run => {
      const dot = run.length === 1;
      const node = document.createElementNS(svg.namespaceURI, dot ? 'path' : 'polyline');
      node.setAttribute('class', dot ? 'chart-dot' : 'chart-line');
      node.setAttribute(dot ? 'd' : 'points', dot ? `M ${run[0]} h 0` : run.join(' '));
      return node;
    });
    byId('curves').replaceChildren(...curves);
    const target = Date.parse(dates[months]);
    const index = Number.isFinite(target) ? nearest(target, (p, t) => Math.abs(Date.parse(p.date) - t)) : points.length - 1;
    selectPoint(index, Number.isFinite(target));
  }

  function drawTable() {
    const rows = document.createDocumentFragment();
    for (let i = points.length - 1; i >= 0; i--) {
      const row = document.createElement('tr');
      const date = document.createElement('th');
      date.scope = 'row';
      date.append(timeNode(points[i].date));
      const cell = document.createElement('td');
      cell.textContent = points[i].value;
      row.append(date, cell);
      rows.append(row);
    }
    if (!points.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 2;
      cell.textContent = '此区间没有可用的配对观测。';
      row.append(cell);
      rows.append(row);
    }
    byId('point-rows').replaceChildren(rows);
    byId('table-caption').textContent = `近 ${months} 个日历月的逐日金油比，共 ${points.length} 个观测日`;
  }

  function showView() {
    const available = model.windows[12]?.first < model.points.length;
    if (!available && document.activeElement?.closest('.view-tabs, .periods, #table-panel')) {
      // The last sample disappeared. Keep keyboard navigation at the chart's empty message.
      byId('chart-panel').hidden = false;
      slider.tabIndex = -1;
      slider.focus({ preventScroll: true });
    }
    main.querySelector('.view-tabs').hidden = !available;
    main.querySelector('.periods').hidden = !available;
    for (const [i, tab] of tabs.entries()) {
      const selected = view === ['chart', 'table'][i];
      tab.setAttribute('aria-selected', String(selected));
      tab.tabIndex = selected ? 0 : -1;
      const panel = byId(tab.getAttribute('aria-controls'));
      panel.hidden = available ? !selected : i === 1;
      if (available) {
        panel.setAttribute('role', 'tabpanel');
        panel.setAttribute('aria-labelledby', tab.id);
      } else {
        panel.removeAttribute('role');
        panel.removeAttribute('aria-labelledby');
      }
    }
    if (view === 'table') table.scrollTop = Number(offsets[months]) || 0;
    else drawDates();
  }

  function showFactorWindow() {
    for (const section of main.querySelectorAll('[data-factor-months]')) {
      section.hidden = Number(section.dataset.factorMonths) !== months;
    }
  }

  function filter() {
    showFactorWindow();
    range = model.windows[months];
    points = range ? model.points.slice(range.first) : [];
    radios.forEach(r => { r.checked = Number(r.value) === months; });
    byId('period-count').textContent = `${points.length} 个观测日`;
    byId('coverage').textContent = range?.coverage || '没有配对观测。';
    byId('chart-summary').textContent = range?.summary || '没有可绘制的有效金油比观测。';
    drawTrace();
    drawTable();
    showView();
  }

  function parsePlot(root) {
    const next = JSON.parse(root.querySelector('#plot-data')?.textContent || 'null');
    if (!next || !Array.isArray(next.points) || !next.windows ||
        (next.points.length && ![3, 6, 12].every(m => Array.isArray(next.windows[m]?.ticks)))) {
      throw new Error('图表数据格式有变，请重新打开工作台。');
    }
    const required = ['.chart-empty'];
    if (next.windows[12]?.first < next.points.length) required.push('.chart-frame', '#plot-svg', '#curves', '#cursor', '#chart-dates');
    if (required.some(selector => !root.querySelector(selector))) throw new Error('走势图不完整，请重新读取。');
    return next;
  }

  function announce() {
    byId('change-status').textContent = `近 ${months} 个日历月，${points.length} 个观测日，${view === 'chart' ? '图表' : '表格'}视图。`;
    persist();
  }
  for (const [i, tab] of tabs.entries()) {
    tab.addEventListener('click', () => {
      saveOffset();
      view = i === 0 ? 'chart' : 'table';
      showView(); announce();
    });
    tab.addEventListener('keydown', event => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      const j = { ArrowLeft: 1 - i, ArrowRight: 1 - i, Home: 0, End: 1 }[event.key];
      if (j === undefined) return;
      event.preventDefault();
      tabs[j].focus(); tabs[j].click();
    });
  }
  for (const radio of radios) radio.addEventListener('change', () => {
    saveOffset(); months = Number(radio.value); filter(); announce();
  });
  slider.addEventListener('keydown', event => {
    if (!points.length || event.altKey || event.ctrlKey || event.metaKey) return;
    const index = { ArrowRight: active + 1, ArrowUp: active + 1, ArrowLeft: active - 1, ArrowDown: active - 1,
      Home: 0, End: points.length - 1, PageUp: active + 10, PageDown: active - 10 }[event.key];
    if (index === undefined) return;
    event.preventDefault(); selectPoint(index);
  });
  slider.addEventListener('click', event => {
    if (!points.length) return;
    const bounds = byId('plot-svg').getBoundingClientRect();
    // Use the drawing surface inside the axis border. A synthesized tap can round by one pixel.
    const localX = event.clientX - bounds.left;
    if (localX <= 1) selectPoint(0);
    else if (localX >= bounds.width - 1) selectPoint(points.length - 1);
    else selectPoint(nearest(model.width * localX / bounds.width, (p, t) => Math.abs(x(p) - t)));
  });
  const disclosureKey = el => el.dataset.month || el.id;
  function restoreDisclosures(root) {
    for (const el of root.querySelectorAll('details')) {
      const state = disclosures[disclosureKey(el)];
      if (typeof state === 'boolean') el.open = state;
    }
  }
  restoreDisclosures(main);
  main.addEventListener('toggle', event => {
    if (event.target.tagName !== 'DETAILS') return;
    disclosures[disclosureKey(event.target)] = event.target.open;
    persist();
  }, true);
  window.addEventListener('pagehide', () => { saveOffset(); persist(); });
  if ('ResizeObserver' in window) new ResizeObserver(drawDates).observe(slider);
  else window.addEventListener('resize', drawDates);
  model = parsePlot(main);
  filter();
  if (!interval) return;

  const controls = document.querySelector('.refresh-controls');
  const refresh = byId('refresh-button');
  const automatic = byId('auto-refresh');
  const statusArea = byId('status-area');
  const status = byId('refresh-status');
  const context = byId('refresh-context');
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  let pointerDown = false;
  let scrolling = false;
  let scrollTimer;
  let resumeRead;
  let controller = null;
  let background = false;
  let timer;
  let etag;
  let enabled = true;
  let lastError = '';

  function ready() {
    return main.dataset.ready === 'true';
  }

  function reading() {
    return interacting() || (ready() && (main.querySelector('.worksheet-details[open]') ||
      document.activeElement?.closest('#plot, #table-scroll, .view-tabs, .periods')));
  }

  function interacting() {
    return pointerDown || scrolling || !document.getSelection()?.isCollapsed;
  }

  function show(state, text) {
    statusArea.dataset.state = state;
    if (status.textContent !== text) status.textContent = text;
  }

  function idle(message = '') {
    if (lastError) {
      show('error', lastError);
    } else if (!enabled || reading()) {
      const reason = enabled ? '阅读期间已暂缓自动刷新' : '已暂停自动刷新';
      show('paused', message ? `${message} · ${reason}` : reason);
    } else {
      show('idle', message || `每 ${interval / 1000} 秒检查更新`);
    }
  }

  function schedule() {
    clearTimeout(timer);
    if (enabled && !document.hidden && !reading() && !controller) {
      timer = setTimeout(() => update(true), interval);
    }
  }

  function reveal(element) {
    if (reducedMotion.matches || !element.animate) return;
    const style = getComputedStyle(element);
    const duration = parseFloat(style.getPropertyValue('--motion-reveal'));
    if (!duration) return;
    for (const animation of element.getAnimations()) animation.cancel();
    element.animate([{ opacity: 0.72 }, { opacity: 1 }], {
      duration, easing: style.getPropertyValue('--motion-ease').trim() || 'ease-out',
    });
  }

  function updateHistory(node, next) {
    const existing = new Map([...node.querySelectorAll('[data-month]')].map(el => [el.dataset.month, el]));
    const incoming = [...next.querySelectorAll('[data-month]')];
    if (!incoming.length || !existing.size) {
      if (node.contains(document.activeElement)) byId('history-details').querySelector('summary').focus({ preventScroll: true });
      node.replaceChildren(...next.childNodes);
      restoreDisclosures(node);
      return;
    }
    // Merge by calendar month. A surviving summary never detaches or loses focus.
    let following = null;
    for (const month of incoming.reverse()) {
      const key = month.dataset.month;
      const current = existing.get(key);
      if (current) {
        const oldTable = current.querySelector('table');
        const newTable = month.querySelector('table');
        if (!oldTable.isEqualNode(newTable)) oldTable.replaceWith(newTable);
        existing.delete(key);
        following = current;
      } else {
        if (typeof disclosures[key] === 'boolean') month.open = disclosures[key];
        node.insertBefore(month, following);
        following = month;
      }
    }
    for (const month of existing.values()) {
      if (month.contains(document.activeElement)) byId('history-details').querySelector('summary').focus({ preventScroll: true });
      month.remove();
    }
  }

  function applyReport(text) {
    const incoming = document.createElement('template');
    incoming.innerHTML = text;
    const nextSlots = new Map([...incoming.content.querySelectorAll('[data-update]')]
      .map(node => [node.dataset.update, node]));
    if (slots.some(node => !nextSlots.has(node.dataset.update))) throw new Error('数据格式有变，请重新打开工作台。');
    const changes = slots.filter(node => !originals.get(node.dataset.update).isEqualNode(nextSlots.get(node.dataset.update)));
    const plotChanged = changes.some(node => node.dataset.update === 'chart');
    const first = !ready();
    const nextModel = plotChanged ? parsePlot(nextSlots.get('chart')) : model;
    if (plotChanged) saveOffset();
    for (const node of changes) {
      const key = node.dataset.update;
      const next = nextSlots.get(key);
      originals.set(key, next.cloneNode(true));
      if (key === 'history') updateHistory(node, next);
      else node.replaceChildren(...next.childNodes);
    }
    main.dataset.ready = 'true';
    if (plotChanged) {
      model = nextModel;
      filter();
    } else if (changes.some(node => node.dataset.update === 'attribution')) {
      showFactorWindow();
    }
    context.hidden = true;
    if (!first) {
      for (const node of changes) if (node.hasAttribute('data-motion')) reveal(node);
    }
    if (first) return '数据已载入';
    // Retrieval metadata (including the timestamped snapshot hash) changes on each online check.
    const updated = changes.some(node => !['cache', 'method'].includes(node.dataset.update));
    return updated ? '研究数据已更新' : '数据无变化';
  }

  function cancel() {
    if (!controller) return;
    controller.abort();
    controller = null;
    refresh.textContent = ready() ? '立即刷新' : '重新读取';
    main.removeAttribute('aria-busy');
    idle('已取消本次读取');
    schedule();
  }

  async function update(isBackground) {
    if (controller || (isBackground && (!enabled || document.hidden || reading()))) return;
    clearTimeout(timer);
    const active = new AbortController();
    controller = active;
    background = isBackground;
    refresh.textContent = '取消读取';
    main.setAttribute('aria-busy', 'true');
    // An unchanged automatic check is silent. Only announce explicit work or meaningful results.
    if (!ready() || !isBackground) show('loading', ready() ? '正在检查更新…' : '正在读取研究数据…');
    try {
      const response = await fetch('/report', {
        cache: 'no-store', signal: active.signal,
        headers: etag ? { 'If-None-Match': etag } : {},
      });
      let message = '数据无变化';
      if (response.status !== 304) {
        if (!response.ok) {
          const reason = await response.json().catch(() => ({}));
          throw new Error(reason.error || '工作台服务暂时无法读取数据。');
        }
        const text = await response.text();
        if (controller !== active) return;
        if (interacting()) {
          // Keep a selected passage or an in-progress gesture intact, including during a manual read.
          show('paused', '数据已读取，结束当前操作后更新');
          await new Promise(resolve => {
            resumeRead = resolve;
            active.signal.addEventListener('abort', resolve, { once: true });
          });
          resumeRead = null;
          if (controller !== active) return;
        }
        message = applyReport(text);
        etag = response.headers.get('ETag');
      }
      if (controller !== active) return;
      const recovered = Boolean(lastError);
      lastError = '';
      if (!isBackground || recovered || message !== '数据无变化' || !ready()) {
        idle(recovered ? '已恢复读取' : message);
      } else if (statusArea.dataset.state === 'loading') {
        idle();
      }
    } catch (error) {
      if (controller !== active) return;
      const detail = error instanceof TypeError ? '请确认本地工作台仍在运行。' : error.message;
      lastError = `${ready() ? '更新失败，已保留上次数据。' : '暂时无法读取数据。'}${detail}`;
      show('error', lastError);
    } finally {
      if (controller === active) {
        controller = null;
        main.removeAttribute('aria-busy');
        refresh.textContent = lastError || !ready() ? '重新读取' : '立即刷新';
        schedule();
      }
    }
  }

  refresh.addEventListener('click', () => controller ? cancel() : update(false));
  automatic.addEventListener('click', () => {
    enabled = !enabled;
    automatic.setAttribute('aria-pressed', String(enabled));
    if (!enabled && background) cancel();
    if (!controller) idle();
    schedule();
    if (enabled && !ready() && !document.hidden && !reading()) update(true);
  });
  function readingChanged() {
    if (resumeRead && !interacting()) resumeRead();
    if (reading() && background) cancel();
    if (!controller && ready()) idle();
    schedule();
  }
  main.addEventListener('toggle', readingChanged, true);
  main.addEventListener('focusin', readingChanged);
  main.addEventListener('focusout', () => queueMicrotask(readingChanged));
  main.addEventListener('pointerdown', () => { pointerDown = true; readingChanged(); });
  function releasePointer() {
    if (pointerDown) { pointerDown = false; readingChanged(); }
  }
  window.addEventListener('pointerup', releasePointer, true);
  window.addEventListener('pointercancel', releasePointer, true);
  window.addEventListener('blur', releasePointer);
  table.addEventListener('scroll', () => {
    scrolling = true;
    readingChanged();
    clearTimeout(scrollTimer);
    scrollTimer = setTimeout(() => { scrolling = false; readingChanged(); }, 200);
  });
  document.addEventListener('selectionchange', readingChanged);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && background) cancel();
    schedule();
    if (!document.hidden && enabled && !ready()) update(true);
  });
  reducedMotion.addEventListener('change', () => {
    if (reducedMotion.matches) {
      for (const node of slots) for (const animation of node.getAnimations()) animation.cancel();
    }
  });
  controls.hidden = false;
  statusArea.hidden = false;
  if (ready() || document.hidden) { idle(); schedule(); }
  else update(true);
})();
