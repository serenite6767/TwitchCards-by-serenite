// TwitchCards — хранилище карточек (IndexedDB) и настроек (localStorage)
(() => {
'use strict';


const RARITIES = {
  gray:   { id: 'gray',   label: 'Обычная',      plural: 'Обычные',      color: '#9aa4b2' },
  blue:   { id: 'blue',   label: 'Редкая',       plural: 'Редкие',       color: '#5b93ff' },
  purple: { id: 'purple', label: 'Эпическая',    plural: 'Эпические',    color: '#ad6bff' },
  yellow: { id: 'yellow', label: 'Легендарная',  plural: 'Легендарные',  color: '#ffc94a' },
};
const RARITY_ORDER = ['gray', 'blue', 'purple', 'yellow'];

const DB_NAME = 'twitchcards';
const DB_VERSION = 1;
const STORE = 'cards';
const SETTINGS_KEY = 'twitchcards:settings';
const MSG_KEY = 'twitchcards:message';
const DEFAULT_SETTINGS = { duration: 6, pos: 'center' };

let dbPromise = null;

function openDB() {
  if (!dbPromise) {
    dbPromise = new Promise((resolve, reject) => {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE)) {
          const store = db.createObjectStore(STORE, { keyPath: 'id' });
          store.createIndex('rarity', 'rarity');
          store.createIndex('createdAt', 'createdAt');
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }
  return dbPromise;
}

async function getAllCards() {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const req = db.transaction(STORE, 'readonly').objectStore(STORE).getAll();
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => reject(req.error);
  });
}

async function addCards(cards) {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, 'readwrite');
    const store = tx.objectStore(STORE);
    cards.forEach((card) => store.put(card));
    tx.oncomplete = () => resolve(cards.length);
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

async function deleteCard(id) {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, 'readwrite');
    tx.objectStore(STORE).delete(id);
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error);
  });
}

async function updateCard(card) {
  return addCards([card]);
}

async function clearCards() {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, 'readwrite');
    tx.objectStore(STORE).clear();
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error);
  });
}

// --- Настройки показа ---

function getSettings() {
  try {
    return { ...DEFAULT_SETTINGS, ...JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}') };
  } catch {
    return { ...DEFAULT_SETTINGS };
  }
}

function saveSettings(patch) {
  const next = { ...getSettings(), ...patch };
  try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(next)); } catch { /* ignore */ }
  return next;
}

// --- Связь с оверлеем (BroadcastChannel + localStorage как запасной канал) ---

let channel = null;
try { channel = new BroadcastChannel('twitchcards'); } catch { /* не поддерживается */ }

  // Комната стримера: у админки ВСЕГДА своя уникальная комната (общий 'default' не используется).
  const _qs = new URLSearchParams(location.search);
  const _isAdmin = !/overlay\.html|viewer\.html/.test(location.pathname);
  const _urlRoom = (_qs.get('room') || '').trim().toLowerCase().replace(/[^a-z0-9_-]/g, '').slice(0, 32);
  let _room = '';
  if (_urlRoom && _urlRoom !== 'default') {
    _room = _urlRoom;
  } else if (_isAdmin) {
    try { _room = localStorage.getItem('tc_room') || ''; } catch { _room = ''; }
    if (_room === 'default') _room = ''; // старый общий room больше не используем
    if (!_room) _room = 'r' + Math.random().toString(36).slice(2, 10);
  } else {
    _room = _urlRoom || 'default';
  }
  if (_isAdmin) {
    try { localStorage.setItem('tc_room', _room); } catch { /* ignore */ }
  }
  window.TC_ROOM = _room;
  window.TCWithRoom = (path) => {
    const sep = path.indexOf('?') === -1 ? '?' : '&';
    return path + sep + 'room=' + encodeURIComponent(window.TC_ROOM || 'default');
  };

function sendToOverlays(msg) {
  const payload = { ...msg, id: uid(), ts: Date.now() };
  // Тот же браузер (превью в админке): BroadcastChannel + localStorage
  try { channel && channel.postMessage(payload); } catch { /* ignore */ }
  try { localStorage.setItem(MSG_KEY, JSON.stringify(payload)); } catch { /* слишком большая картинка — уйдёт через канал ниже */ }
  // Другой браузер (OBS): релей на локальном сервере server.py (своя комната)
  if (location.protocol === 'http:' || location.protocol === 'https:') {
    try {
      const url = window.TCWithRoom ? window.TCWithRoom('api/send') : 'api/send';
      fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      }).catch(() => { /* сервер не запущен — останутся только локальные каналы */ });
    } catch { /* ignore */ }
  }
  return payload;
}

// --- Утилиты ---

function uid() {
  if (globalThis.crypto && crypto.randomUUID) return crypto.randomUUID();
  return Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
}

function compressImage(file, maxSide = 1000, quality = 0.9) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      URL.revokeObjectURL(url);
      const scale = Math.min(1, maxSide / Math.max(img.naturalWidth, img.naturalHeight));
      const w = Math.max(1, Math.round(img.naturalWidth * scale));
      const h = Math.max(1, Math.round(img.naturalHeight * scale));
      const canvas = document.createElement('canvas');
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext('2d');
      ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(img, 0, 0, w, h);
      let dataUrl = canvas.toDataURL('image/webp', quality);
      if (!dataUrl.startsWith('data:image/webp')) dataUrl = canvas.toDataURL('image/jpeg', quality);
      resolve(dataUrl);
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error('Не удалось прочитать изображение'));
    };
    img.src = url;
  });
}

function detectRarityFromName(name = '') {
  const n = name.toLowerCase();
  if (/(yellow|gold|жёлт|желт|легенд|legend)/.test(n)) return 'yellow';
  if (/(purple|violet|фиолет|эпик|epic)/.test(n)) return 'purple';
  if (/(blue|син|редк|rare)/.test(n)) return 'blue';
  if (/(gray|grey|сер|обыч|об[ыи]ч|common)/.test(n)) return 'gray';
  return null;
}

// Экспорт в глобальный namespace для классических скриптов (работает и по file://)
window.TCStore = {
  RARITIES, RARITY_ORDER, MSG_KEY, DEFAULT_SETTINGS,
  openDB, getAllCards, addCards, deleteCard, updateCard, clearCards,
  getSettings, saveSettings, sendToOverlays, uid, compressImage, detectRarityFromName,
};
})();
