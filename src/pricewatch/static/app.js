document.querySelectorAll('form[data-confirm]').forEach(form => {
  form.addEventListener('submit', event => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  });
});
document.querySelectorAll('.card-time-picker').forEach(picker => {
  const hour = picker.querySelector('select[name="check_hour"]');
  const minute = picker.querySelector('select[name="check_minute"]');
  function restoreSavedTime() {
    const saved = picker.dataset.savedTime || '';
    hour.value = saved ? saved.slice(0, 2) : '';
    minute.value = saved ? saved.slice(3, 5) : '';
  }
  document.addEventListener('click', event => {
    if (picker.open && !picker.contains(event.target)) {
      restoreSavedTime();
      picker.open = false;
    }
  });
  picker.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      picker.open = false;
      picker.querySelector('summary').focus();
    }
  });
  picker.addEventListener('toggle', () => {
    if (!picker.open) restoreSavedTime();
  });
  picker.querySelector('[data-cancel-time]').addEventListener('click', () => {
    restoreSavedTime();
    picker.open = false;
  });
});
const productGrid = document.querySelector('.product-grid');
if (productGrid) {
  let choice = 'cards';
  try {
    if (localStorage.getItem('pricewatch-view') === 'list') choice = 'list';
  } catch { /* Storage is optional. */ }
  function setView(view) {
    productGrid.dataset.view = view;
    document.querySelectorAll('[data-view-choice]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.viewChoice === view));
    });
    try { localStorage.setItem('pricewatch-view', view); } catch { /* Session only. */ }
  }
  document.querySelectorAll('[data-view-choice]').forEach(button => {
    button.addEventListener('click', () => setView(button.dataset.viewChoice));
  });
  setView(choice);
  const cards = [...document.querySelectorAll('.product-card[data-product-id]')];
  const cardById = new Map(cards.map(card => [card.dataset.productId, card]));
  const filters = document.querySelectorAll('[data-filter]');
  const search = document.querySelector('.search input');
  const warning = document.querySelector('#sync-warning');
  const index = new Map(cards.map(card => [
    card, [card.dataset.sku, ...Array.from(card.querySelectorAll('.site, h3, dt, dd'),
      node => node.textContent)].join(' ').toLowerCase()
  ]));
  let selected = 'all';
  function applyFilters() {
    const terms = search.value.trim().toLowerCase().split(/\s+/);
    filters.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.filter === selected)));
    for (const card of cards) {
      const matches = selected === 'all' || card.dataset.status === selected ||
        (selected === 'issues' && card.dataset.issue === 'true');
      card.hidden = !matches || !terms.every(term => index.get(card).includes(term));
    }
    document.getElementById('no-matches').hidden = cards.some(card => !card.hidden);
  }
  filters.forEach(button => button.addEventListener('click', () => {
    selected = button.dataset.filter;
    applyFilters();
  }));
  search.addEventListener('input', applyFilters);
  document.querySelector('[data-reset]').addEventListener('click', () => {
    search.value = '';
    selected = 'all';
    applyFilters();
    search.focus();
  });
  function drawTrend(figure, prices) {
    figure.hidden = !prices.length;
    const svg = figure.querySelector('svg');
    const label = figure.querySelector('figcaption');
    svg.style.display = prices.length < 2 ? 'none' : '';
    label.textContent = prices.length < 2 ? '仅有一次报价' : `最近 ${prices.length} 次报价`;
    if (prices.length < 2) return;
    const min = Math.min(...prices);
    const range = Math.max(...prices) - min;
    const y = price => range ? 54 - (price - min) * 48 / range : 30;
    const points = prices.map((price, i) => `${4 + i * 192 / (prices.length - 1)},${y(price)}`).join(' ');
    svg.querySelector('polyline').setAttribute('points', points);
    svg.querySelector('polygon').setAttribute('points', `4,60 ${points} 196,60`);
    svg.querySelector('circle').setAttribute('cy', y(prices.at(-1)));
  }
  for (const figure of productGrid.querySelectorAll('.trend')) {
    drawTrend(figure, JSON.parse(figure.dataset.trend));
  }
  applyFilters();
  function updateStatus(card, state) {
    if (!state.status) return;
    const paused = state.status === 'paused';
    const review = state.status === 'needs_attention';
    card.dataset.status = state.status;
    card.dataset.issue = String(state.has_issue);
    card.querySelector('.badge').textContent = review ? '配置待确认' :
      paused ? '已暂停' : state.has_issue ? '检查异常' : '监控中';
    card.querySelector('.quote-label').textContent = state.has_issue ? '上次可信报价' : '最近报价';
    card.querySelector('.review-link').hidden = !review;
    card.querySelector('.failure-link').hidden = review || !state.has_issue;
    const toggle = card.querySelector('.auto-switch');
    toggle.disabled = review;
    toggle.setAttribute('aria-checked', String(state.status === 'active'));
    toggle.title = review ? '请先核对配置' : paused ? '开启自动检查' : '关闭自动检查';
    drawTrend(card.querySelector('.trend'), state.trend);
  }
  let pollTimer;
  let pollInFlight = false;
  let statusGeneration = 0;
  function setChecking(card, checking) {
    const button = card.querySelector('.manual-refresh');
    button.disabled = checking;
    button.classList.toggle('is-checking', checking);
    button.setAttribute('aria-busy', String(checking));
  }
  function showCheckStatus(card, message, kind) {
    const status = card.querySelector('.card-check-status');
    status.textContent = message;
    status.dataset.kind = kind;
  }
  function updateCard(card, state) {
    const oldRunId = card.dataset.runId || '';
    const newRunId = state.run_id == null ? '' : String(state.run_id);
    if (card.dataset.awaitingRun === 'true' && !state.pending && newRunId === oldRunId) {
      if (card.dataset.requestAccepted === 'true') {
        card.dataset.awaitingRun = '';
        card.dataset.requestAccepted = '';
        setChecking(card, false);
        showCheckStatus(card, '检查未完成，请查看状态页', 'failed');
      } else if (card.dataset.requestAccepted === 'unknown') {
        card.dataset.awaitingRun = '';
        card.dataset.requestAccepted = '';
        setChecking(card, false);
        showCheckStatus(card, '未能确认检查已提交，请重试', 'failed');
      }
      return;
    }
    if (!state.pending) {
      card.dataset.awaitingRun = '';
      card.dataset.requestAccepted = '';
    }
    card.dataset.runId = newRunId;
    updateStatus(card, state);
    setChecking(card, state.pending);
    showCheckStatus(card, state.status_text, state.status_kind);
    card.querySelector('.price').textContent = state.price;
    card.querySelector('.card-lowest').textContent = state.lowest;
    const change = card.querySelector('.price-change');
    change.textContent = state.price_change_text;
    change.dataset.kind = state.price_change_kind;
  }
  function schedulePoll(delay) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(() => { void pollStatus(); }, delay);
  }
  async function pollStatus() {
    if (document.visibilityState === 'hidden') {
      schedulePoll(30000);
      return;
    }
    if (pollInFlight) {
      schedulePoll(1000);
      return;
    }
    pollInFlight = true;
    const generationAtStart = statusGeneration;
    try {
      const response = await fetch('/check-status', {
        credentials: 'same-origin', cache: 'no-store', headers: {Accept: 'application/json'}
      });
      if (!response.ok) throw new Error('status unavailable');
      const result = await response.json();
      if (generationAtStart !== statusGeneration) {
        schedulePoll(0);
        return;
      }
      warning.hidden = true;
      const ids = Object.keys(result.products);
      if (ids.length !== cards.length || ids.some(id => !cardById.has(id))) {
        warning.textContent = '监控商品已变动，请刷新页面查看最新列表。';
        warning.hidden = false;
        return;
      }
      for (const [id, state] of Object.entries(result.products)) {
        const card = cardById.get(id);
        if (card) updateCard(card, state);
      }
      applyFilters();
      document.querySelector('#paused-count').textContent =
        cards.filter(card => card.dataset.status === 'paused').length;
      if (result.summary) {
        document.querySelector('#monitoring-count').textContent = result.summary.monitoring_count;
        const abnormal = document.querySelector('#abnormal-count');
        abnormal.textContent = result.summary.abnormal_count;
        abnormal.dataset.hasIssues = String(result.summary.abnormal_count > 0);
        document.querySelector('#next-check-time').textContent = result.summary.next_check_time;
      }
      schedulePoll(cards.some(card => card.querySelector('.manual-refresh').disabled) ? 2000 : 30000);
    } catch (_) {
      warning.textContent = '暂时无法同步，当前显示上次结果。稍后会自动重试。';
      warning.hidden = false;
      cards.filter(card => card.dataset.awaitingRun === 'true').forEach(card => {
        showCheckStatus(card, '状态暂不可用，正在重试…', 'running');
      });
      schedulePoll(15000);
    } finally {
      pollInFlight = false;
    }
  }
  cards.forEach(card => {
    const form = card.querySelector('form[data-manual-check]');
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (form.querySelector('.manual-refresh').disabled) return;
      statusGeneration += 1;
      card.dataset.awaitingRun = 'true';
      card.dataset.requestAccepted = '';
      setChecking(card, true);
      showCheckStatus(card, '正在检查…', 'running');
      try {
        const response = await fetch(form.action, {
          method: 'POST', credentials: 'same-origin',
          headers: {Accept: 'application/json'}, body: new FormData(form)
        });
        if (response.status !== 202 || !(await response.json()).pending) {
          throw new Error('check was not accepted');
        }
        card.dataset.requestAccepted = 'true';
        statusGeneration += 1;
        schedulePoll(0);
      } catch (_) {
        card.dataset.requestAccepted = 'unknown';
        statusGeneration += 1;
        showCheckStatus(card, '正在确认检查状态…', 'running');
        schedulePoll(0);
      }
    });
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') schedulePoll(0);
  });
  schedulePoll(0);
}
const backupForm = document.getElementById('backup-form');
if (backupForm) {
  backupForm.addEventListener('submit', async event => {
    event.preventDefault();
    const result = document.getElementById('backup-result');
    const button = backupForm.querySelector('button');
    if (button.disabled) return;
    button.disabled = true;
    result.textContent = '正在创建备份…';
    try {
      const response = await fetch(backupForm.action, {
        method: 'POST', credentials: 'same-origin', body: new FormData(backupForm)
      });
      if (!response.ok) throw new Error('备份失败');
      const backup = await response.json();
      const link = document.createElement('a');
      link.href = backup.download_url;
      link.textContent = '备份完成 · 点击下载';
      link.className = 'link';
      result.replaceChildren(link);
      document.getElementById('no-backups')?.remove();
      const list = document.querySelector('.backup-list');
      const row = document.querySelector('#backup-row').content.cloneNode(true);
      row.querySelector('time').textContent = backup.created_at;
      row.querySelector('a').href = backup.download_url;
      row.querySelector('a').setAttribute('aria-label', '下载 ' + backup.created_at + ' 的备份');
      list.prepend(row);
      if (list.childElementCount > 10) list.lastElementChild.remove();
      list.scrollTop = 0;
    } catch (_) {
      result.textContent = '备份失败，请稍后再试';
    } finally {
      button.disabled = false;
    }
  });
}

// Keep the current page and any unsaved edits when switching appearance.
const themes = document.querySelector('.theme-picker');
themes?.addEventListener('submit', async event => {
  event.preventDefault();
  if (themes.getAttribute('aria-busy') === 'true') return;
  const button = event.submitter;
  const data = new FormData(themes, button);
  themes.setAttribute('aria-busy', 'true');
  try {
    const response = await fetch(themes.action, {
      method: 'POST', body: data, headers: {Accept: 'application/json'}
    });
    if (!response.ok || (await response.json()).theme !== button.value) throw new Error();
    themes.submitError?.remove();
    document.documentElement.dataset.theme = button.value;
    themes.querySelectorAll('button').forEach(item => {
      item.setAttribute('aria-pressed', String(item === button));
    });
  } catch {
    themes.submitError ??= document.createElement('p');
    themes.submitError.className = 'error';
    themes.submitError.role = 'alert';
    themes.submitError.textContent = '外观保存失败，请刷新后重试。';
    document.querySelector('main').prepend(themes.submitError);
  } finally {
    themes.removeAttribute('aria-busy');
  }
});

document.querySelectorAll('form[data-loading]').forEach(form => {
  form.addEventListener('submit', event => {
    if (form.hasAttribute('aria-busy')) {
      event.preventDefault();
      return;
    }
    form.setAttribute('aria-busy', 'true');
    const submitter = event.submitter || [...form.elements].find(el => el.type === 'submit');
    if (!submitter) return;
    const button = submitter.querySelector('span') || submitter;
    form.loadingLabel = button;
    button.dataset.original = button.textContent;
    button.textContent = submitter.dataset.loading || form.dataset.loading;
  });
});
window.addEventListener('pageshow', () => {
  document.querySelectorAll('form[data-loading][aria-busy]').forEach(form => {
    form.removeAttribute('aria-busy');
    const button = form.loadingLabel;
    if (!button) return;
    button.textContent = button.dataset.original;
    delete button.dataset.original;
  });
});

const checking = document.querySelector('[data-checking]');
if (checking) {
  const dirty = () => { checking.dataset.edited = 'true'; };
  document.querySelectorAll('.detail-grid form').forEach(form => form.addEventListener('input', dirty));
  async function waitForCheck() {
    try {
      const response = await fetch('/check-status', {cache: 'no-store'});
      const state = (await response.json()).products[checking.dataset.checking];
      if (state.pending) {
        setTimeout(waitForCheck, 2000);
      } else if (checking.dataset.edited) {
        checking.textContent = '检查已结束。请保存当前修改或刷新页面查看结果。';
      } else {
        location.reload();
      }
    } catch {
      checking.textContent = '暂时无法读取检查结果，请刷新页面或查看运行状态。';
    }
  }
  setTimeout(waitForCheck, 2000);
}

// Guest appearance is local to this browser. Logged-in pages use the account setting.
const guestTheme = document.querySelector('.guest-theme');
if (guestTheme) {
  const choices = [...guestTheme.querySelectorAll('button')];
  function setAppearance(theme) {
    document.documentElement.dataset.theme = theme;
    for (const button of choices) button.setAttribute('aria-pressed', String(button.value === theme));
  }
  let saved;
  try { saved = localStorage.getItem('pricewatch-guest-theme'); } catch { /* optional */ }
  setAppearance(choices.some(button => button.value === saved) ? saved : 'system');
  guestTheme.hidden = false;
  for (const button of choices) button.addEventListener('click', () => {
    setAppearance(button.value);
    try { localStorage.setItem('pricewatch-guest-theme', button.value); } catch { /* optional */ }
  });
}

document.querySelectorAll('.reveal').forEach(button => {
  const field = document.getElementById(button.getAttribute('aria-controls'));
  function show(visible) {
    field.type = visible ? 'text' : 'password';
    button.classList.toggle('shown', visible);
    button.querySelector('.sr-only').textContent = (visible ? '隐藏' : '显示') + button.dataset.field;
  }
  button.hidden = false;
  button.addEventListener('click', () => show(field.type === 'password'));
  field.form.addEventListener('submit', () => show(false));
  window.addEventListener('pagehide', () => show(false));
});

const confirmation = document.querySelector('[name=confirm_password]');
if (confirmation) {
  const first = confirmation.form.elements.namedItem('password');
  const validate = () => confirmation.setCustomValidity(
    confirmation.value && first.value !== confirmation.value ? '两次密码不一致，请重新输入。' : ''
  );
  [first, confirmation].forEach(input => input.addEventListener('input', validate));
}

document.querySelectorAll('.option-row select').forEach(select => {
  const hint = select.nextElementSibling;
  const showChoice = () => {
    hint.textContent = select.value;
    hint.hidden = !select.value || select.value.length < 30;
  };
  select.addEventListener('change', showChoice);
  select.form.addEventListener('reset', () => requestAnimationFrame(() => {
    select.selectedIndex = 0;
    showChoice();
  }));
  showChoice();
});

// The range also exposes the selected observation to keyboard and touch users.
const scrubber = document.querySelector('.chart-stage input');
if (scrubber) {
  const chart = scrubber.closest('.detail-trend');
  const points = chart.querySelectorAll('.chart-point');
  let selected;
  function inspectQuote() {
    selected?.classList.remove('current');
    selected = points[scrubber.valueAsNumber];
    selected.classList.add('current');
    const {date, price} = selected.dataset;
    chart.querySelector('[data-chart-date]').textContent = date;
    chart.querySelector('[data-chart-price]').textContent = price;
    scrubber.setAttribute('aria-valuetext', date + ' ' + price);
  }
  scrubber.hidden = false;
  scrubber.addEventListener('input', inspectQuote);
  inspectQuote();
}

const settingsNav = document.querySelector('.settings-nav');
if (settingsNav) {
  const links = [...settingsNav.querySelectorAll('a')];
  function showSection() {
    const fallback = new URLSearchParams(location.search).has('password') ? '#account' : '#notifications';
    const current = links.find(link => link.hash === location.hash) || links.find(link => link.hash === fallback);
    for (const link of links) {
      document.getElementById(link.hash.slice(1)).hidden = link !== current;
      if (link === current) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
  }
  showSection();
  window.addEventListener('hashchange', showSection);
}
const archivedSearch = document.querySelector('.archive-head input');
if (archivedSearch) {
  archivedSearch.parentElement.hidden = false;
  const empty = document.querySelector('#archive-empty');
  const items = [...document.querySelectorAll('.archive-item')];
  function matchArchive() {
    const words = archivedSearch.value.toLowerCase().trim().split(/\s+/);
    for (const item of items) {
      const text = item.querySelector('.archive-info').textContent.toLowerCase();
      item.hidden = !words.every(word => text.includes(word));
    }
    empty.hidden = items.some(item => !item.hidden);
  }
  archivedSearch.addEventListener('input', matchArchive);
  empty.querySelector('button').addEventListener('click', () => {
    archivedSearch.value = '';
    matchArchive();
    archivedSearch.focus();
  });
  matchArchive();
}
const recordFilter = document.querySelector('.record-filter');
if (recordFilter) {
  const buttons = recordFilter.querySelectorAll('button');
  const records = [...document.querySelectorAll('tr[data-outcome]')];
  recordFilter.hidden = false;
  for (const button of buttons) button.addEventListener('click', () => {
    for (const item of buttons) item.setAttribute('aria-pressed', String(item === button));
    for (const row of records) row.hidden = button.value === 'issues' && row.dataset.outcome === 'ok';
    document.querySelector('#records-empty').hidden = records.some(row => !row.hidden);
  });
}

const networkForm = document.querySelector('#network-form');
if (networkForm) {
  const roles = ['primary', 'backup'];
  const test = document.querySelector('#test-network');
  const error = document.querySelector('#network-error');
  const field = (role, key) => networkForm.elements.namedItem(role + '_' + key);
  const result = role => networkForm.querySelector('[data-test-result="' + role + '"]');
  const labels = {'192.168.50.100': 'OP100', '192.168.50.200': 'OP200'};
  function changed(edited = true) {
    error.hidden = true;
    document.querySelector('#network-saved')?.remove();
    document.querySelector('#network-edited').hidden = !edited;
    for (const role of roles) {
      const host = field(role, 'host').value.trim();
      networkForm.querySelector('[data-route="' + role + '"]').textContent = labels[host] || '自定义';
      networkForm.querySelector('[data-route="' + role + '"]').dataset.tone = 'neutral';
      result(role).textContent = '';
    }
  }
  networkForm.addEventListener('input', () => changed());
  networkForm.addEventListener('reset', () => setTimeout(() => changed(false), 0));
  document.querySelector('#swap-network').addEventListener('click', () => {
    for (const key of ['host', 'port']) {
      const a = field('primary', key), b = field('backup', key);
      [a.value, b.value] = [b.value, a.value];
    }
    changed();
  });
  async function submitNetwork(checkOnly) {
    if (!networkForm.reportValidity() || test.disabled) return;
    const body = new FormData(networkForm);
    const controls = [test, ...networkForm.querySelectorAll('button, input')];
    controls.forEach(control => { control.disabled = true; });
    error.hidden = true;
    const label = test.querySelector('span');
    if (checkOnly) label.textContent = '测试中…';
    try {
      const response = await fetch(networkForm.action + (checkOnly ? '/test' : ''), {
        method: 'POST', body, headers: {Accept: 'application/json'}
      });
      if (response.redirected) {
        location.assign(response.url);
        return;
      }
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '请检查代理设置');
      if (!checkOnly && data.saved) {
        const target = new URL('/settings?network=saved#network', location.origin);
        if (location.href === target.href) location.reload();
        else location.assign(target.href);
        return;
      }
      for (const role of roles) {
        const row = data[role];
        result(role).textContent = row.message + ' · ' + row.elapsed_ms + ' ms';
        result(role).dataset.tone = row.ok ? 'ok' : 'warn';
        networkForm.querySelector('[data-route="' + role + '"]').dataset.tone = result(role).dataset.tone;
      }
    } catch (err) {
      error.textContent = err instanceof TypeError || err instanceof SyntaxError
        ? '请求失败，请刷新后重试。' : err.message;
      error.hidden = false;
    } finally {
      controls.forEach(control => { control.disabled = false; });
      label.textContent = '测试连接';
    }
  }
  test.addEventListener('click', () => submitNetwork(true));
  networkForm.addEventListener('submit', event => { event.preventDefault(); submitNetwork(false); });
}
