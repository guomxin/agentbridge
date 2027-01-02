"""Reconstruct the 8869aa8a discovery receipt for already sealed watch cards.

Only these exact changes in presentation and optional read fields are known.
The live source, grants, route, tools, watch target and all other fields must
still match. Never use this projection to start a turn or dispatch a call.
"""
from copy import deepcopy

from . import conversation_tool_catalog as catalog
from . import conversation_tool_watches as watches

# Current and previous descriptions. A later edit does not match this transition.
_HINTS = {
    "discover": (
        "查本轮授权函数。域内按空白分词，任一词命中即可。未加载的函数用 describe 加载。保持筛选条件，使用 nextOffset 翻页。",
        "遍历本轮授权函数，可按域或关键词筛选。先发现，再用 describe 加载所需函数。保持筛选条件，使用 nextOffset 翻页。",
    ),
    "agentbridge_server_profile": (
        "只回答有哪些业务域。不列具体能力，不校验单项权限，查询数据无需先调用。",
        "仅列授权业务域名称，无需在查询业务数据前调用。",
    ),
    "smartlight_asset_detail": (
        "只查控制柜、RTU 或灯杆本体详情。须有对应类型和编号，不可用其他资产的同名或同号替代。",
        "按资产类型和编号读取控制柜、RTU 或灯杆详情。",
    ),
    "agentbridge_business_watch_create": (
        "对 OA 历史行提议关注。默认每小时、7 天、所有变化、仅工作台，检查可能标为已读。要求设置时用 proposal，"
        "另有分析可在出卡后继续。仅比较设置才用 preview。提醒端点仅选 list 提供的 endpointRefs。",
        "对 OA 历史行提议关注。默认每小时、7 天、所有变化、仅工作台，检查可能标为已读。 可传 preview 仅比较，"
        "或传 proposal 交本人确认。"
        "Telegram 提醒须从本轮 list 的 endpointRefs 选择本人端点，空数组仅在工作台查看。",
    ),
    "agentbridge_skill_catalog": (
        "查看本人可用的业务助手和版本。可按有权来源筛选。"
        "按 id 和模式用 search_context(kind=method) 读取规范。",
        "查看本人可用的业务助手和版本。可按有权来源筛选。",
    ),
    "database_capabilities": (
        "查询库内数据时先用 {} 取有权来源和参数，再用 database_execute 查数据。目录没有业务数据。"
        "续页传 next_after_source_id 的值到 after_source_id。"
        "查看单项参数须同时传 source_id 和 capability，库名不能当作 id。"
        "独立数据库不提供当前账号到库内人员的本人映射。库权限、人员目录和业务系统登录状态均不能证明本人身份。"
        "若要查本人但没有明确的库内人员条件，直接说明缺口并请用户补充，不要为此反复查目录、尝试登录或改查其他系统。",
        "用空参数 {} 列出获准数据库，按 next_after_source_id 续页。"
        "已知 source_id 和 capability 可直接查看单项参数。勿用库名或空字符串作为 source_id。"
        "独立数据库不提供当前账号到库内人员的本人映射。库权限、人员目录和业务系统登录状态均不能证明本人身份。"
        "若要查本人但没有明确的库内人员条件，直接说明缺口并请用户补充，不要为此反复查目录、尝试登录或改查其他系统。",
    ),
    "oa_meeting_room_availability_list": (
        "查会议室容量、空闲、可见预订人和部门。起止时间 YYYY-MM-DD HH:MM，宽泛时段可先查并说明所用范围。"
        "仅查空闲用 only_available。别名匹配多个候选时请本人选择。",
        "查会议室容量、空闲和占用时段内可见的预订人及部门。指定起止时间 YYYY-MM-DD HH:MM，"
        "仅查空闲时用 only_available。别名匹配多个候选时请本人选择。",
    ),
    "oa_workflow_history_next": (
        "按原历史查询本轮最新 cursorRef 继续查询或取下一页。 仅查列表全程不进详情，其他模式可能标已读，"
        "无需额外确认。",
        "按原历史查询本轮最新 cursorRef 继续查询或取下一页。 直接读取，可能标为已读，无需额外确认。"
        "不提交或发送回执。",
    ),
    "oa_workflow_history_query": (
        "按日期查已发或已办，可按结果行提议关注。只需清单或禁止打开详情时用 list_only=true。"
        "默认会补查缺失节点。 仅查列表全程不进详情，其他模式可能标已读，无需额外确认。",
        "按受理时本地日期查已发或已办历史及状态。coverage 和 delivery 分别表示查询覆盖和交付进度。"
        " 直接读取，可能标为已读，无需额外确认。不提交或发送回执。",
    ),
    "smartlight_rtu_status_list": (
        "分页查 RTU 和设备编号。查全量仅传分页，不传关键词、工区、分组、型号或在线状态。",
        "按关键词、工区、分组、型号或在线状态分页查 RTU，获取设备编号。",
    ),
}


def _before_only_result(tools):
    """Only the optional single-directory declaration changed in this revision."""
    from .conversation_tool_display import DATABASE
    projected = deepcopy(tools)
    for tool in projected:
        if tool["name"] in (catalog.CATALOG, DATABASE):
            fields = tool["parameters"]["properties"]
            if fields.get("onlyResult") == dict(type="boolean", description="仅当本轮只要这一份目录，配合 list 立即终答。多份勿传。"):
                del fields["onlyResult"]
    return projected


def _before_columns(tools):
    projected = _before_only_result(tools)
    for tool in projected:
        if tool["name"] != "read_result":
            continue
        fields = tool["parameters"]["properties"]
        if fields.get("columns") == dict(
                type="array", items=dict(type="string", enum=["title", "sender", "date", "read",
                                                              "initiated_at", "processed_at", "workflow_state_text"]),
                minItems=1, maxItems=7, uniqueItems=True, description="OA 流程列，必含 title，自动编号") and (
                fields.get("groupBy") == dict(type="string", enum=["sender", "date", "read"])
                and fields.get("fullTitle") == dict(type="boolean")):
            for name in ("columns", "groupBy", "fullTitle"):
                del fields[name]
    return projected


def _single_list(tools):
    """Reconstruct only the exact pre-serial display options on existing read tools."""
    from .conversation_tool_display import DATABASE, LAYOUTS
    projected = _before_columns(tools)
    for tool in projected:
        fields = tool["parameters"]["properties"]
        expected = dict(type="string", enum=["data", "context", "list"])
        if tool["name"] == "oa_workflow_pending_list":
            expected["description"] = "固定表格，定制勿传"
        if tool["name"] in LAYOUTS and fields.get("display") == expected:
            fields["display"] = (dict(type="string", enum=["data", "list"], description="默认 data 可继续。仅用目录终答选 list。")
                                 if tool["name"] in {DATABASE, catalog.CATALOG, catalog.DETAIL} else
                                 dict(type="string", enum=["list"], description="固定表格，定制勿传"))
    return projected


def _previous(tools):
    projected = _single_list(tools)
    for tool in projected:
        name = tool["name"]
        if name in _HINTS:
            current, previous = _HINTS[name]
            if tool["description"] == current:
                tool["description"] = previous
        fields = tool["parameters"]["properties"]
        if name == "oa_workflow_history_query" and fields.get("list_only") == {
            "type": "boolean", "description": "只查列表，不打开详情补查节点，不能同时传 selection。",
        }:
            del fields["list_only"]
        if name in watches.KEYS:
            for key, description in (("preview", "只看设置效果，不出卡。"), ("proposal", "准备本人确认卡，默认设置传 {}。确认前不执行。")):
                if fields.get(key, {}).get("description") == description:
                    del fields[key]["description"]
        display = fields.get("display")
        if display in (dict(type="string", enum=["list"], description="固定表格，定制勿传"),
                       dict(type="string", enum=["data", "list"], description="默认 data 可继续。仅用目录终答选 list。")):
            fields["display"] = dict(type="string", enum=["list"], description="单清单固定表格终答，合答或定制请省略")
        positions = fields.get("positions", {})
        if positions.get("description") == "display=list 展示顺序，源行号从 1 起":
            positions["description"] = "与 display=list 一起使用，按所给顺序展示源结果行号，从 1 开始"
    return projected


def matches(service, subject, token, route, tools, revision, key):
    if key not in {watches.CREATE, watches.UPDATE} or not route.get("autonomy"):
        return False
    return any(revision == catalog.revision(service, subject, token, route, project(tools))
               for project in (_before_only_result, _before_columns, _single_list, _previous))
