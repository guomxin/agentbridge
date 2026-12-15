"""Verified, read-only annual-leave-quota form at the review approval node."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re

TEMPLATE_ID = "-1530883476682093790"
FORM_APP_ID = "3071393615741076473"
FIELD_LABELS = {
    "field0001_id": "姓名",
    "field0007_id": "年假总天数（天）",
    "field0008_id": "已休年假（天）",
    "field0009_id": "剩余年假（天）",
    "field0005_id": "剩余年休假处理方式",
    "field0006_id": "审批意见",
}
MASTER_FIELDS = tuple(FIELD_LABELS)
NUMBER_FIELDS = ("field0007_id", "field0008_id", "field0009_id")
OPTIONAL_FIELDS = {"field0006_id"}
ALLOWED_TREATMENT_OPTIONS = frozenset({
    "本年12月31日之前休完",
    "本年度剩余年休假顺延至次年3月31日休完",
})


def _days(value: str) -> Decimal:
    if not re.fullmatch(r"(?:0|[1-9]\d{0,5})(?:\.\d{1,2})?", value):
        raise ValueError("The annual-leave-quota days value is unavailable or invalid.")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("The annual-leave-quota days value is unavailable or invalid.") from exc


def annual_leave_quota_business_snapshot(page) -> dict:
    frames = [
        frame
        for frame in page.frames
        if "/cap4/" in str(frame.url or "") and frame.locator("#field0001_id").count() == 1
    ]
    if len(frames) != 1:
        raise ValueError("The annual-leave-quota CAP4 form is unavailable or ambiguous.")
    snapshot = frames[0].evaluate(ANNUAL_LEAVE_QUOTA_SNAPSHOT_SCRIPT)
    if not isinstance(snapshot, dict) or snapshot.get("browse_only") is not True:
        raise ValueError("Annual-leave-quota fields must be read-only at the review node.")
    fields = snapshot.get("fields")
    if not isinstance(fields, list) or len(fields) != len(FIELD_LABELS):
        raise ValueError("The annual-leave-quota field structure changed.")
    if any(not isinstance(field, dict) or not isinstance(field.get("id"), str) for field in fields):
        raise ValueError("The annual-leave-quota field structure changed.")
    if {field["id"] for field in fields} != set(FIELD_LABELS):
        raise ValueError("The annual-leave-quota field structure changed.")
    values: dict[str, str] = {}
    for field in fields:
        key, value, record = field["id"], field.get("value"), field.get("record_id")
        if (
            not isinstance(value, str)
            or len(value) > 10000
            or not isinstance(record, str)
            or record != ""
        ):
            raise ValueError("The annual-leave-quota field value or row identity is invalid.")
        if key in values or (key not in OPTIONAL_FIELDS and not value.strip()):
            raise ValueError("The annual-leave-quota fields are incomplete or ambiguous.")
        values[key] = value.strip()
    total = _days(values["field0007_id"])
    used = _days(values["field0008_id"])
    remaining = _days(values["field0009_id"])
    if total <= 0 or used < 0 or remaining < 0 or total - used != remaining:
        raise ValueError("The annual-leave-quota day totals are inconsistent.")
    if values["field0005_id"] not in ALLOWED_TREATMENT_OPTIONS:
        raise ValueError("The annual-leave-quota treatment option is missing, ambiguous, or unverified.")
    return {"business_fields_browse_only": True, "fields": deepcopy(fields)}


def annual_leave_quota_summary_fields(snapshot: dict) -> list[dict[str, str]]:
    by_id = {
        field["id"]: str(field.get("value") or "")
        for field in snapshot.get("fields") or []
        if isinstance(field, dict) and field.get("id") in FIELD_LABELS
    }
    return [
        {"label": FIELD_LABELS[field_id], "value": by_id.get(field_id, "")}
        for field_id in MASTER_FIELDS
    ]


ANNUAL_LEAVE_QUOTA_SNAPSHOT_SCRIPT = r"""
() => {
  const clean = value => String(value || '').replace(/\s+/g, ' ').trim();
  const elements = Array.from(document.querySelectorAll('[id^="field"][id$="_id"]'))
    .filter(el => el.closest('[id^="field"][id$="_id"]') === el);
  const editable = control => {
    const style = getComputedStyle(control);
    return !control.disabled && !control.readOnly && control.type !== 'hidden'
      && style.visibility !== 'hidden' && style.display !== 'none'
      && style.opacity !== '0' && control.getClientRects().length > 0;
  };
  const isReadOnlyElement = element => {
    const section = element.querySelector(':scope > section');
    if (!section || !section.classList.contains('is-none') || section.classList.contains('is-must')) {
      return false;
    }
    if (Array.from(element.querySelectorAll('input,textarea,select,[contenteditable="true"]')).some(editable)) {
      return false;
    }
    const wrapper = element.querySelector('.field-content-wrapper');
    if (!wrapper) {
      return false;
    }
    if (wrapper.querySelector('.field-content, .cap4-radio__cnt, .cap4-number__cnt, .cap4-people__cnt')) {
      return false;
    }
    if (!wrapper.querySelector('[class*="__browse"]')) {
      return false;
    }
    const vueData = section.__vue__?.$props?.data;
    if (vueData !== undefined && vueData !== null && vueData.auth !== 'browse') {
      return false;
    }
    if (section.classList.contains('cap4-radio')) {
      if (!wrapper.querySelector('.cap4-radio__browse') || wrapper.querySelector('.cap4-radio__cnt')) {
        return false;
      }
    }
    return true;
  };
  return {
    browse_only: elements.length > 0 && elements.every(isReadOnlyElement),
    fields: elements.map(element => {
      const section = element.querySelector(':scope > section');
      let value = clean(element.querySelector('.field-content-wrapper')?.innerText);
      if (section?.classList.contains('cap4-radio')) {
        const selected = Array.from(element.querySelectorAll('.cap4-radio__item')).filter(item =>
          item.querySelector('.cap4-radio-xuanzhong, .cap-icon-danxuan-xuanzhong'));
        value = selected.length === 0 ? '' : selected.length === 1
          ? clean(selected[0].querySelector('.cap4-radio__text')?.textContent) : '__ambiguous__';
      }
      return {
        id: element.id,
        value,
        record_id: String(element.closest('tr[data-record-id]')?.getAttribute('data-record-id') || ''),
      };
    }),
  };
}
"""
