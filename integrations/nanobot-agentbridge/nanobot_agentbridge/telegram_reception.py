"""Fence new private intake to its original platform second and current pairing epoch."""
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from .private_files import private_text
from .telegram_media_receipts import BINDING_FIELDS,SOURCE_FIELDS,_initialize,_path,_pin_source,prepare_source,received_time,source_key
from .workspace_query_delivery import pairing_ref


async def scope(session,meta,record):
    from aiohttp import web
    matched=re.fullmatch(r'telegram:([1-9][0-9]*):([1-9][0-9]*)',record['endpoint_key'])
    if not matched:
        raise web.HTTPForbidden()
    result=await session.call_tool('agentbridge_host_telegram_endpoint',{
        'bot_id':matched[1],'sender_id':matched[2]},meta=meta)
    value=result.structuredContent or {}
    if (result.isError or value.get('endpointId')!=record['endpoint_id']
            or value.get('endpointKey')!=record['endpoint_key'] or value.get('conversationRef')!=record['session_key']
            or not pairing_ref(value.get('pairingRef')) or type(value.get('generationScoped')) is not bool
            or (value['generationScoped'] and (type(value.get('receptionFloor')) is not int or value['receptionFloor']<=0
                or record['credential_ref']!='tg-'+value['pairingRef']))):
        raise web.HTTPForbidden()
    return value


def _freeze_local_source(host, record, body, pairing):
    from aiohttp import web
    key, _ = source_key(record, body)
    if not all(isinstance(record.get(k), str) and record[k] for k in SOURCE_FIELDS):
        raise web.HTTPForbidden()
    route = {k: record[k] for k in SOURCE_FIELDS}
    frozen = (
        record["user_subject"],
        key,
        record["endpoint_id"],
        body["receivedAt"],
        pairing,
        json.dumps(route, sort_keys=True),
        hashlib.sha256(private_text(Path(record["tokenFile"])).strip().encode()).hexdigest(),
    )
    path = _path(host, record)
    if path.is_symlink():
        raise web.HTTPForbidden()
    path.touch(mode=0o600, exist_ok=True)
    with sqlite3.connect(path) as db:
        _initialize(db)
        db.execute("INSERT OR IGNORE INTO telegram_media_sources VALUES(?,?,?,?,?,?,?)", frozen)
        saved = db.execute("SELECT * FROM telegram_media_sources WHERE subject=? AND request_key=?", frozen[:2]).fetchone()
        if saved != frozen:
            raise web.HTTPForbidden()
    return {"recorded": True, "pairingRef": pairing, "receivedAt": body["receivedAt"]}


async def receive(host,record,body):
    from aiohttp import web
    from .session_pool import open_host_session
    req=host.worker_payload(record,None)
    body=dict(body)
    intent=body.pop("conversation",None)
    resolved={}
    async with open_host_session(host,req,lane='telegram-reception') as (session,meta,level):
        if intent and level=="L3":
            meta={**meta, "io.agentbridge/conversation-version":1}
        current=await scope(session,meta,record)
        if intent and level=="L3" and current.get("conversationVersion")==1:
            if not isinstance(intent,dict) or type(body.get("messageId")) is not int:
                raise web.HTTPForbidden()
            key="tg:"+record["endpoint_key"][9:]+":"+str(body["messageId"])
            data={**intent, "endpointKey":record["endpoint_key"], "requestKey":key}
            file_action = intent.get("kind") in ("fileClaim", "fileAck")
            delivering=file_action or intent.get("kind") in ("deliver", "present", "mediaPart")
            if file_action:
                fields = {"kind", "runId", "answerHash"}
                if intent["kind"] == "fileAck":
                    fields.update(("fileId", "sha256", "messageId"))
                if set(intent) != fields or not record["endpoint_key"].startswith("telegram:"):
                    raise web.HTTPForbidden()
                del data["kind"]
            if not delivering:
                data["headProtocol"]=1
                stamp=received_time(body.get("receivedAt"))
                if current["generationScoped"] and stamp.timestamp()<=current["receptionFloor"]:
                    raise web.HTTPForbidden()
                data["receivedAt"]=int(stamp.timestamp())
            reply=await session.call_tool("agentbridge_host_conversation",
                {"action":intent["kind"] if delivering else "receive","data":data},meta=meta)
            decision=reply.structuredContent
            if reply.isError or not isinstance(decision,dict):
                raise web.HTTPServiceUnavailable()
            if delivering:
                status = {"allowed":decision.get("allowed") is True, "stopped":decision.get("stopped") is True}
                if intent["kind"] == "deliver" and status["allowed"] and "presentationVersion" in decision:
                    status.update(presentationVersion=decision["presentationVersion"], partCount=decision.get("partCount"))
                    if decision["presentationVersion"] == 3:
                        status.update(tails=decision.get("tails"), displayHash=decision.get("displayHash"))
                        if decision.get("tailsOnly") is True:
                            status["tailsOnly"] = True
                if intent["kind"] == "deliver" and status["allowed"] and type(decision.get("fileCount")) is int:
                    if decision["fileCount"] > 0:
                        status["fileCount"] = decision["fileCount"]
                if intent["kind"] == "fileClaim" and status["allowed"]:
                    file = decision.get("file")
                    fields = ("id", "filename", "contentType", "contentBase64", "sha256")
                    if not isinstance(file, dict) or not all(isinstance(file.get(k), str) for k in fields):
                        return {"allowed": False}
                    status["file"] = {k: file[k] for k in fields}
                return status
            if decision.get("mode") == "legacy":
                decision={"mode":"stop","reason":"会话版本已变化，请更新服务后再试。本次未办理。"}
            if decision.get("mode") not in ("shared","stop"):
                raise web.HTTPServiceUnavailable()
            resolved={"conversation":decision}
        elif intent and level=="L3":
            # A missing protocol is not permission to call the unscoped runner.
            resolved={"conversation":{"mode":"stop","reason":"会话入口暂不可用，本次未办理。"}}
    if not current['generationScoped']:
        return {'accepted':True,'generationScoped':False,**resolved}
    if level not in {'L2','L3'}:
        raise web.HTTPForbidden()
    stamp=received_time(body.get('receivedAt'))
    if stamp.timestamp()<=current['receptionFloor']:
        raise web.HTTPForbidden()
    if level=='L3':
        result=await prepare_source(host,record,body)
        if result['pairingRef']!=current['pairingRef']:
            raise web.HTTPForbidden()
    else:
        result=_freeze_local_source(host,record,body,current['pairingRef'])
    return {'accepted':True,'generationScoped':True,**result,**resolved}


async def validate(host,record,key,*,opened=None):
    """Called by accept/history before admitting a new role or model execution."""
    from aiohttp import web
    matched=re.fullmatch(r'tg:([1-9][0-9]*):([1-9][0-9]*):([1-9][0-9]*)',str(key))
    if not matched or record['endpoint_key']!='telegram:'+matched[1]+':'+matched[2]:
        raise web.HTTPForbidden()
    if opened is None:
        from .session_pool import open_host_session
        async with open_host_session(host,host.worker_payload(record,None),lane='telegram-reception') as (session,meta,level):
            current=await scope(session,meta,record)
    else:
        # Pi serializes a delivery on one lane. Re-check the endpoint on the
        # caller's authenticated session instead of waiting for our own lease.
        session,meta,level=opened
        current=await scope(session,meta,record)
    if not current['generationScoped']:
        return None
    path=_path(host,record)
    if level not in {'L2','L3'} or not path.is_file() or path.is_symlink():
        raise web.HTTPForbidden()
    with sqlite3.connect(path) as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_media_sources'").fetchone()
        row=db.execute('SELECT received_at,pairing FROM telegram_media_sources WHERE subject=? AND request_key=?',
                       (record['user_subject'],key)).fetchone() if exists else None
    if not row or row[1]!=current['pairingRef'] or received_time(row[0]).timestamp()<=current['receptionFloor']:
        raise web.HTTPForbidden()
    body={'messageId':int(matched[3]),'receivedAt':row[0],'pairingRef':row[1]}
    _pin_source(path,record,body)
    return body


def reply_target(msg, bot):
    ref = msg.get("reply_to_message")
    if (bot and isinstance(ref, dict) and type(ref.get("message_id")) is int
            and type(msg.get("message_id")) is int and 0 < ref["message_id"] < msg["message_id"]
            and isinstance(ref.get("from"), dict) and ref["from"].get("id") == bot and ref["from"].get("is_bot") is True
            and isinstance(ref.get("chat"), dict) and ref["chat"].get("type") == "private"
            and ref["chat"].get("id") == msg.get("chat", {}).get("id")
            and not any(k in ref for k in ("forward_origin", "via_bot", "sender_chat", "business_connection_id"))):
        return ref["message_id"]


def _intent(msg, bot=None):
    from agentbridge.core.chat_mirror import public_mirror_text
    from .telegram_media import MEDIA_FIELDS, shared_intake
    text = msg["text"].strip() if isinstance(msg.get("text"), str) else ""
    if text.startswith("/once"):
        from .shared_conversation import parse_once
        try:
            body, limits = parse_once(text)
        except ValueError:
            return {"kind": "unsupported"}
        if (any(k in msg for k in (*MEDIA_FIELDS, "reply_to_message", "external_reply", "quote",
                "forward_origin", "forward_from", "forward_date", "via_bot", "sender_chat", "business_connection_id"))
                or not public_mirror_text(text, maximum=20000) or not public_mirror_text(body)):
            return {"kind": "unsupported"}
        return {"kind": "limitedText", "turnLimits": limits, "inputHash": hashlib.sha256(text.encode()).hexdigest(),
                "bodyHash": hashlib.sha256(body.encode()).hexdigest()}
    if any(key in msg for key in MEDIA_FIELDS):
        return shared_intake(msg, bot)[0]
    from agentbridge.core.conversation_commands import SLASH
    ordinary = not text.startswith("/") or text in SLASH
    if "reply_to_message" in msg and ordinary and public_mirror_text(text, maximum=20000):
        if target := reply_target(msg, bot):
            return {"kind":"text", "inputHash":hashlib.sha256(text.encode()).hexdigest(), "replyTo":target}
    if "reply_to_message" not in msg and public_mirror_text(text, maximum=20000):
        if re.fullmatch(r"/(?:threads|private|pause|resume|use(?: [0-9a-f]{8})?|newchat(?: .{1,48})?)", text):
            return {"kind":"command","command":text}
        if ordinary:
            return {"kind":"text","inputHash":hashlib.sha256(text.encode()).hexdigest()}
    return {"kind":"unsupported"}


def preflight(pilot,msg,chat,message,binding,digest):
    from agentbridge.workspace.gateway import GatewayRequestError
    from .telegram_errors import TelegramUnavailable
    date=msg.get('date')
    stamp=None
    if type(date) is int and date>0:
        try:
            stamp=datetime.fromtimestamp(date,timezone.utc).isoformat()
        except (ValueError,OverflowError):
            pass
    intent = _intent(msg, pilot.bot_id)
    retried=False
    while True:
        try:
            value=pilot.gateway._request('telegram-received-source',{
                'binding':binding,'messageId':message,'receivedAt':stamp,'conversation':intent})
            if value.get('accepted') is not True or type(value.get('generationScoped')) is not bool:
                raise TelegramUnavailable('Original intake acknowledgement unavailable')
            if value['generationScoped']:
                if value.get('receivedAt')!=stamp or not pairing_ref(value.get('pairingRef')):
                    raise TelegramUnavailable('Original intake scope unavailable')
                frozen=json.dumps({k:binding[k] for k in BINDING_FIELDS},sort_keys=True)
                with pilot.db:
                    pilot.db.execute('INSERT OR IGNORE INTO telegram_inbound_sources VALUES(?,?,?,?,?,?)',
                        (pilot.bot_id,chat,message,frozen,value['pairingRef'],stamp))
                    original=pilot.db.execute('SELECT binding_json,pairing,received_at FROM telegram_inbound_sources WHERE bot=? AND chat=? AND message=?',
                        (pilot.bot_id,chat,message)).fetchone()
                    if tuple(original)!=(frozen,value['pairingRef'],stamp):
                        raise TelegramUnavailable('Original intake scope changed')
            decision=value.get("conversation") or {}
            if isinstance(msg.get("text"), str) and msg["text"].lstrip().startswith("/once"):
                if intent["kind"] != "limitedText":
                    decision = dict(mode="stop", reason="请单独发纯文本，如 /once noHistory,noFetch 你的问题。")
                elif decision.get("mode") not in ("shared", "stop"):
                    decision = dict(mode="stop", reason="当前入口不支持本轮限制，未执行。")
            if decision.get("mode")=="stop":
                with pilot.db:
                    first=pilot.db.execute("INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?,'conversation_notice',NULL,NULL)",
                        (pilot.bot_id,chat,message,binding["user_subject"],digest)).rowcount
                if first:
                    pilot.deliver(chat,message,decision["reason"])
                return False
            if decision.get("mode")=="shared":
                with pilot.db:
                    pilot.db.execute("INSERT OR IGNORE INTO telegram_conversation_messages VALUES(?,?,?)",
                        (pilot.bot_id,chat,message))
            return True
        except GatewayRequestError as exc:
            binding_code=pilot.host_type.upper()+'_BINDING_UNAVAILABLE'
            if (not retried and exc.code==binding_code
                    and chat in getattr(pilot,'_paired_bindings',{})):
                retried=True
                pilot._paired_bindings.pop(chat,None)
                fresh_binding,fresh_digest=pilot._binding(chat)
                if fresh_binding==binding and fresh_digest==digest:
                    continue
            if exc.code not in {binding_code,pilot.host_type.upper()+'_INVALID_REQUEST'}:
                raise TelegramUnavailable('Original intake scope temporarily unavailable') from None
            with pilot.db:
                first=pilot.db.execute("INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?,'reception_rejected',NULL,NULL)",
                    (pilot.bot_id,chat,message,binding['user_subject'],digest)).rowcount
            if first:
                pilot.deliver(chat,message,'这条消息无法确认属于当前配对，未开始处理。请在完成配对后重新发送。')
            return False
