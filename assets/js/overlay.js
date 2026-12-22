// TwitchCards — оверлей для OBS (прозрачный фон, красивый показ карточек)
(() => {
'use strict';


// Классический скрипт (не модуль), чтобы работал и при открытии файла напрямую.
const { RARITIES, getAllCards, getSettings, MSG_KEY } = window.TCStore;

const params = new URLSearchParams(location.search);
if (params.has('preview')) document.body.classList.add('is-preview');
const ROOM = (params.get('room') || 'default').trim().toLowerCase().replace(/[^a-z0-9_-]/g, '') || 'default';

let settings = getSettings();
if (params.get('duration')) settings.duration = Number(params.get('duration')) || settings.duration;
if (params.get('pos')) settings.pos = params.get('pos');

// Вид карточки (анимация / шрифт / сила тени) — из URL или настроек админки
const VIS = {
  anim: params.get('anim') || (settings.overlay && settings.overlay.anim) || 'pop',
  font: params.get('font') || (settings.overlay && settings.overlay.font) || 'system',
  shadow: params.get('shadow') || (settings.overlay && settings.overlay.shadow),
  back: params.get('back') || (settings.overlay && settings.overlay.back) || 'classic',
};

function applyVisual() {
  document.body.dataset.anim = VIS.anim || 'pop';
  document.body.dataset.font = VIS.font || 'system';
  document.body.dataset.back = VIS.back || 'classic';
  const sh = Number(VIS.shadow);
  const alpha = Math.max(0, Math.min(1, (isNaN(sh) || VIS.shadow === undefined || VIS.shadow === null ? 60 : sh) / 100));
  document.documentElement.style.setProperty('--shadow-alpha', alpha.toFixed(2));
}
applyVisual();

const stage = document.getElementById('stage');
const queue = [];
let showing = false;
let hideTimer = null;
let currentEl = null;

const PARTICLE_COUNT = { gray: 0, blue: 7, purple: 12, yellow: 18 };

function clampDuration(value) {
  return Math.min(30000, Math.max(1200, (Number(value) || 6) * 1000));
}

function applyPosition() {
  document.body.dataset.pos = settings.pos || 'center';
}
applyPosition();

// ===== Очередь показов =====

let showToken = 0;
let packTimers = [];

function clearPackTimers() {
  packTimers.forEach((t) => clearTimeout(t));
  packTimers = [];
}

function pushCard(card, duration) {
  if (!card || !card.image) return;
  queue.push({ kind: 'card', card, duration });
  if (queue.length > 20) queue.splice(0, queue.length - 20);
  if (!showing) next();
}

function pushPack(pack) {
  if (!pack || !Array.isArray(pack.cards) || !pack.cards.length) return;
  queue.push({
    kind: 'pack',
    cards: pack.cards,
    user: pack.user || '',
    duration: pack.duration,
    holdMs: pack.holdMs,
  });
  if (queue.length > 20) queue.splice(0, queue.length - 20);
  if (!showing) next();
}

function next() {
  clearTimeout(hideTimer);
  if (!queue.length) {
    showing = false;
    return;
  }
  showing = true;
  const item = queue.shift();
  if (item.kind === 'pack') {
    showPack(item);
    return;
  }
  showCard(item.card, item.duration);
}

function clearAll() {
  queue.length = 0;
  clearTimeout(hideTimer);
  clearPackTimers();
  showToken += 1;
  showing = false;
  if (currentEl) {
    const el = currentEl;
    currentEl = null;
    el.classList.remove('is-in');
    el.classList.add('is-out');
    setTimeout(() => el.remove(), 450);
  }
}

function hideCurrent() {
  clearTimeout(hideTimer);
  if (!currentEl) {
    showing = false;
    return;
  }
  const el = currentEl;
  currentEl = null;
  el.classList.remove('is-in');
  el.classList.add('is-out');
  setTimeout(() => {
    el.remove();
    if (queue.length) next();
    else showing = false;
  }, 420);
}

// ===== Анимация открытия пачки: пачка выезжает, раскрывается, из неё по очереди выходят карты =====

function showPack(item) {
  const token = showToken;
  const el = document.createElement('div');
  el.className = 'pack-show';
  el.dataset.rarity = 'yellow';

  const glow = document.createElement('div');
  glow.className = 'pack-glow';
  const rays = document.createElement('div');
  rays.className = 'pack-rays';
  const box = document.createElement('div');
  box.className = 'pack-box-visual';
  const logo = document.createElement('div');
  logo.className = 'pack-logo';
  logo.textContent = 'TC';
  const shine = document.createElement('div');
  shine.className = 'pack-shine';
  box.append(logo, shine);
  const flash = document.createElement('div');
  flash.className = 'pack-flash';
  const label = document.createElement('div');
  label.className = 'pack-caption';
  label.textContent = item.user ? `пачка · ${item.user}` : 'пачка';

  el.append(glow, rays, box, flash, label);
  stage.appendChild(el);
  currentEl = el;

  requestAnimationFrame(() => requestAnimationFrame(() => el.classList.add('is-in')));

  const holdMs = Math.max(800, Number(item.holdMs) || 1600);
  clearPackTimers();
  packTimers.push(setTimeout(() => {
    if (token !== showToken) return;
    el.classList.add('is-opening');
  }, holdMs));
  packTimers.push(setTimeout(() => {
    if (token !== showToken) return;
    el.remove();
    if (currentEl === el) currentEl = null;
    const cards = Array.isArray(item.cards) ? item.cards : [];
    for (let i = cards.length - 1; i >= 0; i--) {
      queue.unshift({
        kind: 'card',
        card: { ...cards[i], by: item.user || '', pack: { index: i + 1, total: cards.length } },
        duration: item.duration,
      });
    }
    next();
  }, holdMs + 480));
}

// ===== Отрисовка карточки =====

function showCard(card, durationSec) {
  const rarity = RARITIES[card.rarity] ? card.rarity : 'gray';
  const meta = RARITIES[rarity];

  const el = document.createElement('div');
  el.className = 'reveal';
  el.dataset.rarity = rarity;

  const glow = document.createElement('div');
  glow.className = 'reveal-glow';

  const rays = document.createElement('div');
  rays.className = 'reveal-rays';

  const particles = document.createElement('div');
  particles.className = 'reveal-particles';
  const count = PARTICLE_COUNT[rarity] ?? 0;
  for (let i = 0; i < count; i++) {
    const p = document.createElement('span');
    const angle = Math.random() * Math.PI * 2;
    const dist = 120 + Math.random() * 160;
    p.style.setProperty('--tx', `${(Math.cos(angle) * dist).toFixed(1)}px`);
    p.style.setProperty('--ty', `${(Math.sin(angle) * dist).toFixed(1)}px`);
    p.style.setProperty('--size', `${(3 + Math.random() * 5).toFixed(1)}px`);
    p.style.setProperty('--delay', `${(Math.random() * 0.35).toFixed(2)}s`);
    p.style.setProperty('--dur', `${(0.9 + Math.random() * 0.9).toFixed(2)}s`);
    particles.appendChild(p);
  }

  const cardEl = document.createElement('div');
  cardEl.className = 'reveal-card';
  const front = document.createElement('div');
  front.className = 'reveal-front';
  const img = document.createElement('img');
  img.alt = '';
  img.src = card.image;
  const shine = document.createElement('div');
  shine.className = 'reveal-shine';
  front.append(img, shine);
  const back = document.createElement('div');
  back.className = 'reveal-back';
  cardEl.append(front, back);

  const label = document.createElement('div');
  label.className = 'reveal-label';
  const nameEl = document.createElement('div');
  nameEl.className = 'reveal-name';
  nameEl.textContent = card.name || '';
  const rarityEl = document.createElement('div');
  rarityEl.className = 'reveal-rarity';
  const dot = document.createElement('i');
  dot.className = 'dot';
  dot.style.background = meta.color;
  rarityEl.append(dot, document.createTextNode(meta.label));
  label.append(nameEl, rarityEl);

  el.append(glow, rays, particles, cardEl, label);
  if (card.by) {
    const byEl = document.createElement('div');
    byEl.className = 'reveal-by';
    byEl.textContent = `выбил ${card.by}`;
    label.appendChild(byEl);
  }
  if (card.pack && card.pack.total) {
    const packEl = document.createElement('div');
    packEl.className = 'reveal-pack';
    packEl.textContent = `пачка · ${card.pack.index} / ${card.pack.total}`;
    label.appendChild(packEl);
  }
  stage.appendChild(el);
  currentEl = el;

  // Запуск анимации появления. Основной путь — rAF, но если кадры
  // не рисуются (фоновая вкладка, OBS), сработает таймер-подстраховка.
  let started = false;
  const start = () => {
    if (started) return;
    started = true;
    el.classList.add('is-in');
  };
  requestAnimationFrame(() => requestAnimationFrame(start));
  setTimeout(start, 90);

  hideTimer = setTimeout(hideCurrent, clampDuration(durationSec || settings.duration));
}

// ===== Приём команд из админки (BroadcastChannel + localStorage) =====

const seen = new Set();

function handleMessage(msg) {
  if (!msg || typeof msg !== 'object') return;
  if (msg.id) {
    if (seen.has(msg.id)) return;
    seen.add(msg.id);
    if (seen.size > 300) seen.clear();
  }
  if (msg.type === 'pack' && Array.isArray(msg.cards)) {
    pushPack(msg);
  } else if (msg.type === 'reveal' && msg.card) {
    pushCard(msg.card, msg.duration);
  } else if (msg.type === 'clear') {
    clearAll();
  } else if (msg.type === 'settings' && msg.settings) {
    const s = msg.settings;
    settings = { ...settings, ...s, overlay: { ...(settings.overlay || {}), ...(s.overlay || {}) } };
    if (s.overlay) {
      if (s.overlay.anim) VIS.anim = s.overlay.anim;
      if (s.overlay.font) VIS.font = s.overlay.font;
      if (s.overlay.shadow !== undefined) VIS.shadow = s.overlay.shadow;
      if (s.overlay.back) VIS.back = s.overlay.back;
      applyVisual();
    }
    applyPosition();
  }
}

let channel = null;
try { channel = new BroadcastChannel('twitchcards'); } catch { /* не поддерживается */ }
if (channel) channel.addEventListener('message', (e) => handleMessage(e.data));

window.addEventListener('storage', (e) => {
  if (e.key !== MSG_KEY || !e.newValue) return;
  try { handleMessage(JSON.parse(e.newValue)); } catch { /* ignore */ }
});

// Клавиша Escape (если окно в фокусе) — скрыть текущую карточку
window.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') clearAll();
});

// ===== Релей через локальный сервер (server.py) =====
// Нужен, потому что OBS Browser Source — отдельный браузер, и BroadcastChannel /
// localStorage из Chrome/Edge до него не доходят. Оверлей long-polling-ом
// забирает команды с сервера.

function startRelayPolling() {
  if (location.protocol !== 'http:' && location.protocol !== 'https:') return;
  let since = 0;
  let skipHistory = true;

  const loop = async () => {
    while (true) {
      try {
        const res = await fetch(`api/poll?since=${since}&room=${encodeURIComponent(ROOM)}`, { cache: 'no-store' });
        if (res.ok) {
          const data = await res.json();
          if (typeof data.seq === 'number') since = data.seq;
          if (Array.isArray(data.messages)) {
            if (skipHistory) {
              // при загрузке страницы не проигрываем старые команды
              skipHistory = false;
            } else {
              data.messages.forEach((msg) => handleMessage(msg));
            }
          }
        }
      } catch (err) {
        // сервер недоступен или перезапущен — ждём и пробуем снова
        await new Promise((resolve) => setTimeout(resolve, 500));
      }
    }
  };
  loop();
}

if (!params.has('preview')) startRelayPolling();

// ===== Демо-режим: overlay.html?demo=1 — случайные карточки по кругу =====

function demoCard(rarity) {
  const meta = RARITIES[rarity];
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="300" height="400" viewBox="0 0 300 400">`
    + `<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">`
    + `<stop offset="0" stop-color="${meta.color}"/><stop offset="1" stop-color="#101216"/>`
    + `</linearGradient></defs>`
    + `<rect width="300" height="400" fill="url(#g)"/>`
    + `<text x="150" y="208" font-family="Arial, sans-serif" font-size="24" font-weight="700" fill="#ffffff" text-anchor="middle">DEMO</text>`
    + `</svg>`;
  return {
    name: `Демо-карточка · ${meta.label}`,
    rarity,
    image: 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg),
  };
}

async function startDemo() {
  let cards = [];
  try {
    cards = await Promise.race([
      getAllCards(),
      new Promise((resolve) => setTimeout(() => resolve([]), 1500)),
    ]);
  } catch { cards = []; }
  if (!cards.length) cards = ['gray', 'blue', 'purple', 'yellow'].map(demoCard);
  let index = Math.floor(Math.random() * cards.length);
  const interval = Math.max(1500, (Number(params.get('interval')) || 4) * 1000);
  setTimeout(() => pushCard(cards[index]), 400);
  setInterval(() => {
    index = (index + 1) % cards.length;
    pushCard(cards[index]);
  }, interval);
}

if (params.has('demo')) startDemo();
})();

