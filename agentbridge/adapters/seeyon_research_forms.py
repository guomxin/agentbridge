"""Read-only CAP4 contracts for R&D project initiation and configuration libraries."""
from __future__ import annotations

from datetime import date
from hashlib import sha256
import re

from agentbridge.adapters.seeyon_product_initiation import validate_cap4_files


RESEARCH_PROJECT_FIELDS = {
    "field0022_id": ("申请人", "people-new"),
    "field0024_id": ("工号", "text"),
    "field0023_id": ("部门", "field-choose"),
    "field0025_id": ("填写日期", "date"),
    "field0001_id": ("研发项目名称", "text"),
    "field0004_id": ("研发立项类型", "radio"),
    "field0073_id": ("研发项目类型", "radio"),
    "field0002_id": ("研发项目编号", "text"),
    "field0006_id": ("研发项目经理", "people-new"),
    "field0074_id": ("预估研发项目工时", "number"),
    "field0043_id": ("研发项目立项时间", "date"),
    "field0075_id": ("研发项目开始时间", "date"),
    "field0026_id": ("研发项目计划完成时间", "date"),
    "field0094_id": ("需求计划完成时间", "date"),
    "field0095_id": ("设计计划完成时间", "date"),
    "field0096_id": ("开发计划完成时间", "date"),
    "field0097_id": ("测试计划完成时间", "date"),
    "field0011_id": ("研发项目任务", "textarea"),
    "field0089_id": ("研发项目计划", "attach"),
    "field0093_id": ("是否归档到资本化", "select"),
    "field0076_id": ("是否新建配置库", "radio"),
    "field0077_id": ("配置库地址", "text"),
    "field0083_id": ("销售合同编号", "text"),
    "field0084_id": ("销售合同名称", "text"),
    "field0085_id": ("销售合同相关业务部门", "field-choose"),
    "field0012_id": ("销售合同名称明细", "text"),
    "field0013_id": ("销售相关业务部门明细", "field-choose"),
    "field0090_id": ("产品编号", "text"),
    "field0091_id": ("产品名称", "text"),
    "field0092_id": ("产品版本号", "text"),
    "field0082_id": ("相关业务部门", "field-choose"),
    "field0038_id": ("产品经理", "people-new"),
    "field0035_id": ("架构师", "people-new"),
    "field0036_id": ("QA", "people-new"),
    "field0010_id": ("测试经理", "people-new"),
    "field0040_id": ("其他必要人员", "people-new"),
    "field0041_id": ("审批意见", "flow"),
}

CONFIG_LIBRARY_FIELDS = {
    "field0001_id": ("申请人", "people-new"),
    "field0002_id": ("工号", "text"),
    "field0003_id": ("所属部门", "field-choose"),
    "field0004_id": ("申请时间", "date"),
    "field0005_id": ("配置库类型", "select"),
    "field0006_id": ("配置管理员", "people-new"),
    "field0007_id": ("配置库地址", "text"),
    "field0008_id": ("研发项目名称", "text"),
    "field0009_id": ("研发项目编号", "text"),
    "field0010_id": ("研发项目经理", "people-new"),
    "field0011_id": ("测试负责人", "people-new"),
    "field0012_id": ("QA人员", "people-new"),
    "field0013_id": ("产品名称", "text"),
    "field0014_id": ("产品编号", "text"),
    "field0015_id": ("产品库属性", "radio"),
    "field0016_id": ("产品类型", "select"),
    "field0017_id": ("产品经理", "people-new"),
    "field0018_id": ("开发组长", "people-new"),
    "field0019_id": ("开发组员", "people-new"),
    "field0020_id": ("负责子系统名称", "text"),
    "field0021_id": ("审批意见", "flow"),
}

FORMS = {"research_project": RESEARCH_PROJECT_FIELDS, "config_library": CONFIG_LIBRARY_FIELDS}
ROWS = {
    "research_project": ("field0012_id", "field0013_id"),
    "config_library": ("field0018_id", "field0019_id", "field0020_id"),
}
_REQUIRED = {
    "research_project": {"申请人", "工号", "部门", "填写日期", "研发项目名称", "研发项目编号", "研发项目经理",
                         "研发项目立项时间", "研发项目开始时间", "研发项目计划完成时间", "研发项目任务",
                         "产品编号", "产品名称", "产品经理", "相关业务部门"},
    "config_library": {"申请人", "工号", "所属部门", "申请时间", "产品名称", "产品编号", "产品经理", "产品类型"},
}
# A different branch can expose additional required fields or editable controls.
_CHOICES = {
    "research_project": {"研发立项类型": {"产品类"}, "研发项目类型": {"瀑布型", "看版型", "Scrum型"},
                         "是否新建配置库": {"是", "否"}, "是否归档到资本化": {"是", "否"}},
    "config_library": {"配置库类型": {"产品配置库"}, "产品库属性": {"新建", "复用"}},
}


def research_snapshot(page, profile: str) -> dict:
    frames = [f for f in page.frames if "/cap4/" in str(f.url or "") and f.locator("#field0001_id").count()]
    if len(frames) != 1:
        raise ValueError("Expected one R&D form.")
    data = frames[0].evaluate(RESEARCH_SNAPSHOT_SCRIPT)
    if not isinstance(data, dict) or data.get("browse_only") is not True:
        raise ValueError("The R&D form is editable or incomplete.")
    schema, columns = FORMS[profile], ROWS[profile]
    fields = data.get("fields")
    if not isinstance(fields, list) or not 0 < len(fields) <= 1000:
        raise ValueError("Invalid R&D fields.")
    master, rows, frozen = {}, {}, []
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError("Invalid R&D field.")
        key, record, value = field.get("id"), field.get("record_id"), field.get("value")
        if (not isinstance(key, str) or key not in schema or not isinstance(value, str) or len(value) > 20000
                or (field.get("label"), field.get("kind")) != schema[key]):
            raise ValueError("The R&D field contract has changed.")
        label, kind = schema[key]
        value = value.strip()
        if key in columns:
            if not isinstance(record, str) or not re.fullmatch(r"-?[1-9][0-9]{0,19}", record):
                raise ValueError("Unidentified R&D detail row.")
            group = rows.setdefault(record, {})
        else:
            if record != "":
                raise ValueError("Unexpected R&D detail row.")
            group = master
        if label in group:
            raise ValueError("Duplicate R&D field.")
        group[label] = value
        if kind == "date" and value:
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except ValueError:
                raise ValueError("Invalid R&D date.") from None
        entry = {"id": key, "record_id": record, "value": value}
        if kind in {"people-new", "field-choose", "radio", "select"}:
            # Equal display names must not conceal a change of person, department or option.
            ref = field.get("reference")
            if not isinstance(ref, str) or len(ref) > 20000 or bool(ref.strip()) != bool(value):
                raise ValueError("Incomplete R&D reference.")
            entry["reference_digest"] = sha256(ref.encode()).hexdigest()
        frozen.append(entry)
    if (len(master) != len(schema) - len(columns) or not rows
            or any(len(row) != len(columns) for row in rows.values())
            or not all(master.get(label) for label in _REQUIRED[profile])
            or any(master.get(label) not in options for label, options in _CHOICES[profile].items())):
        raise ValueError("Missing R&D fields or unsupported form branch.")
    if profile == "config_library":
        if any(not all(row.values()) for row in rows.values()):
            raise ValueError("Incomplete configuration library development group.")
    else:
        hours = master["预估研发项目工时"]
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", hours) or not hours.strip("0."):
            raise ValueError("Invalid R&D project hours.")
        if master["是否新建配置库"] == "否" and not master["配置库地址"]:
            raise ValueError("Missing existing configuration library.")
    files = [] if data.get("files") == [] else validate_cap4_files(data.get("files"))
    archive = data.get("archive_label")
    if (not isinstance(archive, str) or len(archive) > 500 or (len(files) > 1 and not archive)
            or (not files and archive) or (files and profile != "research_project")
            or master.get("研发项目计划", "") != "\n".join(f["name"] for f in files)):
        raise ValueError("Inconsistent R&D attachments.")
    return {"business_fields_browse_only": True, "fields": frozen, "files": files, "archive_label": archive}


def summary_fields(profile, snapshot):
    return [{"label": FORMS[profile][f["id"]][0], "value": f["value"]}
            for f in snapshot["fields"] if not f["record_id"]]


RESEARCH_SNAPSHOT_SCRIPT = r"""
() => {
  let browseOnly = true, archive = '';
  const files = [];
  const fields = Array.from(document.querySelectorAll('[id^="field"][id$="_id"]'), el => {
    const section = el.querySelector(':scope > section');
    const data = section?.__vue__?.$props?.data;
    const wrapper = section?.querySelector('.field-content-wrapper');
    const browse = wrapper?.querySelector('[class*="__browse"]');
    const kind = [...(section?.classList || [])].find(x => x.startsWith('cap4-'))?.slice(5);
    if (!browse || !browse.classList.contains('cap4-' + kind?.replace('-new','') + '__browse')
        || data?.auth !== 'browse' || el.querySelectorAll(':scope > section').length !== 1
        || !section.classList.contains('is-none') || section.classList.contains('is-must')
        || el.querySelector('input:not([type=hidden]),select,[contenteditable]:not([contenteditable=false]),.field-content'))
      browseOnly = false;
    let value = browse?.innerText.trim() || '';
    // CAP4 measures the browse-only project description in a hidden text mirror.
    const mirrors = el.querySelectorAll('textarea');
    if (mirrors.length && (kind !== 'textarea' || mirrors.length !== 1 || mirrors[0].tabIndex !== -1
        || getComputedStyle(mirrors[0]).visibility !== 'hidden' || getComputedStyle(mirrors[0]).opacity !== '0'
        || mirrors[0].value.trim() !== value)) browseOnly = false;
    if (kind === 'radio') {
      const selected = browse?.querySelectorAll('.cap4-radio-xuanzhong, .cap-icon-danxuan-xuanzhong');
      value = selected?.length === 1
        ? selected[0].closest('.cap4-radio__item')?.querySelector('.cap4-radio__text')?.innerText.trim() : '';
      if (!value) browseOnly = false;
    }
    if (kind === 'attach') {
      const items = data?.value;
      const rows = browse?.querySelectorAll('.cap4-attach__att');
      const links = wrapper?.querySelectorAll('a.cap4-attach-downall');
      const ids = links?.[0]?.pathname.split('/').pop().split(',');
      archive = (links?.[0]?.title || links?.[0]?.innerText || '').trim();
      if (!Array.isArray(items) || items.length !== rows?.length || links.length > 1
          || (items.length > 1 && !ids) || (ids && ids.length !== items.length) || (!items.length && value))
        browseOnly = false;
      else items.forEach((file, i) => {
        if (!rows[i].innerText.includes(file?.name) || (ids && ids[i] !== file?.fileUrl)) browseOnly = false;
        files.push({id: file?.fileUrl, name: file?.name, size: file?.size});
      });
      value = files.map(file => file.name).join('\n');
    }
    return {id: el.id, label: data?.display, kind, value,
      reference: ['people-new','field-choose','radio','select'].includes(kind) ? data?.value : undefined,
      record_id: el.closest('tr[data-record-id]')?.getAttribute('data-record-id') ?? ''};
  });
  return {browse_only: browseOnly, fields, files, archive_label: archive};
}
"""
