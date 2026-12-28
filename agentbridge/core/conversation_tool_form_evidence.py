"""Check that the user's evidence identifies each *role*, independently of proposal order.

Only explicitly mapped values can prefill a live field. Unsupported mappings
remain local suggestions. An empty form is still valid if the user requested
one without supplying the optional fields.
"""
import re
from collections import defaultdict

# Labels express field roles, not a grammar for choosing a business action.
_LABELS = {
    "origin": "出发地|起点|始发地", "destination": "目的地|终点|到达地",
    "subject": "主题|会议名称|标题", "purpose": "用途|使用事由",
    "project": "项目名称|项目|项目名", "content": "正文|内容|工作内容",
    "remark": "备注", "location": "地点|位置|补签地点",
    "repeal_comment": "撤回原因|撤回意见|原因", "cancellation_reason": "取消原因|原因",
    "reason": "事由|原因", "explanation": "事由说明|说明",
}
_ROUTE = re.compile(
    r"从\s*(?P<origin>[^，,。；;！？\n]{1,64}?)\s*(?:出发)?\s*(?:前往|去往|到达|飞往|去|到|至|往)"
    r"\s*(?P<destination>[^，,。；;！？\n]{1,64}?)(?=\s*(?:[，,。；;！？\n]|出差|乘坐|坐|$))")
_QUOTED = re.compile(r"""```.*?```|`[^`]*`|“[^”]*”|‘[^’]*’|「[^」]*」|《[^》]*》|"[^"]*"|'[^']*'""", re.S)
_BIND = r"(?:\s*(?:是|为|[:：=])\s*|[ \t]+)"
_SUPERVISOR = re.compile(
    r"(?:^|[，,。；;！!\n])\s*(?:我|本人)?\s*"
    r"(?:(?P<prefix>没有|无|有)\s*(?:直接|直属)(?:上级|领导|主管)"
    r"|(?:是否有)?(?:直接|直属)(?:上级|领导|主管)\s*(?:为|是|[:：=])?\s*"
    r"(?P<option>是|否|有|没有|无|true|false))\s*(?=$|[，,。；;！!\n])", re.I)


def supervisor_values(prompt):
    # A third-party reference in the reason or a question about a manager
    # cannot answer the owner's boolean field. Preserve explicit False.
    for match in _SUPERVISOR.finditer(prompt):
        yield (match["prefix"] or match["option"]).lower() in ("有", "是", "true")


class UnverifiedFields(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__("unverified_fields")


def check(prompt, data, schema, *, original):
    """Validate an independently labelled field, route argument, or typed option.

    Never make omitted ordinary fields appear verified by dropping them from
    the call. Return field names only, not private inputs or guessed corrections.
    """
    expected = defaultdict(list)
    issues = {}
    if "has_direct_supervisor" in schema:
        expected["has_direct_supervisor"].extend(supervisor_values(prompt))
        if "has_direct_supervisor" in data and type(data["has_direct_supervisor"]) is not bool:
            issues["has_direct_supervisor"] = "invalid_type"
    if "origin" in schema:
        for match in _ROUTE.finditer(prompt):
            for field, value in match.groupdict().items():
                expected[field].append(value.strip())
    for field, labels in _LABELS.items():
        if field not in schema:
            continue
        label = "(?:" + labels + ")" + _BIND
        for match in re.finditer(label + r"([^，,；;。！？\n]+)", prompt):
            expected[field].append(match[1].strip())
        # Only an explicit outer label can bind a quoted literal as a
        # value. Never interpret instructions or field names inside it.
        for literal in _QUOTED.finditer(original):
            if (not literal[0].startswith("`")
                    and re.search(label + "$", original[max(0, literal.start() - 64):literal.start()])):
                expected[field].append(literal[0][1:-1])
    for field, rule in schema.items():
        if isinstance(rule, dict) and "enum" in rule:
            expected[field].extend(v for v in rule["enum"] if v in prompt)
    if "hours" in schema:
        expected["hours"].extend(float(v) for v in re.findall(
            r"(?<![0-9.])([0-9]{1,2}(?:\.\d+)?)\s*(?:个)?小时", prompt))
    for field, values in expected.items():
        if not values:
            continue
        if len(set(values)) != 1:
            issues[field] = "conflict"
        elif field not in data:
            issues[field] = "missing"
        elif data[field] != values[0]:
            issues[field] = "conflict"
    for field, value in data.items():
        if field == "hours":
            if not expected.get(field) or value < 0.5 or value % 0.5:
                issues[field] = "unbound"
        elif field not in ("start_time", "end_time") and not expected.get(field):
            # In ordinary scheduling the name may be the noun itself,
            # without a label, e.g. a literal meeting name ending in 会.
            if field != "subject" or not value.endswith(("会", "会议")) or prompt.count(value) != 1:
                issues[field] = "unbound"
    if issues:
        raise UnverifiedFields(issues)
