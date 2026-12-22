// TwitchCards — интерфейс: коллекция, загрузка карточек, управление оверлеем
(() => {
'use strict';


// Классический скрипт (не модуль), чтобы работал и при открытии файла напрямую.
const {
  RARITIES, RARITY_ORDER, getAllCards, addCards, deleteCard, updateCard, compressImage,
  detectRarityFromName, getSettings, saveSettings, sendToOverlays, uid,
} = window.TCStore;

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const ICONS = {
  play: '<svg viewBox="0 0 24 24" width="15" height="15" fill="currentColor" aria-hidden="true"><path d="M8 5.5v13l11-6.5z"/></svg>',
  edit: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20h4l10.5-10.5a2.12 2.12 0 0 0-3-3L5 17v3z"/><path d="m13.5 6.5 3 3"/></svg>',
  trash: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16"/><path d="M9 7V4.5h6V7"/><path d="M6.5 7l.8 12.1a1.5 1.5 0 0 0 1.5 1.4h6.4a1.5 1.5 0 0 0 1.5-1.4L17.5 7"/><path d="M10 11v5.5M14 11v5.5"/></svg>',
  close: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>',
};

const state = {
  cards: [],
  filter: 'all',
  query: '',
  uploadRarity: 'gray',
  autoDetect: true,
  queue: [],       // { key, name, rarity, image, error }
  testRarity: 'random',
  twitch: { status: null, log: [] },
  chances: { gray: 70, blue: 20, purple: 8, yellow: 2 },
};

// ===== Общие помощники =====

function plural(n, one, few, many) {
  const n10 = n % 10;
  const n100 = n % 100;
  if (n10 === 1 && n100 !== 11) return one;
  if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
  return many;
}

function cardCountLabel(n) {
  return `${n} ${plural(n, 'карточка', 'карточки', 'карточек')}`;
}

let toastTimer = null;
function toast(text) {
  const el = $('#toast');
  if (!el) return;
  el.textContent = text;
  el.classList.add('is-visible');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('is-visible'), 2600);
}

function makeChip({ id, label, color = null, active = false, dataAttr = 'rarity' }) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'chip' + (active ? ' is-active' : '');
  btn.dataset[dataAttr] = id;
  if (color) {
    const dot = document.createElement('i');
    dot.className = 'dot';
    dot.style.background = color;
    btn.appendChild(dot);
  }
  const span = document.createElement('span');
  span.textContent = label;
  btn.appendChild(span);
  return btn;
}

// ===== Предупреждение, если админка и оверлей на разных адресах =====

function renderOriginWarning() {
  const el = $('#origin-warning');
  if (!el) return;
  const isFile = location.protocol === 'file:';
  el.hidden = !isFile;
  const link = $('#origin-warning-link');
  if (link) link.textContent = 'http://localhost:8080/';
}

// ===== Инициализация и вкладки =====

async function init() {
  bindTabs();
  bindCollection();
  bindUpload();
  bindOverlayPanel();
  renderOriginWarning();
  bindTwitch();
  applyRoomUi();
  positionTabPill(false);
  window.addEventListener('resize', () => positionTabPill(false));
  window.addEventListener('load', () => positionTabPill(false));
  await handleOAuthHash();
  state.twitch.log = loadDrops();
  renderDrops();
  startTwitchEventsPolling();

  try {
    state.cards = await getAllCards();
  } catch (err) {
    console.error(err);
    toast('Не удалось открыть хранилище карточек');
  }
  state.cards.sort((a, b) => b.createdAt - a.createdAt);
  await syncCardsWithServer();
  await loadChances();

  renderFilters();
  renderCollection();
  renderOverlayPanel();
}

// Коллекция хранится и на сервере (rooms/<room>/cards): переживает передеплой и смену браузера.
// Локальные (ещё не загруженные на сервер) карточки догружаются автоматически.
async function syncCardsWithServer() {
  if (!twitchServerAvailable()) return;
  try {
    const data = await twitchFetch('api/cards');
    const serverCards = Array.isArray(data.cards) ? data.cards : [];
    const serverIds = new Set(serverCards.map((c) => c.id));
    const localOnly = state.cards.filter((c) => !serverIds.has(c.id) && String(c.image || '').startsWith('data:'));
    let server = serverCards;
    if (localOnly.length) {
      try {
        const res = await twitchFetch('api/cards', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            cards: localOnly.map((c) => ({ id: c.id, name: c.name, rarity: c.rarity, image: c.image, createdAt: c.createdAt, chance: c.chance == null ? 100 : c.chance, description: c.description || '' })),
          }),
        });
        if (Array.isArray(res.cards)) server = res.cards;
      } catch { /* оффлайн — останутся локальные */ }
    }
    const byId = new Map();
    server.forEach((c) => byId.set(c.id, c));
    state.cards.forEach((c) => { if (!byId.has(c.id)) byId.set(c.id, c); });
    state.cards = Array.from(byId.values()).sort((a, b) => (b.createdAt || 0) - (a.createdAt || 0));
  } catch { /* сервер недоступен — работаем с локальными */ }
}

function bindTabs() {
  $$('.tab').forEach((tab) => tab.addEventListener('click', () => setTab(tab.dataset.tab)));
  $('#empty-upload').addEventListener('click', () => setTab('upload'));
  const initial = location.hash.replace('#', '');
  if (['collection', 'upload', 'overlay', 'twitch'].includes(initial)) setTab(initial);
}

function setTab(name) {
  $$('.tab').forEach((t) => {
    const active = t.dataset.tab === name;
    t.classList.toggle('is-active', active);
    t.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  $$('.panel').forEach((p) => p.classList.toggle('is-active', p.id === `panel-${name}`));
  positionTabPill(true);
  try { history.replaceState(null, '', `#${name}`); } catch { /* file:// в некоторых браузерах */ }
  if (name === 'overlay') updateRelayStatus();
  if (name === 'twitch') renderTwitchPanel();
}

// Плавно переезжающая «таблетка» под активной вкладкой
function positionTabPill(animate = true) {
  const tabs = $('.tabs');
  const pill = $('#tab-pill');
  if (!tabs || !pill) return;
  const active = tabs.querySelector('.tab.is-active');
  if (!active) return;
  if (!animate) pill.classList.add('no-anim');
  pill.style.width = `${active.offsetWidth}px`;
  pill.style.transform = `translateX(${active.offsetLeft}px)`;
  pill.style.opacity = '1';
  if (!animate) {
    requestAnimationFrame(() => requestAnimationFrame(() => pill.classList.remove('no-anim')));
  }
}

// ===== Коллекция =====

function countByRarity(cards) {
  const counts = { gray: 0, blue: 0, purple: 0, yellow: 0 };
  cards.forEach((c) => { if (counts[c.rarity] !== undefined) counts[c.rarity]++; });
  return counts;
}

function renderFilters() {
  const wrap = $('#filters');
  wrap.innerHTML = '';
  const counts = countByRarity(state.cards);
  const items = [
    { id: 'all', label: 'Все', count: state.cards.length, color: null },
    ...RARITY_ORDER.map((r) => ({ id: r, label: RARITIES[r].plural, count: counts[r], color: RARITIES[r].color })),
  ];
  items.forEach((item) => {
    const btn = makeChip({
      id: item.id, label: item.label, color: item.color,
      active: state.filter === item.id, dataAttr: 'filter',
    });
    const b = document.createElement('b');
    b.textContent = item.count;
    btn.appendChild(b);
    wrap.appendChild(btn);
  });
}

function renderCollection() {
  const grid = $('#card-grid');
  const empty = $('#collection-empty');
  const query = state.query.trim().toLowerCase();

  const visible = state.cards.filter((c) =>
    (state.filter === 'all' || c.rarity === state.filter) &&
    (!query || c.name.toLowerCase().includes(query))
  );

  $('#collection-count').textContent = cardCountLabel(state.cards.length);

  grid.innerHTML = '';
  const frag = document.createDocumentFragment();
  visible.forEach((card) => frag.appendChild(cardTemplate(card)));
  grid.appendChild(frag);

  const isEmpty = visible.length === 0;
  empty.hidden = !isEmpty;
  grid.hidden = isEmpty;
  if (isEmpty) {
    const noCards = state.cards.length === 0;
    $('#empty-title').textContent = noCards ? 'Карточек пока нет' : 'Ничего не найдено';
    $('#empty-text').textContent = noCards
      ? 'Загрузите изображения во вкладке «Загрузка» — можно сразу много.'
      : 'Попробуйте изменить фильтр или поисковый запрос.';
    $('#empty-upload').hidden = !noCards;
  }
}

function cardTemplate(card) {
  const r = RARITIES[card.rarity] || RARITIES.gray;
  const el = document.createElement('article');
  el.className = 'tcard';
  el.dataset.id = card.id;
  el.dataset.rarity = r.id;

  const media = document.createElement('div');
  media.className = 'tcard-media';
  const img = document.createElement('img');
  img.src = card.image;
  img.alt = card.name;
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
  el.appendChild(media);

  const body = document.createElement('div');
  body.className = 'tcard-body';

  const name = document.createElement('h3');
  name.className = 'tcard-name';
  name.textContent = card.name;
  name.title = `${card.name} · ${r.label} · шанс ${card.chance == null ? 100 : card.chance}%`;

  const actions = document.createElement('div');
  actions.className = 'tcard-actions';

  const editBtn = document.createElement('button');
  editBtn.type = 'button';
  editBtn.className = 'icon-btn';
  editBtn.dataset.action = 'edit';
  editBtn.title = 'Редактировать (название, описание, редкость, шанс)';
  editBtn.setAttribute('aria-label', `Редактировать «${card.name}»`);
  editBtn.innerHTML = ICONS.edit;

  const showBtn = document.createElement('button');
  showBtn.type = 'button';
  showBtn.className = 'icon-btn';
  showBtn.dataset.action = 'show';
  showBtn.title = 'Показать на стриме';
  showBtn.setAttribute('aria-label', `Показать «${card.name}» на стриме`);
  showBtn.innerHTML = ICONS.play;

  const delBtn = document.createElement('button');
  delBtn.type = 'button';
  delBtn.className = 'icon-btn danger';
  delBtn.dataset.action = 'delete';
  delBtn.title = 'Удалить';
  delBtn.setAttribute('aria-label', `Удалить «${card.name}»`);
  delBtn.innerHTML = ICONS.trash;

  actions.append(editBtn, showBtn, delBtn);
  body.append(name, actions);
  el.appendChild(body);
  return el;
}

function bindCollection() {
  let editingCardId = null;

  function openEditModal(card) {
    if (!card) return;
    editingCardId = card.id;
    $('#edit-name').value = card.name || '';
    const descEl = $('#edit-desc');
    if (descEl) descEl.value = card.description || '';
    $('#edit-rarity').value = card.rarity || 'gray';
    $('#edit-chance').value = card.chance == null ? 100 : card.chance;
    $('#edit-modal').hidden = false;
    setTimeout(() => {
      const el = $('#edit-name');
      if (el) { el.focus(); el.select(); }
    }, 30);
  }

  function closeEditModal() {
    editingCardId = null;
    const modal = $('#edit-modal');
    if (modal) modal.hidden = true;
  }

  async function saveEditModal() {
    const card = state.cards.find((c) => c.id === editingCardId);
    if (!card) { closeEditModal(); return; }
    const name = $('#edit-name').value.trim() || 'Без названия';
    const rarity = $('#edit-rarity').value || 'gray';
    const chance = Math.max(0, Math.min(100, Math.round(Number($('#edit-chance').value) || 0)));
    const descEl = $('#edit-desc');
    const description = descEl ? descEl.value.trim().slice(0, 500) : (card.description || '');
    card.name = name;
    card.rarity = rarity;
    card.chance = chance;
    card.description = description;
    try { await updateCard(card); } catch { /* локально не сохранилось — не критично */ }
    if (twitchServerAvailable()) {
      try {
        await twitchFetch('api/cards/update', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: card.id, name, rarity, chance, description }),
        });
      } catch { /* оффлайн/ещё не на сервере — уедет при следующей синхронизации */ }
    }
    closeEditModal();
    renderFilters();
    renderCollection();
    renderOverlayPanel();
    toast(`Карточка «${name}» обновлена`);
  }

  $('#edit-save').addEventListener('click', saveEditModal);
  $('#edit-cancel').addEventListener('click', closeEditModal);
  $('#edit-modal').addEventListener('click', (e) => {
    if (e.target === $('#edit-modal')) closeEditModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('#edit-modal').hidden) closeEditModal();
  });

  $('#filters').addEventListener('click', (e) => {
    const chip = e.target.closest('[data-filter]');
    if (!chip) return;
    state.filter = chip.dataset.filter;
    renderFilters();
    renderCollection();
  });

  let searchTimer = null;
  $('#search-input').addEventListener('input', (e) => {
    const value = e.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.query = value;
      renderCollection();
    }, 120);
  });

  $('#card-grid').addEventListener('click', async (e) => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const cardId = btn.closest('.tcard')?.dataset.id;
    const card = state.cards.find((c) => c.id === cardId);
    if (!card) return;

    if (btn.dataset.action === 'edit') {
      openEditModal(card);
    } else if (btn.dataset.action === 'show') {
      revealCard(card);
    } else if (btn.dataset.action === 'delete') {
      try {
        await deleteCard(card.id);
        twitchFetch('api/cards/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id: card.id }),
        }).catch(() => {});
        state.cards = state.cards.filter((c) => c.id !== card.id);
        renderFilters();
        renderCollection();
        renderOverlayPanel();
        toast(`«${card.name}» удалена`);
      } catch (err) {
        console.error(err);
        toast('Не удалось удалить карточку');
      }
    }
  });
}

// ===== Загрузка карточек =====

function bindUpload() {
  const drop = $('#dropzone');
  const input = $('#file-input');

  $('#browse-btn').addEventListener('click', (e) => { e.stopPropagation(); input.click(); });
  drop.addEventListener('click', () => input.click());
  drop.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); }
  });
  input.addEventListener('change', () => {
    addFilesToQueue(input.files);
    input.value = '';
  });

  ['dragenter', 'dragover'].forEach((type) => {
    drop.addEventListener(type, (e) => { e.preventDefault(); drop.classList.add('is-drag'); });
  });
  ['dragleave', 'drop'].forEach((type) => {
    drop.addEventListener(type, (e) => { e.preventDefault(); drop.classList.remove('is-drag'); });
  });
  drop.addEventListener('drop', (e) => {
    if (e.dataTransfer?.files?.length) addFilesToQueue(e.dataTransfer.files);
  });

  // Перетаскивание в любое место панели загрузки тоже работает
  const panel = $('#panel-upload');
  panel.addEventListener('dragover', (e) => {
    if (!e.target.closest('.dropzone')) e.preventDefault();
  });
  panel.addEventListener('drop', (e) => {
    if (e.target.closest('.dropzone')) return;
    e.preventDefault();
    if (e.dataTransfer?.files?.length) addFilesToQueue(e.dataTransfer.files);
  });

  renderUploadRarityChips();
  $('#upload-rarity-chips').addEventListener('click', (e) => {
    const chip = e.target.closest('[data-rarity]');
    if (!chip) return;
    state.uploadRarity = chip.dataset.rarity;
    renderUploadRarityChips();
  });

  const autoDetect = $('#auto-detect');
  autoDetect.checked = state.autoDetect;
  autoDetect.addEventListener('change', () => {
    state.autoDetect = autoDetect.checked;
  });

  $('#queue-clear').addEventListener('click', () => {
    state.queue = [];
    renderQueue();
  });
  $('#queue-add').addEventListener('click', commitQueue);

  $('#queue-list').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-action="remove"]');
    if (!btn) return;
    const key = btn.closest('.qitem')?.dataset.key;
    state.queue = state.queue.filter((i) => i.key !== key);
    renderQueue();
  });
  $('#queue-list').addEventListener('change', (e) => {
    const sel = e.target.closest('select.qrarity');
    if (!sel) return;
    const item = state.queue.find((i) => i.key === sel.closest('.qitem')?.dataset.key);
    if (!item) return;
    item.rarity = sel.value;
    sel.closest('.qitem').dataset.rarity = sel.value;
  });
  $('#queue-list').addEventListener('input', (e) => {
    const inp = e.target.closest('input.qname');
    if (!inp) return;
    const item = state.queue.find((i) => i.key === inp.closest('.qitem')?.dataset.key);
    if (item) item.name = inp.value;
  });
}

function renderUploadRarityChips() {
  const wrap = $('#upload-rarity-chips');
  wrap.innerHTML = '';
  RARITY_ORDER.forEach((r) => {
    wrap.appendChild(makeChip({
      id: r, label: RARITIES[r].label, color: RARITIES[r].color,
      active: state.uploadRarity === r,
    }));
  });
}

function addFilesToQueue(fileList) {
  const files = Array.from(fileList || []).filter((f) => f.type.startsWith('image/'));
  if (!files.length) {
    toast('Выберите изображения: PNG, JPG или WebP');
    return;
  }

  files.forEach((file) => {
    const name = file.name.replace(/\.[^.]+$/, '').replace(/[_]+/g, ' ').trim() || 'Без названия';
    const detected = state.autoDetect ? detectRarityFromName(name) : null;
    const item = { key: uid(), name, rarity: detected || state.uploadRarity, image: null, error: false };
    state.queue.push(item);

    compressImage(file)
      .then((dataUrl) => { item.image = dataUrl; })
      .catch((err) => { console.warn('Не удалось обработать файл', file.name, err); item.error = true; })
      .finally(() => updateQueueItem(item));
  });

  renderQueue();
  toast(`В очереди: ${cardCountLabel(state.queue.length)}`);
}

function queueItemTemplate(item) {
  const el = document.createElement('div');
  el.className = 'qitem';
  el.dataset.key = item.key;
  el.dataset.rarity = item.rarity;

  const thumb = document.createElement('div');
  thumb.className = 'qthumb' + (item.image ? '' : ' is-loading');
  if (item.image) {
    const img = document.createElement('img');
    img.src = item.image;
    img.alt = '';
    thumb.appendChild(img);
  }

  const name = document.createElement('input');
  name.className = 'qname';
  name.type = 'text';
  name.value = item.name;
  name.placeholder = 'Название';
  name.setAttribute('aria-label', 'Название карточки');

  const sel = document.createElement('select');
  sel.className = 'qrarity';
  sel.setAttribute('aria-label', 'Редкость');
  RARITY_ORDER.forEach((r) => {
    const opt = document.createElement('option');
    opt.value = r;
    opt.textContent = RARITIES[r].label;
    if (r === item.rarity) opt.selected = true;
    sel.appendChild(opt);
  });

  const rm = document.createElement('button');
  rm.type = 'button';
  rm.className = 'icon-btn danger';
  rm.dataset.action = 'remove';
  rm.title = 'Убрать из очереди';
  rm.setAttribute('aria-label', 'Убрать из очереди');
  rm.innerHTML = ICONS.close;

  el.append(thumb, name, sel, rm);
  return el;
}

function renderQueue() {
  const wrap = $('#upload-queue');
  const list = $('#queue-list');
  wrap.hidden = state.queue.length === 0;

  list.innerHTML = '';
  const frag = document.createDocumentFragment();
  state.queue.forEach((item) => frag.appendChild(queueItemTemplate(item)));
  list.appendChild(frag);

  $('#queue-count').textContent = state.queue.length ? `· ${state.queue.length}` : '';
  $('#queue-add').textContent = state.queue.length ? `Добавить (${state.queue.length})` : 'Добавить';
}

function updateQueueItem(item) {
  const el = $('#queue-list').querySelector(`.qitem[data-key="${CSS.escape(item.key)}"]`);
  if (!el) return;
  const thumb = el.querySelector('.qthumb');
  thumb.classList.remove('is-loading');
  if (item.image) {
    const img = document.createElement('img');
    img.src = item.image;
    img.alt = '';
    thumb.innerHTML = '';
    thumb.appendChild(img);
  }
}

async function commitQueue() {
  if (!state.queue.length) return;

  const processing = state.queue.filter((i) => !i.image && !i.error);
  if (processing.length) {
    toast(`Обрабатываем изображения… осталось ${processing.length}`);
    return;
  }

  const ready = state.queue.filter((i) => i.image);
  const failed = state.queue.filter((i) => i.error);
  if (!ready.length) {
    toast('Не удалось прочитать изображения');
    state.queue = [];
    renderQueue();
    return;
  }

  const btn = $('#queue-add');
  btn.disabled = true;
  btn.textContent = 'Добавляем…';
  try {
    const now = Date.now();
    const cards = ready.map((item, idx) => ({
      id: uid(),
      name: (item.name || '').trim() || 'Без названия',
      rarity: item.rarity,
      image: item.image,
      createdAt: now + (ready.length - idx),
      description: '',
    }));

    await addCards(cards);
    // сохраняем коллекцию на сервере (переживает передеплой и смену браузера)
    try {
      await twitchFetch('api/cards', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          cards: cards.map((c) => ({ id: c.id, name: c.name, rarity: c.rarity, image: c.image, createdAt: c.createdAt, chance: c.chance == null ? 100 : c.chance, description: c.description || '' })),
        }),
      });
    } catch { /* сервер недоступен — останется локально и догрузится позже */ }
    state.cards = [...cards, ...state.cards].sort((a, b) => b.createdAt - a.createdAt);
    state.queue = failed;

    renderFilters();
    renderCollection();
    renderOverlayPanel();
    toast(`${cardCountLabel(cards.length)} добавлено в коллекцию`);
    if (!failed.length) setTab('collection');
  } catch (err) {
    console.error(err);
    toast('Не удалось сохранить карточки');
  } finally {
    btn.disabled = false;
    renderQueue();
  }
}

// ===== Панель оверлея =====

function overlayStyle() {
  const settings = getSettings();
  return Object.assign({ anim: 'pop', font: 'system', shadow: 7 }, settings.overlay || {});
}

function overlayUrl() {
  const settings = getSettings();
  const ov = overlayStyle();
  const url = new URL('overlay.html', location.href);
  url.searchParams.set('room', window.TC_ROOM || 'default');
  url.searchParams.set('pos', settings.pos);
  url.searchParams.set('duration', settings.duration);
  url.searchParams.set('anim', ov.anim || 'pop');
  url.searchParams.set('font', ov.font || 'system');
  url.searchParams.set('shadow', String(ov.shadow == null ? 7 : ov.shadow));
  return url.href;
}

function revealCard(card) {
  if (!card) return;
  sendToOverlays({
    type: 'reveal',
    card: { id: card.id, name: card.name, rarity: card.rarity, image: card.image, createdAt: card.createdAt },
  });
  toast(`«${card.name}» → на оверлей`);
}

function renderTestRarityChips() {
  const wrap = $('#test-rarity-chips');
  if (!wrap) return;
  wrap.innerHTML = '';
  wrap.appendChild(makeChip({
    id: 'random', label: 'Любая', color: null,
    active: state.testRarity === 'random', dataAttr: 'rarity',
  }));
  RARITY_ORDER.forEach((r) => {
    wrap.appendChild(makeChip({
      id: r, label: RARITIES[r].plural, color: RARITIES[r].color,
      active: state.testRarity === r, dataAttr: 'rarity',
    }));
  });
}

function renderOverlayPanel() {
  const settings = getSettings();
  const ov = overlayStyle();
  $('#overlay-url').textContent = overlayUrl();
  $('#setting-duration').value = settings.duration;
  $('#setting-pos').value = settings.pos;
  const animEl = $('#ov-anim');
  if (animEl) animEl.value = ov.anim || 'pop';
  const fontEl = $('#ov-font');
  if (fontEl) fontEl.value = ov.font || 'system';
  const shadowEl = $('#ov-shadow');
  if (shadowEl) shadowEl.value = ov.shadow == null ? 7 : ov.shadow;
  const chanceMap = { gray: '#chance-gray', blue: '#chance-blue', purple: '#chance-purple', yellow: '#chance-yellow' };
  Object.keys(chanceMap).forEach((key) => {
    const el = $(chanceMap[key]);
    if (el) el.value = state.chances[key] == null ? 0 : state.chances[key];
  });

  const sel = $('#test-card');
  const prev = sel.value;
  sel.innerHTML = '';
  const randomOpt = document.createElement('option');
  randomOpt.value = '';
  randomOpt.textContent = 'Случайная карточка';
  sel.appendChild(randomOpt);
  state.cards.forEach((c) => {
    const opt = document.createElement('option');
    opt.value = c.id;
    opt.textContent = `${c.name} — ${RARITIES[c.rarity]?.label || ''}`;
    sel.appendChild(opt);
  });
  sel.value = state.cards.some((c) => c.id === prev) ? prev : '';

  renderTestRarityChips();
  updateRelayStatus();
}

function applySettingsFromInputs() {
  const duration = Math.min(30, Math.max(1, Number($('#setting-duration').value) || 6));
  const pos = $('#setting-pos').value;
  const settings = saveSettings({ duration, pos });
  $('#setting-duration').value = settings.duration;
  $('#overlay-url').textContent = overlayUrl();
  sendToOverlays({ type: 'settings', settings });
  toast('Настройки показа сохранены');
}

// Статус релея server.py: без него команды из браузера не доходят до OBS
async function updateRelayStatus() {
  const el = $('#relay-status');
  if (!el) return;
  if (location.protocol !== 'http:' && location.protocol !== 'https:') {
    el.dataset.state = 'off';
    el.textContent = 'Страница открыта не через сервер: запустите start-server.bat (python server.py) и откройте http://localhost:8080/ — иначе команды в OBS не дойдут.';
    return;
  }
  try {
    const res = await fetch(window.TCWithRoom ? window.TCWithRoom('api/health') : 'api/health', { cache: 'no-store' });
    if (!res.ok) throw new Error('bad status');
    el.dataset.state = 'on';
    el.textContent = 'Релей активен — команды доходят до оверлея в OBS.';
  } catch {
    el.dataset.state = 'off';
    el.textContent = 'Релей не запущен: закройте старый сервер и запустите python server.py (start-server.bat). Без него команды в OBS не дойдут.';
  }
}

function bindOverlayPanel() {
  renderTestRarityChips();

  $('#copy-url').addEventListener('click', async () => {
    const text = overlayUrl();
    try {
      await navigator.clipboard.writeText(text);
      toast('Ссылка скопирована');
    } catch {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand('copy');
        toast('Ссылка скопирована');
      } catch {
        toast('Скопируйте ссылку вручную');
      }
      ta.remove();
    }
  });

  $('#setting-duration').addEventListener('change', applySettingsFromInputs);
  $('#setting-pos').addEventListener('change', applySettingsFromInputs);

  const chancesSave = $('#chances-save');
  if (chancesSave) {
    chancesSave.addEventListener('click', async () => {
      const chances = {
        gray: Math.max(0, Math.min(100, Number($('#chance-gray').value) || 0)),
        blue: Math.max(0, Math.min(100, Number($('#chance-blue').value) || 0)),
        purple: Math.max(0, Math.min(100, Number($('#chance-purple').value) || 0)),
        yellow: Math.max(0, Math.min(100, Number($('#chance-yellow').value) || 0)),
      };
      const total = chances.gray + chances.blue + chances.purple + chances.yellow;
      if (total <= 0) {
        toast('Сумма шансов должна быть больше 0');
        return;
      }
      try {
        const res = await twitchFetch('api/room/settings', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ rarity_chances: chances }),
        });
        state.chances = res.rarity_chances || chances;
        toast(`Шансы сохранены (сумма ${total}%, доли считаются автоматически)`);
      } catch (err) {
        toast('Не удалось сохранить шансы: ' + err.message);
      }
    });
  }

  const ovApply = $('#ov-apply');
  if (ovApply) {
    ovApply.addEventListener('click', () => {
      const overlay = {
        anim: $('#ov-anim').value || 'pop',
        font: $('#ov-font').value || 'system',
        shadow: Math.max(0, Math.min(60, Number($('#ov-shadow').value) || 0)),
      };
      const settings = saveSettings({ overlay });
      $('#overlay-url').textContent = overlayUrl();
      sendToOverlays({ type: 'settings', settings });
      toast('Вид карточки на оверлее обновлён');
    });
  }

  $('#test-rarity-chips').addEventListener('click', (e) => {
    const chip = e.target.closest('[data-rarity]');
    if (!chip) return;
    state.testRarity = chip.dataset.rarity;
    renderTestRarityChips();
  });

  $('#test-show').addEventListener('click', () => {
    if (!state.cards.length) {
      toast('Сначала загрузите карточки');
      return;
    }
    const id = $('#test-card').value;
    let card = id ? state.cards.find((c) => c.id === id) : null;
    if (!card) {
      const pool = state.testRarity === 'random'
        ? state.cards
        : state.cards.filter((c) => c.rarity === state.testRarity);
      if (!pool.length) {
        toast('Нет карточек этой редкости');
        return;
      }
      card = pool[Math.floor(Math.random() * pool.length)];
    }
    revealCard(card);
  });

  $('#test-hide').addEventListener('click', () => {
    sendToOverlays({ type: 'clear' });
    toast('Оверлей скрыт');
  });
}

// ===== Twitch-интеграция =====

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch { /* fallback ниже */ }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { /* ignore */ }
  ta.remove();
  return ok;
}

function twitchServerAvailable() {
  return location.protocol === 'http:' || location.protocol === 'https:';
}

async function twitchFetch(path, options) {
  if (!twitchServerAvailable()) throw new Error('Страница открыта не через server.py');
  const url = window.TCWithRoom ? window.TCWithRoom(path) : path;
  const res = await fetch(url, options);
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const data = await res.json();
      if (data && data.error) msg = data.error;
    } catch { /* ignore */ }
    throw new Error(msg);
  }
  return res.json();
}

// Комната: показываем в UI, добавляем ?room= в адрес, обновляем ссылки на страницу зрителя/превью
function applyRoomUi() {
  const room = window.TC_ROOM || 'default';
  try {
    const u = new URL(location.href);
    if (u.searchParams.get('room') !== room) {
      u.searchParams.set('room', room);
      history.replaceState(null, '', u.pathname + u.search + u.hash);
    }
  } catch { /* ignore */ }
  $$('a[href^="viewer.html"]').forEach((a) => {
    a.href = `viewer.html?room=${encodeURIComponent(room)}`;
  });
  const preview = $('#overlay-preview');
  if (preview) preview.src = `overlay.html?preview=1&room=${encodeURIComponent(room)}`;
  const roomEl = $('#room-code');
  if (roomEl) roomEl.textContent = room;
}

// Возврат после Twitch OAuth (Implicit Flow): в адресе #access_token=...&state=...
async function handleOAuthHash() {
  const raw = location.hash.startsWith('#') ? location.hash.slice(1) : '';
  if (!raw || raw.startsWith('/') || (!raw.includes('access_token=') && !raw.includes('error='))) return;
  const p = new URLSearchParams(raw);
  const token = p.get('access_token') || '';
  const oauthState = p.get('state') || '';
  const err = p.get('error_description') || p.get('error') || '';
  try { history.replaceState(null, '', location.pathname + location.search + '#twitch'); } catch { /* ignore */ }
  if (err || !token) {
    toast('Twitch: ' + (err || 'не получен токен'));
    setTab('twitch');
    return;
  }
  if (oauthState.startsWith('v_')) {
    try {
      const res = await twitchFetch('api/viewer/oauth', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ access_token: token, state: oauthState }),
      });
      location.replace((res && res.redirect) || 'viewer.html');
    } catch (e) {
      toast('Вход зрителя не удался: ' + e.message);
      setTab('twitch');
    }
    return;
  }
  if (oauthState.startsWith('c_')) {
    try {
      const status = await twitchFetch('api/chat/oauth', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ access_token: token, state: oauthState }),
      });
      state.twitch.status = status;
      setTab('twitch');
      renderTwitchPanel();
      toast('Бот для чата подключён');
    } catch (e) {
      toast('Не удалось подключить бота: ' + e.message);
      setTab('twitch');
    }
    return;
  }
  try {
    const status = await twitchFetch('api/twitch/oauth', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ access_token: token, state: oauthState }),
    });
    state.twitch.status = status;
    setTab('twitch');
    renderTwitchPanel();
    toast('Twitch подключён');
  } catch (e) {
    toast('Не удалось подключить Twitch: ' + e.message);
    setTab('twitch');
  }
}

function renderTwitchStatus(status) {
  const el = $('#twitch-status');
  if (!el) return;
  if (!status) {
    el.dataset.state = 'off';
    el.textContent = 'Сервер server.py не запущен — Twitch-интеграция недоступна.';
    return;
  }
  if (status.connected) {
    el.dataset.state = 'on';
    let text = `Twitch подключён: ${status.user_name || status.user_login}`;
    text += status.reward_title ? ` · награда «${status.reward_title}»` : ' · выберите награду справа';
    if (!status.enabled) text += ' · приём выключен';
    el.textContent = text;
  } else {
    el.dataset.state = 'off';
    el.textContent = 'Нажмите «Подключить Twitch» — откроется страница Twitch для разрешения доступа (Client ID уже встроен, Client Secret не нужен).';
  }
  if (status.last_error) {
    el.dataset.state = 'off';
    el.textContent += ` · ${status.last_error}`;
  }
}

function fillRewardSelect(sel, rewards, selectedId, errorText = '') {
  if (!sel) return;
  sel.innerHTML = '';
  const none = document.createElement('option');
  none.value = '';
  none.textContent = errorText
    ? '— ошибка загрузки наград —'
    : (rewards.length ? '— не выбрана —' : '— список пуст —');
  if (errorText) none.title = errorText;
  sel.appendChild(none);
  rewards.forEach((r) => {
    const opt = document.createElement('option');
    opt.value = r.id;
    opt.textContent = `${r.title} · ${r.cost} балл.`
      + (r.is_paused ? ' · на паузе' : '')
      + (r.is_enabled === false ? ' · выключена' : '')
      + (r.is_manageable === false ? ' · создана не приложением' : '');
    if (r.id === selectedId) opt.selected = true;
    sel.appendChild(opt);
  });
  sel.value = selectedId || '';
}

function renderRewards(rewards, selectedId, errorText = '') {
  fillRewardSelect($('#twitch-reward'), rewards, selectedId, errorText);
}

function renderPackRewards(rewards, selectedId, errorText = '') {
  fillRewardSelect($('#twitch-pack-reward'), rewards, selectedId, errorText);
}

function renderChatStatus(status) {
  const el = $('#chat-status');
  if (!el) return;
  if (!status) {
    el.dataset.state = 'off';
    el.textContent = 'Сервер server.py не запущен — чат недоступен.';
    return;
  }
  if (!status.channel_login) {
    el.dataset.state = 'off';
    el.textContent = 'Укажите канал Twitch и нажмите «Сохранить чат».';
    return;
  }
  if (status.chat_connected) {
    el.dataset.state = 'on';
    el.textContent = `Чат подключён (${status.chat_info || '#' + status.channel_login}) — вход зрителей и команда работают.`;
  } else {
    el.dataset.state = 'off';
    el.textContent = `Канал #${status.channel_login}: ${status.chat_info || 'подключение…'}`;
  }
}

function renderChatBotStatus(status) {
  const el = $('#chatbot-status');
  if (!el) return;
  if (!status) {
    el.dataset.state = 'off';
    el.textContent = 'Сервер server.py не запущен — бот недоступен.';
    return;
  }
  const login = status.chat_bot_login || 'twitchcardsbot';
  if (status.chat_bot_connected) {
    el.dataset.state = 'on';
    el.textContent = `Бот ${login} в чате${status.channel_login ? ' #' + status.channel_login : ''} — отвечает зрителям и пишет о выпадениях.`;
    return;
  }
  if (!status.connected) {
    el.dataset.state = 'off';
    el.textContent = `Сначала нажмите «Подключить Twitch» в блоке 1 — бот ${login} сам зайдёт в чат вашего канала.`;
    return;
  }
  if (!status.chat_bot_ready) {
    el.dataset.state = 'off';
    el.textContent = `Бот ${login} ещё не настроен на сервере (владелец подключает его один раз на странице /owner-bot).`;
    return;
  }
  el.dataset.state = 'off';
  el.textContent = `Бот ${login} подключается к чату${status.channel_login ? ' #' + status.channel_login : ''}: ${status.chat_bot_info || 'подключение…'}`;
}

async function renderTwitchPanel() {
  const warn = $('#twitch-origin-warning');
  if (warn) warn.hidden = twitchServerAvailable();
  if (!twitchServerAvailable()) {
    renderTwitchStatus(null);
    renderChatStatus(null);
    renderChatBotStatus(null);
    renderDrops();
    return;
  }
  try {
    const status = await twitchFetch('api/twitch/status');
    state.twitch.status = status;
    $('#twitch-redirect-uri').textContent = status.oauth_redirect || status.redirect_uri;
    $('#twitch-enabled').checked = !!status.enabled;
    $('#chatbot-announce').checked = status.chat_announce_enabled !== false;
    $('#chatbot-replies').checked = status.chat_bot_replies !== false;
    renderRewards(status.rewards || [], status.reward_id);
    renderPackRewards(status.rewards || [], status.pack_reward_id);
    renderTwitchStatus(status);
    renderChatStatus(status);
    renderChatBotStatus(status);
    if (status.connected && !(status.rewards || []).length) {
      refreshRewards(true); // автоподтягивание списка наград после перезапуска сервера/подключения
    }
  } catch (err) {
    renderTwitchStatus(null);
    renderChatStatus(null);
    renderChatBotStatus(null);
  }
  renderDrops();
}

const DROPS_KEY = 'twitchcards:drops';

function loadDrops() {
  try {
    const data = JSON.parse(localStorage.getItem(DROPS_KEY) || '[]');
    return Array.isArray(data) ? data : [];
  } catch {
    return [];
  }
}

function saveDrops(list) {
  try { localStorage.setItem(DROPS_KEY, JSON.stringify(list.slice(0, 40))); } catch { /* ignore */ }
}

function addDropLog(entry) {
  state.twitch.log.unshift(entry);
  if (state.twitch.log.length > 40) state.twitch.log.length = 40;
  saveDrops(state.twitch.log);
  renderDrops();
}

function renderDrops() {
  const wrap = $('#twitch-log');
  if (!wrap) return;
  wrap.innerHTML = '';
  const list = state.twitch.log;
  if (!list.length) {
    const p = document.createElement('p');
    p.className = 'muted small';
    p.textContent = 'Пока пусто. Здесь появятся выпадения после первой награды.';
    wrap.appendChild(p);
    return;
  }
  list.forEach((entry) => {
    const meta = RARITIES[entry.rarity] || RARITIES.gray;
    const row = document.createElement('div');
    row.className = 'drop';
    row.dataset.rarity = meta.id;

    const time = document.createElement('span');
    time.className = 'drop-time';
    const d = new Date(entry.ts || Date.now());
    time.textContent = d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });

    const who = document.createElement('span');
    who.className = 'drop-who';
    who.textContent = entry.user;

    const what = document.createElement('span');
    what.className = 'drop-card';
    const dot = document.createElement('i');
    dot.className = 'dot';
    dot.style.background = meta.color;
    what.append(dot, document.createTextNode(`${entry.name} · ${meta.label}`));

    row.append(time, who, what);
    wrap.appendChild(row);
  });
}

const PACK_SIZE = 5;
const PACK_CARD_DURATION = 3.6; // сек на карту в пачке (не больше общей длительности показа)

// Шанс редкости из настроек комнаты (state.chances, по умолчанию 70/20/8/2)
function rollChanceRarity(available) {
  let entries = Object.entries(state.chances)
    .filter(([r, w]) => (!available || available.has(r)) && Number(w) > 0);
  if (!entries.length) {
    entries = Object.entries(state.chances).filter(([r]) => !available || available.has(r));
  }
  if (!entries.length) return null;
  const total = entries.reduce((sum, [, w]) => sum + Number(w), 0);
  if (total <= 0) return entries[0][0];
  let x = Math.random() * total;
  for (const [r, w] of entries) {
    x -= Number(w);
    if (x <= 0) return r;
  }
  return entries[entries.length - 1][0];
}

async function loadChances() {
  if (!twitchServerAvailable()) return;
  try {
    const data = await twitchFetch('api/room/settings');
    const c = data.rarity_chances || {};
    state.chances = {
      gray: Number(c.gray) || 0,
      blue: Number(c.blue) || 0,
      purple: Number(c.purple) || 0,
      yellow: Number(c.yellow) || 0,
    };
  } catch { /* оффлайн — остаются значения по умолчанию */ }
}

function fulfillRedemption(opts) {
  if (!opts.redemptionId) return;
  twitchFetch('api/twitch/fulfill', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ redemption_id: opts.redemptionId, reward_id: opts.rewardId || '' }),
  }).catch(() => { /* оставим награду невыполненной — не критично */ });
}

function announceChat(text) {
  twitchFetch('api/chat/announce', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
  }).catch(() => { /* бот не критичен */ });
}

function saveViewerDrop(opts, name, card) {
  if (!opts.userId) return;
  twitchFetch('api/drops', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      user_id: opts.userId,
      user_login: opts.userLogin || '',
      user_name: name,
      card: { id: card.id, name: card.name, rarity: card.rarity, image: card.image },
    }),
  }).catch(() => { /* коллекция зрителя не сохранилась — не критично */ });
}

// Одна случайная карточка на оверлей (с именем зрителя)
function drawCardFor(userName, opts = {}) {
  const name = String(userName || 'Зритель').trim() || 'Зритель';
  if (!state.cards.length) {
    toast(`«${name}»: коллекция пуста — нечего выдать`);
    return;
  }
  const card = pickCardByChance();
  sendToOverlays({
    type: 'reveal',
    card: { id: card.id, name: card.name, rarity: card.rarity, image: card.image, by: name },
  });
  addDropLog({ user: name, name: card.name, rarity: card.rarity, reward: opts.reward || '', ts: Date.now() });
  toast(`«${name}» выбивает «${card.name}»`);
  const rarityLabel = (RARITIES[card.rarity] || RARITIES.gray).label;
  const mention = opts.userLogin ? `@${opts.userLogin}` : name;
  announceChat(`${mention} выбивает карточку «${card.name}» · ${rarityLabel}`);
  fulfillRedemption(opts);
  saveViewerDrop(opts, name, card);
}

// Взвешенный ролл редкости для пачки (шансы из настроек комнаты)
function rollPackRarity() {
  const present = new Set(state.cards.map((c) => c.rarity));
  return rollChanceRarity(present);
}

function pickWeightedFromPool(pool) {
  const weights = pool.map((c) => {
    const v = Number(c.chance == null ? 100 : c.chance);
    return Math.max(0, Math.min(100, isNaN(v) ? 100 : v));
  });
  const total = weights.reduce((sum, w) => sum + w, 0);
  if (total <= 0) return pool[Math.floor(Math.random() * pool.length)];
  let x = Math.random() * total;
  for (let i = 0; i < pool.length; i++) {
    x -= weights[i];
    if (x <= 0) return pool[i];
  }
  return pool[pool.length - 1];
}

// Одна карта с учётом шансов редкости (для одиночной карточки)
function pickCardByChance() {
  const present = new Set(state.cards.map((c) => c.rarity));
  const rarity = rollChanceRarity(present);
  const pool = state.cards.filter((c) => c.rarity === rarity);
  const source = pool.length ? pool : state.cards;
  return pickWeightedFromPool(source);
}

// Пачка из 5 карт: может выпасть и всё обычное, и фиолетовые, и пара лег
function drawPackCards() {
  const picked = [];
  for (let i = 0; i < PACK_SIZE; i++) {
    const rarity = rollPackRarity();
    const pool = rarity ? state.cards.filter((c) => c.rarity === rarity) : [];
    const source = pool.length ? pool : state.cards;
    picked.push(pickWeightedFromPool(source));
  }
  return picked;
}

function drawPackFor(userName, opts = {}) {
  const name = String(userName || 'Зритель').trim() || 'Зритель';
  if (!state.cards.length) {
    toast(`«${name}»: коллекция пуста — нечего выдать`);
    return;
  }
  const cards = drawPackCards();
  const mention = opts.userLogin ? `@${opts.userLogin}` : name;
  const baseDuration = getSettings().duration || 6;
  const cardDuration = Math.min(baseDuration, PACK_CARD_DURATION);
  // Оверлей: анимация открытия пачки + по очереди 5 карт
  sendToOverlays({
    type: 'pack',
    user: name,
    login: opts.userLogin || '',
    duration: cardDuration,
    holdMs: 1600,
    cards: cards.map((c) => ({ id: c.id, name: c.name, rarity: c.rarity, image: c.image })),
  });
  cards.forEach((card, idx) => {
    addDropLog({ user: name, name: card.name, rarity: card.rarity, reward: opts.reward || 'Пачка', ts: Date.now() + idx });
    saveViewerDrop(opts, name, card);
  });
  toast(`«${name}» открывает пачку (${cards.length} карт)`);
  const list = cards.map((c) => `«${c.name}» (${(RARITIES[c.rarity] || RARITIES.gray).label})`).join(', ');
  announceChat(`${mention} открывает пачку из ${cards.length} карт: ${list}`);
  fulfillRedemption(opts);
}

function handleTwitchEvent(msg) {
  if (!msg || typeof msg !== 'object') return;
  const r = msg.redemption;
  if (!r) return;
  const opts = {
    redemptionId: r.redemption_id || null,
    rewardId: r.reward_id || '',
    reward: r.reward_title || '',
    userId: r.user_id || '',
    userLogin: r.user_login || '',
  };
  if (msg.type === 'pack-open' || r.kind === 'pack') {
    drawPackFor(r.user_name, opts);
    return;
  }
  if (msg.type === 'twitch-redeem' || msg.type === 'chat-draw') {
    drawCardFor(r.user_name, opts);
  }
}

// События Twitch приходят из админки через long-poll сервера
function startTwitchEventsPolling() {
  if (!twitchServerAvailable()) return;
  if (location.search.includes('nopoll')) return; // ?nopoll=1 — не опрашивать (отладка/автотесты)
  let since = 0;
  let skipHistory = true;
  const loop = async () => {
    while (true) {
      try {
        const evUrl = window.TCWithRoom ? window.TCWithRoom(`api/twitch/events?since=${since}`) : `api/twitch/events?since=${since}`;
        const res = await fetch(evUrl, { cache: 'no-store' });
        if (res.ok) {
          const data = await res.json();
          if (typeof data.seq === 'number') since = data.seq;
          if (Array.isArray(data.messages)) {
            if (skipHistory) {
              skipHistory = false; // не проигрываем старые события при загрузке
            } else {
              data.messages.forEach(handleTwitchEvent);
            }
          }
        }
      } catch { /* сервер недоступен */ }
      await new Promise((resolve) => setTimeout(resolve, 300));
    }
  };
  loop();
}

function bindTwitch() {
  $('#copy-redirect').addEventListener('click', async () => {
    const text = $('#twitch-redirect-uri').textContent.trim();
    const ok = await copyText(text);
    toast(ok ? 'Redirect URL скопирован' : 'Скопируйте адрес вручную');
  });

  $('#twitch-connect').addEventListener('click', async () => {
    try {
      const check = await twitchFetch('api/twitch/check-client');
      if (!check.ok) {
        toast(check.message || 'Twitch недоступен');
        return;
      }
      location.href = window.TCWithRoom ? window.TCWithRoom('auth/broadcaster') : 'auth/broadcaster';
    } catch (err) {
      toast('Не удалось перейти к Twitch: ' + err.message);
    }
  });

  $('#twitch-disconnect').addEventListener('click', async () => {
    try {
      const status = await twitchFetch('api/twitch/disconnect', { method: 'POST', body: '{}' });
      state.twitch.status = status;
      renderTwitchPanel();
      toast('Twitch отключён');
    } catch (err) {
      toast(err.message);
    }
  });

  $('#twitch-refresh-rewards').addEventListener('click', () => refreshRewards(false));

  $('#reward-create').addEventListener('click', async () => {
    try {
      const title = $('#reward-new-title').value.trim() || 'Карточка';
      const cost = Number($('#reward-new-cost').value) || 500;
      const res = await twitchFetch('api/twitch/rewards/create', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title, cost }),
      });
      const newId = (res.reward && res.reward.id) || '';
      const isPack = /пачк|pack/i.test(title);
      if (newId) {
        const patch = isPack ? { pack_reward_id: newId } : { reward_id: newId };
        const status = await twitchFetch('api/twitch/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(patch),
        });
        state.twitch.status = status;
        renderTwitchStatus(status);
      }
      renderRewards(res.rewards || [], (state.twitch.status || {}).reward_id);
      renderPackRewards(res.rewards || [], (state.twitch.status || {}).pack_reward_id);
      toast(`Награда «${(res.reward && res.reward.title) || title}» создана и выбрана${isPack ? ' (слот пачки)' : ''}`);
    } catch (err) {
      toast('Не удалось создать награду: ' + err.message);
    }
  });

  $('#twitch-reward').addEventListener('change', async (e) => {
    try {
      const status = await twitchFetch('api/twitch/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reward_id: e.target.value }),
      });
      state.twitch.status = status;
      renderTwitchStatus(status);
      const picked = (status.rewards || []).find((r) => r.id === status.reward_id);
      if (picked && picked.is_manageable === false) {
        toast('Награда создана в панели Twitch: отметка «выполнено» может быть недоступна — лучше создать награду кнопкой «Создать награду»');
      } else {
        toast(status.reward_id ? `Награда выбрана: ${status.reward_title || 'ок'}` : 'Награда снята');
      }
    } catch (err) {
      toast('Не удалось сохранить награду: ' + err.message);
    }
  });

  $('#twitch-pack-reward').addEventListener('change', async (e) => {
    try {
      const status = await twitchFetch('api/twitch/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pack_reward_id: e.target.value }),
      });
      state.twitch.status = status;
      renderTwitchStatus(status);
      const picked = (status.rewards || []).find((r) => r.id === status.pack_reward_id);
      if (picked && picked.is_manageable === false) {
        toast('Награда для пачки создана в панели Twitch: отметка «выполнено» может быть недоступна — лучше создать награду с «Пачка» в названии');
      } else {
        toast(status.pack_reward_id ? `Награда-пачка выбрана: ${status.pack_reward_title || 'ок'}` : 'Слот пачки очищен');
      }
    } catch (err) {
      toast('Не удалось сохранить награду-пачку: ' + err.message);
    }
  });

  $('#gift-send').addEventListener('click', async () => {
    const login = $('#gift-login').value.trim();
    if (!login) {
      toast('Укажите ник зрителя (логин Twitch)');
      return;
    }
    const count = Math.max(1, Math.min(50, Number($('#gift-count').value) || 1));
    try {
      const res = await twitchFetch('api/packs/gift', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user_login: login, count }),
      });
      const st = $('#gift-status');
      if (st) st.textContent = res.opened ? `Подарено и открыто на стриме: ${res.opened}` : `У @${res.user_login} теперь пачек: ${res.packs}`;
      toast(res.opened ? `Подарено пачек: ${res.opened} — открывается на стриме` : `Подарено пачек: ${count} зрителю @${res.user_login}`);
    } catch (err) {
      toast('Не удалось подарить: ' + err.message);
    }
  });

  $('#twitch-enabled').addEventListener('change', async (e) => {
    try {
      const status = await twitchFetch('api/twitch/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: e.target.checked }),
      });
      state.twitch.status = status;
      renderTwitchStatus(status);
    } catch (err) {
      toast(err.message);
    }
  });

  $('#twitch-simulate').addEventListener('click', () => {
    const user = $('#twitch-test-user').value.trim() || 'Зритель';
    drawCardFor(user, { reward: 'Тест (локально)' });
  });

  $('#twitch-simulate-real').addEventListener('click', async () => {
    const user = $('#twitch-test-user').value.trim() || 'Зритель';
    try {
      await twitchFetch('api/twitch/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user_name: user }),
      });
      toast('Тестовая награда отправлена через сервер');
    } catch (err) {
      toast('Сервер недоступен: ' + err.message);
    }
  });

  // --- Бот twitchcardsbot настраивается владельцем сервиса (страница /owner-bot), стримерам входить в него не нужно ---
  $('#chatbot-announce').addEventListener('change', async (e) => {
    try {
      const status = await twitchFetch('api/twitch/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_announce_enabled: e.target.checked }),
      });
      state.twitch.status = status;
      toast(e.target.checked ? 'Объявления в чате включены' : 'Объявления в чате выключены');
    } catch (err) {
      toast('Ошибка: ' + err.message);
    }
  });

  $('#chatbot-replies').addEventListener('change', async (e) => {
    try {
      const status = await twitchFetch('api/twitch/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_bot_replies: e.target.checked }),
      });
      state.twitch.status = status;
      toast(e.target.checked ? 'Ответы бота на команды включены' : 'Ответы бота на команды выключены');
    } catch (err) {
      toast('Ошибка: ' + err.message);
    }
  });

  // периодически обновляем только статусы (не трогая поля формы), пока открыта вкладка «Твич»
  setInterval(async () => {
    if (location.hash !== '#twitch' || !state.twitch.status) return;
    if (!twitchServerAvailable()) return;
    try {
      const status = await twitchFetch('api/twitch/status');
      state.twitch.status = status;
      renderTwitchStatus(status);
      renderChatStatus(status);
      renderChatBotStatus(status);
    } catch { /* ignore */ }
  }, 15000);
}

async function refreshRewards(silent = false) {
  try {
    const data = await twitchFetch('api/twitch/rewards');
    const status = state.twitch.status || {};
    const rewards = data.rewards || [];
    if (state.twitch.status) state.twitch.status.rewards = rewards;
    renderRewards(rewards, status.reward_id);
    renderPackRewards(rewards, status.pack_reward_id);
    if (!silent) {
      toast(rewards.length
        ? `Наград: ${rewards.length}`
        : 'Наград нет — нажмите «Создать награду» (награда с «Пачка» в названии попадёт в слот пачки)');
    }
  } catch (err) {
    renderRewards([], (state.twitch.status || {}).reward_id, err.message);
    renderPackRewards([], (state.twitch.status || {}).pack_reward_id, err.message);
    if (!silent) toast('Не удалось получить награды: ' + err.message);
  }
}

init();
})();




