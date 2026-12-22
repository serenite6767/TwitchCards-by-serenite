#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TwitchCards — локальный сервер: статика + релей команд «админка -> оверлей».

Зачем релей: OBS Browser Source — отдельный браузер, BroadcastChannel/localStorage
не передают сообщения между разными браузерами. Админка шлёт команду POST /api/send,
оверлей в OBS забирает её long-polling-ом GET /api/poll.

Запуск:  python server.py      (порт по умолчанию 8080, другой: set PORT=9000)
"""
import json
import os
import secrets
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
# Публичный адрес: PUBLIC_URL (вручную) или DOMAIN (Bothost задаёт автоматически)
PUBLIC_URL = os.environ.get('PUBLIC_URL', '').rstrip('/')
if not PUBLIC_URL:
    _env_domain = os.environ.get('DOMAIN', '').strip().rstrip('/')
    if _env_domain:
        PUBLIC_URL = 'https://' + _env_domain.replace('https://', '').replace('http://', '')
# Где хранить twitch_config.json: /app/data на хостинге (сохраняется между деплоями), иначе рядом
CONFIG_DIR = os.environ.get('DATA_DIR', '').strip() or ('/app/data' if os.path.isdir('/app/data') else ROOT)
try:
    os.makedirs(CONFIG_DIR, exist_ok=True)
except OSError:
    CONFIG_DIR = ROOT
KEEP_MESSAGES = 30
POLL_TIMEOUT = 20.0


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


RELAY = Relay()

# События Twitch (погашения наград) для админки — тот же механизм long-poll
TWITCH_EVENTS = Relay()
# Публичный адрес (хостинг/туннель) можно задать переменной окружения PUBLIC_URL,
# например: set PUBLIC_URL=https://my-cards.onrender.com
# На Bothost адрес подставляется сам из переменной DOMAIN.
REDIRECT_URI = (PUBLIC_URL + '/auth/callback') if PUBLIC_URL else ('http://localhost:%d/auth/callback' % PORT)
# Redirect URL для Implicit Flow (без Client Secret) — тот же /auth/callback (он регистрируется в Twitch)
OAUTH_REDIRECT = REDIRECT_URI
TWITCH = TwitchIntegration(os.path.join(CONFIG_DIR, 'twitch_config.json'), REDIRECT_URI, TWITCH_EVENTS.publish, implicit_redirect_uri=OAUTH_REDIRECT)

# ===== Зрители: сессии, выпадения, вход по коду из чата =====

VIEWER_SESSIONS_FILE = os.path.join(CONFIG_DIR, 'viewer_sessions.json')
VIEWER_DROPS_FILE = os.path.join(CONFIG_DIR, 'viewer_drops.json')
CODE_TTL = 600
MAX_DROPS_KEPT = 300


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


STATE_LOCK = threading.Lock()
VIEWER_SESSIONS = _load_json(VIEWER_SESSIONS_FILE, {})
VIEWER_DROPS = _load_json(VIEWER_DROPS_FILE, [])
LOGIN_CODES = {}
CHAT_COOLDOWNS = {}
CHAT_CONNECTED = False
CHAT_INFO = 'Канал не указан'


def parse_cookies(header):
    result = {}
    for part in (header or '').split(';'):
        if '=' in part:
            key, value = part.split('=', 1)
            result[key.strip()] = value.strip()
    return result


def viewer_cookie(sid):
    return 'tc_viewer=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000' % sid


def create_viewer_session(user):
    sid = secrets.token_urlsafe(24)
    with STATE_LOCK:
        VIEWER_SESSIONS[sid] = {'user': user, 'ts': int(time.time())}
        _save_json(VIEWER_SESSIONS_FILE, VIEWER_SESSIONS)
    return sid


def cleanup_login_codes():
    now = time.time()
    for code in list(LOGIN_CODES.keys()):
        entry = LOGIN_CODES.get(code)
        if not entry or now - entry.get('ts', 0) > CODE_TTL:
            LOGIN_CODES.pop(code, None)


def make_login_code():
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return ''.join(secrets.choice(alphabet) for _ in range(6))


def chat_get_settings():
    with TWITCH.lock:
        return {'channel': TWITCH.config.get('channel_login', '')}


def chat_on_status(connected, info):
    global CHAT_CONNECTED, CHAT_INFO
    CHAT_CONNECTED = connected
    CHAT_INFO = info


def bot_reply(text):
    """Ответ бота в чат (если бот подключён и ответы включены)."""
    try:
        with TWITCH.lock:
            replies_on = bool(TWITCH.config.get('chat_bot_replies', True))
        if replies_on:
            CHAT_BOT.send(text)
    except Exception:
        pass


def viewer_page_url():
    if PUBLIC_URL:
        return PUBLIC_URL + '/viewer.html'
    return 'http://localhost:%d/viewer.html' % PORT


def handle_chat_message(msg):
    text = (msg.get('text') or '').strip()
    if not text:
        return
    login = msg.get('login') or ''
    name = msg.get('name') or login or 'Зритель'
    mention = '@' + login if login else name
    # 1) Вход зрителя: сообщение с кодом из viewer.html
    tokens = [t.strip('.,!?;:()').upper() for t in text.split()]
    with STATE_LOCK:
        cleanup_login_codes()
        for token in tokens:
            entry = LOGIN_CODES.get(token)
            if entry and not entry.get('user'):
                entry['user'] = {
                    'id': msg.get('user_id') or login or '',
                    'login': login,
                    'name': name,
                }
                bot_reply('%s, вход подтверждён — твои карточки: %s' % (mention, viewer_page_url()))
                return
    low = text.lower()
    words = low.split()
    first = words[0].rstrip('.,!?;:()') if words else ''
    with TWITCH.lock:
        command = (TWITCH.config.get('chat_command') or '').strip().lower()
        cooldown = int(TWITCH.config.get('chat_cooldown') or 0)
        enabled = bool(TWITCH.config.get('chat_enabled', True))
    # 2) Команды-справка — бот отвечает всем
    if first in ('!помощь', '!help', '!команды', '!хелп'):
        parts = []
        if enabled and command:
            parts.append('%s — выбить карточку' % command)
        parts.append('!мои — мои карточки (%s)' % viewer_page_url())
        parts.append('!помощь — эта справка')
        bot_reply('%s, команды: %s' % (mention, '; '.join(parts)))
        return
    if first in ('!мои', '!карточки', '!cards', '!коллекция'):
        bot_reply('%s, мои карточки (вход через Twitch): %s' % (mention, viewer_page_url()))
        return
    # 3) Команда выдачи карточки (например, !карта)
    if not enabled or not command:
        return
    if low == command or low.startswith(command + ' '):
        key = msg.get('user_id') or login or 'anon'
        now = time.time()
        wait = 0
        with STATE_LOCK:
            last = CHAT_COOLDOWNS.get(key, 0)
            if now - last < cooldown:
                wait = int(cooldown - (now - last)) + 1
            else:
                CHAT_COOLDOWNS[key] = now
        if wait:
            bot_reply('%s, карточку можно тянуть раз в %d сек — подожди ещё %d сек.' % (mention, cooldown, wait))
            return
        TWITCH_EVENTS.publish({
            'type': 'chat-draw',
            'redemption': {
                'redemption_id': None,
                'user_id': msg.get('user_id') or '',
                'user_login': login,
                'user_name': name,
                'reward_title': command,
                'redeemed_at': '',
            },
        })


CHAT = ChatReader(chat_get_settings, handle_chat_message, chat_on_status)

CHAT_BOT_CONNECTED = False
CHAT_BOT_INFO = 'Бот не подключён'


def chatbot_get_settings():
    with TWITCH.lock:
        c = TWITCH.config
        return {
            'channel': c.get('channel_login', ''),
            'login': c.get('chat_bot_login', ''),
            'token': c.get('chat_access_token', ''),
            'enabled': bool(c.get('chat_bot_enabled', True)),
        }


def chatbot_on_status(connected, info):
    global CHAT_BOT_CONNECTED, CHAT_BOT_INFO
    CHAT_BOT_CONNECTED = connected
    CHAT_BOT_INFO = info


CHAT_BOT = ChatBot(chatbot_get_settings, chatbot_on_status)


def twitch_status():
    status = TWITCH.public_status()
    status['chat_connected'] = CHAT_CONNECTED
    status['chat_info'] = CHAT_INFO
    status['chat_bot_connected'] = CHAT_BOT_CONNECTED
    status['chat_bot_info'] = CHAT_BOT_INFO
    status['oauth_redirect'] = OAUTH_REDIRECT
    return status


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def handle_one_request(self):
        # Клиент мог закрыть вкладку/обновить страницу, пока висел long-poll —
        # обрыв соединения (Broken pipe / reset) не считаем ошибкой сервера.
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
</head><body><div class="box"><h2>TwitchCards</h2><p id="s">Обработка входа через Twitch…</p><p><a href="/#twitch">Вернуться в админку</a></p></div>
<script>
(function () {
  var msg = document.getElementById('s');
  var hash = location.hash ? location.hash.slice(1) : '';
  var p = new URLSearchParams(hash);
  var token = p.get('access_token') || '';
  var st = p.get('state') || '';
  var err = p.get('error_description') || p.get('error') || '';
  if (!token) {
    msg.textContent = err ? ('Twitch: ' + err) : 'Токен не получен — попробуйте войти ещё раз';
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
    location.replace(mode === 'viewer' ? '/viewer.html' : '/#twitch');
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
            '<p><a style="color:#7ea6ff" href="/#twitch">Вернуться в админку</a></p>'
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

    def _current_viewer(self):
        cookies = parse_cookies(self.headers.get('Cookie', ''))
        sid = cookies.get('tc_viewer', '')
        if not sid:
            return None, ''
        with STATE_LOCK:
            sess = VIEWER_SESSIONS.get(sid)
        if not sess:
            return None, ''
        return sess.get('user') or None, sid

    def _read_json(self):
        try:
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length > 0 else b'{}'
            return json.loads(raw.decode('utf-8') or '{}')
        except Exception as exc:
            raise ValueError('bad json: %s' % exc)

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
            self._json(200, {'ok': True, 'seq': RELAY.seq})
            return
        if parsed.path == '/api/poll':
            self._long_poll_json(RELAY, parsed)
            return
        # --- Twitch ---
        if parsed.path == '/api/twitch/status':
            self._json(200, twitch_status())
            return
        if parsed.path == '/api/twitch/check-client':
            self._json(200, TWITCH.check_client())
            return
        if parsed.path == '/api/twitch/events':
            self._long_poll_json(TWITCH_EVENTS, parsed)
            return
        # --- Зрители ---
        if parsed.path == '/api/viewer/me':
            user, _sid = self._current_viewer()
            self._json(200, {'user': user})
            return
        if parsed.path == '/api/viewer/drops':
            user, _sid = self._current_viewer()
            if not user:
                self._json(401, {'error': 'not logged in'})
                return
            with STATE_LOCK:
                mine = [d for d in VIEWER_DROPS if d.get('user_id') == user.get('id')]
            mine.sort(key=lambda d: d.get('ts', 0), reverse=True)
            self._json(200, {'user': user, 'drops': mine[:200]})
            return
        if parsed.path == '/api/viewer/login-status':
            qs = parse_qs(parsed.query)
            code = (qs.get('code') or [''])[0].strip().upper()
            user = None
            with STATE_LOCK:
                cleanup_login_codes()
                entry = LOGIN_CODES.get(code)
                if entry and entry.get('user'):
                    user = entry['user']
                    LOGIN_CODES.pop(code, None)
            if not user:
                self._json(200, {'ok': False})
                return
            sid = create_viewer_session(user)
            self._json(200, {'ok': True, 'user': user}, set_cookie=viewer_cookie(sid))
            return
        if parsed.path == '/api/twitch/rewards':
            try:
                rewards = TWITCH.list_rewards()
            except Exception as exc:
                self._json(500, {'error': str(exc)})
                return
            self._json(200, {'rewards': rewards})
            return
        if parsed.path == '/api/twitch/auth':
            try:
                target = TWITCH.build_auth_url()
            except Exception as exc:
                self._html(400, 'Не удалось начать подключение Twitch: %s' % exc)
                return
            self._redirect(target)
            return
        if parsed.path == '/auth/broadcaster':
            try:
                check = TWITCH.check_client()
                if not check.get('ok'):
                    self._html(400, 'Подключение Twitch недоступно: %s' % check.get('message'))
                    return
                target = TWITCH.build_implicit_auth_url('broadcaster')
            except Exception as exc:
                self._html(400, 'Не удалось начать подключение Twitch: %s' % exc)
                return
            self._redirect(target)
            return
        if parsed.path == '/auth/viewer':
            try:
                check = TWITCH.check_client()
                if not check.get('ok'):
                    self._html(400, 'Вход через Twitch недоступен: %s' % check.get('message'))
                    return
                target = TWITCH.build_implicit_auth_url('viewer')
            except Exception as exc:
                self._html(400, 'Не удалось начать вход через Twitch: %s' % exc)
                return
            self._redirect(target)
            return
        if parsed.path == '/auth/chatbot':
            try:
                check = TWITCH.check_client()
                if not check.get('ok'):
                    self._html(400, 'Подключение бота недоступно: %s' % check.get('message'))
                    return
                target = TWITCH.build_implicit_auth_url('chatbot')
            except Exception as exc:
                self._html(400, 'Не удалось начать подключение бота: %s' % exc)
                return
            self._redirect(target)
            return
        if parsed.path == '/auth/callback':
            qs = parse_qs(parsed.query)
            if 'code' not in qs and 'error' not in qs:
                # возврат Implicit Flow: токен в #access_token обработает страница
                self._implicit_landing()
                return
            try:
                result = TWITCH.handle_callback(parse_qs(parsed.query))
            except Exception as exc:
                self._html(400, 'Ошибка входа через Twitch: %s' % exc)
                return
            if result.get('mode') == 'viewer':
                sid = create_viewer_session(result.get('user') or {})
                self._redirect('/viewer.html', viewer_cookie(sid))
                return
            self._redirect('/#twitch')
            return
        if parsed.path == '/':
            self.path = '/index.html'
        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == '/api/send':
            try:
                payload = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            seq = RELAY.publish(payload)
            self._json(200, {'ok': True, 'seq': seq})
            return
        # --- Twitch ---
        if parsed.path == '/api/twitch/config':
            try:
                patch = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            TWITCH.update_config(patch)
            CHAT.notify()
            CHAT_BOT.notify()
            self._json(200, twitch_status())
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
                created = TWITCH.create_reward(title, cost)
            except Exception as exc:
                self._json(500, {'error': str(exc)})
                return
            self._json(200, {'ok': True, 'reward': created, 'rewards': TWITCH.rewards_cache})
            return
        if parsed.path == '/api/twitch/disconnect':
            TWITCH.disconnect()
            self._json(200, twitch_status())
            return
        # --- Implicit Flow (без Client Secret): фронтенд присылает токен из #access_token ---
        if parsed.path == '/api/twitch/oauth':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            token = str((data or {}).get('access_token') or '')
            oauth_state = str((data or {}).get('state') or '')
            if TWITCH.pop_state_mode(oauth_state) != 'broadcaster':
                self._json(400, {'error': 'Сессия подключения устарела — нажмите «Подключить Twitch» заново'})
                return
            try:
                TWITCH.accept_broadcaster_token(token)
            except Exception as exc:
                self._json(400, {'error': str(exc)})
                return
            self._json(200, twitch_status())
            return
        if parsed.path == '/api/viewer/oauth':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            token = str((data or {}).get('access_token') or '')
            oauth_state = str((data or {}).get('state') or '')
            if TWITCH.pop_state_mode(oauth_state) != 'viewer':
                self._json(400, {'error': 'Сессия входа устарела — нажмите «Войти через Twitch» заново'})
                return
            try:
                user = TWITCH.accept_viewer_token(token)
            except Exception as exc:
                self._json(400, {'error': str(exc)})
                return
            sid = create_viewer_session(user)
            self._json(200, {'ok': True, 'user': user}, set_cookie=viewer_cookie(sid))
            return
        # --- Зрители и чат ---
        if parsed.path == '/api/viewer/login-code':
            with TWITCH.lock:
                channel = (TWITCH.config.get('channel_login') or '').strip().lstrip('#')
            if not channel:
                self._json(400, {'error': 'Стример ещё не указал канал Twitch'})
                return
            code = make_login_code()
            with STATE_LOCK:
                cleanup_login_codes()
                LOGIN_CODES[code] = {'ts': time.time(), 'user': None}
            self._json(200, {'code': code, 'channel': channel, 'ttl': CODE_TTL})
            return
        if parsed.path == '/api/viewer/logout':
            _user, sid = self._current_viewer()
            if sid:
                with STATE_LOCK:
                    VIEWER_SESSIONS.pop(sid, None)
                    _save_json(VIEWER_SESSIONS_FILE, VIEWER_SESSIONS)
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
            entry = {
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
            }
            with STATE_LOCK:
                VIEWER_DROPS.append(entry)
                if len(VIEWER_DROPS) > MAX_DROPS_KEPT:
                    del VIEWER_DROPS[:-MAX_DROPS_KEPT]
                _save_json(VIEWER_DROPS_FILE, VIEWER_DROPS)
            self._json(200, {'ok': True})
            return
        # --- Бот для чата (объявления о выпадениях) ---
        if parsed.path == '/api/chat/oauth':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            token = str((data or {}).get('access_token') or '')
            oauth_state = str((data or {}).get('state') or '')
            if TWITCH.pop_state_mode(oauth_state) != 'chatbot':
                self._json(400, {'error': 'Сессия подключения бота устарела — нажмите «Подключить бота» заново'})
                return
            try:
                TWITCH.accept_chatbot_token(token)
            except Exception as exc:
                self._json(400, {'error': str(exc)})
                return
            CHAT_BOT.notify()
            self._json(200, twitch_status())
            return
        if parsed.path == '/api/chat/bot/disconnect':
            TWITCH.disconnect_chatbot()
            CHAT_BOT.notify()
            self._json(200, twitch_status())
            return
        if parsed.path == '/api/chat/announce':
            try:
                data = self._read_json()
            except ValueError as exc:
                self._json(400, {'error': str(exc)})
                return
            with TWITCH.lock:
                enabled = bool(TWITCH.config.get('chat_announce_enabled', True))
            if not enabled:
                self._json(200, {'ok': False, 'reason': 'disabled'})
                return
            sent = CHAT_BOT.send(str((data or {}).get('text') or ''))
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
            handle_chat_message({'user_id': user_id, 'login': login, 'name': name, 'text': text})
            self._json(200, {'ok': True})
            return
        if parsed.path == '/api/twitch/fulfill':
            try:
                data = self._read_json()
                ok = TWITCH.fulfill((data or {}).get('redemption_id'))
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
            seq = TWITCH_EVENTS.publish({
                'type': 'twitch-redeem',
                'redemption': {
                    'redemption_id': None,
                    'user_name': name,
                    'reward_title': 'Тестовая награда',
                    'redeemed_at': '',
                },
            })
            self._json(200, {'ok': True, 'seq': seq})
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
    print('  Админка:        http://localhost:%d/' % PORT, flush=True)
    print('  Оверлей в OBS:  http://localhost:%d/overlay.html' % PORT, flush=True)
    print('  Проверка демо:  http://localhost:%d/overlay.html?demo=1' % PORT, flush=True)
    print('  Twitch OAuth:   %s' % REDIRECT_URI, flush=True)
    if PUBLIC_URL:
        print('  Публичный адрес: %s' % PUBLIC_URL, flush=True)
    print('Остановить: Ctrl+C', flush=True)
    TWITCH.start_polling()
    CHAT.start()
    CHAT_BOT.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nОстановлено')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
