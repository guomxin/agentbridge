import { createHash } from 'node:crypto';
import { hostContextMeta } from './host-contract.js';
import { compactCompletedEntries, openTimelineLocalStore } from './timeline-storage.js';
import { telegramBotToken } from './telegram-identity.js';

const hash = value => createHash('sha256').update(value, 'utf8').digest('hex');
const NAMESPACE = 'agentbridge.timeline.projection.v2';
const MAXIMUM_TEXT = 200_000;
const PRIVATE = /\/(?:flow\/)?(?:auth|authorize|input|download|media|results|result-view)\/[a-z0-9_-]+|\/api\/(?:enrollment|private-cards?)\/|[?&#](?:start|ticket|presentation|token|code|signature|sig|key)=[^\s&]+|\bBearer\s+[^\s,;]+|\b(?:set-cookie|cookie|authorization)\s*:|io\.agentbridge\/(?:interaction|telegram-confirmation)|(?:\/agentbridge\s+link|\/start)\s+\S+|(?:确认码|验证码|配对码)\s*[:：]?\s*[0-9]{4,8}|-----BEGIN [A-Z ]*PRIVATE KEY-----/i;
const STRONG_ZH_SECRET_LABEL = '(?:帐密|账密|密码|口令|密钥)';
const WEAK_ZH_SECRET_LABEL = '(?:账号|帐号|用户名)';
const ASCII_SECRET_LABEL = '(?:[A-Za-z0-9]+[_-])*(?:user(?:name)?|password|passwd|pwd|access[_ -]?key(?:[_ -]?id)?|secret(?:[_ -]?key)?|api[_ -]?key|token|bearer)';
const SECRET_LABEL = `(?:${WEAK_ZH_SECRET_LABEL}|${STRONG_ZH_SECRET_LABEL}|${ASCII_SECRET_LABEL})`;
const BOUNDED_SECRET_LABEL = `(?:${STRONG_ZH_SECRET_LABEL}|(?<![\\p{L}\\p{N}_])${WEAK_ZH_SECRET_LABEL}|(?<![A-Za-z0-9_])${ASCII_SECRET_LABEL})`;
const SECRET = new RegExp(`${BOUNDED_SECRET_LABEL}["']?[ \\t]*[:：=][ \\t]*\\S|\\|[ *\u0060]*${SECRET_LABEL}[ *\u0060]*\\||\\b[a-z][a-z0-9+.-]*:\\/\\/[^/\\s:@]+:[^@\\s/]+@`, 'imu');
const PERMANENT_TIMELINE_REJECTION = /(?:History task belongs to another source|Original history identity or payload changed|Existing history has a different source or payload|Only public conversation text can be projected|Invalid private history key)/i;

function toolErrorText(result) {
  if (!result || result.isError !== true) return '';
  if (typeof result.error === 'string') return result.error;
  if (Array.isArray(result.content)) {
    return result.content.map(block => (block?.type === 'text' && typeof block.text === 'string' ? block.text : '')).join('\n');
  }
  return '';
}

// Select public text before durable storage. Central performs the authoritative
// check again. Neither rejected text nor a trusted card URL enters this journal.
export function publicTimelineText(value) {
  if (typeof value !== 'string' || value.includes('\0') || !value.isWellFormed()) return null;
  const text = value.replace(/^[\s\u001c-\u001f\u0085]+|[\s\u001c-\u001f\u0085]+$/gu,'');
  const decoded=text.replace(/(?:%[0-9a-f]{2})+/gi, bytes=>{
    try { return decodeURIComponent(bytes); }
    catch { return bytes.replace(/%([0-9a-f]{2})/gi, (_,hex)=>String.fromCharCode(parseInt(hex,16))); }
  });
  if (!text || /^[0-9]{8}$/.test(text) || PRIVATE.test(decoded) || SECRET.test(decoded)) return null;
  if ([...text].length > MAXIMUM_TEXT) return '原消息超过同步展示上限（200,000 个字符），请回本人 Telegram 原会话查看完整内容。';
  return text;
}

export function openTimelineProjectionStore(api) {
  return openTimelineLocalStore(api);
}

export class TimelineProjectionJournal {
  constructor(store) {
    if (!store || ['lookup','registerIfAbsent','update','entries','delete'].some(name => typeof store[name] !== 'function')) {
      throw new Error('TIMELINE_DURABLE_STORE_UNAVAILABLE');
    }
    this.store = store;
  }
  key(messageKey) { return `message:${hash(messageKey)}`; }
  reserve(record) {
    const key=this.key(record.messageKey);
    let old=this.store.lookup(key);
    if (old) {
      this.check(old,record);
      if (old.state==='sent' || old.state==='rejected') return old;
      if (old.state==='pending') return this.hydrate(old);
    }
    const chunks=bodyChunks(record.request.text);
    const bodyKeys=chunks.map((_,index)=>`body:${hash(record.messageKey)}:${record.payloadHash}:${index}`);
    if (!old) {
      let sequence;
      this.store.update('sequence',value=>({sequence:sequence=(value?.sequence || 0)+1}));
      if (!Number.isSafeInteger(sequence)) throw new Error('TIMELINE_SEQUENCE_INVALID');
      const {text,...request}=record.request;
      this.store.registerIfAbsent(key,{...record,request,bodyKeys,sequence,state:'assembling',attempts:0});
      old=this.check(this.store.lookup(key),record);
    }
    for (let index=0;index<chunks.length;index++) {
      const value={kind:'timeline-body',payloadHash:record.payloadHash,index,text:chunks[index]};
      this.store.registerIfAbsent(bodyKeys[index],value);
      const stored=this.store.lookup(bodyKeys[index]);
      if (JSON.stringify(stored)!==JSON.stringify(value)) throw new Error('TIMELINE_BODY_CONFLICT');
    }
    // The final manifest becomes visible only after every bounded local value was
    // committed. Interrupted assembly is not eligible for network publication.
    this.store.update(key,value=>{
      this.check(value,record);
      return value.state==='assembling' ? {...value,state:'pending'} : undefined;
    });
    const stored=this.store.lookup(key);
    return stored.state==='sent' || stored.state==='rejected' ? stored : this.hydrate(stored);
  }
  check(stored, expected) {
    if (!stored || stored.payloadHash !== expected.payloadHash || stored.namespace !== expected.namespace) {
      throw new Error('TIMELINE_MESSAGE_ID_CONFLICT');
    }
    return stored;
  }
  hydrate(record) {
    if (!Array.isArray(record.bodyKeys) || !record.bodyKeys.length) throw new Error('TIMELINE_BODY_MISSING');
    const text=record.bodyKeys.map((key,index)=>{
      const chunk=this.store.lookup(key);
      if (chunk?.kind!=='timeline-body' || chunk.payloadHash!==record.payloadHash || chunk.index!==index || typeof chunk.text!=='string') {
        throw new Error('TIMELINE_BODY_MISSING');
      }
      return chunk.text;
    }).join('');
    const request={...record.request,text};
    // Preserve the original request field order when checking its canonical hash.
    if (hash(text)!==record.textSha256 || requestHash(request,record.sourceTextSha256)!==record.payloadHash) {
      throw new Error('TIMELINE_BODY_CORRUPT');
    }
    return {...record,request};
  }
  pending(namespace = null) {
    return this.store.entries()
      .map(entry=>entry.value)
      .filter(value=>value?.state==='pending' && (namespace === null || value.namespace === namespace))
      .sort((a,b)=>a.sequence-b.sequence)
      .map(value=>this.hydrate(value));
  }
  attempted(record) {
    this.store.update(this.key(record.messageKey),value=>value?.state==='pending' ? {...value,attempts:value.attempts+1} : undefined);
  }
  complete(record,receipt,completedAt=Date.now()) {
    this.store.update(this.key(record.messageKey),value=>{
      this.check(value,record);
      if (value.state==='sent') return undefined;
      const {request,...metadata}=value;
      return {...metadata,state:'sent',receipt,completedAt};
    });
    // The receipt must survive even if later body cleanup fails. Cleanup never
    // changes delivery state or makes an already acknowledged entry replayable.
    try { this.pruneBody(this.store.lookup(this.key(record.messageKey))); } catch {}
  }
  reject(record,completedAt=Date.now()) {
    this.store.update(this.key(record.messageKey),value=>{
      this.check(value,record);
      if (value.state==='sent' || value.state==='rejected') return undefined;
      const {request,...metadata}=value;
      return {...metadata,state:'rejected',completedAt};
    });
    try { this.pruneBody(this.store.lookup(this.key(record.messageKey))); } catch {}
  }
  pruneBody(record) {
    for (const key of record.bodyKeys || []) this.store.delete(key);
    this.store.update(this.key(record.messageKey),value=>{
      if (!['sent','rejected'].includes(value?.state) || !value.bodyKeys) return undefined;
      const {bodyKeys,...metadata}=value;return metadata;
    });
  }
  pruneCompleted(now = Date.now()) {
    const completed = [];
    for (const entry of this.store.entries()) {
      if (['sent','rejected'].includes(entry.value?.state)) {
        if (entry.value.bodyKeys) this.pruneBody(entry.value);
        completed.push({ key: entry.key, order: entry.value.sequence ?? 0, completedAt: entry.value.completedAt ?? entry.value.createdAt });
      }
    }
    compactCompletedEntries(this.store, completed, { now });
  }
}

function bodyChunks(text) {
  const chunks=[];let value='',size=0;
  for (const character of text) {
    const bytes=Buffer.byteLength(JSON.stringify(character),'utf8')-2;
    if (size+bytes>24_000 && value) {chunks.push(value);value='';size=0;}
    value+=character;size+=bytes;
  }
  if (value) chunks.push(value);
  return chunks;
}
function requestHash(request,sourceTextSha256) {
  return hash(JSON.stringify([Object.keys(request).sort().map(key=>[key,request[key]]),sourceTextSha256]));
}

export class DurableTimelineProjection {
  constructor({identityRouter,store,hostConfig={},logger,now=Date.now,sleep=delay}) {
    this.router=identityRouter;this.journal=new TimelineProjectionJournal(store);this.hostConfig=hostConfig;
    this.logger=logger;this.now=now;this.sleep=sleep;this.queues=new Map();this.timer=null;
  }
  identity(binding, sessionKey, endpointKey) {
    const credential=this.router.catalogCacheKeyForBinding(binding);
    const account=binding.accountId || 'default';
    const token=telegramBotToken(this.hostConfig, account);
    // A configured Bot id is a route namespace, never a credential in the journal.
    const botId=token ? token.split(':',1)[0] : null;
    if (!credential || !botId) throw new Error('TIMELINE_SOURCE_IDENTITY_UNAVAILABLE');
    const routeNamespace=hash(JSON.stringify([this.router.endpoint?.url,binding.channel,account,botId,sessionKey,endpointKey]));
    return {routeNamespace,namespace:hash(JSON.stringify([credential,routeNamespace]))};
  }
  capture({resolved,sessionKey,endpointKey,role,text,event={},context={},taskId=null,originalMessageId=null}) {
    const selected=publicTimelineText(text);
    if (!selected) return Promise.resolve(false);
    const binding=resolved.binding;
    const sourceId=event.messageId ?? context.messageId;
    if (!['string','number'].includes(typeof sourceId) || !String(sourceId).trim() || String(sourceId).length>256) {
      this.warn('TIMELINE_PLATFORM_MESSAGE_ID_UNAVAILABLE');return Promise.resolve(false);
    }
    let record;
    try {
      const {namespace,routeNamespace}=this.identity(binding,sessionKey,endpointKey);
      const messageKey=`telegram:v2:${routeNamespace}:${role}:${String(sourceId)}`;
      const to=String(context.conversationId || event.conversationId || event.to || binding.senderId).replace(/^telegram:/u,'');
      const accountId=context.accountId || event.accountId || binding.accountId;
      if (!/^[1-9][0-9]*$/.test(to) || to!==String(binding.senderId) || (accountId || 'default')!==(binding.accountId || 'default') || context.threadId || event.threadId) {
        throw new Error('TIMELINE_SOURCE_ROUTE_CONFLICT');
      }
      const request={agent_host:'openclaw',projection_v2:true,endpoint_key:endpointKey,client_type:'telegram',external_subject:binding.senderId,
        conversation_ref:sessionKey,message_key:messageKey,role,text:selected,account_id:binding.accountId ?? null,label:binding.label ?? null,
        route:{channel:'telegram',to,accountId:binding.accountId ?? null,threadId:null},task_id:taskId ?? null};
      // Only the authenticated native reply path owns an exact incoming id.
      // Keep the outgoing receipt as the idempotency key. Do not guess from
      // the session's latest turn or untrusted event metadata.
      if (role === 'assistant' && Number.isSafeInteger(originalMessageId) && originalMessageId > 0) {
        request.source_message_id = originalMessageId;
      }
      record=this.journal.reserve({schemaVersion:NAMESPACE,namespace,messageKey,bindingKey:binding.key,sessionKey,endpointKey,
        payloadHash:requestHash(request,hash(text)),sourceTextSha256:hash(text),textSha256:hash(selected),request,createdAt:this.now()});
      if (record.state==='sent') return Promise.resolve(this.hasMatchingReceipt(record,record));
      if (record.state==='rejected') return Promise.resolve(false);
    } catch(error) {this.warn(error);return Promise.resolve(false);}
    // reserve above is synchronous: no network or async hook continuation can
    // precede durable admission once this observation callback has been invoked.
    const key=this.journal.key(record.messageKey);
    return this.schedule(record.namespace).then(async drained=>{
      let stored=this.journal.store.lookup(key);
      if (drained && stored?.state==='pending') {
        await this.schedule(record.namespace);
        stored=this.journal.store.lookup(key);
      }
      return this.hasMatchingReceipt(stored,record);
    });
  }
  hasMatchingReceipt(stored, expected) {
    return Boolean(
      stored && stored.state==='sent' && stored.payloadHash===expected.payloadHash &&
      stored.receipt?.messageKey===expected.messageKey && stored.receipt?.textSha256===expected.textSha256 &&
      stored.receipt?.entryId && stored.receipt?.sourceEndpointId
    );
  }
  resolve(record) {
    const identity=this.router.configuredIdentities().find(value=>value.binding.key===record.bindingKey);
    if (!identity || this.identity(identity.binding,record.sessionKey,record.endpointKey).namespace!==record.namespace) return null;
    const pinned=this.router.resolvePinnedSession({sessionKey:record.sessionKey,channel:'telegram',accountId:identity.binding.accountId});
    if (pinned && (!pinned.bound || pinned.binding.key!==record.bindingKey)) return null;
    // Never restore/register a Telegram endpoint from historical records. The
    // v2 Central call checks the original registered endpoint and current token.
    if (pinned?.bound && this.router.endpointKeyForSession(record.sessionKey)!==record.endpointKey) return null;
    return identity.client;
  }
  async send(record) {
    for (let attempt=0;attempt<3;attempt++) {
      try {
        const client=this.resolve(record);if (!client) return false;
        this.journal.attempted(record);
        const result=await client.callTool('agentbridge_host_timeline_append',record.request,
          {signal:AbortSignal.timeout(5000),meta:hostContextMeta()});
        if (PERMANENT_TIMELINE_REJECTION.test(toolErrorText(result))) {
          this.journal.reject(record, this.now());
          this.warn('TIMELINE_PROJECTION_REJECTED');
          return true;
        }
        const receipt=result?.projectionReceipt;
        if (result?.status!=='succeeded' || !receipt || !receipt.entryId || !receipt.sourceEndpointId || receipt.messageKey!==record.messageKey ||
            receipt.textSha256!==record.textSha256 || receipt.role!==record.request.role ||
            result.entry?.entryId!==receipt.entryId || result.endpoint?.endpointId!==receipt.sourceEndpointId) {
          throw new Error('TIMELINE_PROJECTION_RECEIPT_INVALID');
        }
        this.journal.complete(record,receipt,this.now());return true;
      } catch(error) {
        if (attempt<2) await this.sleep(attempt===0?250:1000);
        else this.warn(error);
      }
    }
    return false;
  }
  schedule(namespace) {
    if (this.queues.has(namespace)) return this.queues.get(namespace);
    const work=Promise.resolve().then(async()=>{
      try {
        for (;;) {
          const record=this.journal.pending(namespace)[0];
          if (!record) return true;
          if (!await this.send(record)) return false;
        }
      } catch(error) {
        this.warn(error);return false;
      } finally {
        this.queues.delete(namespace);
      }
    });
    this.queues.set(namespace,work);return work;
  }
  async recover() {
    this.journal.pruneCompleted(this.now());
    return Promise.allSettled([...new Set(this.journal.pending().map(value=>value.namespace))].map(value=>this.schedule(value)));
  }
  start() {
    if (this.timer) return;
    void this.recover().catch(error=>this.warn(error));
    this.timer=setInterval(()=>void this.recover().catch(error=>this.warn(error)),30_000);this.timer.unref?.();
  }
  stop() {clearInterval(this.timer);this.timer=null;}
  async waitForIdle() {await Promise.allSettled([...this.queues.values()]);}
  warn(error) {
    const message=typeof error==='string' ? error : error?.message;
    const code=/^TIMELINE_[A-Z0-9_]{1,64}$/.test(message || '') ? message
      : /^(?:SQLITE_|E[A-Z])[A-Z0-9_]{0,64}$/.test(error?.code || '') ? error.code : 'TIMELINE_SYNC_FAILED';
    this.logger?.warn?.(`AgentBridge durable timeline mirror pending (${code})`);
  }
}
function delay(ms) {return new Promise(resolve=>{const timer=setTimeout(resolve,ms);timer.unref?.();});}
