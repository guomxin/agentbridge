"""Actual OpenClaw Telegram channel with a private loopback-only Bot API.

Only Telegram transport is synthetic. The host, AgentBridge plugin, central
service and configured model run normally; no production Bot token is imported.
"""
from __future__ import annotations

from hashlib import sha256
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
        self.wrong_recipient = False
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
                if str(body.get('chat_id')) != str(PEER):
                    self.wrong_recipient = True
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
                for key in ('reply_markup', 'reply_parameters'):
                    if isinstance(message.get(key), str):
                        message[key] = json.loads(message[key])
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
            if self.wrong_recipient:
                raise AssertionError("Delivery to another Telegram peer")
            return [dict(m) for mid, m in sorted(self.messages.items()) if mid > after and m['chat']['id'] == PEER]

    def close(self):
        with self.condition:
            self.stopped = True
            self.condition.notify_all()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def configure_telegram(fixture, config: dict, *, reply_mode="message_tool") -> None:
    if getattr(fixture, '_skill_telegram', None) is not None:
        raise ValueError('Telegram transport is already configured')
    # Use the real, message-capable Telegram dispatch policy. The fake API
    # remains the only possible destination and no non-synthetic keys are used.
    if reply_mode not in ("message_tool", "automatic"):
        raise ValueError("Unsupported reply mode")
    fixture._skill_reply_mode = reply_mode
    allowed = ["agentbridge-interactions"]
    if reply_mode == "message_tool":
        allowed.append("message")
        config.setdefault("messages", {})["visibleReplies"] = reply_mode
    else:
        config.get("messages", {}).pop("visibleReplies", None)
    config.setdefault("tools", {})["allow"] = allowed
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


def reply_target(message):
    targets = {str(value) for value in (
        (message.get("reply_parameters") or {}).get("message_id"), message.get("reply_to_message_id")
    ) if value is not None}
    return next(iter(targets)) if len(targets) == 1 else None


def turn_receipts(messages, update):
    """Only a reply to a known, earlier synthetic inbound can be set aside.

    LoopbackTelegram.receive assigns contiguous inbound message IDs starting at
    one. Native cards may not carry reply metadata. Keep every unaddressed or
    conflicting receipt, including multiple answers to this same input.
    """
    current, late = [], []
    for message in messages:
        target = reply_target(message)
        if target and target.isascii() and target.isdecimal() and 0 < int(target) < update:
            late.append({"messageId": message["message_id"], "replyTo": int(target),
                         "receiptSha256": sha256(json.dumps(message, sort_keys=True).encode()).hexdigest()})
        else:
            current.append(message)
    return current, late


def turn_terminal(messages, prompt):
    # A delivery mirror or an earlier answer is not a model completion. Match
    # only the latest user's own text and the latest real assistant response.
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            if _plain(messages[i]).strip() != prompt.strip():
                return None
            actual = next((m for m in reversed(messages[i + 1:]) if m.get("role") == "assistant"
                           and m.get("model") and m["model"] != "delivery-mirror"), {})
            return actual if actual.get("stopReason") == "stop" and _plain(actual).strip() else None
    return None


def tool_receipt(assistant, result, delivered):
    if (assistant.get("role") != "assistant" or assistant.get("stopReason") != "toolUse" or
            result.get("role") != "toolResult" or result.get("toolName") != "message"
            or result.get("isError") is not False or not result.get("toolCallId")):
        return None
    calls = [c for c in assistant.get("content", []) if isinstance(c, dict) and c.get("type") == "toolCall"
             and c.get("name") == "message" and c.get("id") == result["toolCallId"]
             and (c.get("arguments") or {}).get("action") == "send"]
    if len(calls) != 1:
        return None
    for part in result.get("content", []):
        if not isinstance(part, dict) or part.get("type") != "toolResult":
            continue
        try:
            receipt = json.loads(part.get("text", ""))
        except (ValueError, TypeError):
            continue
        if isinstance(receipt, dict) and receipt.get("ok") is True and str(receipt.get("messageId")) in delivered:
            return int(receipt["messageId"])
    return None


def native_send_receipt(fixture, prompt, visible, update, *, plan=False):
    """Match the SDK's completed message(send) to the actual loopback Bot API id.

    In message-tool mode a final send can end in a tool result, without
    assistant text or Telegram reply_to metadata. A send attempt alone,
    an assistant mirror, and a generic tool success are all insufficient.
    """
    if fixture._skill_reply_mode != "message_tool" or not getattr(fixture, "home", None):
        return None
    directory = fixture.home / "openclaw/agents/main/sessions"
    delivered = {str(m["message_id"]) for m in visible
                 if m.get("chat", {}).get("id") == PEER and m.get("text")
                 and (reply_target(m) == str(update) or
                      not any(k in m for k in ("reply_parameters", "reply_to_message_id")))}
    if not delivered:
        return None
    for path in directory.glob("*.jsonl"):
        completed = {}
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            if '"model.completed"' not in line and '"session.ended"' not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue  # Last frame may still be in flight.
            data = record.get("data") or {}
            key = data.get("threadId"), data.get("turnId")
            if not all(key) or any(data.get(k) for k in ("promptError", "aborted", "timedOut", "yieldDetected")):
                continue
            if record.get("type") == "session.ended" and data.get("status") == "success" and key in completed:
                return completed[key]
            if record.get("type") != "model.completed":
                continue
            messages = data.get("messagesSnapshot") or []
            user = next((m for m in reversed(messages) if m.get("role") == "user"), {})
            if (len(messages) < 3 or user.get("sourceChannel") != "telegram" or
                    str(user.get("senderId")) != str(PEER) or _plain(user).strip() != prompt.strip()):
                continue
            if plan:
                # A host projection can end without model text. Require a
                # successful plan call in this turn. Only a proven message
                # receipt preceding the first plan can be a progress notice.
                current = messages[1 + max(i for i, m in enumerate(messages) if m is user):]
                progress = []
                for assistant, result in zip(current, current[1:]):
                    name = result.get("toolName")
                    if (name in ("agentbridge_task_plan_prepare", "agentbridge_task_plan_get")
                            and result.get("role") == "toolResult" and result.get("isError") is False
                            and result.get("toolCallId") and assistant.get("role") == "assistant"
                            and any(isinstance(c, dict) and c.get("type") == "toolCall"
                                    and c.get("name") == name and c.get("id") == result["toolCallId"]
                                    for c in assistant.get("content", []))):
                        completed[key] = progress
                        break
                    if mid := tool_receipt(assistant, result, delivered):
                        progress.append(mid)
            elif mid := tool_receipt(*messages[-2:], delivered):
                completed[key] = mid
    return None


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
    stop = case.get('unassigned')
    while time.monotonic() < deadline:
        visible, late = turn_receipts(transport.visible(marker), update)
        replies = [m for m in visible if reply_target(m) == str(update)]
        if visible and update in transport.received:
            urls = telegram_card_urls(visible)
            card = any(url.startswith(origin.rstrip('/') + '/') for url in urls
                       for origin in fixture._skill_telegram_card_origins)
            history = fixture.gateway_client.call('chat.history', {'sessionKey': SESSION, 'limit': 100, 'maxChars': 200000})
            messages = history.get('messages', [])
            actual = next((m for m in reversed(messages) if m.get('role') == 'assistant'
                           and m.get('model') and m['model'] != 'delivery-mirror'), {})
            state = json.dumps(visible, sort_keys=True)
            stable = stable + 1 if state == last else 0
            last = state
            # Only the native denial and recovery paths can complete without a
            # fresh model turn. Both must reply to this exact inbound message.
            central_stop = (stop and previous == actual and len(visible) == len(replies) == 1
                            and replies[0].get('text', '').endswith('已按要求停止。'))
            recovery = case.get("requires") and (
                any(url.startswith(origin.rstrip('/') + '/') for url in telegram_card_urls(replies)
                    for origin in fixture._skill_telegram_card_origins)
                or case['id'] == 'timeout-status' and any(
                    '原工作日志填写卡仍在等待本人填写' in m.get('text', '') for m in replies))
            # The initial fill card is a proactive send during tool execution.
            # Keep it, but wait for this turn's terminal assistant AND wire reply.
            terminal = turn_terminal(messages, case["prompt"])
            native = (native_send_receipt(fixture, case["prompt"], visible, update)
                      if stable >= 2 and not stop and not case.get("requires") and not terminal else None)
            plan = (native_send_receipt(fixture, case["prompt"], visible, update, plan=True)
                    if stable >= 2 and case.get("output") in {"field", "draft", "empty"} else None)
            notices = [m for m in visible if m["message_id"] in (plan or [])
                       and not telegram_card_urls([m]) and not reply_target(m)]
            body = [m for m in visible if m not in notices]
            projection = plan is not None and len(body) == len(replies) == 1 and body == replies
            unconfirmed = (len(visible) == len(replies) == 1 and
                           replies[0].get("text") == "本次未能确认完整的只读答复，请在原会话核对任务状态。未自动重试。")
            if unconfirmed and stable >= 2:
                raise RuntimeError("Private read outcome not confirmed")
            # The pending-input notification is itself the visible final for
            # message-only fills. observed_turn also verifies this exact URL
            # against the current task, interaction and active presentation.
            standalone = bool(case["id"] == "fill" and fixture._skill_reply_mode == "message_tool"
                              and (terminal or plan is not None) and card and len(urls) == len(body) == 1
                              and not any(k in body[0] for k in ("reply_parameters", "reply_to_message_id")))
            finished = central_stop if stop else recovery or (replies and terminal) or native or standalone or projection
            if finished and stable >= 2:
                if case["id"] in {"similar", "similar-paraphrase", "pending-single", "pending-batch"}:
                    if len(visible) != 1 or len(replies) != 1 or card:
                        raise AssertionError("Expected exactly one original private read reply, without cards")
                return '\n'.join(m.get('text', '') for m in body), card, {
                    'planTerminal': plan is not None, 'progressReceipts': [m['message_id'] for m in notices],
                    'replyMode': fixture._skill_reply_mode,
                    'transport': 'actual-openclaw-telegram-loopback', 'updateConsumed': True,
                    'outboundReceipts': [m['message_id'] for m in visible], 'realTelegram': False, '_card_urls': urls,
                    'originalReplyConfirmed': bool(replies), 'nativeSendReceipt': native, 'standaloneCard': standalone, 'replyReceipts': [m['message_id'] for m in replies],
                    'priorTurnDeliveries': late, 'modelTerminal': bool(terminal),
                    **({'stoppedBeforeModel': True} if central_stop else {}),
                    'model': (terminal or {}).get('model'), 'provider': (terminal or {}).get('provider')}
        time.sleep(.5)
    raise TimeoutError('Actual Telegram channel did not deliver a final response within the observation interval')


def close_telegram(fixture):
    transport = getattr(fixture, '_skill_telegram', None)
    if transport is not None:
        transport.close()
        fixture._skill_telegram = None
