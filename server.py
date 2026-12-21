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
import socket
import threading
import time
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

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
TWITCH = TwitchIntegration(os.path.join(CONFIG_DIR, 'twitch_config.json'), REDIRECT_URI, TWITCH_EVENTS.publish)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        super().end_headers()

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
        self.wfile.write(body)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header('Location', location)
        self.end_headers()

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
            self._json(200, TWITCH.public_status())
            return
        if parsed.path == '/api/twitch/events':
            self._long_poll_json(TWITCH_EVENTS, parsed)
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
        if parsed.path == '/auth/callback':
            try:
                TWITCH.handle_callback(parse_qs(parsed.query))
            except Exception as exc:
                self._html(400, 'Ошибка подключения Twitch: %s' % exc)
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
            self._json(200, TWITCH.update_config(patch))
            return
        if parsed.path == '/api/twitch/disconnect':
            self._json(200, TWITCH.disconnect())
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
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nОстановлено')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
