from __future__ import annotations

from datetime import datetime
from html import escape
from math import ceil
import secrets
from urllib.parse import parse_qs

from agentbridge.auth.card import AuthCardResponse, MAX_AUTH_BODY_BYTES
from agentbridge.auth.embedded import EMBEDDED_SAFE_AREA_CSS, render_embedded_web_app_bridge
from agentbridge.auth.theme import AUTH_BASE_CHROME_CSS, AUTH_THEME_TOKENS_CSS
from agentbridge.core.write_authorizations import (
    WriteAuthorizationAccessDenied,
    WriteAuthorizationNotFound,
    WriteAuthorizationStateError,
    WriteAuthorizationStore,
)


class TrustedActionApplication:
    def __init__(self, *, authorization_store: WriteAuthorizationStore) -> None:
        self.authorization_store = authorization_store

    def get_card(
        self,
        authorization_id: str,
        *,
        secure_cookie: bool,
        presentation_id: str | None = None,
    ) -> AuthCardResponse:
        try:
            authorization = self.authorization_store.get(authorization_id)
            if presentation_id is not None:
                self.authorization_store.get_presentation(
                    authorization_id,
                    presentation_id,
                )
        except WriteAuthorizationNotFound:
            return self._message_response(
                status=404,
                title="操作确认不存在",
                message="请从智能体重新生成操作计划。",
                tone="error",
            )
        state = authorization["state"]
        if state == "pending":
            csrf_token = self.authorization_store.issue_csrf(
                authorization_id,
                presentation_id=presentation_id,
            )
            nonce = secrets.token_urlsafe(18)
            body = _render_confirmation(
                authorization,
                csrf_token=csrf_token,
                nonce=nonce,
                presentation_id=presentation_id,
            )
            card_path = _card_path(authorization_id, presentation_id)
            cookie = (
                f"agentbridge_csrf={csrf_token}; Path={card_path}; "
                f"HttpOnly; SameSite=Strict; Max-Age={_ttl_seconds(authorization)}"
            )
            if secure_cookie:
                cookie += "; Secure"
            headers = _security_headers(nonce)
            headers["Set-Cookie"] = cookie
            return AuthCardResponse(200, headers, body.encode("utf-8"))
        if state == "approved":
            return self._message_response(
                status=200,
                title="操作已授权",
                message="计划已经授权。此页面可以关闭，智能体将检测状态并继续执行。",
                tone="success",
            )
        if state == "consumed":
            return self._message_response(
                status=200,
                title="授权已使用",
                message="这份一次性授权已经进入执行流程。",
                tone="success",
            )
        if state == "rejected":
            return self._message_response(
                status=200,
                title="操作已取消",
                message="中心服务不会执行这份操作计划。",
                tone="neutral",
            )
        return self._message_response(
            status=410,
            title="操作确认已失效",
            message="请返回智能体重新生成操作计划。",
            tone="error",
        )

    def submit_card(
        self,
        authorization_id: str,
        *,
        body: bytes,
        content_type: str,
        csrf_cookie: str,
        presentation_id: str | None = None,
    ) -> AuthCardResponse:
        if len(body) > MAX_AUTH_BODY_BYTES:
            return self._message_response(
                status=413,
                title="请求过大",
                message="操作确认已被拒绝。",
                tone="error",
            )
        if content_type.split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
            return self._message_response(
                status=415,
                title="请求格式不支持",
                message="操作确认已被拒绝。",
                tone="error",
            )

        payload = bytearray(body)
        fields: dict[str, list[str]] = {}
        try:
            try:
                fields = parse_qs(
                    payload.decode("utf-8"),
                    keep_blank_values=True,
                    max_num_fields=3,
                    strict_parsing=True,
                )
            except (UnicodeDecodeError, ValueError):
                return self._message_response(
                    status=400,
                    title="请求格式错误",
                    message="操作确认已被拒绝。",
                    tone="error",
                )
            if set(fields) != {"csrf_token", "decision"} or any(
                len(values) != 1 for values in fields.values()
            ):
                return self._message_response(
                    status=400,
                    title="确认字段不匹配",
                    message="请从智能体重新打开操作确认卡。",
                    tone="error",
                )
            decision = fields["decision"][0]
            if decision not in {"approve", "reject"}:
                return self._message_response(
                    status=400,
                    title="确认选项无效",
                    message="操作确认已被拒绝。",
                    tone="error",
                )
            try:
                if presentation_id is not None:
                    self.authorization_store.get_presentation(
                        authorization_id,
                        presentation_id,
                    )
                authorization = self.authorization_store.decide(
                    authorization_id,
                    decision=decision,
                    csrf_token=fields["csrf_token"][0],
                    csrf_cookie=csrf_cookie,
                    presentation_id=presentation_id,
                )
            except WriteAuthorizationNotFound:
                return self._message_response(
                    status=404,
                    title="操作确认不存在",
                    message="请从智能体重新生成操作计划。",
                    tone="error",
                )
            except WriteAuthorizationAccessDenied:
                return self._message_response(
                    status=403,
                    title="操作确认校验失败",
                    message="请从智能体重新打开操作确认卡。",
                    tone="error",
                )
            except WriteAuthorizationStateError:
                try:
                    current = self.authorization_store.get(authorization_id)
                except WriteAuthorizationNotFound:
                    current = None
                if current is not None and current["state"] in {
                    "approved",
                    "consumed",
                }:
                    return self._message_response(
                        status=200,
                        title="操作已在其他可信端确认",
                        message="中心服务已经接受首次有效确认，业务操作只会执行一次。",
                        tone="success",
                    )
                if current is not None and current["state"] == "rejected":
                    return self._message_response(
                        status=200,
                        title="操作已在其他可信端取消",
                        message="中心服务不会执行这份操作计划。",
                        tone="neutral",
                    )
                return self._message_response(
                    status=410,
                    title="操作确认已失效",
                    message="请返回智能体重新生成操作计划。",
                    tone="error",
                )
            if authorization["state"] == "approved":
                return self._message_response(
                    status=200,
                    title="操作已授权",
                    message="计划已经授权。此页面可以关闭，智能体将检测状态并继续执行。",
                    tone="success",
                )
            return self._message_response(
                status=200,
                title="操作已取消",
                message="中心服务不会执行这份操作计划。",
                tone="neutral",
            )
        finally:
            for index in range(len(payload)):
                payload[index] = 0
            fields.clear()

    @staticmethod
    def _message_response(
        *,
        status: int,
        title: str,
        message: str,
        tone: str,
    ) -> AuthCardResponse:
        nonce = secrets.token_urlsafe(18)
        body = _document(
            title=title,
            nonce=nonce,
            close_when_complete=tone in {"success", "neutral"},
            body=f"""
            <main class="shell">
              <section class="card status-card {escape(tone)}" aria-labelledby="status-title">
                <div class="status-mark" aria-hidden="true"></div>
                <p class="eyebrow">AGENTBRIDGE TRUSTED ACTION</p>
                <h1 id="status-title">{escape(title)}</h1>
                <p class="status-copy">{escape(message)}</p>
              </section>
            </main>
            """,
        )
        return AuthCardResponse(status, _security_headers(nonce), body.encode("utf-8"))


def _render_confirmation(
    authorization: dict,
    *,
    csrf_token: str,
    nonce: str,
    presentation_id: str | None,
) -> str:
    summary = authorization.get("summary") if isinstance(authorization.get("summary"), dict) else {}
    fields = summary.get("fields") if isinstance(summary.get("fields"), list) else []
    title = str(summary.get("title") or "确认执行计划")
    effect = str(summary.get("effect") or "按上方冻结计划执行")
    notice = str(
        summary.get("authorization_notice")
        or f"授权后，AgentBridge 将执行：{effect}。请确认操作内容和执行效果无误。"
    )
    authorize_label = str(summary.get("authorize_label") or "授权执行")
    alarm_actions = {
        "smartlight.alarm.work_area.submit": ("确认并提交工区", "提交范围", False),
        "smartlight.alarm.work_area.revoke": ("确认并撤回工区提交", "撤回范围", False),
        "smartlight.alarm.dispose": ("确认并标记已处置", "此操作不能由 AgentBridge 恢复", True),
    }
    alarm_action = alarm_actions.get(authorization.get("capability_name"))
    if alarm_action:
        authorize_label = alarm_action[0]
    notice_heading = alarm_action[1] if alarm_action else "确认执行后果"
    notice_class = " irreversible" if alarm_action and alarm_action[2] else ""
    rows = []
    for item in fields:
        if not isinstance(item, dict):
            continue
        label = escape(str(item.get("label") or "项目"))
        value = escape(str(item.get("value") or "未填写"))
        rows.append(f"<div><dt>{label}</dt><dd>{value}</dd></div>")
    return _document(
        title=f"确认{title}",
        nonce=nonce,
        body=f"""
        <main class="shell">
          <section class="card" aria-labelledby="card-title">
            <header class="card-header">
              <div class="brand-mark" aria-hidden="true"><span></span></div>
              <div>
                <p class="eyebrow">AGENTBRIDGE TRUSTED ACTION</p>
                <h1 id="card-title">{escape(title)}</h1>
              </div>
            </header>
            <dl class="detail-list">
              <div><dt>执行身份</dt><dd>{escape(str(summary.get('principal') or '当前用户'))}</dd></div>
              <div><dt>目标系统</dt><dd>{escape(str(summary.get('system') or '未标明'))}</dd></div>
              <div><dt>执行效果</dt><dd>{escape(effect)}</dd></div>
              {''.join(rows)}
            </dl>
            <p class="notice{notice_class}"><strong>{escape(notice_heading)}</strong><br>{escape(notice)}</p>
            <details class="plan-details"><summary>查看计划校验信息</summary><dl class="detail-list">
              <div><dt>计划指纹</dt><dd class="hash">{escape(str(authorization.get('plan_hash') or ''))}</dd></div>
            </dl></details>
            <form method="post" action="{escape(_card_path(authorization['authorization_id'], presentation_id))}" id="action-form">
              <input type="hidden" name="csrf_token" value="{escape(csrf_token)}">
              <div class="actions">
                <button type="submit" name="decision" value="reject" class="secondary">取消操作</button>
                <button type="submit" name="decision" value="approve" class="primary">{escape(authorize_label)}</button>
              </div>
            </form>
            <footer>可在任一可信端确认；中心服务只接受一次决定并只执行一次</footer>
          </section>
        </main>
        """,
    )


def _card_path(
    authorization_id: str,
    presentation_id: str | None,
) -> str:
    base = f"/authorize/{authorization_id}"
    if presentation_id is None:
        return base
    return f"{base}/present/{presentation_id}"


def _document(
    *,
    title: str,
    nonce: str,
    body: str,
    close_when_complete: bool = False,
) -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="light dark">
  <title>{escape(title)} · AgentBridge</title>
  <style nonce="{nonce}">
    {AUTH_THEME_TOKENS_CSS}
    {AUTH_BASE_CHROME_CSS}
    .card {{ width: 540px; }}
    .detail-list {{
      margin: 0;
      padding: 4px 16px;
      border: 1px solid var(--line);
      border-radius: 12px;
      background: var(--subtle-bg);
    }}
    .detail-list div {{ display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 12px; padding: 11px 0; }}
    .detail-list div + div {{ border-top: 1px solid var(--line); }}
    dt {{ color: var(--muted); font-size: 13px; }}
    dd {{ margin: 0; color: var(--ink-strong); font-size: 13px; line-height: 1.55; overflow-wrap: anywhere; }}
    .hash {{ color: var(--muted); font-family: var(--mono); font-size: 11px; }}
    .notice {{
      margin: 18px 0;
      padding: 13px 14px;
      border: 1px solid var(--warning-border);
      border-left: 4px solid var(--amber);
      border-radius: 10px;
      background: var(--warning-bg);
      color: var(--warning-ink);
      font-size: 13px;
      line-height: 1.6;
    }}
    .notice.irreversible {{
      border-color: var(--error-border);
      border-left-color: var(--red);
      background: var(--error-bg);
      color: var(--error-ink);
    }}
    .plan-details {{ font-size: 12px; color: var(--muted); margin: 16px 0 18px; }}
    .plan-details summary {{ cursor: pointer; font-weight: 600; color: var(--muted); padding: 4px 0; }}
    .plan-details .detail-list {{ margin-top: 8px; }}
    .actions {{ display: grid; grid-template-columns: 1fr 1.35fr; gap: 12px; }}
    button {{
      min-height: 46px;
      border-radius: 10px;
      padding: 9px 15px;
      font: inherit;
      font-size: 14px;
      font-weight: 650;
      cursor: pointer;
      transition: background .16s ease-out, border-color .16s ease-out, box-shadow .16s ease-out, transform .14s ease-out, color .16s ease-out;
    }}
    button.primary {{
      border: 1px solid var(--primary-btn-border);
      background: var(--primary-btn-bg);
      color: var(--button-ink);
      box-shadow: var(--primary-btn-shadow);
    }}
    button.primary:hover:not(:disabled) {{
      background: var(--primary-btn-hover-bg);
      box-shadow: var(--primary-btn-hover-shadow);
    }}
    button.secondary {{
      border: 1px solid var(--line-strong);
      background: var(--secondary-bg);
      color: var(--secondary-ink);
    }}
    button.secondary:hover:not(:disabled) {{
      background: var(--selected-bg);
      border-color: var(--selected-border);
      color: var(--selected-ink);
    }}
    button:active:not(:disabled) {{ transform: scale(.985); }}
    button:focus-visible {{ outline: 2px solid var(--focus-ring); outline-offset: 2px; }}
    button:disabled {{ cursor: wait; opacity: .62; box-shadow: none; }}
    @media (max-width: 560px) {{
      .shell {{ align-items: flex-start; padding: 20px 12px; }}
      .card {{ padding: 22px 18px; }}
      h1 {{ font-size: 20px; }}
      .detail-list div {{ grid-template-columns: 78px minmax(0, 1fr); }}
      .actions {{ grid-template-columns: 1fr; }}
    }}
    {EMBEDDED_SAFE_AREA_CSS}
  </style>
</head>
<body>{body}{render_embedded_web_app_bridge(nonce=nonce, close_when_complete=close_when_complete)}</body>
</html>"""


def _security_headers(nonce: str) -> dict[str, str]:
    return {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
        "Content-Security-Policy": (
            "default-src 'none'; "
            f"style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        ),
    }


def _ttl_seconds(authorization: dict) -> int:
    try:
        created = datetime.fromisoformat(authorization["created_at"])
        expires = datetime.fromisoformat(authorization["expires_at"])
        return max(1, min(1800, ceil((expires - created).total_seconds())))
    except (KeyError, TypeError, ValueError):
        return 600


def _format_expiry(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value).astimezone()
    except (TypeError, ValueError):
        return escape(str(value))
    return escape(parsed.strftime("%Y-%m-%d %H:%M"))
