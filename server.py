#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TwitchCards — сервер: статика + комнаты (у каждого стримера свои данные) + релей OBS + Twitch + чат + зрители.

Комнаты: все ссылки/API содержат ?room=<id> (по умолчанию 'default').
У каждой комнаты свои: relay-события оверлея, события Twitch, Twitch-конфиг,
чат/бот, сессии и коллекции зрителей — данные разных стримеров не смешиваются.
"""
import json
import os
import random
import re
import secrets
import shutil
import socket
import threading
import time
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from chat import ChatBot, ChatReader
from twitch import TwitchIntegration

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('PORT', '8080'))
PUBLIC_URL = os.environ.get('PUBLIC_URL', '').rstrip('/')
if not PUBLIC_URL:
    _env_domain = os.environ.get('DOMAIN', '').strip().rstrip('/')
    if _env_domain:
        PUBLIC_URL = 'https://' + _env_domain.replace('https://', '').replace('http://', '')
CONFIG_DIR = os.environ.get('DATA_DIR', '').strip() or ('/app/data' if os.path.isdir('/app/data') else ROOT)
try:
    os.makedirs(CONFIG_DIR, exist_ok=True)
except OSError:
    CONFIG_DIR = ROOT
KEEP_MESSAGES = 30
POLL_TIMEOUT = 20.0
REDIRECT_URI = (PUBLIC_URL + '/auth/callback') if PUBLIC_URL else ('http://localhost:%d/auth/callback' % PORT)
OAUTH_REDIRECT = REDIRECT_URI
CODE_TTL = 600
MAX_DROPS_KEPT = 300
PACK_SIZE = 5
DEFAULT_CHANCES = {'gray': 70, 'blue': 20, 'purple': 8, 'yellow': 2}
RARITY_LABELS = {'gray': 'Обычная', 'blue': 'Редкая', 'purple': 'Эпическая', 'yellow': 'Легендарная'}
PACK_CARD_DURATION = 3.5


class Relay:
    def __init__(self):
        self.cond = threading.Condition()
        self.seq = 0
        self.messages = []

    def publish(self, payload):
        with self.cond:
            self.seq += 1
            self.messages.append((self.seq, payload))
            if len(self.messages) > KEEP_MESSAGES:
                self.messages = self.messages[-KEEP_MESSAGES:]
            self.cond.notify_all()
            return self.seq

    def poll(self, since, timeout=POLL_TIMEOUT):
        with self.cond:
            oldest = self.seq - len(self.messages)
            if since < oldest:
                since = oldest
            deadline = time.time() + timeout
            while True:
                new = [(s, m) for (s, m) in self.messages if s > since]
                if new:
                    return self.seq, [m for _, m in new]
                remaining = deadline - time.time()
                if remaining <= 0:
                    return self.seq, []
                self.cond.wait(remaining)


def _load_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    try:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def parse_cookies(header):
    result = {}
    for part in (header or '').split(';'):
        if '=' in part:
            key, value = part.split('=', 1)
            result[key.strip()] = value.strip()
    return result


def viewer_cookie(sid):
    return 'tc_viewer=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000' % sid


def make_login_code():
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return ''.join(secrets.choice(alphabet) for _ in range(6))


ROOM_RE = re.compile(r'[^a-z0-9_-]')


def normalize_room(raw):
    rid = ROOM_RE.sub('', str(raw or '').strip().lower())[:32]
    return rid or 'default'


# ===== Общий аккаунт-бот Twitch (twitchcardsbot): токен хранится один раз для всех комнат =====
BOT_LOGIN_DEFAULT = 'twitchcardsbot'
BOT_FILE = os.path.join(CONFIG_DIR, 'bot_config.json')
_BOT_SAVED = _load_json(BOT_FILE, {})
BOT = {
    'login': BOT_LOGIN_DEFAULT,
    'name': _BOT_SAVED.get('name') or '',
    'access_token': os.environ.get('BOT_ACCESS_TOKEN', '').strip() or _BOT_SAVED.get('access_token') or '',
}
BOT_LOCK = threading.Lock()


def bot_save():
    _save_json(BOT_FILE, BOT)


def notify_all_chat_bots():
    for room in list(ROOMS.values()):
        try:
            room.chat_bot.notify()
        except Exception:
            pass


class Room:
    """Изолированная комната стримера: свои события, Twitch, чат, бот, сессии и выпадения."""

    def __init__(self, room_id):
        self.id = room_id
        self.dir = os.path.join(CONFIG_DIR, 'rooms', room_id)
        try:
            os.makedirs(self.dir, exist_ok=True)
        except OSError:
            self.dir = CONFIG_DIR
        self.state_lock = threading.Lock()
        self.relay = Relay()
        self.twitch_events = Relay()
        cfg_path = os.path.join(self.dir, 'twitch_config.json')
        self.twitch = TwitchIntegration(
            cfg_path, REDIRECT_URI,
            self._on_twitch_event, implicit_redirect_uri=OAUTH_REDIRECT)
        self.sessions_file = os.path.join(self.dir, 'viewer_sessions.json')
        self.drops_file = os.path.join(self.dir, 'viewer_drops.json')
        self.packs_file = os.path.join(self.dir, 'viewer_packs.json')
        self.cards_file = os.path.join(self.dir, 'cards.json')
        self.cards_img_dir = os.path.join(self.dir, 'card_images')
        try:
            os.makedirs(self.cards_img_dir, exist_ok=True)
        except OSError:
            pass
        self.sessions = _load_json(self.sessions_file, {})
        self.drops = _load_json(self.drops_file, [])
        drops_changed = False
        for d in self.drops:
            if isinstance(d, dict) and not d.get('id'):
                d['id'] = secrets.token_urlsafe(8)
                drops_changed = True
        if drops_changed:
            _save_json(self.drops_file, self.drops)
        self.packs = _load_json(self.packs_file, {})
        self.cards = _load_json(self.cards_file, [])
        self.settings_file = os.path.join(self.dir, 'settings.json')
        self.settings = _load_json(self.settings_file, {})
        self.chances = self._normalize_chances(self.settings.get('rarity_chances'))
        self.login_codes = {}
        self.chat_cooldowns = {}
        self.chat_connected = False
        self.chat_info = 'Канал не указан'
        self.chat_bot_connected = False
        self.chat_bot_info = 'Бот не подключён'
        self.chat = ChatReader(self._chat_settings, self._on_chat_message, self._on_chat_status)
        self.chat_bot = ChatBot(self._chatbot_settings, self._on_chatbot_status)
        self.chat.start()
        self.chat_bot.start()

    def _chat_settings(self):
        with self.twitch.lock:
            return {'channel': self.twitch.config.get('channel_login', '')}

    def _on_chat_status(self, connected, info):
        self.chat_connected = connected
        self.chat_info = info

    def _chatbot_settings(self):
        with self.twitch.lock:
            channel = self.twitch.config.get('channel_login', '')
        with BOT_LOCK:
            login = BOT.get('login') or BOT_LOGIN_DEFAULT
            token = BOT.get('access_token') or ''
        return {'channel': channel, 'login': login, 'token': token, 'enabled': bool(token)}

    def _on_chatbot_status(self, connected, info):
        self.chat_bot_connected = connected
        self.chat_bot_info = info

    def _on_chat_message(self, msg):
        try:
            handle_chat_message(self, msg)
        except Exception:
            pass

    def create_session(self, user):
        sid = secrets.token_urlsafe(24)
        with self.state_lock:
            self.sessions[sid] = {'user': user, 'ts': int(time.time())}
            _save_json(self.sessions_file, self.sessions)
        return sid

    def viewer_by_sid(self, sid):
        with self.state_lock:
            sess = self.sessions.get(sid)
        return sess.get('user') if sess else None

    def drop_session(self, sid):
        with self.state_lock:
            self.sessions.pop(sid, None)
            _save_json(self.sessions_file, self.sessions)

    def cleanup_codes(self):
        now = time.time()
        for code in list(self.login_codes.keys()):
            entry = self.login_codes.get(code)
            if not entry or now - entry.get('ts', 0) > CODE_TTL:
                self.login_codes.pop(code, None)

    def add_drop(self, entry):
        if isinstance(entry, dict) and not entry.get('id'):
            entry['id'] = secrets.token_urlsafe(8)
        with self.state_lock:
            self.drops.append(entry)
            if len(self.drops) > MAX_DROPS_KEPT:
                del self.drops[:-MAX_DROPS_KEPT]
            _save_json(self.drops_file, self.drops)

    def delete_drop(self, uid_set, drop_id):
        with self.state_lock:
            before = len(self.drops)
            self.drops = [d for d in self.drops if not (d.get('id') == drop_id and d.get('user_id') in uid_set)]
            removed = before - len(self.drops)
            if removed:
                _save_json(self.drops_file, self.drops)
            mine = [d for d in self.drops if d.get('user_id') in uid_set]
        return bool(removed), mine

    def add_gift(self, login, count):
        key = str(login or '').strip().lower().lstrip('@')
        if not key:
            return 0
        try:
            count = max(1, min(50, int(count)))
        except (TypeError, ValueError):
            count = 1
        with self.state_lock:
            self.packs[key] = int(self.packs.get(key, 0)) + count
            _save_json(self.packs_file, self.packs)
            return self.packs[key]

    def get_packs(self, login):
        key = str(login or '').strip().lower()
        with self.state_lock:
            return int(self.packs.get(key, 0))

    def take_pack(self, login):
        key = str(login or '').strip().lower()
        with self.state_lock:
            cur = int(self.packs.get(key, 0))
            if cur <= 0:
                return False
            if cur == 1:
                self.packs.pop(key, None)
            else:
                self.packs[key] = cur - 1
            _save_json(self.packs_file, self.packs)
            return True

    # ----- Коллекция карточек стримера (хранится на сервере, переживает передеплой) -----

    def save_card(self, card):
        import base64
        cid = re.sub(r'[^A-Za-z0-9_-]', '', str((card or {}).get('id') or ''))[:64]
        if not cid:
            return None
        name = str(card.get('name') or 'Без названия')[:120]
        rarity = str(card.get('rarity') or 'gray')
        if rarity not in ('gray', 'blue', 'purple', 'yellow'):
            rarity = 'gray'
        image = str(card.get('image') or '')
        ext = 'webp'
        raw = b''
        if image.startswith('data:') and ',' in image:
            header, b64 = image.split(',', 1)
            if 'image/png' in header:
                ext = 'png'
            elif 'image/jpeg' in header or 'image/jpg' in header:
                ext = 'jpg'
            try:
                raw = base64.b64decode(b64)
            except Exception:
                raw = b''
        try:
            created = int(card.get('createdAt') or int(time.time() * 1000))
        except (TypeError, ValueError):
            created = int(time.time() * 1000)
        try:
            chance = max(0, min(100, int(round(float(card.get('chance', 100))))))
        except (TypeError, ValueError):
            chance = 100
        with self.state_lock:
            if raw:
                try:
                    with open(os.path.join(self.cards_img_dir, '%s.%s' % (cid, ext)), 'wb') as f:
                        f.write(raw)
                except OSError:
                    pass
            entry = {'id': cid, 'name': name, 'rarity': rarity, 'ext': ext, 'createdAt': created, 'chance': chance}
            self.cards = [c for c in self.cards if c.get('id') != cid]
            self.cards.append(entry)
            _save_json(self.cards_file, self.cards)
        return entry

    def update_card(self, cid, patch):
        cid = re.sub(r'[^A-Za-z0-9_-]', '', str(cid or ''))[:64]
        if not cid or not isinstance(patch, dict):
            return None
        with self.state_lock:
            entry = next((c for c in self.cards if c.get('id') == cid), None)
            if not entry:
                return None
            if 'name' in patch:
                entry['name'] = str(patch.get('name') or 'Без названия')[:120]
            if 'rarity' in patch:
                rr = str(patch.get('rarity') or 'gray')
                if rr not in ('gray', 'blue', 'purple', 'yellow'):
                    rr = 'gray'
                entry['rarity'] = rr
            if 'chance' in patch:
                try:
                    entry['chance'] = max(0, min(100, int(round(float(patch.get('chance'))))))
                except (TypeError, ValueError):
                    pass
            _save_json(self.cards_file, self.cards)
            return dict(entry)

    def delete_card(self, cid):
        cid = re.sub(r'[^A-Za-z0-9_-]', '', str(cid or ''))[:64]
        if not cid:
            return
        with self.state_lock:
            self.cards = [c for c in self.cards if c.get('id') != cid]
            _save_json(self.cards_file, self.cards)
        for ext in ('webp', 'png', 'jpg'):
            try:
                os.remove(os.path.join(self.cards_img_dir, '%s.%s' % (cid, ext)))
            except OSError:
                pass

    def cards_public(self):
        out = []
        with self.state_lock:
            items = list(self.cards)
        for c in sorted(items, key=lambda x: x.get('createdAt') or 0, reverse=True):
            ch = c.get('chance')
            try:
                ch = 100 if ch is None else max(0, min(100, int(round(float(ch)))))
            except (TypeError, ValueError):
                ch = 100
            out.append({
                'id': c.get('id'),
                'name': c.get('name') or 'Без названия',
                'rarity': c.get('rarity') or 'gray',
                'createdAt': c.get('createdAt') or 0,
                'chance': ch,
                'image': '/api/card-image?room=%s&id=%s' % (self.id, c.get('id')),
            })
        return out

    def card_image(self, cid):
        cid = re.sub(r'[^A-Za-z0-9_-]', '', str(cid or ''))[:64]
        if not cid:
            return None, None
        with self.state_lock:
            entry = next((c for c in self.cards if c.get('id') == cid), None)
        if not entry:
            return None, None
        ext = entry.get('ext') or 'webp'
        path = os.path.join(self.cards_img_dir, '%s.%s' % (cid, ext))
        if not os.path.isfile(path):
            return None, None
        mime = {'webp': 'image/webp', 'png': 'image/png', 'jpg': 'image/jpeg'}.get(ext, 'application/octet-stream')
        return path, mime

    def viewer_user_by_login(self, login):
        key = str(login or '').strip().lower()
        if not key:
            return None
        with self.state_lock:
            for sess in self.sessions.values():
                u = (sess or {}).get('user') or {}
                if (u.get('login') or '').lower() == key:
                    return u
        return None

    # ----- Моментальная выдача на сервере (пачка/карта сразу на оверлей, без админки) -----

    def _on_twitch_event(self, payload):
        """События погашения наград: если коллекция есть на сервере — обрабатываем сразу здесь."""
        try:
            if payload.get('type') == 'twitch-redeem' and payload.get('redemption'):
                if self.cards:
                    self.server_handle_redeem(payload.get('redemption') or {})
                    return
        except Exception:
            pass
        self.twitch_events.publish(payload)

    # ----- Шансы редкостей (настраиваются в админке, хранятся в rooms/<room>/settings.json) -----

    @staticmethod
    def _normalize_chances(raw):
        out = dict(DEFAULT_CHANCES)
        if isinstance(raw, dict):
            for key in out:
                if key in raw:
                    try:
                        out[key] = max(0, min(100, int(round(float(raw[key])))))
                    except (TypeError, ValueError):
                        pass
        return out

    def save_chances(self, raw):
        with self.state_lock:
            self.chances = self._normalize_chances(raw)
            self.settings['rarity_chances'] = self.chances
            _save_json(self.settings_file, self.settings)
            return dict(self.chances)

    def _roll_rarity(self, cards):
        present = {c.get('rarity') for c in cards}
        with self.state_lock:
            chances = dict(self.chances)
        entries = [(r, w) for r, w in chances.items() if r in present and w > 0]
        if not entries:
            entries = [(r, DEFAULT_CHANCES.get(r, 1)) for r in chances if r in present]
        if not entries:
            return None
        total = sum(w for _, w in entries)
        x = random.uniform(0, total)
        for r, w in entries:
            x -= w
            if x <= 0:
                return r
        return entries[-1][0]

    def _server_drop(self, user_id, user_login, user_name, card):
        if not user_id:
            return
        self.add_drop({
            'user_id': user_id,
            'user_login': user_login,
            'user_name': user_name,
            'card': {
                'id': card.get('id') or '',
                'name': card.get('name') or '',
                'rarity': card.get('rarity') or 'gray',
                'image': card.get('image') or '',
            },
            'ts': int(time.time()),
        })

    def _server_announce(self, text):
        try:
            with self.twitch.lock:
                enabled = bool(self.twitch.config.get('chat_announce_enabled', True))
            if enabled:
                self.chat_bot.send(text)
        except Exception:
            pass

    @staticmethod
    def _pick_weighted(pool):
        weights = []
        for c in pool:
            try:
                weights.append(max(0, min(100, int(round(float(c.get('chance', 100)))))))
            except (TypeError, ValueError):
                weights.append(100)
        total = sum(weights)
        if total <= 0:
            return random.choice(pool)
        x = random.uniform(0, total)
        for c, w in zip(pool, weights):
            x -= w
            if x <= 0:
                return c
        return pool[-1]

    def server_handle_redeem(self, r):
        cards = self.cards_public()
        if not cards:
            return False
        pool_cards = []
        for c in cards:
            ch = c.get('chance')
            try:
                ch = 100 if ch is None else max(0, min(100, int(round(float(ch)))))
            except (TypeError, ValueError):
                ch = 100
            pool_cards.append({'id': c['id'], 'name': c['name'], 'rarity': c['rarity'],
                               'chance': ch, 'image': c['image']})
        name = r.get('user_name') or r.get('user_login') or 'Зритель'
        user_id = r.get('user_id') or ''
        user_login = r.get('user_login') or ''
        mention = '@' + user_login if user_login else name
        kind = r.get('kind') or 'card'
        if kind == 'pack':
            picked = []
            for _ in range(PACK_SIZE):
                rarity = self._roll_rarity(pool_cards)
                pool = [c for c in pool_cards if c['rarity'] == rarity] or pool_cards
                picked.append(dict(self._pick_weighted(pool)))
            self.relay.publish({
                'type': 'pack',
                'user': name,
                'login': user_login,
                'duration': PACK_CARD_DURATION,
                'holdMs': 1600,
                'cards': picked,
            })
            for c in picked:
                self._server_drop(user_id, user_login, name, c)
            preview = ', '.join('«%s» (%s)' % (c['name'], RARITY_LABELS.get(c['rarity'], '')) for c in picked)
            self._server_announce('%s открывает пачку из %d карт: %s' % (mention, len(picked), preview))
        else:
            # одна карточка: редкость по шансам, затем карта по её шансу внутри редкости
            rar = self._roll_rarity(pool_cards)
            pool = [c for c in pool_cards if c['rarity'] == rar] or pool_cards
            c = dict(self._pick_weighted(pool))
            self.relay.publish({
                'type': 'reveal',
                'card': {'id': c['id'], 'name': c['name'], 'rarity': c['rarity'], 'image': c['image'], 'by': name},
            })
            self._server_drop(user_id, user_login, name, c)
            self._server_announce('%s выбивает карточку «%s» · %s' % (mention, c['name'], RARITY_LABELS.get(c['rarity'], '')))
        if r.get('redemption_id'):
            try:
                self.twitch.fulfill(r['redemption_id'], r.get('reward_id') or None)
            except Exception:
                pass
        return True

    def status(self):
        st = self.twitch.public_status()
        st['chat_connected'] = self.chat_connected
        st['chat_info'] = self.chat_info
        with BOT_LOCK:
            st['chat_bot_login'] = BOT.get('login') or BOT_LOGIN_DEFAULT
            st['chat_bot_name'] = BOT.get('name') or ''
            st['chat_bot_ready'] = bool(BOT.get('access_token'))
        st['chat_bot_connected'] = self.chat_bot_connected
        st['chat_bot_info'] = self.chat_bot_info
        st['oauth_redirect'] = OAUTH_REDIRECT
        st['room'] = self.id
        return st


ROOMS = {}
ROOMS_LOCK = threading.Lock()
STATE_ROOMS = {}
STATE_ROOMS_LOCK = threading.Lock()


def _claim_legacy_config(room_id):
    """Старый однопользовательский twitch_config.json переносим ровно в одну (первую) комнату."""
    marker = os.path.join(CONFIG_DIR, '.rooms_migrated')
    if os.path.exists(marker):
        return
    try:
        room_dir = os.path.join(CONFIG_DIR, 'rooms', room_id)
        os.makedirs(room_dir, exist_ok=True)
        legacy = os.path.join(CONFIG_DIR, 'twitch_config.json')
        dst = os.path.join(room_dir, 'twitch_config.json')
        if os.path.isfile(legacy) and not os.path.exists(dst):
            shutil.copyfile(legacy, dst)
        with open(marker, 'w', encoding='utf-8') as f:
            f.write(room_id)
    except Exception:
        pass


def get_room(room_id):
    rid = normalize_room(room_id)
    with ROOMS_LOCK:
        room = ROOMS.get(rid)
        if room is None:
            _claim_legacy_config(rid)
            room = Room(rid)
            ROOMS[rid] = room
        return room


def remember_oauth_state(url, room_id):
    try:
        state = parse_qs(urlparse(url).query).get('state', [''])[0]
    except Exception:
        state = ''
    if state:
        with STATE_ROOMS_LOCK:
            if len(STATE_ROOMS) > 500:
                STATE_ROOMS.clear()
            STATE_ROOMS[state] = room_id
    return state


def resolve_oauth_state(state):
    with STATE_ROOMS_LOCK:
        return STATE_ROOMS.pop(str(state or ''), None)


def viewer_page_url(room_id):
    base = PUBLIC_URL if PUBLIC_URL else ('http://localhost:%d' % PORT)
    return '%s/viewer.html?room=%s' % (base, room_id)


def bot_reply(room, text):
    try:
        with room.twitch.lock:
            replies_on = bool(room.twitch.config.get('chat_bot_replies', True))
        if replies_on:
            room.chat_bot.send(text)
    except Exception:
        pass


def handle_chat_message(room, msg):
    text = (msg.get('text') or '').strip()
    if not text:
        return
    login = msg.get('login') or ''
    name = msg.get('name') or login or 'Зритель'
    mention = '@' + login if login else name
    # 1) Вход зрителя: сообщение с кодом из viewer.html
    tokens = [t.strip('.,!?;:()').upper() for t in text.split()]
    with room.state_lock:
        room.cleanup_codes()
        for token in tokens:
            entry = room.login_codes.get(token)
            if entry and not entry.get('user'):
                entry['user'] = {
                    'id': msg.get('user_id') or login or '',
                    'login': login,
                    'name': name,
                }
                bot_reply(room, '%s, вход подтверждён — твои карточки: %s' % (mention, viewer_page_url(room.id)))
                return
    low = text.lower()
    words = low.split()
    first = words[0].rstrip('.,!?;:()') if words else ''
    # 2) Команды-справка — бот отвечает всем (карточки выдаются только за баллы канала)
    if first in ('!помощь', '!help', '!команды', '!хелп'):
        bot_reply(room, '%s, команды: !мои — мои карточки; !помощь — эта справка. Карточки выбиваются за баллы канала на стриме.' % mention)
        return
    if first in ('!мои', '!карточки', '!cards', '!коллекция'):
        bot_reply(room, '%s, мои карточки (вход через Twitch): %s' % (mention, viewer_page_url(room.id)))
        return


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def _json(self, code, obj, set_cookie=None):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        if set_cookie:
            self.send_header('Set-Cookie', set_cookie)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _implicit_landing(self):
        """Страница-обработчик возврата Implicit Flow: токен приходит в #access_token=..."""
        body = '''<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TwitchCards — вход через Twitch</title>
<link rel="icon" href="data:,">
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0d0e11;color:#e9ebef;font-family:system-ui,"Segoe UI",Arial,sans-serif}.box{max-width:540px;padding:28px;text-align:center}a{color:#7ea6ff}p{line-height:1.6}</style>
</head><body><div class="box"><h2>TwitchCards</h2><p id="s">Обработка входа через Twitch…</p><p><a href="/">На главную</a></p></div>
<script>
(function () {
  var msg = document.getElementById('s');
  var hash = location.hash ? location.hash.slice(1) : '';
  var p = new URLSearchParams(hash);
  var token = p.get('access_token') || '';
  var st = p.get('state') || '';
  var err = p.get('error_description') || p.get('error') || '';
  if (!token) {
    msg.textContent = err ? ('Twitch: ' + err) : 'Токен не получен — попробуйте ещё раз';
    return;
  }
  var mode = st.indexOf('v_') === 0 ? 'viewer' : (st.indexOf('c_') === 0 ? 'chatbot' : 'broadcaster');
  var apiUrl = mode === 'viewer' ? '/api/viewer/oauth' : (mode === 'chatbot' ? '/api/chat/oauth' : '/api/twitch/oauth');
  fetch(apiUrl, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ access_token: token, state: st })
  }).then(function (r) {
    return r.json().then(function (j) { return { ok: r.ok, data: j }; });
  }).then(function (res) {
    if (!res.ok) throw new Error((res.data && res.data.error) || 'Ошибка входа');
    location.replace((res.data && res.data.redirect) || (mode === 'viewer' ? '/viewer.html' : '/'));
  }).catch(function (e) {
    msg.textContent = 'Ошибка входа через Twitch: ' + e.message;
  });
})();
</script></body></html>'''
        data = body.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _html(self, code, text):
        body = (
            '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
            '<title>TwitchCards</title></head>'
            '<body style="font-family:system-ui;background:#0d0e11;color:#e9ebef;padding:40px;line-height:1.6">'
            '<h2>TwitchCards</h2><p>%s</p>'
            '<p><a style="color:#7ea6ff" href="/">На главную</a></p>'
            '</body></html>' % escape(str(text))
        ).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _redirect(self, location, set_cookie=None):
        self.send_response(302)
        self.send_header('Location', location)
        if set_cookie:
            self.send_header('Set-Cookie', set_cookie)
        self.end_headers()

    def _room(self, parsed):
        qs = parse_qs(parsed.query)
        return get_room((qs.get('room') or ['default'])[0])

    def _current_viewer(self, room):
        cookies = parse_cookies(self.headers.get('Cookie', ''))
        sid = cookies.get('tc_viewer', '')
        if not sid:
            return None, ''
        return room.viewer_by_sid(sid), sid

    def _read_json(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length > 0 else b'{}'
            return json.loads(raw.decode('utf-8') or '{}')
        except Exception as exc:
            raise ValueError('bad json: %s' % exc)

    def _viewer_delete_drop(self, parsed):
        """Удалить карточку (выпадение) из инвентаря вошедшего зрителя."""
        room = self._room(parsed)
        user, _sid = self._current_viewer(room)
        if not user:
            self._json(401, {'error': 'Нужно войти заново'})
            return
        try:
            data = self._read_json()
        except ValueError as exc:
            self._json(400, {'error': str(exc)})
            return
        drop_id = str((data or {}).get('id') or '')
        if not drop_id:
            self._json(400, {'error': 'Не указан id карточки'})
            return
        lid = (user.get('login') or '').lower()
        uid_set = {x for x in (user.get('id'), ('login:' + lid) if lid else '') if x}
        removed, mine = room.delete_drop(uid_set, drop_id)
        mine.sort(key=lambda d: d.get('ts', 0), reverse=True)
        self._json(200, {'ok': bool(removed), 'drops': mine[:200]})

    def _long_poll_json(self, relay, parsed):
        qs = parse_qs(parsed.query)
        try:
            since = int(qs.get('since', ['0'])[0])
        except ValueError:
            since = 0
        seq, messages = relay.poll(since)
        self._json(200, {'seq': seq, 'messages': messages})

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/health':
            room = self._room(parsed)
            self._json(200, {'ok': True, 'seq': room.relay.seq, 'room': room.id})
            return
        if parsed.path == '/api/poll':
            room = self._room(parsed)
            self._long_poll_json(room.relay, parsed)
            return
        # --- Twitch ---
        if parsed.path == '/api/twitch/status':
            room = self._room(parsed)
            self._json(200, room.status())
            return
        if parsed.path == '/api/twitch/check-client':
            room = self._room(parsed)
            self._json(200, room.twitch.check_client())
            return
        if parsed.path == '/api/twitch/events':
            room = self._room(parsed)
            self._long_poll_json(room.twitch_events, parsed)
            return
        if parsed.path == '/api/twitch/rewards':
            room = self._room(parsed)
            try:
                rewards = room.twitch.list_rewards()
            except Exception as exc:
                self._json(500, {'error': str(exc)})
                return
            self._json(200, {'rewards': rewards})
            return
        # --- Зрители ---
        if parsed.path == '/api/viewer/me':
            room = self._room(parsed)
            user, _sid = self._current_viewer(room)
            self._json(200, {'user': user, 'room': room.id})
            return
        if parsed.path == '/api/viewer/drops':
            room = self._room(parsed)
            user, _sid = self._current_viewer(room)
            if not user:
                self._json(401, {'error': 'not logged in'})
                return
            with room.state_lock:
                lid = (user.get('login') or '').lower()
                uid_set = {x for x in (user.get('id'), ('login:' + lid) if lid else '') if x}
                mine = [d for d in room.drops if d.get('user_id') in uid_set]
            mine.sort(key=lambda d: d.get('ts', 0), reverse=True)
            self._json(200, {'user': user, 'drops': mine[:200]})
            return
        if parsed.path == '/api/viewer/drops/delete':
            # Удаление карточки из инвентаря зрителя (метод POST — см. do_POST)
            self._viewer_delete_drop(parsed)
            return
        if parsed.path == '/api/viewer/packs':
            room = self._room(parsed)
            user, _sid = self._current_viewer(room)
            if not user:
                self._json(401, {'error': 'not logged in'})
                return
            self._json(200, {'packs': room.get_packs(user.get('login'))})
            return
        if parsed.path == '/api/viewer/login-status':
            room = self._room(parsed)
            qs = parse_qs(parsed.query)
            code = (qs.get('code') or [''])[0].strip().upper()
            user = None
            with room.state_lock:
                room.cleanup_codes()
                entry = room.login_codes.get(code)
                if entry and entry.get('user'):
                    user = entry['user']
                    room.login_codes.pop(code, None)
            if not user:
                self._json(200, {'ok': False})
                return
            sid = room.create_session(user)
            self._json(200, {'ok': True, 'user': user}, set_cookie=viewer_cookie(sid))
            return
        # --- настройка общего бота twitchcardsbot (делается владельцем сервиса один раз) ---
        if parsed.path == '/owner-bot':
            try:
                tmp_room = get_room('default')
                check = tmp_room.twitch.check_client()
                if not check.get('ok'):
                    self._html(400, 'Подключение бота недоступно: %s' % check.get('message'))
                    return
                target = tmp_room.twitch.build_implicit_auth_url('chatbot')
            except Exception as exc:
                self._html(400, 'Не удалось начать подключение бота: %s' % exc)
                return
            remember_oauth_state(target, '@owner')
            self._redirect(target)
            return
        # --- OAuth редиректы ---
        if parsed.path in ('/auth/broadcaster', '/auth/viewer', '/api/twitch/auth'):
            room = self._room(parsed)
            mode = {'/auth/broadcaster': 'broadcaster', '/auth/viewer': 'viewer'}.get(parsed.path, 'broadcaster')
            try:
                if parsed.path != '/api/twitch/auth':
                    check = room.twitch.check_client()
                    if not check.get('ok'):
                        self._html(400, 'Вход через Twitch недоступен: %s' % check.get('message'))
                        return
                if parsed.path == '/api/twitch/auth':
                    target = room.twitch.build_auth_url()
                else:
                    target = room.twitch.build_implicit_auth_url(mode)
            except Exception as exc:
                self._html(400, 'Не удалось начать вход через Twitch: %s' % exc)
                return
            remember_oauth_state(target, room.id)
            self._redirect(target)
            return
        if parsed.path == '/auth/callback':
            qs = parse_qs(parsed.query)
            if 'code' not in qs and 'error' not in qs:
                # возврат Implicit Flow: токен в #access_token обработает страница
                self._implicit_landing()
                return
            # устаревший Authorization Code Flow
            state = (qs.get('state') or [''])[0]
            room_id = resolve_oauth_state(state) or 'default'
            room = get_room(room_id)
            try:
                result = room.twitch.handle_callback(qs)
            except Exception as exc:
                self._html(400, 'Ошибка входа через Twitch: %s' % exc)
                return
            if result.get('mode') == 'viewer':
                sid = room.create_session(result.get('user') or {})
                self._redirect('/viewer.html?room=%s' % room.id, viewer_cookie(sid))
                return
            self._redirect('/?room=%s#twitch' % room.id)
            return
        if parsed.path == '/api/room/settings':
            room = self._room(parsed)
            self._json(200, {'rarity_chances': dict(room.chances)})
            return
        if parsed.path == '/api/cards':
            room = self._room(parsed)
            self._json(200, {'cards': room.cards_public()})
            return
        if parsed.path == '/api/card-image':
            room = self._room(parsed)
            qs = parse_qs(parsed.query)
            path, mime = room.card_image((qs.get('id') or [''])[0])
            if not path:
                self.send_error(404)
                return
            try:
                with open(path, 'rb') as f:
                    data = f.read()
            except OSError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            return
        if parsed.path == '/':
            self.path = '/index.html'
        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/send':
            room = self._room(parsed)
            try:
                payload = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            seq = room.relay.publish(payload)
            self._json(200, {'ok': True, 'seq': seq})
            return
        # --- Implicit Flow: токен приходит с фронта, комната определяется по state ---
        if parsed.path in ('/api/twitch/oauth', '/api/viewer/oauth', '/api/chat/oauth'):
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            token = str((data or {}).get('access_token') or '')
            oauth_state = str((data or {}).get('state') or '')
            expected = {'/api/twitch/oauth': 'broadcaster', '/api/viewer/oauth': 'viewer', '/api/chat/oauth': 'chatbot'}[parsed.path]
            room_id = resolve_oauth_state(oauth_state)
            if not room_id:
                self._json(400, {'error': 'Сессия входа устарела — нажмите кнопку подключения заново'})
                return
            if room_id == '@owner':
                # подключение общего бота twitchcardsbot владельцем сервиса
                tmp_room = get_room('default')
                try:
                    if expected != 'chatbot' or tmp_room.twitch.pop_state_mode(oauth_state) != 'chatbot':
                        raise ValueError('Сессия устарела — откройте /owner-bot заново')
                    bot_user = tmp_room.twitch.check_chat_bot_token(token)
                    if (bot_user.get('login') or '').lower() != BOT_LOGIN_DEFAULT:
                        raise ValueError('Войдите под аккаунтом %s' % BOT_LOGIN_DEFAULT)
                    with BOT_LOCK:
                        BOT['login'] = BOT_LOGIN_DEFAULT
                        BOT['name'] = bot_user.get('name') or BOT_LOGIN_DEFAULT
                        BOT['access_token'] = token
                        bot_save()
                    notify_all_chat_bots()
                except Exception as exc:
                    self._json(400, {'error': str(exc)})
                    return
                self._json(200, {'ok': True, 'redirect': '/#twitch'})
                return
            room = get_room(room_id)
            if room.twitch.pop_state_mode(oauth_state) != expected:
                self._json(400, {'error': 'Сессия входа устарела — нажмите кнопку подключения заново'})
                return
            try:
                if expected == 'broadcaster':
                    room.twitch.accept_broadcaster_token(token)
                    room.chat.notify()
                    room.chat_bot.notify()
                elif expected == 'viewer':
                    user = room.twitch.accept_viewer_token(token)
                    sid = room.create_session(user)
                    self._json(200, {'ok': True, 'user': user, 'redirect': '/viewer.html?room=%s' % room.id},
                               set_cookie=viewer_cookie(sid))
                    return
                else:
                    raise ValueError('Бот подключается владельцем сервиса (страница /owner-bot)')
            except Exception as exc:
                self._json(400, {'error': str(exc)})
                return
            self._json(200, dict(room.status(), redirect='/?room=%s#twitch' % room.id))
            return
        room = self._room(parsed)
        # --- Twitch (комната) ---
        if parsed.path == '/api/twitch/config':
            try:
                patch = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            room.twitch.update_config(patch)
            room.chat.notify()
            room.chat_bot.notify()
            self._json(200, room.status())
            return
        if parsed.path == '/api/twitch/rewards/create':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            title = str((data or {}).get('title') or 'Карточка')
            cost = (data or {}).get('cost')
            try:
                created = room.twitch.create_reward(title, cost)
            except Exception as exc:
                self._json(500, {'error': str(exc)})
                return
            self._json(200, {'ok': True, 'reward': created, 'rewards': room.twitch.rewards_cache})
            return
        if parsed.path == '/api/twitch/disconnect':
            room.twitch.disconnect()
            self._json(200, room.status())
            return
        if parsed.path == '/api/twitch/fulfill':
            try:
                data = self._read_json()
                ok = room.twitch.fulfill((data or {}).get('redemption_id'), (data or {}).get('reward_id') or None)
            except Exception as exc:
                self._json(500, {'error': str(exc)})
                return
            self._json(200, {'ok': bool(ok)})
            return
        if parsed.path == '/api/twitch/test':
            try:
                data = self._read_json()
            except ValueError:
                data = {}
            name = str((data or {}).get('user_name') or 'Зритель')[:60]
            seq = room.twitch_events.publish({
                'type': 'twitch-redeem',
                'redemption': {
                    'redemption_id': None,
                    'user_id': '',
                    'user_login': '',
                    'user_name': name,
                    'reward_title': 'Тестовая награда',
                    'redeemed_at': '',
                },
            })
            self._json(200, {'ok': True, 'seq': seq})
            return
        if parsed.path == '/api/viewer/login-code':
            with room.twitch.lock:
                channel = (room.twitch.config.get('channel_login') or '').strip().lstrip('#')
            if not channel:
                self._json(400, {'error': 'Стример ещё не указал канал Twitch'})
                return
            code = make_login_code()
            with room.state_lock:
                room.cleanup_codes()
                room.login_codes[code] = {'ts': time.time(), 'user': None}
            self._json(200, {'code': code, 'channel': channel, 'ttl': CODE_TTL})
            return
        if parsed.path == '/api/viewer/drops/delete':
            self._viewer_delete_drop(parsed)
            return
        if parsed.path == '/api/viewer/logout':
            _user, sid = self._current_viewer(room)
            if sid:
                room.drop_session(sid)
            self._json(200, {'ok': True}, set_cookie='tc_viewer=; Path=/; Max-Age=0; SameSite=Lax')
            return
        if parsed.path == '/api/drops':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            user_id = str((data or {}).get('user_id') or '')
            card = (data or {}).get('card') or {}
            if not user_id or not card:
                self._json(400, {'error': 'need user_id and card'})
                return
            room.add_drop({
                'user_id': user_id,
                'user_login': str(data.get('user_login') or ''),
                'user_name': str(data.get('user_name') or ''),
                'card': {
                    'id': str(card.get('id') or ''),
                    'name': str(card.get('name') or ''),
                    'rarity': str(card.get('rarity') or 'gray'),
                    'image': str(card.get('image') or ''),
                },
                'ts': int(time.time()),
            })
            self._json(200, {'ok': True})
            return
        if parsed.path == '/api/room/settings':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            chances = room.save_chances((data or {}).get('rarity_chances') or {})
            self._json(200, {'ok': True, 'rarity_chances': chances})
            return
        if parsed.path == '/api/cards':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            cards = (data or {}).get('cards') or []
            if not isinstance(cards, list):
                self._json(400, {'error': 'need cards list'})
                return
            saved = 0
            for c in cards[:500]:
                if isinstance(c, dict) and room.save_card(c):
                    saved += 1
            self._json(200, {'ok': True, 'saved': saved, 'cards': room.cards_public()})
            return
        if parsed.path == '/api/cards/update':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            patch = {k: (data or {})[k] for k in ('name', 'rarity', 'chance') if k in (data or {})}
            saved = room.update_card((data or {}).get('id'), patch)
            if not saved:
                self._json(404, {'error': 'Карточка не найдена на сервере'})
                return
            self._json(200, {'ok': True, 'card': saved, 'cards': room.cards_public()})
            return
        if parsed.path == '/api/cards/delete':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            room.delete_card((data or {}).get('id'))
            self._json(200, {'ok': True, 'cards': room.cards_public()})
            return
        if parsed.path == '/api/packs/gift':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            login = str((data or {}).get('user_login') or '').strip().lower().lstrip('@')
            if not login:
                self._json(400, {'error': 'Укажите ник зрителя (логин Twitch)'})
                return
            try:
                count = int((data or {}).get('count') or 1)
            except (TypeError, ValueError):
                count = 1
            count = max(1, min(50, count))
            viewer = room.viewer_user_by_login(login)
            uid = (viewer or {}).get('id') or ('login:' + login)
            uname = (viewer or {}).get('name') or login
            opened = 0
            if room.cards:
                # подаренная пачка сразу открывается на оверлее (без сайта и без ожидания)
                for _ in range(count):
                    try:
                        if room.server_handle_redeem({
                            'user_id': uid,
                            'user_login': login,
                            'user_name': uname,
                            'kind': 'pack',
                            'redemption_id': None,
                            'reward_id': '',
                        }):
                            opened += 1
                    except Exception:
                        pass
            if opened:
                self._json(200, {'ok': True, 'user_login': login, 'packs': room.get_packs(login), 'opened': opened})
                return
            total = room.add_gift(login, count)
            try:
                room.chat_bot.send('@%s, тебе подарено пачек карточек: %d' % (login, count))
            except Exception:
                pass
            self._json(200, {'ok': True, 'user_login': login, 'packs': total, 'opened': 0})
            return
        if parsed.path == '/api/packs/open':
            user, _sid = self._current_viewer(room)
            if not user:
                self._json(401, {'error': 'not logged in'})
                return
            if not room.take_pack(user.get('login')):
                self._json(400, {'error': 'У тебя нет пачек для открытия'})
                return
            handled = False
            try:
                handled = room.server_handle_redeem({
                    'user_id': user.get('id') or '',
                    'user_login': user.get('login') or '',
                    'user_name': user.get('name') or user.get('login') or 'Зритель',
                    'kind': 'pack',
                    'redemption_id': None,
                    'reward_id': '',
                })
            except Exception:
                handled = False
            if not handled:
                room.twitch_events.publish({
                    'type': 'pack-open',
                    'redemption': {
                        'redemption_id': None,
                        'reward_id': '',
                        'kind': 'pack',
                        'user_id': user.get('id') or '',
                        'user_login': user.get('login') or '',
                        'user_name': user.get('name') or user.get('login') or 'Зритель',
                        'reward_title': 'Подаренная пачка',
                        'redeemed_at': '',
                    },
                })
            self._json(200, {'ok': True, 'packs': room.get_packs(user.get('login'))})
            return
        if parsed.path == '/api/chat/bot/disconnect':
            with BOT_LOCK:
                BOT['access_token'] = ''
                BOT['name'] = ''
                bot_save()
            notify_all_chat_bots()
            self._json(200, room.status())
            return
        if parsed.path == '/api/chat/announce':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            with room.twitch.lock:
                enabled = bool(room.twitch.config.get('chat_announce_enabled', True))
            if not enabled:
                self._json(200, {'ok': False, 'reason': 'disabled'})
                return
            sent = room.chat_bot.send(str((data or {}).get('text') or ''))
            self._json(200, {'ok': bool(sent), 'reason': '' if sent else 'bot-not-connected'})
            return
        if parsed.path == '/api/chat/test':
            try:
                data = self._read_json()
            except ValueError:
                data = {}
            text = str((data or {}).get('text') or '')
            login = str((data or {}).get('login') or 'testuser').strip().lower() or 'testuser'
            name = str((data or {}).get('display_name') or login)
            user_id = str((data or {}).get('user_id') or ('test-' + login))
            handle_chat_message(room, {'user_id': user_id, 'login': login, 'name': name, 'text': text})
            self._json(200, {'ok': True})
            return
        self._json(404, {'error': 'not found'})

    def log_message(self, fmt, *args):
        try:
            print('[http] ' + (fmt % args), flush=True)
        except Exception:
            pass


def make_server(port, force_ipv4=False):
    def make_v4():
        class V4Server(ThreadingHTTPServer):
            daemon_threads = True

        return V4Server(('0.0.0.0', port), Handler)

    def make_v6():
        class V6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6
            daemon_threads = True

            def server_bind(self):
                try:
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                except OSError:
                    pass
                super().server_bind()

        return V6Server(('::', port), Handler)

    if force_ipv4:
        try:
            return make_v4()
        except OSError:
            return make_v6()
    try:
        return make_v6()
    except OSError:
        return make_v4()


def main():
    try:
        server = make_server(PORT, force_ipv4=bool(PUBLIC_URL))
    except OSError as exc:
        print('Не удалось занять порт %d: %s' % (PORT, exc))
        print('Возможно, сервер уже запущен. Закройте его или задайте другой порт: set PORT=9000')
        return
    print('TwitchCards server', flush=True)
    print('  Слушает:        0.0.0.0:%d (порт: %s)' % (PORT, os.environ.get('PORT', 'по умолчанию 8080')), flush=True)
    print('  Админка:        http://localhost:%d/?room=default' % PORT, flush=True)
    print('  Оверлей в OBS:  http://localhost:%d/overlay.html?room=default' % PORT, flush=True)
    print('  Twitch OAuth:   %s' % REDIRECT_URI, flush=True)
    if PUBLIC_URL:
        print('  Публичный адрес: %s' % PUBLIC_URL, flush=True)
    print('Комнаты: у каждого стримера свой ?room=..., данные комнат изолированы.', flush=True)
    print('Остановить: Ctrl+C', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nОстановлено')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()







