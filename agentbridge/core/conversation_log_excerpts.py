"""Conservative, verbatim extracts shared by weekly answers and their citations."""

import re


CAUTION = "核对提示 · 存在更正或多项记录，需核对。"
_RISK = r"风险|阻塞|受阻|延期|异常|失败|隐患|超时|故障"
_NO_RISK = re.compile(rf"(?:暂无|没有|未发现|未见|未出现|无)(?:明显|新增|其他|重大|任何)?(?:{_RISK})")
_PENDING = re.compile(
    r"尚未|仍未|还未|还没|并未|未能|仍需|有待|等待|没能|不能|无法|不确定|可能|存疑|[？?]"
    r"|(?:没(?:有)?|未|不)(?:按|如期|完成|通过|验收|获批|确认|核实|解决|结案|办结|部署|上线|发布|交付|收到|处理|达标|成功|签字|批准)"
    r"|(?<![接招对善优看款期])待(?:定|办|审|批|核|复|验|签|测|处理|确认|开发|部署|上线|发布|回归|回复|反馈|整改|跟进|完成|解决|交付|补充)"
    r"|更正|勘误|有误|撤回|撤销|作废|驳回|取消|暂缓|回滚|需核对"
)
_FUTURE = re.compile(
    r"明天|明日|后天|下周|下星期|下个月|下月|下季度|明年|下一步|后续将|将于|即将|拟于|拟在|打算|预计|准备于"
    r"|(?<![按依照])计划(?!书|表|单|稿|已|的)|(?<!已)安排(?!表|已)"
)
_PROGRESS = re.compile(
    r"已|正在|进行中|完成|通过|签字|验收|上线|发布|交付|部署|归档|修复|解决|落地|接待|召开|联调|提交|跟进"
)


def category(line):
    """Never let a completion verb outweigh a pending action or future date."""
    text = _NO_RISK.sub("", line)
    if _PENDING.search(text):
        return "待核实与未完成项"
    if _FUTURE.search(text):
        return "计划与安排"
    if re.search(_RISK, text):
        return "问题与风险记录"
    if text != line or _PROGRESS.search(text):
        return "日志所述进展"
    return "待核实与未完成项"


_TICKET = re.compile(
    r"(?<![A-Za-z0-9_-])(?:[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+|[A-Za-z]+[0-9]+)(?![A-Za-z0-9_-])"
    r"|(?:工单(?:号|编号)?|单号|人员编号|员工编号|用户编号|#)\s*[:：]?\s*[0-9]+"
    r"|(?:另一(?:个|张|条)?|另外的?|其他|其它|别的|其余)(?:工单|单|事项|项目|人员)"
)
_REVISION = re.compile(r"^(?:更正|修正|勘误|纠正|撤回|澄清|补充更正|刚才|上句|上述|上条|上一条|原结论)")
_NEGATION = re.compile(
    r"^(?:实际|其实|但|并未|尚未|仍未|还没"
    r"|未(?!来)|没有|该工单|该事项|验收未|测试未|审批未)"
)
# A correction without its own selector is only attributable if it is adjacent
# and contains nothing except a backward reference and/or a short status.
# In particular, do not attach free text after a “更正” heading to a ticket.
_BACKREF = (
    r"(?:刚才|刚刚|此前|上句|上条|上一条|上述|原)?的?(?:结论|说法|信息|消息|结果|状态|记录|描述|内容)?"
    r"(?:有误|错误|不准确|不正确|写错了?|作废)"
)
_STATUS = re.compile(
    r"(?:更正|修正|勘误|纠正|撤回|澄清|补充更正)?"
    rf"(?:{_BACKREF})?"
    r"(?:但|该工单|该项|此项|该事项)?(?:实际(?:情况)?|其实|目前)?(?:为|是)?"
    r"(?:验收|测试|审批)?(?:尚未|仍未|还未|还没|并未|并没有|没有|未能|未|不|已|已经|仍在|正在|待)?"
    r"(?:正式|成功|按期)?"
    r"(?:完成|通过验收|验收通过|通过|验收|签字|上线|发布|交付|部署|处理|办结|修复|回归|解决|回滚|取消|撤销|关闭|审批|测试)"
    r"(?:成功|失败|中|了)?"
    rf"|(?:更正|修正|勘误|纠正)?{_BACKREF}"
)


def _foreign(part, target, word):
    other = target.sub(" ", part)
    return _TICKET.search(other) or (word.isdecimal() and re.search(r"[0-9]+", other))


def _isolated(part, target, word):
    """Reject shared predicates, for example “A、B 均已办结”."""
    for clause in re.split(r"[，,]", part):
        if target.search(clause) and not _foreign(clause, target, word):
            status = target.sub("", clause)
            if _PENDING.search(status) or _PROGRESS.search(status) or _FUTURE.search(status):
                yield clause.strip()


def lines(scope, body):
    """Keep the same row and literal selector, even for follow-up reads."""
    word = scope.get("keyword")
    if word:
        pattern = re.escape(word)
        ticket = scope["ticket"] or _TICKET.fullmatch(word)
        target = re.compile(rf"(?<![A-Za-z0-9_-]){pattern}(?![A-Za-z0-9_-])" if ticket else pattern)
    result = []
    ambiguous = False
    for paragraph in re.split(r"\n[ \t\r]*\n", body):
        adjacent = False
        for part in re.split(r"[\r\n]+|(?<=[。；;！？!?])", paragraph):
            part = part.strip()
            if not part:
                continue
            hit = not word or target.search(part)
            mixed = word and hit and _foreign(part, target, word)
            # Bind a short correction to its assertion before grouping by
            # status, so the assertion never appears as standalone progress.
            revision = _REVISION.match(part)
            if adjacent and not mixed and (revision or word and _NEGATION.match(part)):
                if (word and hit) or _STATUS.fullmatch(re.sub(r"[\s，,：:。！!]", "", part)):
                    result[-1] += "\n" + part
                    continue
                if word:
                    ambiguous = True
            elif word and revision and not hit and result and not _TICKET.search(part):
                # A gap or an intervening item breaks attribution. Do not
                # publish the other paragraph or silently ignore the caveat.
                ambiguous = True
            adjacent = False
            if not hit:
                continue
            if mixed:
                ambiguous = True
                result.extend(_isolated(part, target, word))
                continue
            result.append(part)
            adjacent = True
    if ambiguous:
        result.append(CAUTION)
    return result
