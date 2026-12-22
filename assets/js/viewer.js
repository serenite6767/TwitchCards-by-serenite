// TwitchCards — страница зрителя: вход через Twitch и «Мои карточки»
(() => {
'use strict';

const { RARITIES, RARITY_ORDER } = window.TCStore;
const $ = (sel) => document.querySelector(sel);
const ROOM = ((new URLSearchParams(location.search)).get('room') || 'default')
  .trim().toLowerCase().replace(/[^a-z0-9_-]/g, '') || 'default';

const state = {
  user: null,
  drops: [],
  packs: 0,
  catalog: {},        // id карточки -> данные коллекции стримера (описание, шанс, редкость)
  catalogList: [],
  rarityChances: { gray: 70, blue: 20, purple: 8, yellow: 2 },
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

// ===== Вход через Twitch =====

function showLoginSection() {
  $('#viewer-login-section').hidden = false;
  $('#viewer-cabinet').hidden = true;
  $('#viewer-account').hidden = true;
  $('#viewer-login-start').hidden = false;
  $('#viewer-login-error').hidden = true;
}

function showLoginError(text) {
  const err = $('#viewer-login-error');
  err.hidden = false;
  err.textContent = text;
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
  const suffix = drops.length ? ' · нажмите на карточку, чтобы открыть характеристики' : '';
  $('#viewer-count').textContent = `Выбито: ${drops.length} ${pluralCards(drops.length)}${suffix}`;
  empty.hidden = drops.length > 0;
  grid.hidden = drops.length === 0;

  const frag = document.createDocumentFragment();
  drops.forEach((entry) => {
    const card = entry.card || {};
    const r = RARITIES[card.rarity] || RARITIES.gray;
    const el = document.createElement('article');
    el.className = 'tcard is-clickable';
    el.dataset.rarity = r.id;
    el.dataset.dropId = entry.id || '';
    el.tabIndex = 0;
    el.setAttribute('role', 'button');
    el.setAttribute('aria-label', `Характеристики карточки «${card.name || 'Карточка'}»`);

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

    const hint = document.createElement('span');
    hint.className = 'tcard-hint';
    hint.textContent = 'Характеристики';
    hint.setAttribute('aria-hidden', 'true');
    media.appendChild(hint);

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

// Коллекция стримера (описания, шансы) и шансы редкостей — для характеристик карточки
async function loadCatalog() {
  try {
    const [cardsData, settingsData] = await Promise.all([
      api('api/cards'),
      api('api/room/settings'),
    ]);
    const list = Array.isArray(cardsData.cards) ? cardsData.cards : [];
    state.catalogList = list;
    const map = {};
    list.forEach((c) => { if (c && c.id) map[c.id] = c; });
    state.catalog = map;
    const chances = settingsData && settingsData.rarity_chances;
    if (chances && typeof chances === 'object') {
      state.rarityChances = { ...state.rarityChances, ...chances };
    }
  } catch { /* сервер недоступен — карточка покажется по данным выпадения */ }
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

// ===== Характеристики карточки (модалка по клику) =====

function pluralWord(n, one, few, many) {
  const n10 = n % 10;
  const n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return one;
  if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
  return many;
}

function dropCardKey(card) {
  if (!card) return '';
  return card.id ? String(card.id) : `${card.name || ''}|${card.rarity || 'gray'}`;
}

function formatPercent(value) {
  if (!isFinite(value)) return '—';
  if (value <= 0) return '0%';
  if (value >= 10) return `${Math.round(value)}%`;
  if (value >= 1) return `${value.toFixed(1).replace(/\.0$/, '')}%`;
  return `${value.toFixed(2).replace(/0+$/, '').replace(/\.$/, '')}%`;
}

// Шанс карточки: доля её редкости в пуле × доля карточки внутри редкости (как считает сервер)
function effectiveChance(cardId) {
  const card = cardId ? state.catalog[cardId] : null;
  const list = state.catalogList;
  if (!card || !RARITIES[card.rarity] || !list.length) return null;
  const present = new Set(list.map((c) => c.rarity));
  let entries = RARITY_ORDER.filter((r) => present.has(r))
    .map((r) => [r, Math.max(0, Number(state.rarityChances[r]) || 0)])
    .filter(([, w]) => w > 0);
  if (!entries.length) entries = RARITY_ORDER.filter((r) => present.has(r)).map((r) => [r, 1]);
  const totalR = entries.reduce((sum, [, w]) => sum + w, 0);
  if (totalR <= 0) return null;
  const rarityWeight = (entries.find(([r]) => r === card.rarity) || [null, 0])[1];
  if (!rarityWeight) return { percent: 0, rarityPercent: 0, cardShare: 0 };
  const rarityProb = rarityWeight / totalR;
  const pool = list.filter((c) => c.rarity === card.rarity);
  const idx = pool.findIndex((c) => c.id === cardId);
  if (idx < 0) return null;
  const weights = pool.map((c) => Math.max(0, Number(c.chance) || 0));
  const totalC = weights.reduce((sum, w) => sum + w, 0);
  const cardProb = totalC > 0 ? weights[idx] / totalC : 1 / pool.length;
  return { percent: rarityProb * cardProb * 100, rarityPercent: rarityProb * 100, cardShare: cardProb * 100 };
}

let modalHideTimer = null;

function openCardModal(entry) {
  const card = (entry && entry.card) || {};
  const cat = (card.id && state.catalog[card.id]) || null;
  const rarityId = (cat && cat.rarity) || card.rarity || 'gray';
  const r = RARITIES[rarityId] || RARITIES.gray;
  const name = (cat && cat.name) || card.name || 'Карточка';
  const description = String((cat && cat.description) || card.description || '').trim();
  const image = card.image || (cat && cat.image) || '';

  const modal = $('.card-modal');
  if (modal) modal.dataset.rarity = r.id;

  const badge = $('#card-modal-rarity');
  badge.innerHTML = '';
  const dot = document.createElement('i');
  dot.className = 'dot';
  dot.style.background = r.color;
  badge.append(dot, document.createTextNode(r.label));

  $('#card-modal-name').textContent = name;

  const descEl = $('#card-modal-desc');
  if (description) {
    descEl.textContent = description;
    descEl.classList.remove('is-empty');
  } else {
    descEl.textContent = 'Описание для этой карточки пока не задано.';
    descEl.classList.add('is-empty');
  }

  const img = $('#card-modal-img');
  img.src = image;
  img.alt = name;

  const key = dropCardKey(card);
  const copies = state.drops.filter((d) => dropCardKey(d && d.card) === key).length || 1;
  const dups = Math.max(0, copies - 1);
  $('#card-modal-rarity-text').textContent = r.label;
  $('#card-modal-dups').textContent = dups > 0
    ? `${dups} ${pluralWord(dups, 'повторка', 'повторки', 'повторок')} · всего ${copies} шт.`
    : 'Единственный экземпляр';

  const chance = effectiveChance(card.id);
  const chanceEl = $('#card-modal-chance');
  const noteEl = $('#card-modal-chance-note');
  if (chance) {
    chanceEl.textContent = formatPercent(chance.percent);
    chanceEl.dataset.state = chance.percent > 0 ? 'on' : 'off';
    noteEl.textContent = `Шанс редкости «${r.label}» — ${formatPercent(chance.rarityPercent)} в пуле, `
      + `эта карточка — ${formatPercent(chance.cardShare)} внутри своей редкости.`;
  } else {
    chanceEl.textContent = '—';
    chanceEl.dataset.state = 'off';
    noteEl.textContent = 'Шанс недоступен: карточка не найдена в текущей коллекции стримера.';
  }

  const backdrop = $('#card-modal');
  clearTimeout(modalHideTimer);
  backdrop.hidden = false;
  document.body.classList.add('modal-open');
  requestAnimationFrame(() => requestAnimationFrame(() => backdrop.classList.add('is-open')));
  setTimeout(() => {
    const closeBtn = $('#card-modal-close');
    if (closeBtn) closeBtn.focus();
  }, 50);
}

function closeCardModal() {
  const backdrop = $('#card-modal');
  if (!backdrop || backdrop.hidden) return;
  backdrop.classList.remove('is-open');
  document.body.classList.remove('modal-open');
  clearTimeout(modalHideTimer);
  modalHideTimer = setTimeout(() => { backdrop.hidden = true; }, 260);
}

function openDropById(dropId) {
  const entry = state.drops.find((d) => String(d.id || '') === String(dropId));
  if (entry) openCardModal(entry);
}

function onCardClick(e) {
  const el = e.target.closest('.tcard');
  if (!el) return;
  openDropById(el.dataset.dropId);
}

function onCardKeydown(e) {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const el = e.target.closest('.tcard');
  if (!el) return;
  e.preventDefault();
  openDropById(el.dataset.dropId);
}

async function init() {
  $('#viewer-logout').addEventListener('click', logout);
  $('#viewer-grid').addEventListener('click', onCardClick);
  $('#viewer-grid').addEventListener('keydown', onCardKeydown);
  $('#card-modal-close').addEventListener('click', closeCardModal);
  $('#card-modal').addEventListener('click', (e) => {
    if (e.target === $('#card-modal')) closeCardModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeCardModal();
  });
  $('#viewer-login-btn').addEventListener('click', () => {
    location.href = 'auth/viewer?room=' + encodeURIComponent(ROOM);
  });

  if (!serverAvailable()) {
    showLoginSection();
    showLoginError('Страница открыта не через сервер (server.py) — вход и коллекция недоступны.');
    $('#viewer-login-btn').disabled = true;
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
  await loadCatalog();
  await loadDrops();
  await loadPacks();
  setInterval(async () => {
    await loadCatalog();
    await loadDrops();
    await loadPacks();
  }, 15000);
}

init();
})();
