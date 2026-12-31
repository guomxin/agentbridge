"""Short-lived, owner/source-bound CSV delivery; no historical result API."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import base64
import csv
import hashlib
import io
import json
import math
import re
from uuid import uuid4

from agentbridge.core.data_source_secrets import ProtectedJsonStore
from agentbridge.core.sqlite_pool import is_schema_initialized, mark_schema_initialized, sqlite_connection
from agentbridge.database.independent import DatabaseRejected, _SLOTS, acquire_source_slot
from agentbridge.database.registry import EXPORTABLE_CAPABILITIES
import threading
import time
from agentbridge.database.report_lease import report_lease


def _csv_cell(value):
    if (type(value) is int or (type(value) is float and math.isfinite(value))
            or (type(value) is Decimal and value.is_finite())):
        return value
    text = '' if value is None else str(value)
    if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r')):
        return "'" + text
    return text


def result_digest(capability, result):
    """Compare business rows, excluding ephemeral evidence IDs and transport metadata."""
    from agentbridge.database.evidence import text_revision

    digest = hashlib.sha256()

    def add(value):
        digest.update(json.dumps(value, default=str, sort_keys=True, separators=(',', ':')).encode())
        digest.update(b'\n')

    evidence = capability in ('database.logs.query', 'database.comments.analyze')
    if not evidence:
        add(result['columns'])
    for row in result['rows']:
        if not evidence:
            add(row)
            continue
        # Compact evidence may contain only the text revision, not the body.
        fields = ('id', 'log_date', 'type_code', 'user_id', 'username', 'fullname', 'current_department',
                  'project_id', 'project', 'hours', 'status', 'updated_at', 'work_log_id', 'created_at',
                  'commenter_id', 'commenter_username', 'commenter')
        add([row.get(key) for key in fields])
        add(row.get('source_revision_hash') or text_revision(row.get('content')))
        if capability == 'database.comments.analyze':
            add(row.get('log_revision_hash') or text_revision(row.get('log_content')))
    return digest.hexdigest()


class Reports:
    def __init__(self, runtime, *, check_query=None, expected_columns=None):
        self.runtime=runtime
        self.check_query=check_query
        self.expected_columns=expected_columns
        self.path=runtime.home/'database'/'reports.sqlite3'
        self.payloads=ProtectedJsonStore(runtime.home/'database'/'reports',purpose='agentbridge.database-csv.v1')
        if not is_schema_initialized(self.path, 'database_reports'):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
                c.execute('CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, owner TEXT, source TEXT, request_key TEXT, fingerprint TEXT, status TEXT, expires TEXT, UNIQUE(owner,source,request_key))')
            mark_schema_initialized(self.path, 'database_reports')

    def stats(self):
        """Read-only retention counts and disk footprint; never reads report payloads."""
        now=datetime.now(timezone.utc).isoformat()
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            rows=c.execute('SELECT source, status, expires FROM reports').fetchall()
        total_rows=len(rows)
        active_ready=expired_ready=running=failed=expired=0
        by_source={}
        for sid, status, expires in rows:
            entry=by_source.setdefault(sid, {'active_ready':0, 'expired_or_failed':0})
            if status=='ready':
                if expires>now:
                    active_ready+=1
                    entry['active_ready']+=1
                else:
                    expired_ready+=1
                    entry['expired_or_failed']+=1
            elif status=='running':
                running+=1
            elif status=='failed':
                failed+=1
                entry['expired_or_failed']+=1
            elif status=='expired':
                expired+=1
                entry['expired_or_failed']+=1
        payload_files=0
        payload_bytes=0
        if self.payloads.root.exists():
            for path in self.payloads.root.glob('*'):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    payload_bytes+=path.stat().st_size
                    payload_files+=1
                except FileNotFoundError:
                    pass
        return {
            'checked_at': now,
            'total_rows': total_rows,
            'active_ready': active_ready,
            'expired_ready': expired_ready,
            'running': running,
            'failed': failed,
            'expired': expired,
            'payload_files': payload_files,
            'payload_bytes': payload_bytes,
            'by_source': by_source,
        }

    def cleanup(self):
        now=datetime.now(timezone.utc).isoformat()
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            candidates=c.execute("SELECT id FROM reports WHERE status IN ('running','failed','expired') OR expires<?",(now,)).fetchall()
        active=False
        cleaned_reports=0
        removed_orphans=0
        skipped_active=0
        for (rid,) in candidates:
            with report_lease(self._lease_path(rid)) as acquired:
                if not acquired:
                    active=True
                    skipped_active+=1
                    continue
                with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
                    c.execute('BEGIN IMMEDIATE')
                    status,expires=c.execute('SELECT status,expires FROM reports WHERE id=?',(rid,)).fetchone()
                    if expires<now or status in ('running','failed','expired'):
                        # A free OS lease proves no executor owns this running row.
                        # Even a complete file is discarded: never guess that
                        # post-query authorization checks or final commit finished.
                        self.payloads.delete(rid)
                        c.execute('UPDATE reports SET status=? WHERE id=?',
                                  ('expired' if expires<now or status=='expired' else 'failed',rid))
                        cleaned_reports+=1
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            known={self.payloads.path(rid).name for (rid,) in c.execute('SELECT id FROM reports')}
        cutoff=time.time()-3600
        for path in self.payloads.root.glob('*'):
            if path.is_symlink() or not path.is_file(): continue
            orphan=(path.suffix=='.bin' and path.name not in known) or (path.suffix=='.tmp' and not active)
            try:
                if orphan and path.stat().st_mtime<cutoff:
                    path.unlink(missing_ok=True)
                    removed_orphans+=1
            except FileNotFoundError:
                pass  # Another cleanup cycle already removed the orphan.
        return {
            'cleaned_reports': cleaned_reports,
            'removed_orphans': removed_orphans,
            'skipped_active': skipped_active,
        }

    def _lease_path(self, rid):
        return self.path.parent/'report-leases'/(self.payloads.path(rid).stem+'.lock')

    def export(self, owner, sid, args):
        self.cleanup()
        rid=uuid4().hex
        # Acquire before publishing running, hold through payload + terminal row.
        try:
            with report_lease(self._lease_path(rid),blocking=True):
                return self._export(owner,sid,args,rid)
        finally:
            with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
                published=c.execute('SELECT 1 FROM reports WHERE id=?',(rid,)).fetchone()
            if not published:
                self._lease_path(rid).unlink(missing_ok=True)

    def _export(self, owner, sid, args, rid):
        if not isinstance(args,dict) or set(args)-{'query_capability','query_arguments','request_key','format'} or args.get('format','csv')!='csv':
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        cap=args.get('query_capability'); query=args.get('query_arguments'); key=args.get('request_key')
        if cap not in EXPORTABLE_CAPABILITIES or not isinstance(query,dict) or not isinstance(key,str) or not 1<=len(key)<=128:
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        if set(query)&{'after','page_size','after_id','text_offset','expected_revision'}: raise DatabaseRejected('DATABASE_EXPORT_FILTERS_ONLY')
        if cap == 'database.free.read' and query.get('dry_run') is True:
            raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        grant,record=self.runtime.snapshot(owner,cap,sid)
        export_grant,_=self.runtime.snapshot(owner,'database.report.export',sid)
        fingerprint=hashlib.sha256(json.dumps(args,sort_keys=True,ensure_ascii=True).encode()).hexdigest()
        now=datetime.now(timezone.utc)
        expires=(now+timedelta(hours=24)).isoformat()
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT id,fingerprint,status FROM reports WHERE owner=? AND source=? AND request_key=?',(owner,sid,key)).fetchone()
            if old:
                if old[1]!=fingerprint: raise DatabaseRejected('DATABASE_REPORT_KEY_CONFLICT')
                if old[2]!='ready': raise DatabaseRejected('DATABASE_REPORT_'+old[2].upper())
                return self._public(self._load(owner,sid,old[0]))
            c.execute('INSERT INTO reports VALUES (?,?,?,?,?,?,?)',(rid,owner,sid,key,fingerprint,'running',expires))
        global_slot=False; local_slot=False; slot=None
        try:
            global_slot=_SLOTS.acquire(blocking=False)
            if not global_slot: raise DatabaseRejected('DATABASE_BUSY')
            slot = acquire_source_slot(sid, (record.get('active') or {}).get('max_concurrency', 2))
            local_slot = slot is not None
            if not local_slot: raise DatabaseRejected('DATABASE_BUSY')
            result=self.runtime._execute(owner,cap,query,grant,sid,export=True)
            columns = result['columns']
            if (not columns or self.expected_columns is not None and columns != self.expected_columns
                    or result.get('truncated') or any(set(columns) - row.keys() for row in result['rows'])):
                raise DatabaseRejected('DATABASE_EXPORT_INCOMPLETE')
            export_bytes=record['active']['export_bytes']
            buf=bytearray(b'\xef\xbb\xbf')
            scratch=io.StringIO(newline='')
            writer=csv.writer(scratch)
            writer.writerow([_csv_cell(k) for k in result['columns']])
            buf.extend(scratch.getvalue().encode('utf-8'))
            if len(buf)>export_bytes: raise DatabaseRejected('DATABASE_EXPORT_LIMIT_EXCEEDED')
            for row in result['rows']:
                scratch.seek(0)
                scratch.truncate(0)
                writer.writerow([_csv_cell(row.get(k)) for k in result['columns']])
                buf.extend(scratch.getvalue().encode('utf-8'))
                if len(buf)>export_bytes: raise DatabaseRejected('DATABASE_EXPORT_LIMIT_EXCEEDED')
            data=bytes(buf)
            self.runtime.unchanged(owner,cap,sid,grant,record)
            self.runtime.unchanged(owner,'database.report.export',sid,export_grant,record)
            payload={'report_id':rid,'owner':owner,'source_id':sid,'source_revision':record['revision'],
                'query_capability':cap,'grant':grant,'export_grant':export_grant,'expires_at':expires,
                'filename':f'{sid}-{now:%Y%m%d-%H%M%S}.csv','content_type':'text/csv; charset=utf-8',
                'content_base64':base64.b64encode(data).decode(),'byte_size':len(data),'row_count':len(result['rows']),
                'sha256':hashlib.sha256(data).hexdigest(),'queried_at':result['queried_at'],
                'result_digest':result_digest(cap, result)}
            self.payloads.save(rid,payload)
            with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
                c.execute("UPDATE reports SET status='ready' WHERE id=?",(rid,))
            self.runtime.grants.audit(owner,'database.report.export','succeeded',{'source_id':sid,'report_id':rid,'row_count':payload['row_count'],'sql_sha256':result['sql_sha256']})
            return self._public(payload)
        except Exception:
            self.payloads.delete(rid)
            with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
                c.execute("UPDATE reports SET status='failed' WHERE id=?",(rid,))
            raise
        finally:
            if local_slot: slot.release()
            if global_slot: _SLOTS.release()

    def _load(self,owner,sid,rid):
        if not isinstance(rid,str) or not re.fullmatch('[0-9a-f]{32}',rid): raise DatabaseRejected('DATABASE_REPORT_DENIED')
        with sqlite_connection(self.path, timeout=30, row_factory=None) as c:
            row=c.execute('SELECT status,expires FROM reports WHERE id=? AND owner=? AND source=?',(rid,owner,sid)).fetchone()
        if not row or row[0]!='ready' or row[1]<=datetime.now(timezone.utc).isoformat(): raise DatabaseRejected('DATABASE_REPORT_UNAVAILABLE')
        try: value=self.payloads.load(rid)
        except (OSError,ValueError): raise DatabaseRejected('DATABASE_REPORT_UNAVAILABLE') from None
        if (value.get('report_id'), value.get('owner'), value.get('source_id')) != (rid, owner, sid):
            raise DatabaseRejected('DATABASE_REPORT_DENIED')
        if self.check_query is not None:
            self.check_query(value['query_capability'])
        grant,record=self.runtime.snapshot(owner,value['query_capability'],sid)
        export_grant,_=self.runtime.snapshot(owner,'database.report.export',sid)
        if grant!=value['grant'] or export_grant!=value['export_grant'] or record['revision']!=value['source_revision']:
            raise DatabaseRejected('DATABASE_AUTHORIZATION_CHANGED')
        if min(row[1], value['expires_at']) <= datetime.now(timezone.utc).isoformat():
            raise DatabaseRejected('DATABASE_REPORT_UNAVAILABLE')
        return value

    def _public(self,value):
        return {**{k:value[k] for k in ('report_id','source_id','filename','expires_at','byte_size','row_count','sha256','queried_at')},
                'reportExpiresAt':value['expires_at'],'download_capability':'database.report.download','authentication_required':True,'note':'报告留存期限见 reportExpiresAt；下载入口期限见 downloadExpiresAt。入口过期而报告仍留存时，以原 report_id 调用 database.report.download 续取，无需重新查询。'}

    def compare(self, owner, sid, rid, expected_digest):
        """Compare a retained export to the original read without issuing a download."""
        with report_lease(self._lease_path(rid), blocking=True):
            saved = self._load(owner, sid, rid).get('result_digest')
            return saved == expected_digest if saved else None

    def download(self,owner,sid,args):
        if not isinstance(args,dict) or set(args)!={'report_id'}: raise DatabaseRejected('INVALID_DATABASE_ARGUMENTS')
        rid=args['report_id']
        if not isinstance(rid,str) or not re.fullmatch('[0-9a-f]{32}',rid): raise DatabaseRejected('DATABASE_REPORT_DENIED')
        with report_lease(self._lease_path(rid),blocking=True):
            return self._download(owner,sid,args)

    def _download(self,owner,sid,args):
        value=self._renew_download(owner,sid,args['report_id'])
        # Existing host delivery contract consumes this file and hides base64 from the model.
        return {**self._public(value),'download_expires_at':value['download_expires_at'],'downloadExpiresAt':value['download_expires_at'],'schemaVersion':'agentbridge.protected_csv_delivery.v1',
                'file':{k:value[k] for k in ('filename','content_type','content_base64')}}

    def _renew_download(self,owner,sid,rid):
        value=self._load(owner,sid,rid)
        value['download_expires_at']=min(value['expires_at'],(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat())
        self.payloads.save(value['report_id'],value)
        self.runtime.grants.audit(owner,'database.report.download','succeeded',{'source_id':sid,'report_id':value['report_id']})
        return value

    def _web_metadata(self,value):
        expires=value.get('download_expires_at')
        ready=isinstance(expires,str) and expires>datetime.now(timezone.utc).isoformat()
        return {'report_id':value['report_id'],'source_id':value['source_id'],
                'filename':value['filename'],'byte_size':value['byte_size'],
                'report_expires_at':value['expires_at'],'download_expires_at':expires,
                'state':'ready' if ready else 'expired','can_reissue':True,
                'download_url':f"/api/database/reports/{value['source_id']}/{value['report_id']}/download" if ready else None}

    def describe(self,owner,sid,rid):
        """Current authenticated retention/entry state; never renew or expose CSV bytes."""
        if not isinstance(rid,str) or not re.fullmatch('[0-9a-f]{32}',rid):
            raise DatabaseRejected('DATABASE_REPORT_DENIED')
        with report_lease(self._lease_path(rid),blocking=True):
            return self._web_metadata(self._load(owner,sid,rid))

    def renew_web_download(self,owner,sid,rid):
        """Renew only the owned, retained report's entry without rerunning its query."""
        if not isinstance(rid,str) or not re.fullmatch('[0-9a-f]{32}',rid):
            raise DatabaseRejected('DATABASE_REPORT_DENIED')
        with report_lease(self._lease_path(rid),blocking=True):
            return self._web_metadata(self._renew_download(owner,sid,rid))

    def web_download(self,owner,sid,rid):
        value=self._load(owner,sid,rid)
        if value.get('download_expires_at','')<=datetime.now(timezone.utc).isoformat():
            raise DatabaseRejected('DATABASE_DOWNLOAD_EXPIRED')
        return {'body':base64.b64decode(value['content_base64']), 'filename':value['filename'],'content_type':value['content_type']}
