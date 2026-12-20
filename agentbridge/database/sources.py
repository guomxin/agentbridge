"""Versioned PostgreSQL sources. No business-system identity or credentials in catalogs."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from uuid import uuid4

from agentbridge.core.data_source_secrets import DataSourceSecretStore
from agentbridge.core.sqlite_pool import is_schema_initialized, mark_schema_initialized, sqlite_connection
from agentbridge.database.registry import (
    COMMON_CAPABILITIES as COMMON,
    TAIHUA_CAPABILITIES as TAIHUA,
    TAIHUA_RELATIONS,
    capabilities_for_pack,
)

LEGACY = 'taihua_primary'


class SourceConflict(ValueError):
    pass


def source_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', value):
        raise ValueError('数据源标识无效')
    return value


def validate(value):
    keys = {'source_id','name','description','engine','host','port','dbname','username','sslmode',
            'allowed_relations','template_pack','statement_timeout_ms','export_rows','export_bytes'}
    optional_keys = {'max_concurrency', 'semantic_notes'}
    if not isinstance(value, dict) or not keys.issubset(value) or (set(value) - keys - optional_keys):
        raise ValueError('数据源配置字段无效')
    source_id(value['source_id'])
    for key in ('name','host','dbname','username'):
        if not isinstance(value[key], str) or not value[key].strip() or len(value[key]) > 256 or any(ord(c)<32 for c in value[key]):
            raise ValueError('数据源名称或连接参数无效')
    if not isinstance(value['description'], str) or len(value['description']) > 2000:
        raise ValueError('数据源说明无效')
    if value['engine'] != 'postgresql' or value['template_pack'] not in ('generic','taihua_logs'):
        raise ValueError('不支持此数据库引擎或能力包')
    if value['sslmode'] not in ('verify-full','disable'):
        raise ValueError('TLS 配置无效')
    # Existing intranet source retains its approved transport. New sources require TLS.
    if value['sslmode'] == 'disable' and (value['source_id'],value['host'],value['port'],value['dbname']) != (LEGACY,'10.10.50.101',35432,'sisyphus'):
        raise ValueError('新数据源必须启用 verify-full TLS')
    for key,low,high in [('port',1,65535),('statement_timeout_ms',1000,30000),('export_rows',1,100000),('export_bytes',1024,10485760)]:
        if type(value[key]) is not int or not low <= value[key] <= high:
            raise ValueError('查询预算或端口无效')
    relations = value['allowed_relations']
    if not isinstance(relations,list) or not 1 <= len(relations) <= 100 or any(not isinstance(r,str) or not re.fullmatch(r'[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*',r) or r.split('.')[0] in ('pg_catalog','information_schema') for r in relations):
        raise ValueError('请填写完整限定的开放表或视图（schema.table）')
    if value['template_pack']=='taihua_logs' and not set(TAIHUA_RELATIONS).issubset(relations):
        raise ValueError('日志系统能力包需要五个 analysis 视图')
    normalized = {**value, 'allowed_relations': sorted(set(relations))}
    if 'max_concurrency' in value:
        mc = value['max_concurrency']
        if type(mc) is not int or not 1 <= mc <= 4:
            raise ValueError('单源并发上限须为 1 至 4 的整数')
        normalized['max_concurrency'] = mc
    if 'semantic_notes' in value:
        notes = value['semantic_notes']
        if not isinstance(notes, list) or len(notes) > 10 or any(
            not isinstance(item, str) or not item.strip() or len(item) > 300 for item in notes
        ):
            raise ValueError('语义说明须为最多 10 条、每条不超过 300 字的文本列表')
        normalized['semantic_notes'] = [item.strip() for item in notes]
    return normalized


class Sources:
    def __init__(self, home, *, initialize=True):
        # initialize=False is for a catalog already initialized by its owner.
        # Keep key-file validation per handle; never cache grants or source records.
        self.home=Path(home)
        self.path=self.home/'database'/'catalog.sqlite3'
        if initialize:
            self.path.parent.mkdir(parents=True,exist_ok=True)
        self.secrets=DataSourceSecretStore(self.home/'database'/'credentials')
        if initialize:
            self._initialize()

    def _initialize(self):
        from agentbridge.core.sqlite_pool import is_schema_initialized, mark_schema_initialized, sqlite_connection

        if is_schema_initialized(self.path, "database_sources"):
            return
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            c.execute('CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, record TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS source_audit (id TEXT PRIMARY KEY, source TEXT, actor TEXT, reason TEXT, action TEXT, at TEXT, revision INTEGER)')
        mark_schema_initialized(self.path, "database_sources")

    def migrate(self):
        """Idempotent import; existing registration always wins, including disabled sources."""
        if self.get(LEGACY, required=False): return
        path=self.home/'analytics'/'source.json'
        if not path.exists(): return
        from agentbridge.database.legacy_source import LegacySourceConfig
        old=LegacySourceConfig.load(path)
        old.validate()
        value=validate(dict(source_id=LEGACY,name='日志库',description='日志、人员、部门、项目及评论',engine='postgresql',
            host=old.host,port=old.port,dbname=old.dbname,username=old.username,sslmode=old.sslmode,
            allowed_relations=TAIHUA_RELATIONS,template_pack='taihua_logs',statement_timeout_ms=10000,export_rows=10000,export_bytes=10485760))
        ref=f'{LEGACY}:{uuid4().hex}'
        self.secrets.save(ref,DataSourceSecretStore(self.home/'analytics'/'credentials').load(f'{LEGACY}:{old.credential_version}'))
        record={'source_id':LEGACY,'revision':1,'state':'enabled' if old.enabled and old.privileges_reviewed and old.single_instance else 'disabled',
                'active':{**value,'credential_ref':ref},'draft':{**value,'credential_ref':ref},'draft_revision':1,
                'preflight':{'status':'migrated','revision':1},'migration':'legacy-v1'}
        from agentbridge.core.sqlite_pool import sqlite_connection
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            c.execute('INSERT OR IGNORE INTO sources VALUES (?,?)',(LEGACY,json.dumps(record)))

    def get(self, sid, *, required=True):
        from agentbridge.core.sqlite_pool import sqlite_connection
        source_id(sid)
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            row=c.execute('SELECT record FROM sources WHERE id=?',(sid,)).fetchone()
        if not row:
            if required: raise ValueError('数据源不存在')
            return None
        return json.loads(row[0])

    def list(self):
        from agentbridge.core.sqlite_pool import sqlite_connection
        self.migrate()
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            return [json.loads(r[0]) for r in c.execute('SELECT record FROM sources ORDER BY id')]

    @staticmethod
    def public(record):
        result=json.loads(json.dumps(record))
        for key in ('active','draft'):
            if result.get(key): result[key].pop('credential_ref',None)
        return result

    @staticmethod
    def capabilities(config):
        return capabilities_for_pack(config['template_pack'])

    def grantable_capabilities(self, sid):
        self.migrate()
        record = self.get(sid)
        return self.capabilities(record['active'] or record['draft'])

    def active_unchanged(self, sid, original, current):
        """Prove a continuous, draft-only interval for a completed log summary.

        Older sources may predate the revision ledger. Only changes *after*
        the pinned revision need evidence. Never expose configuration snapshots.
        """
        if type(original) is not int or type(current) is not int or not 0 < original < current:
            return False
        try:
            with sqlite_connection(self.path, timeout=5, row_factory=None) as conn:
                conn.execute("BEGIN")
                row = conn.execute("SELECT record FROM sources WHERE id=?", (sid,)).fetchone()
                record = json.loads(row[0]) if row else {}
                if (record.get("revision") != current or record.get("state") != "enabled"
                        or not record.get("active")):
                    return False
                revisions = conn.execute(
                    "SELECT revision, action, snapshot FROM source_revisions "
                    "WHERE source=? AND revision>? AND revision<=? ORDER BY revision",
                    (sid, original, current),
                )
                last = original
                for revision, action, data in revisions:
                    if revision != last + 1 or action not in ("save", "restore_draft", "preflight"):
                        return False
                    snapshot = json.loads(data)
                    if (not isinstance(snapshot, dict) or snapshot.get("source_id") != sid
                            or snapshot.get("revision") != revision or snapshot.get("state") != "enabled"
                            or snapshot.get("active") != record["active"]):
                        return False
                    last = revision
                return last == current
        except (sqlite3.Error, TypeError, ValueError):
            return False

    def _ensure_revisions_table(self, conn):
        conn.execute(
            'CREATE TABLE IF NOT EXISTS source_revisions ('
            'source TEXT NOT NULL, revision INTEGER NOT NULL, actor TEXT NOT NULL, '
            'reason TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL, '
            'snapshot TEXT NOT NULL, PRIMARY KEY(source, revision))'
        )

    def revisions(self, sid, *, limit=30):
        from agentbridge.core.sqlite_pool import sqlite_connection

        source_id(sid)
        self.get(sid)
        bounded = max(1, min(100, int(limit)))
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            self._ensure_revisions_table(c)
            rows = c.execute(
                'SELECT revision, actor, reason, action, at, snapshot '
                'FROM source_revisions WHERE source=? ORDER BY revision DESC LIMIT ?',
                (sid, bounded),
            ).fetchall()
        items = []
        for rev, actor, reason, action, at, raw_snap in rows:
            snap = json.loads(raw_snap)
            pub = self.public(snap)
            items.append({
                'revision': rev,
                'actor': actor,
                'reason': reason,
                'action': action,
                'at': at,
                'state': pub.get('state'),
                'draft_revision': pub.get('draft_revision'),
                'preflight_status': (pub.get('preflight') or {}).get('status'),
                'config': pub.get('draft') or pub.get('active'),
            })
        return items

    def write(self, sid, action, *, revision, actor, reason, config=None, password=None, target_revision=None):
        source_id(sid)
        if type(revision) is not int or revision<0 or not isinstance(reason,str) or not reason.strip():
            raise ValueError('请提供版本与变更原因')
        old=self.get(sid,required=False)
        if (old or {}).get('revision',0)!=revision: raise SourceConflict('数据源已变化，请刷新后重试')
        new=json.loads(json.dumps(old)) if old else {'source_id':sid,'revision':0,'state':'draft','active':None}
        if action=='save':
            config=validate(config)
            if config['source_id']!=sid: raise ValueError('数据源标识不一致')
            ref=(new.get('draft') or {}).get('credential_ref')
            if password is not None:
                if not isinstance(password,str) or not password or len(password)>4096: raise ValueError('凭据无效')
                ref=f'{sid}:{uuid4().hex}'
                self.secrets.save(ref,{'password':password})
                new['credential_updated_at']=datetime.now(timezone.utc).isoformat()
            if not ref: raise ValueError('请安全配置只读数据库密码')
            new.update(draft={**config,'credential_ref':ref},draft_revision=revision+1,preflight={'status':'pending'})
        elif action=='restore_draft':
            if not old: raise ValueError('数据源不存在')
            if type(target_revision) is not int or target_revision<1:
                raise ValueError('请提供有效的目标历史版本')
            with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
                self._ensure_revisions_table(c)
                snap_row=c.execute('SELECT snapshot FROM source_revisions WHERE source=? AND revision=?',(sid,target_revision)).fetchone()
            if not snap_row:
                raise ValueError('历史版本不存在')
            snap=json.loads(snap_row[0])
            snap_cfg=dict(snap.get('draft') or snap.get('active') or {})
            snap_ref=snap_cfg.pop('credential_ref',None)
            restored_cfg=validate(snap_cfg)
            ref=None
            if snap_ref:
                try:
                    self.secrets.load(snap_ref)
                    ref=snap_ref
                except Exception:
                    ref=None
            if not ref:
                ref=(new.get('draft') or {}).get('credential_ref')
            if not ref:
                raise ValueError('目标版本凭据不可用，请重新配置密码')
            new.update(draft={**restored_cfg,'credential_ref':ref},draft_revision=revision+1,preflight={'status':'pending'})
        elif action=='preflight':
            if not old: raise ValueError('请先保存草稿')
            checked_at=datetime.now(timezone.utc).isoformat()
            try:
                metadata=preflight(self,old['draft'])
                new['preflight']={'status':'passed','revision':old['draft_revision'],'checked_at':checked_at,'objects':metadata}
            except Exception as exc:
                from agentbridge.database.independent import DatabaseRejected
                import psycopg
                if isinstance(exc, DatabaseRejected):
                    code = str(exc)
                elif isinstance(exc, psycopg.Error):
                    code = classify_pg_error(exc)
                else:
                    code = 'DATABASE_PREFLIGHT_FAILED'
                new['preflight']={'status':'failed','revision':old['draft_revision'],'checked_at':checked_at,'code':code}
        elif action=='enable':
            if not old or old['preflight'].get('status')!='passed' or old['preflight'].get('revision')!=old['draft_revision']:
                raise ValueError('当前草稿尚未通过只读预检')
            new.update(active=old['draft'],state='enabled')
        elif action=='disable':
            if not old: raise ValueError('数据源不存在')
            new['state']='disabled'
        else: raise ValueError('数据源操作无效')
        new['revision']=revision+1
        now_iso=datetime.now(timezone.utc).isoformat()
        with sqlite_connection(self.path, row_factory=None) as c:
            c.execute('BEGIN IMMEDIATE')
            self._ensure_revisions_table(c)
            row=c.execute('SELECT record FROM sources WHERE id=?',(sid,)).fetchone()
            if (json.loads(row[0]) if row else {}).get('revision',0)!=revision: raise SourceConflict('数据源已变化，请刷新后重试')
            serialized=json.dumps(new)
            c.execute('INSERT INTO sources VALUES (?,?) ON CONFLICT(id) DO UPDATE SET record=excluded.record',(sid,serialized))
            c.execute('INSERT INTO source_audit VALUES (?,?,?,?,?,?,?)',(uuid4().hex,sid,actor,reason,action,now_iso,new['revision']))
            c.execute('INSERT OR REPLACE INTO source_revisions VALUES (?,?,?,?,?,?,?)',(sid,new['revision'],actor,reason,action,now_iso,serialized))
        if action in ('save', 'enable', 'disable', 'restore_draft'):
            evict_source_connections(self.home, sid)
        return self.public(new)


_PG_POOL_LOCK = threading.Lock()
_PG_POOLS: OrderedDict[tuple, list] = OrderedDict()
_PG_TOTAL_IDLE = 0
_PG_MAX_IDLE_PER_KEY = 2
_PG_MAX_TOTAL_IDLE = 8
_ORIGINAL_PSYCOPG_CONNECT = None
_HIERARCHY_CACHE: dict[tuple[str, str, int], bool] = {}


def _safe_close_pg(conn) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _pg_pool_enabled(psycopg_module) -> bool:
    if os.environ.get('AGENTBRIDGE_PG_POOL', '1').strip().lower() in {'0', 'false', 'off'}:
        return False
    return _ORIGINAL_PSYCOPG_CONNECT is not None and psycopg_module.connect is _ORIGINAL_PSYCOPG_CONNECT


def _pg_conn_healthy(conn) -> bool:
    return not getattr(conn, 'closed', False) and not getattr(conn, 'broken', False)


def _pg_pool_key(home: Path, config: dict) -> tuple:
    return (
        str(Path(home).resolve()),
        config['source_id'],
        config['credential_ref'],
        config['host'],
        config['port'],
        config['dbname'],
        config['username'],
        config['sslmode'],
        config['statement_timeout_ms'],
    )


def _pop_pg_idle(key: tuple):
    global _PG_TOTAL_IDLE
    stale = []
    chosen = None
    with _PG_POOL_LOCK:
        bucket = _PG_POOLS.get(key)
        if bucket:
            while bucket:
                candidate = bucket.pop()
                _PG_TOTAL_IDLE -= 1
                if chosen is None and _pg_conn_healthy(candidate):
                    chosen = candidate
                else:
                    stale.append(candidate)
            if bucket:
                _PG_POOLS.move_to_end(key)
            else:
                _PG_POOLS.pop(key, None)
    for conn in stale:
        _safe_close_pg(conn)
    return chosen


def _return_pg_idle(key: tuple, conn) -> None:
    global _PG_TOTAL_IDLE
    evicted = []
    if not _pg_conn_healthy(conn):
        _safe_close_pg(conn)
        return
    with _PG_POOL_LOCK:
        bucket = _PG_POOLS.get(key)
        if bucket is None:
            bucket = []
            _PG_POOLS[key] = bucket
        else:
            _PG_POOLS.move_to_end(key)
        if len(bucket) >= _PG_MAX_IDLE_PER_KEY:
            evicted.append(conn)
        else:
            bucket.append(conn)
            _PG_TOTAL_IDLE += 1
            while _PG_TOTAL_IDLE > _PG_MAX_TOTAL_IDLE and _PG_POOLS:
                oldest_key, oldest_bucket = next(iter(_PG_POOLS.items()))
                if oldest_key == key and len(oldest_bucket) <= 1:
                    break
                popped = oldest_bucket.pop(0)
                _PG_TOTAL_IDLE -= 1
                evicted.append(popped)
                if not oldest_bucket:
                    _PG_POOLS.pop(oldest_key, None)
    for stale in evicted:
        _safe_close_pg(stale)


def evict_source_connections(home: Path | str, sid: str) -> int:
    """Close pooled connections and clear metadata caches for one source."""
    global _PG_TOTAL_IDLE
    resolved_home = str(Path(home).resolve())
    to_close = []
    with _PG_POOL_LOCK:
        for key in list(_PG_POOLS):
            if key[0] == resolved_home and key[1] == sid:
                bucket = _PG_POOLS.pop(key)
                _PG_TOTAL_IDLE -= len(bucket)
                to_close.extend(bucket)
        for cache_key in list(_HIERARCHY_CACHE):
            if cache_key[0] == resolved_home and cache_key[1] == sid:
                _HIERARCHY_CACHE.pop(cache_key, None)
    for conn in to_close:
        _safe_close_pg(conn)
    return len(to_close)


def close_all_pg_connections() -> int:
    global _PG_TOTAL_IDLE
    to_close = []
    with _PG_POOL_LOCK:
        for bucket in _PG_POOLS.values():
            to_close.extend(bucket)
        _PG_POOLS.clear()
        _PG_TOTAL_IDLE = 0
        _HIERARCHY_CACHE.clear()
    for conn in to_close:
        _safe_close_pg(conn)
    return len(to_close)


atexit.register(close_all_pg_connections)


def get_cached_hierarchy(home: Path | str, sid: str, revision: int) -> bool | None:
    key = (str(Path(home).resolve()), sid, revision)
    with _PG_POOL_LOCK:
        return _HIERARCHY_CACHE.get(key)


def set_cached_hierarchy(home: Path | str, sid: str, revision: int, available: bool) -> None:
    key = (str(Path(home).resolve()), sid, revision)
    with _PG_POOL_LOCK:
        if len(_HIERARCHY_CACHE) >= 256:
            _HIERARCHY_CACHE.clear()
        _HIERARCHY_CACHE[key] = bool(available)


def classify_pg_error(exc) -> str:
    """Map psycopg exceptions to stable, sanitized database error codes."""
    import psycopg
    from psycopg import errors as pg_errors

    sqlstate = getattr(exc, 'sqlstate', None)
    if isinstance(exc, pg_errors.QueryCanceled) or sqlstate == '57014':
        return 'DATABASE_QUERY_TIMEOUT'
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        return 'DATABASE_SOURCE_UNAVAILABLE'
    if isinstance(exc, (pg_errors.UndefinedTable, pg_errors.UndefinedColumn)) or sqlstate in ('42P01', '42703'):
        return 'DATABASE_SCHEMA_CHANGED'
    if isinstance(exc, pg_errors.InsufficientPrivilege) or sqlstate == '42501':
        return 'DATABASE_ROLE_REJECTED'
    return 'DATABASE_QUERY_FAILED'


class _PooledPgConnection:
    def __init__(self, conn, pool_key: tuple | None):
        self._conn = conn
        self._pool_key = pool_key
        self._released = False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._released:
            return False
        self._released = True
        if not getattr(self._conn, 'closed', False):
            try:
                self._conn.rollback()
            except Exception:
                exc_type = exc_type or RuntimeError
        if self._pool_key is not None and exc_type is None and _pg_conn_healthy(self._conn):
            _return_pg_idle(self._pool_key, self._conn)
        else:
            _safe_close_pg(self._conn)
        return False


def connect(sources, config):
    global _ORIGINAL_PSYCOPG_CONNECT
    import psycopg
    from psycopg.rows import dict_row

    if _ORIGINAL_PSYCOPG_CONNECT is None:
        _ORIGINAL_PSYCOPG_CONNECT = psycopg.connect
    pool_key = _pg_pool_key(sources.home, config) if _pg_pool_enabled(psycopg) else None
    if pool_key is not None:
        reused = _pop_pg_idle(pool_key)
        if reused is not None:
            return _PooledPgConnection(reused, pool_key)
    conn = psycopg.connect(
        host=config['host'],
        port=config['port'],
        dbname=config['dbname'],
        user=config['username'],
        password=sources.secrets.load(config['credential_ref'])['password'],
        sslmode=config['sslmode'],
        connect_timeout=5,
        options=f"-c default_transaction_read_only=on -c statement_timeout={config['statement_timeout_ms']} -c lock_timeout=1000 -c idle_in_transaction_session_timeout=10000 -c work_mem=4096 -c search_path=pg_catalog -c timezone=Asia/Shanghai",
        row_factory=dict_row,
    )
    if pool_key is not None:
        return _PooledPgConnection(conn, pool_key)
    return conn


_REAL_CONNECT = connect


def check_role(conn):
    from agentbridge.database.postgres_policy import ROLE_SQL
    from agentbridge.database.independent import DatabaseRejected
    row=conn.execute(ROLE_SQL).fetchone()
    if not row or not all(row[k] for k in ('readonly','repeatable','default_readonly')) or any(row[k] for k in ('privileged','writable','sequence_update','sequence_usage','temp')):
        raise DatabaseRejected('DATABASE_ROLE_REJECTED')


def preflight(sources,config):
    from agentbridge.database.independent import DatabaseRejected
    with connect(sources,config) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        check_role(conn)
        rows=conn.execute("SELECT table_schema,table_name,column_name,data_type FROM information_schema.columns WHERE (table_schema||'.'||table_name)=ANY(%s) ORDER BY table_schema,table_name,ordinal_position",(config['allowed_relations'],)).fetchall()
        found={r['table_schema']+'.'+r['table_name'] for r in rows}
        if found!=set(config['allowed_relations']): raise DatabaseRejected('DATABASE_RELATION_UNREADABLE')
        for relation in config['allowed_relations']:
            if not conn.execute('SELECT has_table_privilege(%s,\'SELECT\') AS ok',(relation,)).fetchone()['ok']:
                raise DatabaseRejected('DATABASE_RELATION_UNREADABLE')
        if config['template_pack']=='taihua_logs':
            from agentbridge.database.content import INPUT_SCHEMAS,compile_query
            for cap in ('database.logs.query','database.logs.analyze','database.logs.content_analyze','database.comments.analyze'):
                plan=compile_query(cap,{'start_date':'2000-01-01','end_date_exclusive':'2000-01-02'})
                conn.execute('EXPLAIN '+plan.statement,plan.params)
            conn.execute('EXPLAIN SELECT id,username,fullname,dept_id,status FROM analysis.users')
            conn.execute('EXPLAIN SELECT id,name,status FROM analysis.projects')
            conn.execute('EXPLAIN SELECT id,name,status FROM analysis.departments')
        conn.rollback()
        return rows
