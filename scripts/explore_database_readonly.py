"""Read-only source inventory for generic and taihua_logs sources.

Run as the existing central service identity. Never fetches raw text samples
or business content; emits structural metadata and a human-reviewable
semantic_catalog_draft JSON.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from psycopg import sql

from agentbridge.database.sources import Sources, check_role, connect

_TIME_TYPES = frozenset({
    'date',
    'timestamp without time zone',
    'timestamp with time zone',
    'timestamp',
    'timestamptz',
})


def _relation_parts(relation: str) -> tuple[str, str]:
    schema, table = relation.split('.', 1)
    return schema, table


def inventory_source(conn, config: dict) -> dict:
    """Inspect allowed_relations inside a REPEATABLE READ READ ONLY transaction."""
    allowed = list(config.get('allowed_relations') or [])
    columns = conn.execute(
        """SELECT c.table_schema, c.table_name, c.column_name, c.data_type, c.is_nullable,
                  d.description AS column_comment
           FROM information_schema.columns c
           LEFT JOIN pg_catalog.pg_namespace n ON n.nspname = c.table_schema
           LEFT JOIN pg_catalog.pg_class cl ON cl.relnamespace = n.oid AND cl.relname = c.table_name
           LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = cl.oid AND a.attname = c.column_name AND NOT a.attisdropped
           LEFT JOIN pg_catalog.pg_description d ON d.objoid = cl.oid AND d.objsubid = a.attnum
           WHERE (c.table_schema || '.' || c.table_name) = ANY(%s)
           ORDER BY c.table_schema, c.table_name, c.ordinal_position""",
        (allowed,),
    ).fetchall()

    inventory: dict[str, dict] = {}
    semantic_relations: dict[str, dict] = {}
    by_relation: dict[str, list[dict]] = {}
    for col in columns:
        rel = f"{col['table_schema']}.{col['table_name']}"
        by_relation.setdefault(rel, []).append(col)

    for rel in sorted(by_relation):
        cols = by_relation[rel]
        schema, table = _relation_parts(rel)
        ident = sql.Identifier(schema, table)
        row_count = conn.execute(sql.SQL('SELECT count(*) AS n FROM {}').format(ident)).fetchone()['n']

        null_exprs = [
            sql.SQL('count(*) FILTER (WHERE {} IS NULL) AS {}').format(
                sql.Identifier(c['column_name']),
                sql.Identifier(f"null_{idx}"),
            )
            for idx, c in enumerate(cols)
        ]
        null_counts = conn.execute(sql.SQL('SELECT {} FROM {}').format(sql.SQL(', ').join(null_exprs), ident)).fetchone() if cols else {}

        pk_candidates = []
        id_quality = None
        for c in cols:
            cname = c['column_name']
            if cname == 'id' or cname.endswith('_id'):
                pk_candidates.append(cname)
        if any(c['column_name'] == 'id' for c in cols):
            id_quality = conn.execute(
                sql.SQL('SELECT count(*) - count(DISTINCT id) AS duplicate_or_null_ids FROM {}').format(ident)
            ).fetchone()

        time_ranges: dict[str, dict] = {}
        time_cols = [c['column_name'] for c in cols if str(c['data_type']).lower() in _TIME_TYPES]
        for tcol in time_cols:
            tid = sql.Identifier(tcol)
            tr = conn.execute(
                sql.SQL('SELECT min({}) AS min_value, max({}) AS max_value FROM {}').format(tid, tid, ident)
            ).fetchone()
            time_ranges[tcol] = {'min': tr['min_value'], 'max': tr['max_value']}

        col_drafts = []
        for idx, c in enumerate(cols):
            n_null = null_counts.get(f'null_{idx}', 0) if isinstance(null_counts, dict) else 0
            null_rate = round(n_null / row_count, 4) if row_count else None
            col_drafts.append({
                'name': c['column_name'],
                'type': c['data_type'],
                'nullable': c['is_nullable'],
                'comment': c.get('column_comment'),
                'null_rate': null_rate,
            })

        entry = {'columns': cols, 'count': row_count, 'time_ranges': time_ranges}
        if id_quality is not None:
            entry['id_quality'] = id_quality
        inventory[rel] = entry
        semantic_relations[rel] = {
            'description': None,
            'primary_key_candidates': pk_candidates,
            'time_columns': time_cols,
            'row_count': row_count,
            'columns': col_drafts,
        }

    result: dict = {
        'source_id': config['source_id'],
        'template_pack': config['template_pack'],
        'inventory': inventory,
        'semantic_catalog_draft': {
            'relations': semantic_relations,
            'caveats': list(config.get('semantic_notes') or [
                '以下字段释义与主键候选由元数据自动盘点生成，需人工审核后方可作为正式口径。',
                '盘点未读取业务正文样本；空值率与时间范围仅反映当前采集时刻。',
            ]),
        },
    }

    if config['template_pack'] == 'taihua_logs':
        relations = conn.execute(
            """SELECT
              (SELECT count(*) FROM analysis.work_logs l LEFT JOIN analysis.users u ON u.id=l.user_id WHERE u.id IS NULL) AS orphan_log_users,
              (SELECT count(*) FROM analysis.work_logs l LEFT JOIN analysis.projects p ON p.id=l.project_id WHERE l.project_id IS NOT NULL AND p.id IS NULL) AS orphan_log_projects,
              (SELECT count(*) FROM analysis.users u LEFT JOIN analysis.departments d ON d.id=u.dept_id WHERE u.dept_id IS NOT NULL AND d.id IS NULL) AS orphan_user_departments,
              (SELECT count(*) FROM analysis.work_log_comments c LEFT JOIN analysis.work_logs l ON l.id=c.work_log_id WHERE l.id IS NULL) AS orphan_comment_logs,
              (SELECT count(*) FROM analysis.work_log_comments c LEFT JOIN analysis.users u ON u.id=c.user_id WHERE u.id IS NULL) AS orphan_comment_users"""
        ).fetchone()
        quality = conn.execute(
            """SELECT count(*) FILTER(WHERE hours=0) AS zero_hours,
              count(*) FILTER(WHERE hours>24) AS over_24_hours,
              count(*) FILTER(WHERE content IS NULL OR btrim(content)='') AS empty_content,
              max(length(content)) AS max_content_length,
              count(*) FILTER(WHERE log_date IS NULL) AS null_dates,
              count(*) FILTER(WHERE user_id IS NULL) AS null_users
              FROM analysis.work_logs"""
        ).fetchone()
        daily_quality = conn.execute(
            """SELECT count(*) FILTER(WHERE n>1) AS multiple_log_person_days,
              count(*) FILTER(WHERE h>24) AS over_24_hour_person_days FROM
              (SELECT user_id,log_date,count(*) n,sum(hours) h FROM analysis.work_logs GROUP BY user_id,log_date) q"""
        ).fetchone()
        types = conn.execute(
            'SELECT type_code,count(*) AS logs,sum(hours) AS hours FROM analysis.work_logs GROUP BY type_code ORDER BY type_code'
        ).fetchall()
        years = conn.execute(
            'SELECT extract(year FROM log_date) AS year,count(*) AS logs FROM analysis.work_logs GROUP BY 1 ORDER BY 1'
        ).fetchall()
        duplicates = conn.execute(
            """SELECT
              (SELECT count(*) FROM (SELECT fullname FROM analysis.users GROUP BY fullname HAVING count(*)>1) q) AS duplicate_fullnames,
              (SELECT count(*) FROM (SELECT username FROM analysis.users GROUP BY username HAVING count(*)>1) q) AS duplicate_usernames,
              (SELECT count(*) FROM (SELECT name FROM analysis.projects GROUP BY name HAVING count(*)>1) q) AS duplicate_project_names"""
        ).fetchone()
        result.update(
            relations=relations,
            quality=quality,
            daily_quality=daily_quality,
            types=types,
            years=years,
            name_quality=duplicates,
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description='Read-only database inventory and semantic catalog draft generator.')
    parser.add_argument('--home', required=True, type=Path)
    parser.add_argument('--source-id', required=True)
    parser.add_argument('--output', type=Path, default=None)
    args = parser.parse_args()

    sources = Sources(args.home)
    record = sources.get(args.source_id)
    if record['state'] != 'enabled':
        raise ValueError('This inventory requires an enabled data source')
    config = record['active']
    with connect(sources, config) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        check_role(conn)
        payload = inventory_source(conn, config)
        conn.rollback()

    rendered = json.dumps(payload, ensure_ascii=False, default=str, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + '\n', encoding='utf-8')
    else:
        print(rendered)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
