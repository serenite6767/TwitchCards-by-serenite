# -*- coding: utf-8 -*-
"""Анонимное чтение чата Twitch (IRC, justinfan).

Не требует Client ID / Client Secret — достаточно логина канала.
Используется для:
  • входа зрителей по коду, который они пишут в чат;
  • ответов бота (!помощь, !мои) и входа по коду.
"""
import queue
import socket
import ssl
import threading
import time

HOST = 'irc.chat.twitch.tv'
PORT = 6697
PING_AFTER = 60


class ChatReader(threading.Thread):
    def __init__(self, get_settings, on_message, on_status):
        super().__init__(daemon=True)
        self.get_settings = get_settings   # () -> {'channel': str}
        self.on_message = on_message       # (dict) -> None: {user_id, login, name, text}
        self.on_status = on_status         # (connected: bool, info: str) -> None
        self._stop_event = threading.Event()
        self._sock = None
        self._lock = threading.Lock()

    def stop(self):
        self._stop_event.set()
        self.notify()

    def notify(self):
        """Перечитать настройки и переподключиться (например, после смены канала)."""
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def _wait(self, seconds):
        self._stop_event.wait(seconds)

    def run(self):
        backoff = 2
        while not self._stop_event.is_set():
            settings = self.get_settings() or {}
            channel = str(settings.get('channel') or '').strip().lower().lstrip('#')
            if not channel:
                self.on_status(False, 'Канал не указан')
                self._wait(2)
                continue
            try:
                self._connect_and_read(channel)
                backoff = 2
            except Exception as exc:
                if not self._stop_event.is_set():
                    self.on_status(False, 'Чат недоступен: %s' % exc)
                    self._wait(backoff)
                    backoff = min(backoff * 2, 30)
        self.on_status(False, 'Остановлено')

    @staticmethod
    def _send(sock, line):
        sock.sendall((line + '\r\n').encode('utf-8'))

    def _connect_and_read(self, channel):
        ctx = ssl.create_default_context()
        raw = socket.create_connection((HOST, PORT), timeout=20)
        sock = ctx.wrap_socket(raw, server_hostname=HOST)
        sock.settimeout(120)
        with self._lock:
            self._sock = sock
        nick = 'justinfan%05d' % (int(time.time() * 10) % 100000)
        self._send(sock, 'CAP REQ :twitch.tv/tags twitch.tv/commands')
        self._send(sock, 'PASS SCHMOOPIIE')
        self._send(sock, 'NICK ' + nick)
        self._send(sock, 'JOIN #' + channel)
        self.on_status(True, 'Чат #%s' % channel)
        buf = b''
        last_ping = time.time()
        while not self._stop_event.is_set():
            try:
                data = sock.recv(8192)
            except socket.timeout:
                data = b''
                if time.time() - last_ping > PING_AFTER:
                    self._send(sock, 'PING :tmi.twitch.tv')
                    last_ping = time.time()
                continue
            if not data:
                raise ConnectionError('соединение закрыто')
            buf += data
            while b'\r\n' in buf:
                line, buf = buf.split(b'\r\n', 1)
                text = line.decode('utf-8', 'replace')
                if text.startswith('PING'):
                    self._send(sock, 'PONG :tmi.twitch.tv')
                elif ' PRIVMSG ' in text:
                    msg = self._parse_privmsg(text)
                    if msg:
                        self.on_message(msg)
        self._close_sock(sock)
        self.on_status(False, 'Переподключение…')

    def _close_sock(self, sock):
        with self._lock:
            if self._sock is sock:
                self._sock = None
        try:
            sock.close()
        except OSError:
            pass

    @staticmethod
    def _parse_privmsg(line):
        tags = {}
        rest = line
        if rest.startswith('@'):
            raw_tags, _, rest = rest[1:].partition(' ')
            for pair in raw_tags.split(';'):
                if '=' in pair:
                    k, v = pair.split('=', 1)
                    tags[k] = v
        prefix_part, _, rest2 = rest.partition(' ')
        if not rest2.startswith('PRIVMSG'):
            return None
        parts = rest2.split(' ', 2)
        if len(parts) < 3:
            return None
        message = parts[2]
        if message.startswith(':'):
            message = message[1:]
        login = (tags.get('login') or prefix_part.lstrip(':').split('!')[0]).lower()
        name = tags.get('display-name') or login
        if not name:
            return None
        return {
            'user_id': tags.get('user-id') or '',
            'login': login,
            'name': name,
            'text': message.strip(),
        }


class ChatBot(threading.Thread):
    """Отправка сообщений в чат Twitch от аккаунта (OAuth-токен со scope chat:edit)."""

    def __init__(self, get_settings, on_status):
        super().__init__(daemon=True)
        self.get_settings = get_settings   # () -> {'channel', 'login', 'token'}
        self.on_status = on_status         # (connected: bool, info: str) -> None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._sock = None
        self._queue = queue.Queue(maxsize=50)

    def stop(self):
        self._stop_event.set()
        self.notify()

    def notify(self):
        """Переподключиться (смена канала/токена/аккаунта)."""
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def send(self, text):
        text = ' '.join(str(text or '').split())
        if not text:
            return False
        with self._lock:
            if self._sock is None:
                return False
        try:
            self._queue.put_nowait(text[:480])
            return True
        except queue.Full:
            return False

    def _wait(self, seconds):
        self._stop_event.wait(seconds)

    def run(self):
        backoff = 2
        while not self._stop_event.is_set():
            settings = self.get_settings() or {}
            channel = str(settings.get('channel') or '').strip().lower().lstrip('#')
            login = str(settings.get('login') or '').strip().lower()
            token = str(settings.get('token') or '').strip()
            if not settings.get('enabled', True) or not channel or not login or not token:
                self.on_status(False, 'Бот не подключён')
                self._wait(2)
                continue
            try:
                self._run_connection(channel, login, token)
                backoff = 2
            except Exception as exc:
                if not self._stop_event.is_set():
                    self.on_status(False, 'Бот не в чате: %s' % exc)
                    self._wait(backoff)
                    backoff = min(backoff * 2, 30)
        self.on_status(False, 'Остановлено')

    @staticmethod
    def _send_raw(sock, line):
        sock.sendall((line + '\r\n').encode('utf-8'))

    def _run_connection(self, channel, login, token):
        ctx = ssl.create_default_context()
        raw = socket.create_connection((HOST, PORT), timeout=20)
        sock = ctx.wrap_socket(raw, server_hostname=HOST)
        sock.settimeout(1.0)
        with self._lock:
            self._sock = sock
        # старые сообщения из очереди не отправляем после переподключения
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._send_raw(sock, 'CAP REQ :twitch.tv/tags twitch.tv/commands')
        self._send_raw(sock, 'PASS oauth:' + token)
        self._send_raw(sock, 'NICK ' + login)
        self._send_raw(sock, 'JOIN #' + channel)
        self.on_status(True, 'Бот в чате как %s' % login)
        buf = b''
        last_ping = time.time()
        while not self._stop_event.is_set():
            try:
                text = self._queue.get_nowait()
            except queue.Empty:
                text = None
            if text:
                try:
                    self._send_raw(sock, 'PRIVMSG #%s :%s' % (channel, text))
                except OSError:
                    self._queue.put(text)
                    raise ConnectionError('соединение закрыто')
            try:
                data = sock.recv(8192)
            except socket.timeout:
                data = b''
                if time.time() - last_ping > PING_AFTER:
                    try:
                        self._send_raw(sock, 'PING :tmi.twitch.tv')
                    except OSError:
                        raise ConnectionError('соединение закрыто')
                    last_ping = time.time()
                continue
            if not data:
                raise ConnectionError('соединение закрыто')
            buf += data
            while b'\r\n' in buf:
                line, buf = buf.split(b'\r\n', 1)
                text_line = line.decode('utf-8', 'replace')
                if text_line.startswith('PING'):
                    self._send_raw(sock, 'PONG :tmi.twitch.tv')
                elif ' RECONNECT ' in text_line:
                    raise ConnectionError('Twitch просит переподключиться')
                elif 'Login authentication failed' in text_line or 'Improperly formatted auth' in text_line:
                    raise ConnectionError('Twitch не принял токен бота — переподключите бота')
        with self._lock:
            if self._sock is sock:
                self._sock = None
        try:
            sock.close()
        except OSError:
            pass
        self.on_status(False, 'Переподключение…')
