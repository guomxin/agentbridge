"""Independent database capabilities: central subject, no downstream session/API."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from uuid import uuid4

from agentbridge.database.content import INPUT_SCHEMAS, compile_query, add_evidence, positive_id, department_scope_sql
from agentbridge.database.registry import (
    CAPABILITIES,
    EXPORTABLE_CAPABILITIES,
    TAIHUA_NOTES as NOTES,
    TAIHUA_SEMANTIC_CATALOG,
    pack_notes,
)
from agentbridge.database.sources import Sources, LEGACY, source_id as validate_source_id

RELATIONS = frozenset({'work_logs', 'users', 'departments', 'projects', 'work_log_comments'})
INPUT_SCHEMAS['database.report.export'] = {'type':'object','additionalProperties':False,'required':['query_capability','query_arguments','request_key'], 'properties':{'query_capability':{'type':'string','enum':sorted(EXPORTABLE_CAPABILITIES)},'query_arguments':{'type':'object'},'request_key':{'type':'string','minLength':1,'maxLength':128},'format':{'type':'string','enum':['csv']}}}
INPUT_SCHEMAS['database.report.download'] = {'type':'object','additionalProperties':False,'required':['report_id'],'properties':{'report_id':{'type':'string'}}}
_SLOTS = threading.BoundedSemaphore(8)
_SOURCE_LOCK = threading.Lock()
_SOURCE_SLOTS = {}


def acquire_source_slot(source_id: str, limit: int = 2):
    """Acquire a per-source slot respecting dynamic max_concurrency (1..4)."""
    cap = max(1, min(4, int(limit or 2)))
    with _SOURCE_LOCK:
        entry = _SOURCE_SLOTS.get(source_id)
        if not isinstance(entry, tuple) or entry[0] != cap:
            entry = (cap, threading.BoundedSemaphore(cap))
            _SOURCE_SLOTS[source_id] = entry
        slot = entry[1]
    return slot if slot.acquire(blocking=False) else None


def _summarize_explain_plan(raw_json):
    """Extract compact cost/node/relation summary from EXPLAIN (FORMAT JSON)."""
    doc = raw_json[0] if isinstance(raw_json, list) and raw_json else {}
    root = doc.get('Plan') if isinstance(doc, dict) else {}
    if not isinstance(root, dict):
        root = {}
    relations = []
    def walk(node):
        if not isinstance(node, dict):
            return
        rel = node.get('Relation Name')
        if rel:
            schema = node.get('Schema')
            full = f'{schema}.{rel}' if schema else str(rel)
            if full not in relations:
                relations.append(full)
        for child in node.get('Plans') or []:
            walk(child)
    walk(root)
    return {
        'node_type': root.get('Node Type'),
        'startup_cost': root.get('Startup Cost'),
        'total_cost': root.get('Total Cost'),
        'plan_rows': root.get('Plan Rows'),
        'plan_width': root.get('Plan Width'),
        'relations_scanned': relations,
    }


class DatabaseRejected(ValueError):
    def __init__(self, code, *, recovery=None):
        super().__init__(code)
        self.recovery = recovery


def schema_offset(arguments):
    if (not isinstance(arguments, dict) or set(arguments) - {'include_freshness', 'offset'}
            or type(arguments.get('include_freshness', False)) is not bool):
        raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
    offset = arguments.get('offset', 0)
    if type(offset) is not int or not 0 <= offset <= 2147483647:
        raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
    return offset


def directory_filters(arguments):
    """Normalize all selectors before the first query in a native read group."""
    allowed = {'entity', 'keyword', 'parent_id', 'dept_id', 'include_descendants', 'after_id'}
    if not isinstance(arguments, dict) or set(arguments) - allowed:
        raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
    entity, keyword = arguments.get('entity'), arguments.get('keyword', '')
    descendants = arguments.get('include_descendants', False)
    if (entity not in ('users', 'departments', 'projects') or not isinstance(keyword, str) or len(keyword) > 100
            or type(descendants) is not bool or ('parent_id' in arguments and entity != 'departments')
            or (('dept_id' in arguments or 'include_descendants' in arguments) and entity != 'users')
            or (descendants and 'dept_id' not in arguments)):
        raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
    try:
        ids = {k: positive_id(arguments[k]) for k in ('dept_id', 'parent_id', 'after_id') if k in arguments}
    except ValueError:
        raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS') from None
    return entity, keyword, descendants, ids


def rejection_result(exc):
    code = str(exc)
    messages = {
        'DATABASE_SQL_UNSUPPORTED': '此 SQL 结构不受支持。组织下级范围请使用标准查询 include_descendants；不要重复提交同一 SQL。',
        'INVALID_DATABASE_ARGUMENTS': '查询参数无效，请按能力目录的 input_schema 修正，保留用户要求的范围。',
        'DATABASE_DEPARTMENT_NOT_FOUND': '指定部门不存在，请在当前数据源重新检索部门；不要改为无部门条件查询。',
        'DATABASE_HIERARCHY_UNAVAILABLE': '此数据源未提供可读取的部门父子关系，无法核实下属范围；不能按名称猜测。',
        'DATABASE_SCOPE_TOO_LARGE': '组织范围超过 1000 个部门，请缩小范围；未返回部分范围冒充完整结果。',
        'DATABASE_SCOPE_CHANGED': '分页期间组织范围已变化，请从第一页重新查询并说明变化，不能拼接为完整结果。',
        'DATABASE_COMMENT_SCOPE_CHANGED': '评论来源、授权、范围或续读位置无法核对，未读完，不能合并旧片段。',
        'DATABASE_COMMENT_CONTINUATION_DISABLED': '评论续读已暂停，未核实全文。不能用部分内容作完整判断。',
        'DATABASE_EVIDENCE_TOO_LARGE': '响应容量不足，请按 recovery 调整容量参数；保持查询范围，减少 page_size 不一定有效。',
        'DATABASE_CATALOG_TOO_LARGE': '单项能力说明超过传输上限，请由管理员检查能力定义；本次未返回截断的参数结构。',
        'DATABASE_CONTENT_CHANGED': '原正文已变化或不在查询范围内，请从头核对，不能拼接不同版本。',
        'DATABASE_LOG_NOT_FOUND': '这条日志不存在或已删除。',
        'DATABASE_CAPABILITY_DENIED': '当前账号未获准使用此数据源能力。',
        'DATABASE_SOURCE_SELECTION_REQUIRED': '当前账号可访问多个数据源，请明确选择本次使用的来源。',
        'DATABASE_QUERY_FAILED': '数据库查询未完成，请检查数据源结构与可用性；不要据此判断没有记录。',
        'DATABASE_SOURCE_UNAVAILABLE': '数据源当前不可连接或认证失败，请由管理员检查网络、TLS 与连接配置；不要据此判断没有记录。',
        'DATABASE_QUERY_TIMEOUT': '数据库查询超时已终止，请缩小日期范围或增加筛选条件后重试；不要据此判断没有记录。',
        'DATABASE_SCHEMA_CHANGED': '数据源表或字段结构已变化，请重新运行只读预检并核对开放对象。',
        'DATABASE_ROLE_REJECTED': '数据库只读账号权限不符合要求，请由管理员检查角色权限与只读事务配置。',
        'DATABASE_FUNCTION_DENIED': 'SQL 使用了未获准的函数；请核对受支持的查询写法，不能原样重试或扩大查询范围。',
    }
    message = messages.get(code, '数据库请求未完成：' + code)
    recovery = getattr(exc, 'recovery', None) or {
        'DATABASE_FUNCTION_DENIED': {'action':'inspect_schema', 'retry_same_request':False, 'instruction':'读取自由查询单项参数并修正函数；字面关键词可用获准标准日志 keywords。LIKE/ILIKE 的 %、_ 是通配符，改写必须保持原匹配语义；不新增权限或换源。'},
        'DATABASE_SQL_UNSUPPORTED': {'action':'unsupported', 'retry_same_request':False, 'instruction':'组织下级使用标准日志查询 include_descendants；不重复此 SQL。'},
        'INVALID_DATABASE_ARGUMENTS': {'action':'inspect_schema', 'retry_same_request':False, 'instruction':'用 database_capabilities 的 source_id、capability 获取单项参数，修正后重试。'},
        'DATABASE_CAPABILITY_DENIED': {'action':'check_authorization', 'retry_same_request':False, 'instruction':'重新检查当前授权目录；不切换数据源或能力绕过权限。'},
        'DATABASE_SOURCE_SELECTION_REQUIRED': {'action':'select_source', 'retry_same_request':False, 'instruction':'用 database_capabilities 查看可用来源；按用户指定或已确认的来源传 source_id，来源不明确时请用户选择。'},
        'DATABASE_AUTHORIZATION_CHANGED': {'action':'check_authorization', 'retry_same_request':False},
        'DATABASE_SCOPE_CHANGED': {'action':'restart_pagination', 'retry_same_request':False, 'instruction':'保留范围，从第一页重新核验；不拼接变化前后的页。'},
        'DATABASE_COMMENT_SCOPE_CHANGED': {'action':'restart_document', 'retry_same_request':False,
            'instruction':'核对来源和权限，保留原日期、模式和筛选，移除 after、comment_scope、text_offset 和 expected_revision 后按原 comment_id 从头读取。'},
        'DATABASE_COMMENT_CONTINUATION_DISABLED': {'action':'stop', 'retry_same_request':False},
        'DATABASE_CONTENT_CHANGED': {'action':'restart_document', 'retry_same_request':False, 'instruction':'保留来源、日期和筛选条件，按原 log_id 或原 comment_id 从头读取。找不到原文时报告未读完。'},
        'DATABASE_CATALOG_TOO_LARGE': {'action':'capacity_limit', 'retry_same_request':False},
        'DATABASE_SOURCE_UNAVAILABLE': {'action':'inspect_source', 'retry_same_request':False, 'instruction':'数据源暂不可用，请管理员核对连接与状态；不要将不可达当作空结果。'},
        'DATABASE_QUERY_TIMEOUT': {'action':'narrow_scope', 'retry_same_request':False, 'instruction':'缩小日期窗口或增加筛选条件后重新查询；不原样盲目重试。'},
        'DATABASE_SCHEMA_CHANGED': {'action':'inspect_source', 'retry_same_request':False, 'instruction':'请联系管理员对数据源重新运行只读预检。'},
        'DATABASE_ROLE_REJECTED': {'action':'inspect_source', 'retry_same_request':False, 'instruction':'请联系管理员检查数据库只读账号权限。'},
    }.get(code, {'action':'inspect_failure', 'retry_same_request':False})
    return {'status': 'rejected', 'code': code, 'message': message,
            'error': {'code': code, 'message': message}, 'recovery':recovery}


class DatabaseGrantConflict(ValueError):
    pass


class DatabaseGrants:
    def __init__(self, path):
        from agentbridge.core.sqlite_pool import is_schema_initialized, mark_schema_initialized, sqlite_connection

        self.path = Path(path)
        if is_schema_initialized(self.path, "database_grants"):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            c.execute('CREATE TABLE IF NOT EXISTS database_grants (subject TEXT PRIMARY KEY, capabilities TEXT NOT NULL, revision INTEGER NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS database_audit (id TEXT PRIMARY KEY, subject TEXT NOT NULL, capability TEXT NOT NULL, status TEXT NOT NULL, recorded_at TEXT NOT NULL, details TEXT NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS source_grants (subject TEXT, source TEXT, capabilities TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(subject,source))')
            c.execute("INSERT OR IGNORE INTO source_grants SELECT subject,'taihua_primary',capabilities,revision FROM database_grants")
        mark_schema_initialized(self.path, "database_grants")

    def audit(self, subject, capability, status, details):
        from agentbridge.core.sqlite_pool import sqlite_connection

        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            c.execute('INSERT INTO database_audit VALUES (?,?,?,?,?,?)',
                      (uuid4().hex,subject,capability,status,datetime.now(timezone.utc).isoformat(),json.dumps(details)))

    def get(self, subject, source_id=LEGACY):
        from agentbridge.core.sqlite_pool import sqlite_connection

        validate_source_id(source_id)
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            row = c.execute('SELECT capabilities,revision FROM source_grants WHERE subject=? AND source=?', (subject,source_id)).fetchone()
        return {'capabilities': json.loads(row[0]) if row else [], 'revision': row[1] if row else 0}

    def set(self, subject, capabilities, *, source_id, expected_revision=None, change_actor=None, reason=None):
        from agentbridge.core.sqlite_pool import sqlite_connection

        validate_source_id(source_id)
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 256:
            raise ValueError('中央账号无效')
        if not isinstance(capabilities, list) or any(not isinstance(c, str) or c not in CAPABILITIES for c in capabilities):
            raise ValueError('数据库能力无效')
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError('授权版本无效')
        normalized = sorted(set(capabilities))
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT capabilities,revision FROM source_grants WHERE subject=? AND source=?', (subject,source_id)).fetchone()
            before = {'capabilities': json.loads(row[0]) if row else [], 'revision': row[1] if row else 0}
            if expected_revision is not None and before['revision'] != expected_revision:
                raise DatabaseGrantConflict('授权已被其他管理员修改，请重新打开配置后保存。')
            after = {'capabilities': normalized, 'revision': before['revision'] + 1}
            c.execute('INSERT INTO source_grants VALUES (?,?,?,1) ON CONFLICT(subject,source) DO UPDATE SET capabilities=excluded.capabilities,revision=source_grants.revision+1',
                      (subject, source_id, json.dumps(normalized)))
            if change_actor is not None:
                c.execute('INSERT INTO database_audit VALUES (?,?,?,?,?,?)',
                          (uuid4().hex,subject,'database.grants','changed',datetime.now(timezone.utc).isoformat(),
                           json.dumps({'source_id':source_id,'actor':change_actor,'reason':reason,'before':before,'after':after},ensure_ascii=False)))
        return after

    def authorize(self, subject, capability, source_id=LEGACY):
        grant = self.get(subject,source_id)
        if capability not in CAPABILITIES or capability not in grant['capabilities']:
            raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
        return grant

    def summary_by_subject(self):
        from agentbridge.core.sqlite_pool import sqlite_connection

        summary = {}
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            rows = c.execute('SELECT subject, source, capabilities FROM source_grants').fetchall()
        for subject, sid, raw in rows:
            caps = json.loads(raw)
            if not caps:
                continue
            entry = summary.setdefault(subject, {'total_capabilities': 0, 'source_count': 0, 'by_source': {}})
            entry['by_source'][sid] = caps
            entry['source_count'] += 1
            entry['total_capabilities'] += len(caps)
        return summary

    def counts_by_source(self):
        from agentbridge.core.sqlite_pool import sqlite_connection

        counts = {}
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            rows = c.execute('SELECT source, capabilities FROM source_grants').fetchall()
        for sid, raw in rows:
            if json.loads(raw):
                counts[sid] = counts.get(sid, 0) + 1
        return counts

    def audit_summary(self, *, source_id=None, limit=100):
        from agentbridge.core.sqlite_pool import sqlite_connection

        if source_id is not None:
            validate_source_id(source_id)
        bounded = max(1, min(500, int(limit)))
        scan_limit = max(bounded * 5, 500)
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            rows = c.execute(
                'SELECT id, subject, capability, status, recorded_at, details '
                'FROM database_audit ORDER BY rowid DESC LIMIT ?',
                (scan_limit,),
            ).fetchall()
        items = []
        stats = {'total': 0, 'succeeded': 0, 'rejected': 0, 'by_code': {}, 'by_capability': {}}
        for row_id, subject, capability, status, recorded_at, raw_details in rows:
            try:
                details = json.loads(raw_details) if raw_details else {}
            except ValueError:
                details = {}
            if not isinstance(details, dict):
                details = {}
            row_source = details.get('source_id')
            if source_id is not None and row_source != source_id:
                continue
            stats['total'] += 1
            if status == 'succeeded':
                stats['succeeded'] += 1
            elif status == 'rejected':
                stats['rejected'] += 1
            stats['by_capability'][capability] = stats['by_capability'].get(capability, 0) + 1
            code = details.get('code')
            if isinstance(code, str) and code:
                stats['by_code'][code] = stats['by_code'].get(code, 0) + 1
            if len(items) < bounded:
                item = {
                    'id': row_id,
                    'subject': subject,
                    'capability': capability,
                    'status': status,
                    'recorded_at': recorded_at,
                    'source_id': row_source,
                }
                for key in ('code', 'truncated', 'row_count', 'query_id'):
                    if key in details:
                        item[key] = details[key]
                items.append(item)
        return {'items': items, 'stats': stats, 'source_id': source_id}


def validate_sql(statement, allowed_relations=None):
    """Parse PostgreSQL syntax, reject nested writes and executable escape routes."""
    from pglast import parse_sql, ast
    from pglast.visitors import Visitor
    from pglast.stream import RawStream
    if not isinstance(statement, str) or not 1 <= len(statement) <= 16000:
        raise DatabaseRejected('INVALID_DATABASE_SQL')
    try:
        tree = parse_sql(statement)
    except Exception:
        raise DatabaseRejected('INVALID_DATABASE_SQL') from None
    if len(tree) != 1 or not isinstance(tree[0].stmt, ast.SelectStmt):
        raise DatabaseRejected('DATABASE_SELECT_ONLY')
    functions = {'count', 'sum', 'avg', 'min', 'max', 'round', 'abs', 'ceil', 'ceiling', 'floor',
                 'lower', 'upper', 'length', 'char_length', 'btrim', 'ltrim', 'rtrim', 'substring',
                 'to_char', 'concat', 'concat_ws', 'string_agg', 'replace', 'left', 'right', 'split_part', 'initcap',
                 'date_trunc', 'date_part', 'extract', 'row_number', 'rank', 'dense_rank', 'lag', 'lead'}
    types = {'date','timestamp','timestamptz','interval','text','varchar','numeric','int2','int4','int8','float4','float8','bool'}
    ctes = set()
    allowed = set(allowed_relations if allowed_relations is not None else ['analysis.'+r for r in RELATIONS])
    class Ctes(Visitor):
        def visit_CommonTableExpr(self, ancestors, node):
            if node.ctename.lower().startswith(('pg_', 'sql_')):
                raise DatabaseRejected('DATABASE_RELATION_DENIED')
            ctes.add(node.ctename)
    Ctes()(tree)
    class Guard(Visitor):
        def visit(self, ancestors, node):
            name = type(node).__name__
            if name.endswith('Stmt') and name not in {'RawStmt', 'SelectStmt'}:
                raise DatabaseRejected('DATABASE_SELECT_ONLY')
            if name in {'RangeFunction', 'RangeTableFunc', 'TableFunc', 'IntoClause', 'LockingClause', 'CollateClause'}:
                raise DatabaseRejected('DATABASE_SQL_UNSUPPORTED')
        def visit_SelectStmt(self, ancestors, node):
            if node.intoClause or node.lockingClause:
                raise DatabaseRejected('DATABASE_SELECT_ONLY')
        def visit_WithClause(self, ancestors, node):
            if node.recursive:
                raise DatabaseRejected('DATABASE_SQL_UNSUPPORTED')
        def visit_RangeVar(self, ancestors, node):
            if node.catalogname or not ((node.schemaname and node.schemaname+'.'+node.relname in allowed)
                                       or (not node.schemaname and node.relname in ctes)):
                raise DatabaseRejected('DATABASE_RELATION_DENIED')
        def visit_FuncCall(self, ancestors, node):
            parts = [n.sval for n in node.funcname]
            if len(parts) == 2 and parts[0] == 'pg_catalog':
                parts = parts[1:]
            if len(parts) != 1 or parts[0] not in functions:
                raise DatabaseRejected('DATABASE_FUNCTION_DENIED')
        def visit_TypeName(self, ancestors, node):
            parts = [n.sval for n in node.names]
            if len(parts) == 2 and parts[0] == 'pg_catalog':
                parts = parts[1:]
            if len(parts) != 1 or parts[0] not in types:
                raise DatabaseRejected('DATABASE_TYPE_DENIED')
        def visit_A_Expr(self, ancestors, node):
            if node.name and (len(node.name) != 1 or node.name[0].sval not in
                              {'=', '<>', '!=', '<', '>', '<=', '>=', '+', '-', '*', '/', '%', '||', '~~', '!~~', '~~*', '!~~*'}):
                raise DatabaseRejected('DATABASE_OPERATOR_DENIED')
    Guard()(tree)
    return RawStream()(tree)


def log_query(arguments, *, aggregate):
    try:
        plan = compile_query('database.logs.analyze' if aggregate else 'database.logs.query', arguments)
    except ValueError:
        raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS') from None
    return plan.statement, plan.params


class IndependentDatabase:
    def __init__(self, home, *, original_base_url='', before_query=None):
        self.home = Path(home)
        self.original_base_url = original_base_url
        self.before_query = before_query
        self.grants = DatabaseGrants(self.home / 'database' / 'grants.sqlite3')
        self._sources_lock = threading.Lock()
        self._sources_initialized = False

    def _source_store(self):
        # Reuse schema readiness only. Each handle reloads the key protector;
        # every authorization/configuration read still goes to the current files.
        with self._sources_lock:
            if not self._sources_initialized:
                sources = Sources(self.home)
                self._sources_initialized = True
                return sources
        return Sources(self.home, initialize=False)

    def discover(self, subject, source_id=None, capability=None, after_source_id=None):
        """Bounded MCP discovery. Full internal catalog stays available to administrators."""
        from agentbridge.database.evidence import response_chars
        if capability is not None and (source_id is None or after_source_id is not None):
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        if source_id is not None and after_source_id is not None:
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        full = self.catalog(subject, source_id)
        if capability is not None:
            selected = next((c for c in full['capabilities'] if c['name']==capability), None)
            if selected is None: raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
            result = {'source_id':source_id, 'name':full['name'], 'capability':selected,
                      'notes':full['notes'], 'requires_business_session':False}
            if response_chars(result)>14000: raise DatabaseRejected('DATABASE_CATALOG_TOO_LARGE')
            return result
        items = [full] if source_id is not None else sorted(full['sources'], key=lambda s:s['source_id'])
        if after_source_id is not None:
            try:
                validate_source_id(after_source_id)
            except ValueError:
                raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS') from None
            items = [s for s in items if s['source_id']>after_source_id]
        result = {'sources':[], 'has_more':False, 'next_after_source_id':None,
                  'requires_business_session':False,
                  'instructions':'清单不含完整参数。选择来源后以 source_id 和 capability 调用本工具获取单项 input_schema；按 next_after_source_id 翻目录。'}
        for item in items:
            summary = {k:item[k] for k in ('source_id','name')}
            summary['description'] = item['description'][:160]
            summary['capabilities'] = [{k:c[k] for k in ('name','description')} for c in item['capabilities']]
            result['sources'].append(summary)
            if response_chars(result)>11000 or len(result['sources'])>10:
                result['sources'].pop()
                result.update(has_more=True, next_after_source_id=result['sources'][-1]['source_id'])
                break
        result['selection_required'] = source_id is None and full['selection_required']
        return result

    def catalog(self, subject, source_id=None):
        sources=self._source_store()
        items=[]
        for record in sources.list():
            sid=record['source_id']
            if source_id is not None and sid!=source_id: continue
            if record['state']!='enabled': continue
            config=record['active']
            granted=self.grants.get(subject,sid)['capabilities']
            names=[n for n in granted if n in sources.capabilities(config)]
            if not names: continue
            if 'database.report.export' in names: names.append('database.report.download')
            notes = [*pack_notes(config['template_pack']), *config.get('semantic_notes', [])]
            items.append({'source_id':sid,'name':config['name'],'description':config['description'],
                'capabilities':[{'name':n,'description':CAPABILITIES.get(n,'下载本人短期 CSV 文件'), 'input_schema':INPUT_SCHEMAS[n]} for n in names],
                'notes':notes,
                'allowed_relations':config['allowed_relations'],'requires_business_session':False})
        if source_id is not None:
            if not items: raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
            return items[0]
        result={'sources':items,'requires_business_session':False,'selection_required':len(items)>1}
        # Temporary legacy response projection only for the original source.
        if len(items) == 1 and items[0]['source_id'] == LEGACY:
            result.update(source_id=LEGACY,capabilities=items[0]['capabilities'])
        return result

    def resolve_omitted_source(self, subject):
        sources = self.catalog(subject)['sources']
        if not sources:
            raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
        if len(sources) != 1:
            raise DatabaseRejected('DATABASE_SOURCE_SELECTION_REQUIRED')
        return sources[0]['source_id']

    def snapshot(self, subject, capability, source_id):
        grant=self.grants.authorize(subject,capability,source_id)
        sources=self._source_store()
        sources.migrate()
        record=sources.get(source_id,required=False)
        if not record or record['state']!='enabled' or capability not in sources.capabilities(record['active']):
            raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
        return grant,record

    def unchanged(self, subject, capability, sid, grant, record):
        try:
            latest,new=self.snapshot(subject,capability,sid)
        except DatabaseRejected:
            raise DatabaseRejected('DATABASE_AUTHORIZATION_CHANGED') from None
        if latest!=grant or new['revision']!=record['revision']:
            raise DatabaseRejected('DATABASE_AUTHORIZATION_CHANGED')

    def read_original(self, subject, source_id, log_id, *, comment_offset=0, comment_anchor=None, source_revision=None):
        if type(comment_offset) is not int or not 0 <= comment_offset <= 2147483647:
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        if comment_anchor is not None:
            try:
                if comment_offset:
                    raise ValueError
                comment_anchor = positive_id(comment_anchor)
            except ValueError:
                raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS') from None
        granted = self.grants.get(subject, source_id)['capabilities']
        capability = next((c for c in ('database.logs.query', 'database.logs.content_analyze') if c in granted), None)
        if capability is None:
            raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
        include_comments = 'database.comments.analyze' in granted
        if (comment_anchor is not None or comment_offset) and not include_comments:
            raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
        result = self.execute(subject, capability, {'log_id': log_id}, source_id, original=True,
                              source_revision=source_revision,
                              include_comments=include_comments, comment_offset=comment_offset, comment_anchor=comment_anchor)
        if not result['rows']:
            raise DatabaseRejected('DATABASE_LOG_NOT_FOUND')
        from agentbridge.database.content import plain_text
        from agentbridge.database.evidence import text_revision
        row = result['rows'][0]
        comments = [
            {
                'id': str(c['id']),
                'author': c.get('commenter') or c.get('commenter_username'),
                'created_at': str(c['created_at']) if c.get('created_at') is not None else None,
                'text': plain_text(c.get('content', '')),
                'revision': text_revision(c.get('content', '')),
            }
            for c in result.get('original_comments', [])
        ]
        return {'source_id': source_id, 'source_revision':result['source_revision'], 'source_name':result['source_name'],
                'id': str(row['id']), 'author': row.get('fullname') or row.get('username'),
                'log_date': row['log_date'], 'department': row.get('current_department'),
                'project': row.get('project'), 'hours': row.get('hours'),
                'log_type': row.get('type_code'), 'updated_at': row.get('updated_at'),
                'queried_at': result['queried_at'], 'revision': text_revision(row['content']),
                'paragraphs': [{'number': i, 'text': text} for i, text in enumerate(plain_text(row['content']).split('\n'), 1)],
                'comments_visible': include_comments, 'comments': comments,
                'comment_offset': result.get('comment_offset', 0),
                'next_comment_offset': result.get('next_comment_offset')}

    def execute(self, subject, capability, arguments, source_id=None, *, original=False, include_comments=False,
                comment_offset=0, comment_anchor=None, check_report_query=None, read_task_id=None, report_columns=None,
                source_revision=None):
        if source_id is None:
            source_id = self.resolve_omitted_source(subject)
        try:
            validate_source_id(source_id)
        except ValueError:
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS') from None
        if capability in ('database.report.export','database.report.download'):
            from agentbridge.database.reports import Reports
            self.snapshot(subject, 'database.report.export', source_id)
            reports=Reports(self, check_query=check_report_query, expected_columns=report_columns)
            return reports.export(subject,source_id,arguments) if capability.endswith('export') else reports.download(subject,source_id,arguments)
        grant=self.grants.authorize(subject,capability,source_id)
        if not _SLOTS.acquire(blocking=False): raise DatabaseRejected('DATABASE_BUSY')
        record_for_limit = self._source_store().get(source_id, required=False) or {}
        limit = ((record_for_limit.get('active') or {}).get('max_concurrency', 2))
        slot = acquire_source_slot(source_id, limit)
        acquired = slot is not None
        try:
            if not acquired: raise DatabaseRejected('DATABASE_BUSY')
            if original:
                if set(arguments) != {'log_id'}: raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
                result=self._execute(subject,capability,arguments,grant,source_id,original=True,source_revision=source_revision,
                                     include_comments=include_comments,comment_offset=comment_offset,comment_anchor=comment_anchor)
            else:
                result=self._execute(subject,capability,arguments,grant,source_id)
            details = {'source_id':source_id, **{k:result[k] for k in ('query_id','sql_sha256','truncated')}}
            if read_task_id:
                from agentbridge.core.skill_observations import task_read_receipt
                details.update(task_read_receipt(read_task_id, capability, source_id, arguments, result))
            self.grants.audit(subject, capability, 'succeeded', details)
            return result
        except DatabaseRejected as exc:
            self.grants.audit(subject,capability,'rejected',{'source_id':source_id,'code':str(exc)})
            raise
        finally:
            if acquired: slot.release()
            _SLOTS.release()

    def _execute(self, subject, capability, arguments, grant, source_id, *, export=False, original=False,
                 include_comments=False, comment_offset=0, comment_anchor=None, source_revision=None):
        import psycopg
        from agentbridge.database.sources import (
            _REAL_CONNECT,
            check_role,
            classify_pg_error,
            connect,
            get_cached_hierarchy,
            set_cached_hierarchy,
        )
        current,record=self.snapshot(subject,capability,source_id)
        if current!=grant: raise DatabaseRejected('DATABASE_AUTHORIZATION_CHANGED')
        if source_revision is not None and (type(source_revision) is not int or record['revision'] != source_revision):
            raise DatabaseRejected('DATABASE_AUTHORIZATION_CHANGED')
        sources=self._source_store()
        config=record['active']
        plan=None
        directory_entity=None
        directory_dept_root=None
        directory_descendants=False
        if capability=='database.schema':
            offset = schema_offset(arguments)
            statement=(
                "SELECT count(*) OVER () AS total_columns,c.table_schema,c.table_name,c.column_name,c.data_type,d.description AS column_comment "
                "FROM information_schema.columns c "
                "LEFT JOIN pg_catalog.pg_namespace n ON n.nspname=c.table_schema "
                "LEFT JOIN pg_catalog.pg_class cl ON cl.relnamespace=n.oid AND cl.relname=c.table_name "
                "LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid=cl.oid AND a.attname=c.column_name AND NOT a.attisdropped "
                "LEFT JOIN pg_catalog.pg_description d ON d.objoid=cl.oid AND d.objsubid=a.attnum "
                "WHERE (c.table_schema||'.'||c.table_name)=ANY(%s) "
                "ORDER BY c.table_schema,c.table_name,c.ordinal_position"
            )
            params=[config['allowed_relations']]
            if offset:
                statement += ' OFFSET %s'
                params.append(offset)
        elif capability in {'database.logs.query','database.logs.analyze','database.logs.content_analyze','database.comments.analyze'}:
            try:
                plan=compile_query(capability,arguments,source_scope=f"{source_id}:{record['revision']}:{subject}:{grant['revision']}:")
            except ValueError: raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS') from None
            if 'has_comments' in arguments:
                # Even filtering for absence reveals protected comment information.
                self.snapshot(subject, 'database.comments.analyze', source_id)
            if plan.comments:
                from agentbridge.database.evidence import verify_comment_scope
                verify_comment_scope(plan, source_id, arguments)
            statement,params=plan.statement,plan.params
        elif capability=='database.directory':
            entity, keyword, directory_descendants, ids = directory_filters(arguments)
            directory_entity=entity
            directory_dept_root = ids.get('dept_id')
            if entity=='users':
                prefix_sql = department_scope_sql(True) if directory_descendants else ''
                params = ([ [directory_dept_root] ] if directory_descendants else []) + [keyword, keyword]
                clauses = ['(strpos(u.fullname,%s)>0 OR strpos(u.username,%s)>0)']
                if directory_descendants:
                    clauses.append('u.dept_id IN (SELECT id FROM selected_departments)')
                elif directory_dept_root is not None:
                    clauses.append('u.dept_id = %s')
                    params.append(directory_dept_root)
                if 'after_id' in arguments:
                    clauses.append('u.id > %s')
                    params.append(ids['after_id'])
                statement = (
                    f"{prefix_sql}SELECT u.id,u.username,u.fullname,u.dept_id,d.name AS department_name,u.status "
                    f"FROM analysis.users u LEFT JOIN analysis.departments d ON d.id=u.dept_id "
                    f"WHERE {' AND '.join(clauses)} ORDER BY u.id"
                )
            elif entity=='departments':
                params=[keyword]
                clauses=['strpos(d.name,%s)>0']
                if 'parent_id' in arguments:
                    clauses.append('d.parent_id = %s')
                    params.append(ids['parent_id'])
                if 'after_id' in arguments:
                    clauses.append('d.id > %s')
                    params.append(ids['after_id'])
                statement=f"SELECT d.id,d.name,d.status FROM analysis.departments d WHERE {' AND '.join(clauses)} ORDER BY d.id"
            else:
                params=[keyword]
                clauses=['strpos(name,%s)>0']
                if 'after_id' in arguments:
                    clauses.append('id > %s')
                    params.append(ids['after_id'])
                statement=f"SELECT id,name,status FROM analysis.projects WHERE {' AND '.join(clauses)} ORDER BY id"
        elif capability=='database.free.read':
            if not isinstance(arguments,dict) or set(arguments)-{'sql','dry_run'} or 'sql' not in arguments:
                raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
            if type(arguments.get('dry_run', False)) is not bool:
                raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
            statement,params=validate_sql(arguments['sql'],config['allowed_relations']),[]
        else: raise DatabaseRejected('DATABASE_CAPABILITY_DENIED')
        dry_run = capability == 'database.free.read' and arguments.get('dry_run') is True
        # A successful EXPLAIN does not authorize a later read. Both must
        # independently belong to a live turn at the point of connection.
        if self.before_query is not None:
            self.before_query()
        if dry_run:
            explain_row = None
            try:
                with connect(sources, config) as conn:
                    conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                    check_role(conn)
                    explain_row = conn.execute('EXPLAIN (FORMAT JSON) ' + statement, params or None).fetchone()
                    conn.rollback()
            except DatabaseRejected:
                raise
            except psycopg.Error as exc:
                raise DatabaseRejected(classify_pg_error(exc)) from None
            self.unchanged(subject, capability, source_id, grant, record)
            raw_plan = None
            if isinstance(explain_row, dict):
                raw_plan = explain_row.get('QUERY PLAN') or next(iter(explain_row.values()), None)
            elif isinstance(explain_row, (list, tuple)) and explain_row:
                raw_plan = explain_row[0]
            result_notes = [*(NOTES if config['template_pack']=='taihua_logs' else []), *config.get('semantic_notes', [])]
            return {
                'query_id': uuid4().hex,
                'capability': capability,
                'source_id': source_id,
                'source_name': config['name'],
                'source_revision': record['revision'],
                'queried_at': datetime.now(timezone.utc).isoformat(),
                'dry_run': True,
                'columns': [],
                'rows': [],
                'truncated': False,
                'row_limit': 0,
                'explain_summary': _summarize_explain_plan(raw_plan),
                'notes': result_notes,
                'sql_sha256': hashlib.sha256(statement.encode()).hexdigest(),
                'executed_sql': statement,
            }
        row_limit=config['export_rows'] if export else (plan.limit if plan else 200)
        total_matching=None
        resolved_scope=None
        hierarchy_available=None
        freshness=None
        rows=[]
        try:
            with connect(sources,config) as conn:
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                check_role(conn)
                if capability=='database.schema' and arguments.get('include_freshness') is True and config['template_pack']=='taihua_logs':
                    freshness=conn.execute('SELECT min(log_date) AS min_log_date, max(log_date) AS max_log_date, count(*) AS total_logs FROM analysis.work_logs').fetchone()
                if directory_entity=='departments' or (directory_entity=='users' and directory_descendants) or (plan and plan.include_descendants):
                    use_cache = connect is _REAL_CONNECT
                    cached_hierarchy = get_cached_hierarchy(self.home, source_id, record['revision']) if use_cache else None
                    if cached_hierarchy is None:
                        hierarchy_available=bool(conn.execute("SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='analysis' AND table_name='departments' AND column_name='parent_id') AS available").fetchone()['available'])
                        if use_cache:
                            set_cached_hierarchy(self.home, source_id, record['revision'], hierarchy_available)
                    else:
                        hierarchy_available = cached_hierarchy
                    if not hierarchy_available and (arguments.get('include_descendants') or 'parent_id' in arguments):
                        raise DatabaseRejected('DATABASE_HIERARCHY_UNAVAILABLE')
                    if directory_entity=='departments' and hierarchy_available:
                        statement=statement.replace(
                            'SELECT d.id,d.name,d.status FROM analysis.departments d',
                            'SELECT d.id,d.name,d.parent_id,pd.name AS parent_name,d.status FROM analysis.departments d LEFT JOIN analysis.departments pd ON pd.id=d.parent_id',
                        )
                scope_roots = list(plan.department_roots) if (plan and plan.department_roots) else ([directory_dept_root] if (directory_entity=='users' and directory_descendants and directory_dept_root is not None) else [])
                scope_descendants = plan.include_descendants if plan else directory_descendants
                if scope_roots:
                    roots=scope_roots
                    found=conn.execute('SELECT id FROM analysis.departments WHERE id = ANY(%s)',[roots]).fetchall()
                    if {int(x['id']) for x in found}!=set(roots):
                        raise DatabaseRejected('DATABASE_DEPARTMENT_NOT_FOUND')
                    scoped=conn.execute(department_scope_sql(scope_descendants)+
                        'SELECT d.id,d.name FROM analysis.departments d JOIN selected_departments s ON s.id=d.id ORDER BY d.id LIMIT 1001', [roots]).fetchall()
                    if len(scoped)>1000:
                        raise DatabaseRejected('DATABASE_SCOPE_TOO_LARGE')
                    resolved_scope={'root_ids':[str(x) for x in roots],
                        'include_descendants':scope_descendants,'basis':'current_department_membership',
                        'verification':'database_same_transaction','status_filter':'none',
                        'departments':[{'id':str(x['id']),'name':x['name']} for x in scoped]}
                    # Bind cursors to the actual hierarchy as well as the requested filters.
                    if plan and plan.include_descendants:
                        scope_fingerprint=hashlib.sha256(json.dumps(resolved_scope,sort_keys=True).encode()).hexdigest()
                        if 'after' in arguments and arguments['after']['department_scope']!=scope_fingerprint:
                            raise DatabaseRejected('DATABASE_SCOPE_CHANGED')
                if plan and plan.count_statement:
                    total_matching=conn.execute(plan.count_statement,plan.count_params).fetchone()['total_matching']
                with conn.cursor(name='database_read') as cursor:
                    cursor.execute(statement,params or None)
                    columns=[c.name for c in cursor.description]
                    if len(set(columns))!=len(columns): raise DatabaseRejected('DATABASE_DUPLICATE_COLUMNS')
                    size=0
                    import time
                    deadline=time.monotonic()+config['statement_timeout_ms']/1000
                    fetch_calls=0
                    last_check=time.monotonic()
                    while len(rows)<=row_limit:
                        if time.monotonic()>deadline:
                            try:
                                conn.cancel()
                            except Exception:
                                pass
                            raise DatabaseRejected('DATABASE_QUERY_TIMEOUT')
                        text_page=bool(plan and plan.count_statement and not export and not original)
                        batch=cursor.fetchmany(1 if text_page else min(200,row_limit+1-len(rows)))
                        if not batch: break
                        fetch_calls+=1
                        size+=len(json.dumps(batch,default=str).encode())
                        if size>(config['export_bytes'] if export else 1048576): raise DatabaseRejected('DATABASE_RESULT_TOO_LARGE')
                        rows.extend(batch)
                        now_mono=time.monotonic()
                        if not text_page or fetch_calls==1 or fetch_calls%16==0 or (now_mono-last_check)>=0.15:
                            self.unchanged(subject,capability,source_id,grant,record)
                            last_check=now_mono
                        if text_page and size >= 131072 and len(rows) > 1:
                            # Keep a lookahead row; do not read a huge batch only to discard it later.
                            row_limit=min(row_limit,len(rows)-1)
                            break
                original_comments=[]
                if original and include_comments and rows:
                    comment_grant,_=self.snapshot(subject,'database.comments.analyze',source_id)
                    if comment_anchor is not None:
                        # Resolve a comment against this log in the same read snapshot as its page.
                        anchor = conn.execute(
                            'SELECT pos FROM (SELECT id,row_number() OVER (ORDER BY created_at,id) - 1 AS pos '
                            'FROM analysis.work_log_comments WHERE work_log_id=%s) ranked WHERE id=%s',
                            [positive_id(arguments['log_id']), comment_anchor]).fetchone()
                        comment_offset = (anchor['pos'] // 200) * 200 if anchor else 0
                    original_comments=conn.execute(
                        'SELECT m.id,m.created_at,m.user_id AS commenter_id,cu.username AS commenter_username,'
                        'cu.fullname AS commenter,m.content '
                        'FROM analysis.work_log_comments m LEFT JOIN analysis.users cu ON cu.id=m.user_id '
                        'WHERE m.work_log_id = %s ORDER BY m.created_at ASC,m.id ASC LIMIT 201 OFFSET %s',
                        [positive_id(arguments['log_id']), comment_offset],
                    ).fetchall()
                    self.unchanged(subject,'database.comments.analyze',source_id,comment_grant,record)
                conn.rollback()
        except DatabaseRejected: raise
        except psycopg.Error as exc: raise DatabaseRejected(classify_pg_error(exc)) from None
        self.unchanged(subject,capability,source_id,grant,record)
        if export and len(rows)>row_limit: raise DatabaseRejected('DATABASE_EXPORT_LIMIT_EXCEEDED')
        result={'query_id':uuid4().hex,'capability':capability,'source_id':source_id,'source_name':config['name'],'source_revision':record['revision'],
            'queried_at':datetime.now(timezone.utc).isoformat(),'columns':columns,'rows':rows[:row_limit],
            'truncated':len(rows)>row_limit,'row_limit':row_limit,
            'notes':[*(NOTES if config['template_pack']=='taihua_logs' else []), *config.get('semantic_notes', [])],
            'sql_sha256':hashlib.sha256(statement.encode()).hexdigest(),'executed_sql':statement}
        if capability == 'database.logs.analyze' and arguments.get('group_by') == 'project_hours_top10':
            result['notes'] = [*result['notes'], '名次按筛选范围内全部关联项目的登记工时降序排列；同工时按项目 ID 升序取前十。未关联项目若有记录则在末行单列，名次为空。']
        if capability == 'database.logs.analyze' and 'total_groups' in columns:
            result['total_groups'] = rows[0]['total_groups'] if rows else 0
            result['columns'] = [key for key in columns if key != 'total_groups']
            for row in result['rows']:
                row.pop('total_groups')
        if capability == 'database.logs.analyze' and arguments.get('group_by') == 'person_coverage':
            count = len(result['rows'])
            offset = arguments.get('offset', 0)
            total = rows[0].get('total_people') if rows else (None if offset else 0)
            ranking = arguments.get('top_n')
            result.update(total_people=total, returned_people=count, offset=offset, top_n=ranking,
                          next_offset=offset + count if result['truncated'] and not ranking else None,
                          coverage='top_n' if ranking else ('page' if offset or result['truncated'] else 'all'))
            scope = f'按指定排序取前 {ranking} 名' if ranking else f'从第 {offset + 1} 人起'
            result['notes'].append(f'人员范围含未填报者，{scope}，本次返回 {count} 人。未按未知 status 字段自动排除历史或停用账号，请结合 user_status 与 last_log_date 核验。')
        if capability == 'database.schema':
            count = len(result['rows'])
            total = rows[0].get('total_columns') if rows else (None if offset else 0)
            result.update(total_columns=total, returned_columns=count, offset=offset,
                          next_offset=offset + count if result['truncated'] else None)
            for row in result['rows']:
                row.pop('total_columns', None)
            result['columns'] = [c for c in columns if c != 'total_columns']
        if capability == 'database.schema' and config['template_pack'] == 'taihua_logs':
            result['semantic_catalog'] = TAIHUA_SEMANTIC_CATALOG
            if freshness is not None:
                result['freshness'] = freshness
        if original and include_comments:
            result['original_comments'] = original_comments[:200]
            result['comment_offset'] = comment_offset
            result['next_comment_offset'] = comment_offset + 200 if len(original_comments) > 200 else None
        if resolved_scope is not None:
            result['resolved_department_scope']=resolved_scope
        # JSON/JavaScript cannot round-trip bigint IDs as numbers.
        for row in result['rows']:
            for key, value in row.items():
                if (key=='id' or key.endswith('_id')) and type(value) is int and abs(value)>2**53-1:
                    row[key]=str(value)
        if directory_entity:
            for row in result['rows']:
                for key in ('id','dept_id','parent_id'):
                    if row.get(key) is not None: row[key]=str(row[key])
            result['has_more']=result['truncated']
            result['next_after_id']=result['rows'][-1]['id'] if result['truncated'] else None
            result['directory_semantics']={'match':'literal_substring','status_meaning':'unverified',
                'hierarchy_available':hierarchy_available if directory_entity=='departments' else None,
                'instructions':'空候选不等于实体不存在；可缩短关键词重查。同名须按父级/标识消歧，不混用其他系统 ID，不按未知 status 排除。users 支持 dept_id 与 include_descendants=true 筛选当前部门成员；after_id 翻页须保持 entity、keyword、parent_id、dept_id 与 include_descendants。'}
        if plan and plan.count_statement and not export and not original:
            add_evidence(result,plan,total_matching)
            if plan.include_descendants and result['next_cursor']:
                result['next_cursor']['department_scope']=scope_fingerprint
            for row in result['rows']:
                for k in ('evidence_id','log_evidence_id'):
                    if k in row: row[k]=source_id+':'+row[k]
                for passage in row.get('passages',[]): passage['evidence_id']=source_id+':'+passage['evidence_id']
            result['query_scope']={k:v for k,v in arguments.items() if k not in {'after','page_size','comment_scope'}}
            result['columns']=list(result['rows'][0]) if result['rows'] else columns
            from agentbridge.database.evidence import prepare_evidence_page
            result=prepare_evidence_page(result,plan,arguments,getattr(self,'original_base_url',''))
        # CSV needs the database types to distinguish numeric changes from formula-like text.
        if export:
            return result
        if len(json.dumps(result,default=str).encode())>1048576: raise DatabaseRejected('DATABASE_RESULT_TOO_LARGE')
        return json.loads(json.dumps(result,default=str))


def main():
    parser = argparse.ArgumentParser(description='独立数据库能力；本机管理员调用入口，不接受业务系统身份。')
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--subject', required=True)
    parser.add_argument('--source-id', type=validate_source_id, help='授权或撤权时必填，指定要修改的数据源')
    parser.add_argument('action', choices=['catalog','execute','grant'])
    parser.add_argument('--capability', choices=list(CAPABILITIES))
    parser.add_argument('--arguments-file', type=Path)
    parser.add_argument('--capabilities', nargs='*', choices=list(CAPABILITIES), default=[])
    args = parser.parse_args()
    if args.action == 'grant':
        if args.source_id is None:
            parser.error('grant 必须通过 --source-id 指定要修改的数据源')
        try:
            available = Sources(args.home).grantable_capabilities(args.source_id)
        except ValueError as exc:
            parser.error(str(exc))
        if not set(args.capabilities).issubset(available):
            parser.error('此数据源不支持所选能力')
    runtime = IndependentDatabase(args.home)
    if args.action == 'grant':
        result = runtime.grants.set(args.subject, args.capabilities, source_id=args.source_id)
    elif args.action == 'catalog':
        result = runtime.catalog(args.subject,args.source_id)
    else:
        arguments = json.loads(args.arguments_file.read_text(encoding='utf-8-sig')) if args.arguments_file else {}
        try:
            result = runtime.execute(args.subject,args.capability,arguments,args.source_id)
        except DatabaseRejected as exc:
            print(json.dumps(rejection_result(exc), ensure_ascii=False))
            raise SystemExit(1) from None
    print(json.dumps(result,ensure_ascii=False,default=str,indent=2))

if __name__ == '__main__':
    main()
