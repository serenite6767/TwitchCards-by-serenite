// TwitchCards — страница зрителя: вход через Twitch (код в чат) и «Мои карточки»
(() => {
'use strict';

const { RARITIES } = window.TCStore;
const $ = (sel) => document.querySelector(sel);
const ROOM = ((new URLSearchParams(location.search)).get('room') || 'default')
  .trim().toLowerCase().replace(/[^a-z0-9_-]/g, '') || 'default';

const state = {
  user: null,
  drops: [],
  packs: 0,
  loginCode: null,
  loginTimer: null,
  pollTimer: null,
};

function serverAvailable() {
  return location.protocol === 'http:' || location.protocol === 'https:';
}

async function api(path, options) {
  if (!serverAvailable()) throw new Error('Страница открыта не через server.py');
  const sep = path.indexOf('?') === -1 ? '?' : '&';
  const url = path + sep + 'room=' + encodeURIComponent(ROOM);
  const res = await fetch(url, { cache: 'no-store', ...(options || {}) });
  let data = null;
  try { data = await res.json(); } catch { /* ignore */ }
  if (!res.ok) {
    const message = (data && data.error) ? data.error : `HTTP ${res.status}`;
    throw new Error(message);
  }
  return data || {};
}

function toast(text) {
  const el = $('#toast');
  if (!el) return;
  el.textContent = text;
  el.classList.add('is-visible');
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => el.classList.remove('is-visible'), 2600);
}

// ===== Вход через Twitch (код в чат) =====

function showLoginSection() {
  $('#viewer-login-section').hidden = false;
  $('#viewer-cabinet').hidden = true;
  $('#viewer-account').hidden = true;
  $('#viewer-login-start').hidden = false;
  $('#viewer-login-code').hidden = true;
  $('#viewer-login-error').hidden = true;
}

function showLoginError(text) {
  const err = $('#viewer-login-error');
  err.hidden = false;
  err.textContent = text;
}

function stopLoginPolling() {
  clearInterval(state.pollTimer);
  clearTimeout(state.loginTimer);
  state.pollTimer = null;
  state.loginTimer = null;
  state.loginCode = null;
}

async function startLogin() {
  $('#viewer-login-error').hidden = true;
  stopLoginPolling();
  let data;
  try {
    data = await api('api/viewer/login-code', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
  } catch (e) {
    showLoginError('Вход пока недоступен: ' + e.message);
    return;
  }
  state.loginCode = data.code;
  $('#viewer-login-start').hidden = true;
  $('#viewer-login-code').hidden = false;
  $('#viewer-code').textContent = data.code;
  const link = $('#viewer-chat-link');
  link.href = `https://www.twitch.tv/popout/${encodeURIComponent(data.channel)}/chat`;
  link.textContent = `чат канала ${data.channel}`;
  $('#viewer-login-status-text').textContent = 'Ждём сообщение в чате…';
  const ttl = Math.max(30, Number(data.ttl) || 600) * 1000;
  state.pollTimer = setInterval(pollLogin, 2000);
  state.loginTimer = setTimeout(() => {
    stopLoginPolling();
    $('#viewer-login-code').hidden = true;
    $('#viewer-login-start').hidden = false;
    showLoginError('Код устарел — нажмите «Войти через Twitch» ещё раз.');
  }, ttl);
}

async function pollLogin() {
  if (!state.loginCode) return;
  try {
    const data = await api(`api/viewer/login-status?code=${encodeURIComponent(state.loginCode)}`);
    if (data.ok && data.user) {
      stopLoginPolling();
      $('#viewer-login-status-text').textContent = 'Готово! Открываем ваши карточки…';
      location.reload();
    }
  } catch { /* сеть моргнула — попробуем снова */ }
}

// ===== Кабинет зрителя =====

function renderCabinet() {
  const loggedIn = !!state.user;
  $('#viewer-login-section').hidden = loggedIn;
  $('#viewer-cabinet').hidden = !loggedIn;
  $('#viewer-account').hidden = !loggedIn;
  if (loggedIn) {
    const displayName = state.user.name || state.user.login || 'Зритель';
    $('#viewer-name').textContent = displayName;
    $('#viewer-hello').textContent = `Привет, ${displayName}!`;
  }
}

function pluralCards(n) {
  const n10 = n % 10;
  const n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return 'карточка';
  if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return 'карточки';
  return 'карточек';
}

function renderDrops() {
  const grid = $('#viewer-grid');
  const empty = $('#viewer-empty');
  grid.innerHTML = '';
  const drops = state.drops;
  $('#viewer-count').textContent = `Выбито: ${drops.length} ${pluralCards(drops.length)}`;
  empty.hidden = drops.length > 0;
  grid.hidden = drops.length === 0;

  const frag = document.createDocumentFragment();
  drops.forEach((entry) => {
    const card = entry.card || {};
    const r = RARITIES[card.rarity] || RARITIES.gray;
    const el = document.createElement('article');
    el.className = 'tcard';
    el.dataset.rarity = r.id;

    const media = document.createElement('div');
    media.className = 'tcard-media';
    const img = document.createElement('img');
    img.src = card.image || '';
    img.alt = card.name || 'Карточка';
    img.loading = 'lazy';
    img.decoding = 'async';
    media.appendChild(img);
    const badge = document.createElement('span');
    badge.className = 'rarity-badge';
    const dot = document.createElement('i');
    dot.className = 'dot';
    dot.style.background = r.color;
    badge.append(dot, document.createTextNode(r.label));
    media.appendChild(badge);

    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'tcard-del';
    del.dataset.dropId = entry.id || '';
    del.title = 'Удалить карточку из инвентаря';
    del.setAttribute('aria-label', 'Удалить карточку из инвентаря');
    del.innerHTML = '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16"/><path d="M9 7V4.5h6V7"/><path d="M6.5 7l.8 12.1a1.5 1.5 0 0 0 1.5 1.4h6.4a1.5 1.5 0 0 0 1.5-1.4L17.5 7"/></svg>';
    media.appendChild(del);

    const body = document.createElement('div');
    body.className = 'tcard-body';
    const name = document.createElement('h3');
    name.className = 'tcard-name';
    name.textContent = card.name || 'Карточка';
    name.title = name.textContent;
    const when = document.createElement('span');
    when.className = 'drop-when';
    const date = new Date((entry.ts || 0) * 1000);
    const pad = (v) => String(v).padStart(2, '0');
    when.textContent = `${pad(date.getDate())}.${pad(date.getMonth() + 1)} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
    body.append(name, when);

    el.append(media, body);
    frag.appendChild(el);
  });
  grid.appendChild(frag);
}

function packsWord(n) {
  const n10 = n % 10;
  const n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return 'пачка';
  if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return 'пачки';
  return 'пачек';
}

function renderPacks() {
  const box = $('#viewer-packs-box');
  if (!box) return;
  const n = Number(state.packs) || 0;
  box.hidden = n <= 0;
  if (n > 0) {
    $('#viewer-packs-text').textContent = `У тебя ${n} ${packsWord(n)} — можно открыть!`;
  }
}

async function loadPacks() {
  try {
    const data = await api('api/viewer/packs');
    state.packs = Number(data.packs) || 0;
    renderPacks();
  } catch { /* ignore */ }
}

async function openPack() {
  const btn = $('#viewer-open-pack');
  if (btn) btn.disabled = true;
  try {
    const res = await api('api/packs/open', { method: 'POST', body: '{}' });
    state.packs = Number(res.packs) || 0;
    renderPacks();
    toast('Пачка открывается — смотри на стрим!');
    await loadDrops();
    setTimeout(loadDrops, 1500);
    setTimeout(loadDrops, 8000);
    setTimeout(loadDrops, 16000);
  } catch (err) {
    toast(err.message || 'Не удалось открыть пачку');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function loadDrops() {
  try {
    const data = await api('api/viewer/drops');
    state.drops = Array.isArray(data.drops) ? data.drops : [];
    renderDrops();
  } catch { /* ignore */ }
}

async function logout() {
  try { await api('api/viewer/logout', { method: 'POST', body: '{}' }); } catch { /* ignore */ }
  location.reload();
}

// Возврат после Twitch OAuth (Implicit Flow): #access_token=...&state=...
async function handleOAuthHash() {
  const raw = location.hash.startsWith('#') ? location.hash.slice(1) : '';
  if (!raw || raw.startsWith('/') || (!raw.includes('access_token=') && !raw.includes('error='))) return false;
  const p = new URLSearchParams(raw);
  const token = p.get('access_token') || '';
  const oauthState = p.get('state') || '';
  const err = p.get('error_description') || p.get('error') || '';
  try { history.replaceState(null, '', location.pathname + location.search); } catch { /* ignore */ }
  if (err || !token) {
    showLoginSection();
    showLoginError('Twitch: ' + (err || 'не получен токен'));
    return false;
  }
  try {
    await api('api/viewer/oauth', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ access_token: token, state: oauthState }),
    });
    return true;
  } catch (e) {
    showLoginSection();
    showLoginError('Вход через Twitch не удался: ' + e.message);
    return false;
  }
}

async function onDropDeleteClick(e) {
  const btn = e.target.closest('.tcard-del');
  if (!btn || btn.disabled) return;
  const id = btn.dataset.dropId;
  if (!id) {
    toast('Не удалось определить карточку');
    return;
  }
  const cardEl = btn.closest('.tcard');
  const nameEl = cardEl && cardEl.querySelector('.tcard-name');
  const name = nameEl ? nameEl.textContent.trim() : 'эту карточку';
  if (!window.confirm(`Удалить «${name}» из инвентаря? Вернуть карточку будет нельзя.`)) return;
  btn.disabled = true;
  try {
    const res = await api('api/viewer/drops/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    });
    if (res.ok) {
      state.drops = Array.isArray(res.drops) ? res.drops : state.drops.filter((d) => d.id !== id);
      renderDrops();
      toast('Карточка удалена из инвентаря');
    } else {
      btn.disabled = false;
      toast('Карточка уже удалена');
      loadDrops();
    }
  } catch (err) {
    btn.disabled = false;
    toast(err.message || 'Не удалось удалить карточку');
  }
}

async function init() {
  $('#viewer-logout').addEventListener('click', logout);
  $('#viewer-grid').addEventListener('click', onDropDeleteClick);
  $('#viewer-login-btn').addEventListener('click', () => {
    location.href = 'auth/viewer?room=' + encodeURIComponent(ROOM);
  });
  $('#viewer-code-login-btn').addEventListener('click', startLogin);
  $('#viewer-login-cancel').addEventListener('click', () => {
    stopLoginPolling();
    $('#viewer-login-code').hidden = true;
    $('#viewer-login-start').hidden = false;
  });

  if (!serverAvailable()) {
    showLoginSection();
    showLoginError('Страница открыта не через сервер (server.py) — вход и коллекция недоступны.');
    $('#viewer-login-btn').disabled = true;
    $('#viewer-code-login-btn').disabled = true;
    return;
  }

  await handleOAuthHash();

  try {
    const me = await api('api/viewer/me');
    state.user = me.user || null;
  } catch {
    state.user = null;
  }

  if (!state.user) {
    showLoginSection();
    return;
  }

  renderCabinet();
  $('#viewer-open-pack').addEventListener('click', openPack);
  await loadDrops();
  await loadPacks();
  setInterval(loadDrops, 15000);
  setInterval(loadPacks, 15000);
}

init();
})();
