(() => {
  'use strict';
  const interval = Number(document.currentScript.dataset.interval);
  const main = document.getElementById('main');
  const controls = document.querySelector('.refresh-controls');
  const refresh = document.getElementById('refresh-button');
  const automatic = document.getElementById('auto-refresh');
  const statusArea = document.getElementById('status-area');
  const status = document.getElementById('refresh-status');
  const context = document.getElementById('refresh-context');
  const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
  const slots = [...main.querySelectorAll('[data-update]')];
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
    return main.querySelector('.worksheet-details[open]') || !document.getSelection()?.isCollapsed;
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

  function applyReport(text) {
    const incoming = document.createElement('template');
    incoming.innerHTML = text;
    const nextSlots = new Map([...incoming.content.querySelectorAll('[data-update]')]
      .map(node => [node.dataset.update, node]));
    if (!slots.length || slots.some(node => !nextSlots.has(node.dataset.update))) {
      throw new Error('数据格式有变，请重新打开工作台。');
    }
    const history = document.querySelector('[data-update="history"]');
    const months = new Map([...history.querySelectorAll('[data-month]')].map(el => [el.dataset.month, el.open]));
    for (const month of nextSlots.get('history').querySelectorAll('[data-month]')) {
      if (months.has(month.dataset.month)) month.open = months.get(month.dataset.month);
    }
    const focusedMonth = document.activeElement?.closest('[data-month]')?.dataset.month;
    const changes = [];
    for (const node of slots) {
      const next = nextSlots.get(node.dataset.update);
      if (!node.isEqualNode(next)) changes.push([node, next]);
    }
    const first = !ready();
    for (const [node, next] of changes) node.replaceChildren(...next.childNodes);
    if (focusedMonth && !history.contains(document.activeElement)) {
      const summary = history.querySelector(`[data-month="${CSS.escape(focusedMonth)}"] summary`)
        || document.querySelector('#history-details > summary');
      summary.focus({ preventScroll: true });
    }
    main.dataset.ready = 'true';
    context.hidden = true;
    if (!first) {
      for (const [node] of changes) if (node.hasAttribute('data-motion')) reveal(node);
    }
    if (first) return '数据已载入';
    // Retrieval metadata (including the timestamped snapshot hash) changes on each online check.
    const updated = changes.some(([node]) => !['basis', 'method'].includes(node.dataset.update));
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
    if (reading() && background) cancel();
    if (!controller && ready()) idle();
    schedule();
  }
  main.addEventListener('toggle', readingChanged, true);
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
