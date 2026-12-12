"""Actual OpenClaw Telegram channel with a private loopback-only Bot API.

Only Telegram transport is synthetic. The host, AgentBridge plugin, central
service and configured model run normally; no production Bot token is imported.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import tempfile
import threading
import time
from urllib.parse import parse_qs

from tests.support.skill_host_acceptance import run_isolated_process

BOT = 8807
TOKEN = '8807:synthetic-skill-transport-only'
PEER = 501
SESSION = 'agent:main:telegram:direct:501'


class LoopbackTelegram:
    def __init__(self):
        self.condition = threading.Condition()
        self.updates = []
        self.messages = {}
        self.calls = []
        self.sequence = 1000
        self.stopped = False
        self.received = set()
        transport = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.dispatch({k: v[-1] for k, v in parse_qs(self.path.partition('?')[2]).items()})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                try:
                    body = json.loads(raw) if 'json' in self.headers.get('Content-Type', '') else {
                        k: v[-1] for k, v in parse_qs(raw.decode()).items()}
                except (ValueError, UnicodeError):
                    self.send_error(400)
                    return
                self.dispatch(body)

            def dispatch(self, body):
                route = self.path.partition('?')[0]
                if not route.startswith('/bot' + TOKEN + '/'):
                    self.send_error(403)
                    return
                try:
                    result = transport.call(route.rsplit('/', 1)[-1], body)
                except (ValueError, KeyError, TypeError):
                    payload = {'ok': False, 'error_code': 400, 'description': 'Unsupported synthetic Bot API request'}
                else:
                    payload = {'ok': True, 'result': result}
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)

    def call(self, method, body):
        with self.condition:
            self.calls.append(method)
            if method == 'getMe':
                return {'id': BOT, 'is_bot': True, 'first_name': 'Isolated Skill', 'username': 'isolated_skill_fixture_bot'}
            if method == 'getWebhookInfo':
                return {'url': '', 'pending_update_count': 0}
            if method == 'getUpdates':
                offset = int(body.get('offset') or 0)
                self.condition.wait_for(lambda: self.stopped or any(u['update_id'] >= offset for u in self.updates), timeout=1)
                updates = [u for u in self.updates if u['update_id'] >= offset]
                self.received.update(u['update_id'] for u in updates)
                return updates
            if method in {'deleteWebhook', 'setMyCommands', 'deleteMyCommands', 'sendChatAction', 'setMessageReaction', 'answerCallbackQuery'}:
                return True
            if method in {'sendMessage', 'editMessageText', 'editMessageReplyMarkup', 'deleteMessage'}:
                if str(body.get('chat_id')) not in {'501', '502'}:
                    raise ValueError('Only synthetic private recipients are allowed')
                if method == 'sendMessage':
                    self.sequence += 1
                    mid = self.sequence
                else:
                    mid = int(body['message_id'])
                    if mid not in self.messages:
                        raise ValueError('Unknown synthetic message')
                if method == 'deleteMessage':
                    self.messages.pop(mid)
                    return True
                message = {**self.messages.get(mid, {}), 'message_id': mid, 'date': int(time.time()),
                           'chat': {'id': int(body['chat_id']), 'type': 'private'},
                           'from': {'id': BOT, 'is_bot': True, 'first_name': 'Isolated Skill'}}
                message.update({k: body[k] for k in ('text', 'reply_markup', 'reply_parameters', 'reply_to_message_id') if k in body})
                if isinstance(message.get('reply_markup'), str):
                    message['reply_markup'] = json.loads(message['reply_markup'])
                self.messages[mid] = message
                self.condition.notify_all()
                return message
            raise ValueError('Unexpected Bot API method')

    def receive(self, text):
        with self.condition:
            number = len(self.updates) + 1
            self.updates.append({'update_id': number, 'message': {
                'message_id': number, 'date': int(time.time()),
                'chat': {'id': PEER, 'type': 'private', 'first_name': 'Synthetic Alice'},
                'from': {'id': PEER, 'is_bot': False, 'first_name': 'Synthetic Alice'}, 'text': text}})
            self.condition.notify_all()
            return number, self.sequence

    def visible(self, after):
        with self.condition:
            return [dict(m) for mid, m in sorted(self.messages.items()) if mid > after and m['chat']['id'] == PEER]

    def close(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def configure_telegram(fixture, config: dict) -> None:
    if getattr(fixture, '_skill_telegram', None) is not None:
        raise ValueError('Telegram transport is already configured')
    transport = LoopbackTelegram()
    fixture._skill_telegram = transport
    # Codex derives its native-hook relay ID from agent + session, while its
    # registry lives under os.tmpdir(), outside OPENCLAW_STATE_DIR. Parallel
    # synthetic private peers therefore need a process-local temp namespace.
    # Gateway, provider and native hook children inherit this same directory.
    fixture._skill_telegram_tmp = tempfile.mkdtemp(prefix='ab-skill-tg-', dir='/tmp')
    fixture.env['TMPDIR'] = fixture._skill_telegram_tmp
    config.setdefault('channels', {})['telegram'] = {
        'enabled': True, 'botToken': TOKEN, 'apiRoot': transport.url,
        'dmPolicy': 'allowlist', 'allowFrom': ['501', '502'], 'groupPolicy': 'disabled',
        'commands': {'native': False, 'nativeSkills': False},
        'streaming': {'mode': 'off'}, 'replyToMode': 'all',
    }
    config.setdefault('session', {})['dmScope'] = 'per-channel-peer'
    plugins = config['plugins']
    if 'telegram' not in plugins['allow']:
        plugins['allow'].append('telegram')
    plugins.setdefault('entries', {})['telegram'] = {'enabled': True}
    plugin = plugins['entries']['agentbridge-interactions']['config']
    plugin['identityBindings'] = [
        {'channel': 'telegram', 'senderId': str(peer), 'tokenEnv': 'SKILL_HOST_' + label + '_TOKEN'}
        for peer, label in ((501, 'ALICE'), (502, 'BOB'))]
    fixture._skill_telegram_card_origins = tuple(plugin.get('allowedCardOrigins', []))


def _plain(message):
    content = message.get('content', '')
    if isinstance(content, str):
        return content
    return '\n'.join(p.get('text', '') for p in content if p.get('type') == 'text')


def telegram_card_urls(messages):
    """Count one presentation per message, preserving duplicate sends and conflicting targets."""
    urls = []
    for message in messages:
        rows = (message.get('reply_markup') or {}).get('inline_keyboard', [])
        buttons = [button for row in rows for button in row]
        if len(buttons) == 2:
            # The native Telegram renderers expose the same card in the
            # embedded Web App and the external browser. Only this exact
            # pair on a single receipt can represent one presentation.
            embedded = [b['web_app'].get('url') for b in buttons if b.get('web_app') and 'url' not in b]
            external = [b['url'] for b in buttons if b.get('url') and 'web_app' not in b]
            if len(embedded) == 1 and embedded == external:
                urls.append(embedded[0])
                continue
        for button in buttons:
            if 'web_app' in button and 'url' in button:
                urls.extend([button['url'], button['web_app']['url']])
            else:
                urls.append(button.get('url') or (button.get('web_app') or {}).get('url', ''))
    return urls


def telegram_turn(fixture, case, *, node, openclaw, timeout, continuous=False):
    transport = fixture._skill_telegram
    if not continuous and not case.get("requires"):
        code, stdout, _ = run_isolated_process([str(node), str(openclaw), 'gateway', 'call', 'sessions.reset',
            '--params', json.dumps({'key': SESSION, 'reason': 'new'}), '--json', '--timeout', '30000'],
            env=fixture.env, cwd=fixture.home / 'workspace', timeout=40)
        if code != 0 or json.loads(stdout).get('ok') is not True:
            raise RuntimeError('Isolated Telegram session reset failed')
    previous = {}
    if continuous and case.get('unassigned'):
        before = fixture.gateway_client.call('chat.history', {'sessionKey': SESSION, 'limit': 100, 'maxChars': 200000})
        previous = next((m for m in reversed(before.get('messages', [])) if m.get('role') == 'assistant'
                         and m.get('model') and m['model'] != 'delivery-mirror'), {})
    update, marker = transport.receive(case['prompt'])
    deadline = time.monotonic() + timeout
    last = None
    stable = 0
    history = {}
    stop = case.get('unassigned')
    while time.monotonic() < deadline:
        visible = transport.visible(marker)
        if case.get('requires'):
            visible = [message for message in visible
                       if str((message.get('reply_parameters') or {}).get('message_id')
                              or message.get('reply_to_message_id')) == str(update)]
        urls = telegram_card_urls(visible)
        card = any(url.startswith(origin.rstrip('/') + '/') for url in urls
                   for origin in fixture._skill_telegram_card_origins)
        if visible:
            history = fixture.gateway_client.call('chat.history', {'sessionKey': SESSION, 'limit': 100, 'maxChars': 200000})
        messages = history.get('messages', [])
        actual = next((m for m in reversed(messages) if m.get('role') == 'assistant'
                       and m.get('model') and m['model'] != 'delivery-mirror'), {})
        if card and case['output'] in ('field', 'recover'):
            return '\n'.join(m.get('text', '') for m in visible), True, {
                'transport': 'actual-openclaw-telegram-loopback', 'updateConsumed': update in transport.received,
                'outboundReceipts': [m['message_id'] for m in visible], 'realTelegram': False, '_card_urls': urls,
                'model': actual.get('model'), 'provider': actual.get('provider')}
        if visible:
            final = messages[-1] if messages else {}
            has_final = final.get('role') == 'assistant' and final.get('stopReason') not in {'toolUse', 'tool_use'} and _plain(final).strip()
            state = tuple((m['message_id'], m.get('text', '')) for m in visible)
            stable = stable + 1 if state == last else 0
            last = state
            # The pre-model denial hook returns directly to the authenticated
            # channel. It never creates an assistant model transcript.
            central_stop = (stop and previous == actual and update in transport.received
                            and len(visible) == 1 and visible[0].get('text', '').endswith('已按要求停止。')
                            and str((visible[0].get('reply_parameters') or {}).get('message_id')
                                    or visible[0].get('reply_to_message_id')) == str(update))
            status_reply = (case['id'] == 'timeout-status' and update in transport.received
                            and any('原工作日志填写卡仍在等待本人填写' in m.get('text', '') for m in visible))
            if (central_stop if stop else has_final or status_reply) and stable >= 2:
                return '\n'.join(m.get('text', '') for m in visible), card, {
                    'transport': 'actual-openclaw-telegram-loopback', 'updateConsumed': update in transport.received,
                    'outboundReceipts': [m['message_id'] for m in visible], 'realTelegram': False, '_card_urls': urls,
                    **({'originalReplyConfirmed': True, 'stoppedBeforeModel': True} if central_stop else {}),
                    'model': None if central_stop else actual.get('model'),
                    'provider': None if central_stop else actual.get('provider')}
        time.sleep(.5)
    raise TimeoutError('Actual Telegram channel did not deliver a final response within the observation interval')


def close_telegram(fixture):
    transport = getattr(fixture, '_skill_telegram', None)
    if transport is not None:
        transport.close()
        fixture._skill_telegram = None
