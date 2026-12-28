"""Compile explicit turn restrictions once, independently of tool discovery."""
import re

from . import conversation_tool_catalog as catalog, skill_turn

_EXCLUSION = re.compile(
    r"(?:请|本次|本轮|暂时|暂|这次|先)*(?:不要|不必|不准|禁止|无需|不用|别|勿|不)"
    r"(?:再|去|另行|重新|实际)?(?:查询?|检索|读取?|访问|使用|调用)(.+)", re.I)
_DETAIL = r"(?:详情|明细|正文|全文|详细信息)"
_DENY = (r"(?:请|本次|本轮|暂时|暂|这次|先)*(?:不要|不必|不准|禁止|无需|不用|别|勿|不)"
         r"(?:再|去|另行|重新|实际)?(?:查询?|检索|读取?|访问|打开|查看|看|点开)")
_NO_DETAIL = re.compile(rf"(?:{_DENY}(?:任何|具体|单项)?{_DETAIL}|{_DETAIL}{_DENY})")
_PREVIEW = re.compile(r"(?:只|仅)(?:需|要|做|作|给我|进行)?(?:本地)?(?:预检|预览|试填|核对字段)")
_NO_EXECUTE = re.compile(r"(?:不要|禁止|别|不|勿)(?:真的|实际|直接)?执行(?=$|[,。.;!?、])")
_REQUEST = re.compile(r"查|检索|读取|核对(?!字段)|查看|列出|统计")


def _limits(route, message):
    if not message or catalog.statement(message):
        return {}
    # Quoted titles are data. Never extract a new grant from a quotation.
    text = skill_turn._normalize(catalog.unquoted(message))
    preview = bool(route.get("trustedPrepare") and _PREVIEW.search(text) and _NO_EXECUTE.search(text))
    if preview:
        text = _NO_EXECUTE.sub("", text)
    if not (preview or skill_turn._NO_FETCH.search(text) or _NO_DETAIL.search(text)):
        return {}
    excluded, requests, restricted, content_clauses = set(), [], set(), []
    global_list = False
    for sentence in re.split(r"[。;!?\n]", text):
        local = set()
        for clause in re.split(r"[,、]", sentence):
            if _NO_DETAIL.fullmatch(clause):
                if local and not re.search(r"任何|一律|全部|都", clause):
                    restricted.update(local)
                    if "yuque" not in local:
                        continue
                else:
                    global_list = True
            elif ban := _EXCLUSION.fullmatch(clause):
                for term in re.split(r"和|及|与|或", ban[1]):
                    names = [k for k, pattern in catalog._SYSTEMS.items()
                             if re.fullmatch(pattern + r"(?:系统)?", term, re.I)]
                    if len(names) != 1:
                        return {}
                    excluded.update(names)
            elif skill_turn._NO_FETCH.search(clause):
                return {}
            elif not _PREVIEW.search(clause) and (_REQUEST.search(clause)
                    or requests and clause.startswith(("以及", "还有", "和", "及"))):
                names = {k for k, pattern in catalog.TOPICS.items()
                         if k in catalog._SYSTEMS and re.search(pattern, clause, re.I)}
                requests.append(names)
                local.update(names)
            content_clauses.append(clause)
    allowed = {k for names in requests if names.isdisjoint(excluded) for k in names}
    if preview or allowed and (excluded or restricted or global_list):
        return dict(sources=sorted(allowed), listings=sorted(allowed if global_list else restricted & allowed),
                    preview=preview, contentClauses=content_clauses)
    return {}


def compile_limits(route, message):
    if not route.get("autonomy") or not message:
        return {}
    from . import conversation_tool_links as links
    from .conversation_tool_oa import _hard_periods
    result = _limits(route, message)
    result["oaPeriods"] = sorted(set(_hard_periods(message)))
    text = "。".join(result.pop("contentClauses", [catalog.unquoted(message)]))
    result.update(transfers=[[sorted(d), sorted(f), c] for d, f, c in links._restrictions(text)],
                  content=links.permits_content(text))
    return result
