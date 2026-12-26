"""Read-only CAP4 evidence for the R&D product initiation approval node."""
from __future__ import annotations

from datetime import date
import re


TEMPLATE_ID = "-5205660234856511701"
FORM_APP_ID = "-7797029173171305155"
FIELD_LABELS = {
    "field0003_id": "姓名",
    "field0004_id": "工号",
    "field0005_id": "部门",
    "field0006_id": "日期",
    "field0007_id": "产品名称",
    "field0008_id": "财务编号",
    "field0009_id": "立项类型",
    "field0010_id": "产品编号",
    "field0011_id": "产品类型",
    "field0012_id": "产品经理",
    "field0013_id": "相关业务部门",
    "field0014_id": "立项材料",
    "field0015_id": "审批信息",
}
# The two codes may not have been assigned yet. The first approver may
# have no prior opinions. The controls themselves must always be present.
_OPTIONAL_VALUES = {"field0008_id", "field0010_id", "field0015_id"}


def _validated_files(files) -> list[dict]:
    if not isinstance(files, list) or not 1 <= len(files) <= 40:
        raise ValueError("The product initiation materials are missing or incomplete.")
    result, seen = [], set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("The product initiation attachment is invalid.")
        file_id, name, size = item.get("id"), item.get("name"), item.get("size")
        if (
            not isinstance(file_id, str) or not re.fullmatch(r"-?[1-9][0-9]{0,19}", file_id)
            or file_id in seen or not isinstance(name, str) or not name.strip() or len(name) > 500
            or any(ord(c) < 32 for c in name)
            or not isinstance(size, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", size)
        ):
            raise ValueError("The product initiation attachment identity is incomplete or ambiguous.")
        seen.add(file_id)
        result.append({"id": file_id, "name": name, "size": size})
    return result


def product_initiation_business_snapshot(page) -> dict:
    frames = [frame for frame in page.frames
              if "/cap4/" in str(frame.url or "") and frame.locator("#field0007_id").count()]
    if len(frames) != 1:
        raise ValueError("The product initiation form is unavailable or ambiguous.")
    data = frames[0].evaluate(PRODUCT_INITIATION_SNAPSHOT_SCRIPT)
    if not isinstance(data, dict) or data.get("browse_only") is not True:
        raise ValueError("The product initiation form must be read-only at the approval node.")
    fields = data.get("fields")
    if not isinstance(fields, list) or len(fields) != len(FIELD_LABELS):
        raise ValueError("The product initiation form structure changed.")
    values = {}
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError("The product initiation field is invalid.")
        key, value = field.get("id"), field.get("value")
        if (
            not isinstance(key, str) or key not in FIELD_LABELS or key in values
            or field.get("label") != FIELD_LABELS[key] or field.get("record_id") != ""
            or not isinstance(value, str) or len(value) > 20000
            or (key not in _OPTIONAL_VALUES and not value.strip())
        ):
            raise ValueError("The product initiation fields are incomplete or ambiguous.")
        values[key] = value.strip()
    try:
        if date.fromisoformat(values["field0006_id"]).isoformat() != values["field0006_id"]:
            raise ValueError
    except ValueError:
        raise ValueError("The product initiation application date is invalid.") from None
    files = _validated_files(data.get("files"))
    if values["field0014_id"] != "\n".join(item["name"] for item in files):
        raise ValueError("The displayed product initiation materials do not match the attachments.")
    archive_label = data.get("archive_label")
    if not isinstance(archive_label, str) or len(archive_label) > 500 or (len(files) > 1 and not archive_label):
        raise ValueError("The product initiation attachment group is incomplete.")
    return {
        "business_fields_browse_only": True,
        "fields": [{"id": key, "value": values[key], "record_id": ""} for key in FIELD_LABELS],
        "files": files,
        "archive_label": archive_label,
    }


def product_initiation_summary_fields(snapshot: dict) -> list[dict[str, str]]:
    return [
        {"label": "申请日期" if field["id"] == "field0006_id" else FIELD_LABELS[field["id"]],
         "value": field["value"]}
        for field in snapshot["fields"]
    ]


PRODUCT_INITIATION_SNAPSHOT_SCRIPT = r"""
() => {
  const elements = Array.from(document.querySelectorAll('[id^="field"][id$="_id"]'));
  const files = [];
  let archiveLabel = '';
  let browseOnly = elements.length > 0;
  const fields = elements.map(element => {
    const section = element.querySelector(':scope > section');
    const data = section?.__vue__?.$props?.data;
    const wrapper = section?.querySelector('.field-content-wrapper');
    const browse = wrapper?.querySelector('[class*="__browse"]');
    if (element.querySelectorAll(':scope > section').length !== 1
        || !browse || data?.auth !== 'browse' || !section.classList.contains('is-none')
        || section.classList.contains('is-must') || element.querySelector(
          'input:not([type=hidden]),textarea,select,[contenteditable]:not([contenteditable=false]),.field-content'
        )) {
      browseOnly = false;
    }
    let value = browse?.innerText.trim() || '';
    if (element.id === 'field0014_id') {
      // The generic workflow parser only sees "批量下载". Bind each visible
      // file to the matching CAP4 descriptor, never a download URL.
      const items = Array.isArray(data?.value) ? data.value : [];
      const rows = Array.from(wrapper?.querySelectorAll('.cap4-attach__browse .cap4-attach__att') || []);
      const links = wrapper?.querySelectorAll('a.cap4-attach-downall') || [];
      const ids = links[0]?.pathname.split('/').pop().split(',');
      archiveLabel = (links[0]?.title || links[0]?.innerText || '').trim();
      if (items.length !== rows.length || links.length > 1 || (items.length > 1 && !ids)
          || (ids && ids.length !== items.length)) browseOnly = false;
      items.forEach((item, i) => {
        if (!rows[i]?.innerText.includes(item?.name) || (ids && ids[i] !== item?.fileUrl)) {
          browseOnly = false;
        }
        files.push({id: item?.fileUrl, name: item?.name, size: item?.size});
      });
      value = files.map(file => file.name).join('\n');
    }
    return {id: element.id, label: data?.display, value,
            record_id: element.closest('tr[data-record-id]')?.getAttribute('data-record-id') || ''};
  });
  return {browse_only: browseOnly, fields, files, archive_label: archiveLabel};
}
"""
