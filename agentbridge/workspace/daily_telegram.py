"""Verified rows and numbered selections on the originating private Telegram route."""
from agentbridge.core.chat_mirror import public_mirror_text
from agentbridge.core.native_telegram_card_state import private_origin
from agentbridge.core.endpoint_instances import endpoint_instances
from .telegram_pilot_links import mirror_binding, mirror_pair_proof
from .daily_work_intent import request
from .stores import WorkspaceConflictError


def _short(text, limit):
    clean = " ".join(text.split())
    return clean if len(clean) <= limit else clean[:limit - 1] + "…"


def _reply(text):
    if len(text.encode("utf-16-le")) > 6000 or not public_mirror_text(text, maximum=3000):
        text = "汇总过长或包含无法在私聊显示的内容，请在工作台查看。"
    return {"state": "daily_work", "text": text}


def _page(report, page):
    code = report["snapshot"]
    rows = []
    for section in report["sections"]:
        for item in section["items"]:
            ref = item["ref"]
            select = item["selectable"]
            title = _short(item["title"], 100)
            detail = _short(item["detail"], 120)
            source = _short(item["source"], 165)
            reason = _short(item["reason"], 70)
            rows.append((ref if select else None, f"{ref} · {section['label']}{'（可选）' if select else ''}\n{title}\n{detail}\n{source} · {reason}"))
    pages = [""]
    examples = [None]
    for choice, entry in rows:
        if len((pages[-1] + entry).encode("utf-16-le")) > 3800:
            pages.append("")
            examples.append(None)
        examples[-1] = examples[-1] or choice
        pages[-1] += entry + "\n\n"
    if not 1 <= page <= len(pages):
        return "没有这一页，请核对原工作汇总中的页码。"
    first = examples[page - 1]
    sources = " · ".join(s["label"] + (f" {s['count']} 条" if s["status"] == "complete" else " 未查全")
                         for s in report["sources"])
    counts = report["counts"]
    prefix = [f"{report['date']} 工作汇总 · {page}/{len(pages)} 页", sources,
              f"已关联 {counts['linked']} · 待确认 {counts['candidate']} · 建议补充 {counts['suggested']} · 排除 {counts['excluded']}"]
    if report.get("pending"):
        prefix.append(report["pending"])
    footer = []
    if page < len(pages):
        footer.append(f"下一页请发送「工作汇总 {code} 第{page + 1}页」。")
    if report["status"] != "complete":
        footer.append("来源未查全，仅供参考，暂不能生成草稿。")
    elif first:
        footer.append(f"未匹配不代表漏填。确认需补充后可发「日志草稿 {code} {first}」，多个编号用逗号分隔。汇总有效期 10 分钟。")
    elif any(examples):
        footer.append("请在标有可选的页面选择事项。")
    else:
        footer.append("没有可选的补充事项。")
    return "\n".join(prefix) + "\n\n" + pages[page - 1] + "\n".join(footer)


def telegram_daily_work(service, *, text, identity, host, host_instance, registration, endpoint_key, pairing_protocol=None):
    command = request(text)
    if not command or registration["acceptedLevel"] != "L3":
        raise ValueError("请使用当前私聊的工作汇总命令。")
    subject = identity["user_subject"]

    def verify():
        endpoint, grant = private_origin(service, subject=subject, token=identity["token_id"],
            registration=registration, host_instance=host_instance, host=host,
            endpoint_key=endpoint_key, pairing_protocol=pairing_protocol)
        proof = None
        if host in {"nanobot", "pi"}:
            with service.tasks._connect() as db:
                db.execute("BEGIN")
                binding = mirror_binding(db, subject, host_instance, endpoint_instances(db, subject))
                if binding and binding["bot"] == endpoint["account_id"] and binding["host_type"] == host:
                    proof = mirror_pair_proof(db, subject, binding, endpoint["external_subject"])
                if not proof:
                    raise PermissionError("需要核实当前私聊授权。")
        return {"user_subject": subject, "host_type": host, "instance_id": host_instance, "pair": proof,
                "endpoint_id": endpoint["endpoint_id"], "session_key": endpoint["conversation_ref"],
                "route": endpoint["_binding_hash"], "token_id": identity["token_id"], "trace_host": "telegram",
                "generation": tuple(grant) if grant else None}

    origin = verify()
    page = command.pop("page", 1)
    date = command.pop("date", None)
    try:
        result = service.daily_work.handle(service, None, verify, day=date, telegram=True, **command)
    except WorkspaceConflictError:
        return _reply("汇总已失效、正在处理或已有原任务，请核对原任务，必要时重新汇总。")
    except ValueError:
        return _reply("无法核实所选事项，请核对日期、可选编号或减少选择后重新预览。")
    if result.get("state") == "waiting" and command.get("prepare"):
        answer = result
    elif "draft" in result:
        example = "核对填写卡 " + result["snapshot"] + " " + ",".join(command["refs"])
        note = (f"如需打开待填写卡，另发「{example}」。" if result["canPrepare"] else result["prepareHint"])
        answer = _reply(f"{result['date']} 工作日志草稿 · 未保存、未提交\n\n{result['draft']}\n\n{note}")
    else:
        answer = _reply(_page(result, page))
    if verify() != origin:
        raise PermissionError("原私聊绑定已变化。")
    return answer
