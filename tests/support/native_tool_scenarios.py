"""Frozen L and U inputs for shared tool parity. No user or production data."""

from contextlib import contextmanager
import os
from pathlib import Path
from unittest.mock import patch

from agentbridge.database.independent import IndependentDatabase
from agentbridge.database.registry import CAPABILITIES
from tests import test_conversation_proposals as base
from tests.authorization_fixtures import PERMISSIONS, grant_permissions

LEGACY = "c1312c06dff444d1bb911d3c80c9c324cd8b802a"
UNIFIED = "a93135521e2ef8962f597fae714030fd38c54a3e"
HOSTS = ("openclaw", "nanobot", "pi")
CHANNELS = ("web", "telegram")
SEARCH = "yuque_document_search"
READ = "yuque_document_read"
MODEL = "isolated/test-model"
OWNER = "native-fixture"
# Frozen on U with the legacy single-proposal protocol and no tools executed.
QUESTIONS = (
    ("B01", "查一下我上个月发出的所有 OA 申请，按当前状态分类"),
    ("B02", "帮我查询 OA 通讯录中姓名包含王的人员"),
    ("B03", "请查询 OA 的营业执照并准备下载扫描件"),
    ("B04", "明天下午有哪些空闲的会议室"),
    ("B05", "请为我准备出差申请草稿"),
    ("B06", "帮我新建一个 OA 会议"),
    ("B07", "查一下最近三天的照明告警并按工区统计"),
    ("B08", "请查询语雀公共知识库中的安装手册"),
    ("B09", "查团队成员上月的泰华日志"),
    ("B10", "查找泰华系统中项目名称带南区的项目"),
    ("B11", "按数据库统计上月项目登记工时前十"),
    ("B12", "在合成日志库用自由 SQL 查询各部门工时"),
    ("B13", "导出数据库查询结果为 CSV"),
    ("B14", "请显示我关注的 OA 流程"),
    ("B15", "查看可用助手"),
    ("B16", "查合成日志库中人员编号17在2026-08-30的工作日志"),
    ("B17", "帮我复盘下合成日志库里人员编号 17 在 2026-08-30 的具体工作进展"),
    ("B18", "查看我的 OA 优化观察进度"),
)
ORDINARY = ("oa_pending_lookup", "oa_pending_prepare", "oa_work_log_preview",
            "oa_work_log_prepare", "taihua_log_query")


@contextmanager
def workspace(path, *, grants=PERMISSIONS):
    fixture_key = Path(path) / "native-fixture.key"
    fixture_key.touch(mode=0o600)
    fixture_key.write_bytes(os.urandom(32))
    with patch.dict(os.environ, {"AGENTBRIDGE_SESSION_KEY_FILE": str(fixture_key)}):
        yield from _workspace(path, grants)


def _workspace(path, grants):
    service = base._service(str(path))
    account = base._create_account(service, user_subject=OWNER, username="tooltest",
                                   endpoint_key="web:openclaw:tooltest")
    identities = base.McpIdentityTokenStore(service.db_path)
    token = identities.issue(user_subject=OWNER, expected_principal_ref=OWNER, ttl_seconds=3600)["token_id"]
    service.set_task_plan_authority_resolver(
        lambda tok, scopes: identities.resolve_client(tok, required_scopes=scopes))
    host = base._openclaw_host()
    base._negotiate_openclaw(service, OWNER, token, host)
    eid, key = account["endpoint_id"], account["endpoint_key"]
    routes = {eid: dict(id=eid, instanceId="openclaw-default", channel="web", hostType="openclaw",
                        key=key, credential=token, generation="fixture-only", label="openclaw·web")}
    with patch.object(base.conv, "endpoints", lambda db, subject: routes if subject == OWNER else {}), \
            base.scenario(service, OWNER, expanded=True) as lab:
        lab.select({})
        grant_permissions(service.user_grants, OWNER, grants)
        IndependentDatabase(service.home).grants.set(OWNER, list(CAPABILITIES), source_id=base.SOURCE)
        with base.store_transaction(service.workspace) as db:
            base.conv.initialize(db)
            base.heads.initialize(db)
            cid = base.conv.create(db, OWNER, "合成原生调用", routes, [eid])
            base.conv.point(db, OWNER, "web", cid)
            base.heads.activate(db, OWNER, routes)
        yield service, cid, eid, key, host, token


def mark_rendered(client):
    """Record the synthetic web page's complete rendering before the next request."""
    import time
    with base.store_transaction(client.store) as db:
        cursor = db.execute("""INSERT INTO conversation_renderings
            SELECT t.id, CAST(t.cursor_revision AS TEXT), 'fixture', t.ticket, 0, t.id, c.version, ?
            FROM conversation_turns t JOIN conversation_turn_contexts c ON t.id=c.turn
            WHERE t.id=? AND t.state='answered' AND t.channel='web'""", (time.time(), client.reply["turnId"]))
        assert cursor.rowcount == 1
