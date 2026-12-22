# -*- coding: utf-8 -*-
"""Twitch-интеграция TwitchCards: OAuth стримера, Helix API, опрос погашений наград.

Логика: стример один раз подключает Twitch на вкладке «Твич» админки сервера
(server.py). Фоном раз в 3 секунды сервер опрашивает непогашенные награды
выбранного reward_id и отправляет событие 'twitch-redeem' в админку, которая
выбирает случайную карточку из коллекции и показывает её на оверлее.
"""
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request

AUTH_URL = 'https://id.twitch.tv/oauth2/authorize'
TOKEN_URL = 'https://id.twitch.tv/oauth2/token'
API_URL = 'https://api.twitch.tv/helix'
SCOPES = ['channel:read:redemptions', 'channel:manage:redemptions']
CHAT_SCOPES = ['chat:read', 'chat:edit']
DEFAULT_CLIENT_ID = 'wqqptiiouqw7nsyp1vk9b1hl1q3uc4'
POLL_INTERVAL = 2.0


class TwitchIntegration:
    def __init__(self, config_path, redirect_uri, publish_event, implicit_redirect_uri=None):
        self.config_path = config_path
        self.redirect_uri = redirect_uri
        self.implicit_redirect_uri = implicit_redirect_uri or redirect_uri
        self.publish_event = publish_event
        self.lock = threading.RLock()
        self.config = self._load()
        self.states = {}  # state -> 'broadcaster' | 'viewer'
        self.seen_redemptions = set()
        self.last_error = ''
        self.rewards_cache = []
        self._stop = threading.Event()
        self._thread = None

    # ---------- конфиг ----------

    def _load(self):
        defaults = {
            'client_id': DEFAULT_CLIENT_ID, 'client_secret': '',
            'access_token': '', 'refresh_token': '',
            'user_id': '', 'user_login': '', 'user_name': '',
            'reward_id': '', 'reward_title': '', 'pack_reward_id': '', 'pack_reward_title': '', 'enabled': True,
            'channel_login': '', 'chat_command': '', 'chat_cooldown': 0, 'chat_enabled': False,
            'chat_access_token': '', 'chat_bot_login': '', 'chat_bot_name': '',
            'chat_bot_enabled': True, 'chat_announce_enabled': True, 'chat_bot_replies': True,
        }
        try:
            with open(self.config_path, 'r', encoding='utf-8-sig') as f:
                data = json.load(f)
            for k, v in data.items():
                if k not in defaults:
                    continue
                if k == 'client_id' and not str(v or '').strip():
                    continue  # пустой Client ID не затирает встроенный
                defaults[k] = v
        except Exception:
            pass
        return defaults

    def _save(self):
        try:
            with open(self.config_path, 'w', encoding='utf-8') as f:
                json.dump(self.config, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            self.last_error = 'Не удалось сохранить конфиг: %s' % exc

    def update_config(self, patch):
        with self.lock:
            if isinstance(patch, dict):
                if 'client_id' in patch:
                    cid = str(patch.get('client_id') or '').strip()
                    if cid:
                        self.config['client_id'] = cid
                    elif not self.config.get('client_id'):
                        self.config['client_id'] = DEFAULT_CLIENT_ID
                if patch.get('client_secret'):
                    self.config['client_secret'] = str(patch['client_secret']).strip()
                if 'reward_id' in patch:
                    rid = str(patch.get('reward_id') or '').strip()
                    self.config['reward_id'] = rid
                    title = ''
                    for r in self.rewards_cache:
                        if r.get('id') == rid:
                            title = r.get('title') or ''
                            break
                    self.config['reward_title'] = title
                if 'pack_reward_id' in patch:
                    prid = str(patch.get('pack_reward_id') or '').strip()
                    self.config['pack_reward_id'] = prid
                    ptitle = ''
                    for r in self.rewards_cache:
                        if r.get('id') == prid:
                            ptitle = r.get('title') or ''
                            break
                    self.config['pack_reward_title'] = ptitle
                if 'enabled' in patch:
                    self.config['enabled'] = bool(patch.get('enabled'))
                if 'channel_login' in patch:
                    ch = str(patch.get('channel_login') or '').strip().lstrip('#@').lower()
                    if ch.startswith('https://www.twitch.tv/') or ch.startswith('twitch.tv/'):
                        ch = ch.rsplit('/', 1)[-1]
                    self.config['channel_login'] = ch.strip().lower()
                if 'chat_command' in patch:
                    cmd = str(patch.get('chat_command') or '').strip().lower()
                    self.config['chat_command'] = cmd[:40]
                if 'chat_cooldown' in patch:
                    try:
                        cd = int(patch.get('chat_cooldown') or 0)
                    except (TypeError, ValueError):
                        cd = 60
                    self.config['chat_cooldown'] = max(0, min(3600, cd))
                if 'chat_enabled' in patch:
                    self.config['chat_enabled'] = bool(patch.get('chat_enabled'))
                if 'chat_announce_enabled' in patch:
                    self.config['chat_announce_enabled'] = bool(patch.get('chat_announce_enabled'))
                if 'chat_bot_replies' in patch:
                    self.config['chat_bot_replies'] = bool(patch.get('chat_bot_replies'))
                if 'chat_bot_enabled' in patch:
                    self.config['chat_bot_enabled'] = bool(patch.get('chat_bot_enabled'))
            self._save()
        return self.public_status()

    # ---------- HTTP к Twitch ----------

    def _http_json(self, method, url, headers=None, body=None, form=False):
        data = None
        headers = dict(headers or {})
        if body is not None:
            if form:
                data = urllib.parse.urlencode(body).encode('utf-8')
                headers.setdefault('Content-Type', 'application/x-www-form-urlencoded')
            else:
                data = json.dumps(body).encode('utf-8')
                headers.setdefault('Content-Type', 'application/json')
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode('utf-8')
        return json.loads(text) if text else {}

    def _token_request(self, fields):
        return self._http_json('POST', TOKEN_URL, body=fields, form=True)

    def _api(self, method, path, query=None, body=None, retry=True):
        with self.lock:
            token = self.config.get('access_token', '')
            client_id = self.config.get('client_id', '')
        url = API_URL + path
        if query:
            url += '?' + urllib.parse.urlencode(query)
        headers = {'Client-Id': client_id, 'Authorization': 'Bearer ' + token}
        try:
            return self._http_json(method, url, headers=headers, body=body)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                if retry and self.refresh_token():
                    return self._api(method, path, query=query, body=body, retry=False)
                with self.lock:
                    has_refresh = bool(self.config.get('refresh_token'))
                if not has_refresh:
                    raise RuntimeError(
                        'Токен Twitch истёк или отозван — нажмите «Подключить Twitch» заново '
                        '(Implicit Flow не имеет refresh-токена)'
                    )
            detail = ''
            try:
                detail = exc.read().decode('utf-8', 'replace')[:300]
            except Exception:
                pass
            raise RuntimeError('Twitch API %s %s: %s' % (exc.code, path, detail))

    def refresh_token(self):
        with self.lock:
            refresh = self.config.get('refresh_token', '')
            client_id = self.config.get('client_id', '')
            client_secret = self.config.get('client_secret', '')
        if not refresh or not client_id:
            return False
        fields = {'client_id': client_id, 'grant_type': 'refresh_token', 'refresh_token': refresh}
        if client_secret:
            fields['client_secret'] = client_secret
        try:
            data = self._token_request(fields)
        except Exception as exc:
            self.last_error = 'Не удалось обновить токен Twitch: %s' % exc
            return False
        with self.lock:
            self.config['access_token'] = data.get('access_token', '')
            if data.get('refresh_token'):
                self.config['refresh_token'] = data['refresh_token']
            self._save()
        return True

    # ---------- OAuth ----------

    def build_auth_url(self, mode='broadcaster'):
        """OAuth-ссылка. mode='broadcaster' — подключение канала (награды),
        mode='viewer' — вход зрителя (только идентификация, без прав)."""
        with self.lock:
            client_id = self.config.get('client_id', '')
            client_secret = self.config.get('client_secret', '')
            if not client_id or not client_secret:
                raise ValueError('Сначала укажите Client ID и Client Secret приложения Twitch')
            state = secrets.token_urlsafe(16)
            self.states[state] = mode
            if len(self.states) > 100:
                self.states.clear()
                self.states[state] = mode
            params = {
                'client_id': client_id,
                'redirect_uri': self.redirect_uri,
                'response_type': 'code',
                'state': state,
                'force_verify': 'true',
            }
            if mode == 'broadcaster':
                params['scope'] = ' '.join(SCOPES)
            return AUTH_URL + '?' + urllib.parse.urlencode(params)

    def build_implicit_auth_url(self, mode='viewer'):
        """OAuth Implicit Flow (response_type=token) — БЕЗ Client Secret, нужен только Client ID.
        mode: 'viewer' (вход зрителя), 'chatbot' (бот для чата), 'broadcaster' (награды за баллы)."""
        with self.lock:
            client_id = self.config.get('client_id', '')
            if not client_id:
                raise ValueError('Укажите Client ID приложения Twitch (вкладка «Твич» админки). Client Secret не нужен')
            prefix = {'viewer': 'v_', 'chatbot': 'c_'}.get(mode, 'b_')
            state = prefix + secrets.token_urlsafe(12)
            self.states[state] = mode
            if len(self.states) > 100:
                self.states.clear()
                self.states[state] = mode
            params = {
                'client_id': client_id,
                'redirect_uri': self.implicit_redirect_uri,
                'response_type': 'token',
                'state': state,
                'force_verify': 'true',
            }
            if mode == 'broadcaster':
                params['scope'] = ' '.join(SCOPES)
            elif mode == 'chatbot':
                params['scope'] = ' '.join(CHAT_SCOPES)
            return AUTH_URL + '?' + urllib.parse.urlencode(params)

    def pop_state_mode(self, state):
        state = str(state or '')
        with self.lock:
            return self.states.pop(state, None)

    def validate_token(self, access_token):
        return self._http_json('GET', 'https://id.twitch.tv/oauth2/validate',
                               headers={'Authorization': 'OAuth ' + access_token})

    def check_client(self):
        """Проверить Client ID запросом к authorize-эндпоинту Twitch (без перехода по редиректу)."""
        with self.lock:
            client_id = self.config.get('client_id', '')
        if not client_id:
            return {'ok': False, 'status': 0, 'message': 'Client ID не указан'}
        params = {
            'client_id': client_id,
            'redirect_uri': self.implicit_redirect_uri,
            'response_type': 'token',
            'state': 'check',
        }
        url = AUTH_URL + '?' + urllib.parse.urlencode(params)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        req = urllib.request.Request(url, headers={'User-Agent': 'TwitchCards'})
        try:
            with opener.open(req, timeout=15) as resp:
                return {'ok': True, 'status': resp.status, 'message': 'Client ID принят Twitch'}
        except urllib.error.HTTPError as exc:
            code = exc.code
            body = ''
            try:
                body = exc.read().decode('utf-8', 'replace')[:300]
            except Exception:
                pass
            if code in (301, 302, 303, 307, 308):
                return {'ok': True, 'status': code, 'message': 'Client ID принят Twitch'}
            if code == 400:
                msg = 'Twitch отклонил Client ID — проверьте, что скопировали его кнопкой в консоли Twitch'
                try:
                    data = json.loads(body)
                    if data.get('message'):
                        msg = 'Twitch: %s' % data['message']
                        if data['message'] == 'invalid client':
                            msg += ' — скопируйте Client ID кнопкой «Копировать» в консоли Twitch (символы 0/o, 1/l легко перепутать)'
                except Exception:
                    pass
                return {'ok': False, 'status': code, 'message': msg}
            return {'ok': False, 'status': code, 'message': body or ('HTTP %s' % code)}
        except Exception as exc:
            return {'ok': False, 'status': 0, 'message': 'Не удалось проверить: %s' % exc}

    def accept_broadcaster_token(self, access_token):
        """Принять токен стримера из Implicit Flow (Client Secret не нужен)."""
        with self.lock:
            client_id = self.config.get('client_id', '')
        if not client_id:
            raise ValueError('Не указан Client ID')
        info = self.validate_token(access_token)
        if str(info.get('client_id')) != str(client_id):
            raise ValueError('Токен выдан для другого Client ID')
        scopes = info.get('scopes') or []
        if 'channel:read:redemptions' not in scopes and 'channel:manage:redemptions' not in scopes:
            raise ValueError('Не выданы права на награды (channel:read:redemptions) — попробуйте подключить заново')
        user = self._fetch_user_with_token(access_token)
        with self.lock:
            self.config['access_token'] = access_token
            self.config['refresh_token'] = ''
            self.config['user_id'] = user['id']
            self.config['user_login'] = user['login']
            self.config['user_name'] = user['name']
            # канал для чата = логин подключённого стримера (бот и чтение чата подхватывают сами)
            self.config['channel_login'] = user['login']
            self._save()
        self._autopick_reward()
        self.start_polling()
        return self.public_status()

    def check_chat_bot_token(self, access_token):
        """Проверить токен бота для чата (scope chat:edit) и вернуть данные аккаунта."""
        with self.lock:
            client_id = self.config.get('client_id', '')
        if not client_id:
            raise ValueError('Не указан Client ID')
        info = self.validate_token(access_token)
        if str(info.get('client_id')) != str(client_id):
            raise ValueError('Токен выдан для другого Client ID')
        scopes = info.get('scopes') or []
        if 'chat:edit' not in scopes:
            raise ValueError('Не выдано право писать в чат (chat:edit) — подключите бота заново')
        return self._fetch_user_with_token(access_token)

    def accept_viewer_token(self, access_token):
        """Принять токен зрителя из Implicit Flow и вернуть его данные Twitch."""
        with self.lock:
            client_id = self.config.get('client_id', '')
        if not access_token:
            raise ValueError('Нет токена')
        if client_id:
            info = self.validate_token(access_token)
            if str(info.get('client_id')) != str(client_id):
                raise ValueError('Токен выдан для другого Client ID')
        return self._fetch_user_with_token(access_token)

    def accept_chatbot_token(self, access_token):
        """Принять токен бота для чата (scope chat:read chat:edit, Client Secret не нужен)."""
        with self.lock:
            client_id = self.config.get('client_id', '')
        if not client_id:
            raise ValueError('Не указан Client ID')
        info = self.validate_token(access_token)
        if str(info.get('client_id')) != str(client_id):
            raise ValueError('Токен выдан для другого Client ID')
        scopes = info.get('scopes') or []
        if 'chat:edit' not in scopes:
            raise ValueError('Не выдано право писать в чат (chat:edit) — попробуйте подключить бота заново')
        user = self._fetch_user_with_token(access_token)
        with self.lock:
            self.config['chat_access_token'] = access_token
            self.config['chat_bot_login'] = user['login']
            self.config['chat_bot_name'] = user['name']
            self.config['chat_bot_enabled'] = True
            self._save()
        return self.public_status()

    def disconnect_chatbot(self):
        with self.lock:
            self.config['chat_access_token'] = ''
            self.config['chat_bot_login'] = ''
            self.config['chat_bot_name'] = ''
            self._save()
        return self.public_status()

    def handle_callback(self, query):
        error = (query.get('error_description') or query.get('error') or [''])[0]
        if error:
            raise ValueError(error)
        code = (query.get('code') or [''])[0]
        state = (query.get('state') or [''])[0]
        with self.lock:
            mode = self.states.pop(state, None)
            if not mode:
                raise ValueError('Неверный state (ссылка устарела) — попробуйте ещё раз')
            data = self._token_request({
                'client_id': self.config.get('client_id', ''),
                'client_secret': self.config.get('client_secret', ''),
                'code': code,
                'grant_type': 'authorization_code',
                'redirect_uri': self.redirect_uri,
            })
            if mode == 'viewer':
                access = data.get('access_token', '')
                user = self._fetch_user_with_token(access)
                return {'mode': 'viewer', 'user': user}
            self.config['access_token'] = data.get('access_token', '')
            self.config['refresh_token'] = data.get('refresh_token', '')
            self._save()
        self._fetch_user()
        self._autopick_reward()
        self.start_polling()
        return {'mode': 'broadcaster', 'status': self.public_status()}

    def _fetch_user_with_token(self, token):
        url = API_URL + '/users'
        headers = {'Client-Id': self.config.get('client_id', ''), 'Authorization': 'Bearer ' + token}
        data = self._http_json('GET', url, headers=headers)
        users = data.get('data') or []
        if not users:
            raise RuntimeError('Twitch не вернул данные пользователя')
        u = users[0]
        return {
            'id': u.get('id', ''),
            'login': u.get('login', ''),
            'name': u.get('display_name') or u.get('login') or '',
        }

    def _fetch_user(self):
        data = self._api('GET', '/users')
        users = data.get('data') or []
        if not users:
            raise RuntimeError('Twitch не вернул данные пользователя')
        user = users[0]
        with self.lock:
            self.config['user_id'] = user.get('id', '')
            self.config['user_login'] = user.get('login', '')
            self.config['user_name'] = user.get('display_name') or user.get('login') or ''
            self._save()
        return user

    # ---------- Награды ----------

    def list_rewards(self):
        """Список наград канала. ВАЖНО: без only_manageable_rewards=true — иначе Twitch
        вернёт только награды, созданные этим приложением (награды из панели Twitch
        отфильтровываются и список выглядит пустым)."""
        with self.lock:
            user_id = self.config.get('user_id', '')
        if not user_id:
            raise RuntimeError('Twitch ещё не подключён')
        try:
            data = self._api('GET', '/channel_points/custom_rewards', query={
                'broadcaster_id': user_id,
            })
        except RuntimeError as exc:
            text = str(exc)
            if '403' in text and ('affiliate' in text.lower() or 'partner' in text.lower()):
                raise RuntimeError(
                    'награды за баллы недоступны — канал должен быть партнёром или аффилиатом Twitch. '
                    'Это ограничение Twitch: без статуса аффилиата награды за баллы не работают.'
                )
            raise
        rewards = []
        for r in (data.get('data') or []):
            item = {
                'id': r.get('id'),
                'title': r.get('title'),
                'cost': r.get('cost'),
                'is_paused': bool(r.get('is_paused')),
                'is_enabled': bool(r.get('is_enabled', True)),
            }
            if 'is_manageable' in r:
                item['is_manageable'] = bool(r.get('is_manageable'))
            rewards.append(item)
        self.rewards_cache = rewards
        self.last_error = ''
        with self.lock:
            rid = self.config.get('reward_id', '')
            prid = self.config.get('pack_reward_id', '')
            for r in rewards:
                if r.get('id') == rid:
                    self.config['reward_title'] = r.get('title') or ''
                    self._save()
                if r.get('id') == prid:
                    self.config['pack_reward_title'] = r.get('title') or ''
                    self._save()
        return rewards

    def create_reward(self, title, cost, prompt_text=''):
        """Создать награду через API (Client-Id = наше приложение) — такую награду
        приложение сможет отмечать выполненной. Нужен scope channel:manage:redemptions."""
        with self.lock:
            user_id = self.config.get('user_id', '')
        if not user_id:
            raise RuntimeError('Twitch ещё не подключён')
        title = (title or '').strip() or 'Карточка'
        try:
            cost = int(cost)
        except (TypeError, ValueError):
            cost = 500
        cost = max(1, min(1000000, cost))
        body = {
            'title': title[:45],
            'cost': cost,
            'is_enabled': True,
            'is_user_input_required': False,
            'is_global_cooldown_enabled': False,
            'should_redemptions_skip_request_queue': False,
        }
        if prompt_text:
            body['prompt'] = prompt_text[:200]
        try:
            data = self._api('POST', '/channel_points/custom_rewards',
                             query={'broadcaster_id': user_id}, body=body)
        except RuntimeError as exc:
            text = str(exc)
            low = text.lower()
            if '403' in text and ('affiliate' in low or 'partner' in low):
                raise RuntimeError('Награды за баллы недоступны — канал должен быть партнёром или аффилиатом Twitch.')
            if 'duplicate' in low or 'already' in low or 'same title' in low:
                raise RuntimeError('Награда с таким названием уже существует — выберите её в списке.')
            raise
        created = (data.get('data') or [None])[0] or {}
        try:
            self.list_rewards()
        except Exception:
            pass
        return {
            'id': created.get('id'),
            'title': created.get('title') or title,
            'cost': created.get('cost') or cost,
        }

    def _autopick_reward(self):
        try:
            rewards = self.list_rewards()
        except Exception as exc:
            self.last_error = str(exc)
            return
        with self.lock:
            current = self.config.get('reward_id', '')
            if current and any(r.get('id') == current for r in rewards):
                return
            pick = None
            for r in rewards:
                title = (r.get('title') or '').lower()
                if ('карт' in title or 'card' in title) and not r.get('is_paused'):
                    pick = r
                    break
            if not pick:
                active = [r for r in rewards if not r.get('is_paused')]
                pick = active[0] if active else (rewards[0] if rewards else None)
            if pick:
                self.config['reward_id'] = pick.get('id') or ''
                self.config['reward_title'] = pick.get('title') or ''
                self._save()
            # слот пачки: ищем награду со словом «пачк»/«pack»
            with self.lock:
                has_pack = bool(self.config.get('pack_reward_id'))
            if not has_pack:
                pack_pick = None
                for r in rewards:
                    t = (r.get('title') or '').lower()
                    if ('пачк' in t or 'pack' in t) and not r.get('is_paused'):
                        pack_pick = r
                        break
                if pack_pick:
                    with self.lock:
                        self.config['pack_reward_id'] = pack_pick.get('id') or ''
                        self.config['pack_reward_title'] = pack_pick.get('title') or ''
                        self._save()

    # ---------- Опрос наград ----------

    def start_polling(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def stop_polling(self):
        self._stop.set()

    def _can_poll(self):
        with self.lock:
            c = self.config
            return bool(c.get('access_token') and c.get('enabled') and c.get('user_id')
                        and (c.get('reward_id') or c.get('pack_reward_id')))

    def _poll_loop(self):
        while not self._stop.is_set():
            try:
                if self._can_poll():
                    self._poll_once()
                    if self.last_error:
                        self.last_error = ''
            except Exception as exc:
                self.last_error = str(exc)
            self._stop.wait(POLL_INTERVAL)

    def _poll_once(self):
        with self.lock:
            user_id = self.config.get('user_id', '')
            reward_id = self.config.get('reward_id', '')
            reward_title = self.config.get('reward_title', '')
            pack_id = self.config.get('pack_reward_id', '')
            pack_title = self.config.get('pack_reward_title', '')
        targets = []
        if reward_id:
            targets.append((reward_id, 'card', reward_title))
        if pack_id and pack_id != reward_id:
            targets.append((pack_id, 'pack', pack_title))
        for rid, kind, default_title in targets:
            try:
                data = self._api('GET', '/channel_points/custom_rewards/redemptions', query={
                    'broadcaster_id': user_id,
                    'reward_id': rid,
                    'status': 'UNFULFILLED',
                })
            except RuntimeError as exc:
                text = str(exc)
                low = text.lower()
                if '403' in text and ('client' in low or 'manageable' in low):
                    raise RuntimeError(
                        'Награда создана не этим приложением (например, в панели Twitch) — Twitch не отдаёт её погашения '
                        'приложению. Нажмите «Создать награду» в админке и выберите новую награду.'
                    )
                if '403' in text and ('affiliate' in low or 'partner' in low):
                    raise RuntimeError('Награды за баллы доступны только партнёрам/аффилиатам Twitch.')
                raise
            items = data.get('data') or []
            # API отдаёт новые сверху — обрабатываем в хронологическом порядке
            for item in reversed(items):
                redemption_id = item.get('id')
                if not redemption_id or redemption_id in self.seen_redemptions:
                    continue
                self.seen_redemptions.add(redemption_id)
                if len(self.seen_redemptions) > 500:
                    self.seen_redemptions.clear()
                reward = item.get('reward') or {}
                user_name = item.get('user_name') or item.get('user_login') or 'Зритель'
                self.publish_event({
                    'type': 'twitch-redeem',
                    'redemption': {
                        'redemption_id': redemption_id,
                        'reward_id': rid,
                        'kind': kind,
                        'user_id': item.get('user_id') or '',
                        'user_login': item.get('user_login') or '',
                        'user_name': user_name,
                        'reward_title': reward.get('title') or default_title or 'Награда',
                        'redeemed_at': item.get('redeemed_at') or '',
                    },
                })

    # ---------- Прочее ----------

    def fulfill(self, redemption_id, reward_id=None):
        with self.lock:
            user_id = self.config.get('user_id', '')
            rid = reward_id or self.config.get('reward_id', '')
        if not (user_id and rid and redemption_id):
            return False
        self._api('PATCH', '/channel_points/custom_rewards/redemptions', query={
            'broadcaster_id': user_id,
            'reward_id': rid,
            'id': redemption_id,
        }, body={'status': 'FULFILLED'})
        return True

    def disconnect(self):
        with self.lock:
            for key in ('access_token', 'refresh_token', 'user_id', 'user_login', 'user_name', 'reward_id', 'reward_title'):
                self.config[key] = ''
            self.seen_redemptions.clear()
            self.rewards_cache = []
            self.last_error = ''
            self._save()
        return self.public_status()

    def public_status(self):
        with self.lock:
            c = self.config
            return {
                'client_id': c.get('client_id', ''),
                'has_secret': bool(c.get('client_secret')),
                'connected': bool(c.get('access_token') and c.get('user_id')),
                'user_login': c.get('user_login', ''),
                'user_name': c.get('user_name', ''),
                'reward_id': c.get('reward_id', ''),
                'reward_title': c.get('reward_title', ''),
                'pack_reward_id': c.get('pack_reward_id', ''),
                'pack_reward_title': c.get('pack_reward_title', ''),
                'enabled': bool(c.get('enabled', True)),
                'channel_login': c.get('channel_login', ''),
                'chat_command': c.get('chat_command', ''),
                'chat_cooldown': c.get('chat_cooldown', 60),
                'chat_enabled': bool(c.get('chat_enabled', True)),
                'chat_bot_login': c.get('chat_bot_login', ''),
                'chat_bot_name': c.get('chat_bot_name', ''),
                'chat_bot_enabled': bool(c.get('chat_bot_enabled', True)),
                'chat_announce_enabled': bool(c.get('chat_announce_enabled', True)),
                'chat_bot_replies': bool(c.get('chat_bot_replies', True)),
                'redirect_uri': self.redirect_uri,
                'last_error': self.last_error,
                'rewards': self.rewards_cache,
            }



