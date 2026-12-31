"""Literal rows from one already selected page. No model, tools or new consent."""

import re
import unicodedata

from .chat_mirror import public_mirror_text


# A label is a literal search term, never a regular expression or an instruction.
LABEL = r"(?:(?:原文)?字段名?)?[“‘\"'「](?P<label>[\w-]{1,32})[”’\"'」](?:字段)?"
FIELD = r"(?P<field>金额|总额|合计|日期|时间|编号|单号|发票号码?|数量|单价|税率|税额|标题|名称)(?:字段)?"
TARGET = rf"(?P<numbers>数字|数值|号码|数字原文)|原文字段|原文|原始文字|字段|{LABEL}|{FIELD}"


def pattern(location):
    return re.compile(
        rf"(?:请|帮我|请帮我)?(?:准确|精确|精准|逐字|原样)?"
        rf"(?:核对|核验|查找|读取|查看|提取|读出|识别|抄录|列出|摘录)?(?:一下)?{location}"
        rf"(?:中|上|里)?(?:的)?(?:准确|精确|精准|逐字|原样)?(?:核对|提取|识别)?"
        rf"(?:{TARGET})(?:是什么|有哪些|是多少|写的是什么)?[?]?",
        re.IGNORECASE,
    )


# Screen the complete page before filtering individual rows. OCR can split a
# credential label and its value into separate regions or use full-width digits.
_PROTECTED = re.compile(
    r"验证码|确认码|校验码|配对码|动态口令|密码|密钥|一次性口令|"
    r"(?<![a-z])(?:otp|passcode|password|verification\s*code|pin(?:\s*code)?)(?![a-z])",
    re.IGNORECASE,
)


def screened_text(value, *, maximum=4000):
    plain = public_mirror_text(value, maximum=maximum)
    if not plain:
        return None
    normalized = unicodedata.normalize("NFKC", plain)
    if (
        not public_mirror_text(" ".join(normalized.split()), maximum=maximum)
        or _PROTECTED.search(normalized)
        or _PROTECTED.search("".join(normalized.split()))
        or any(unicodedata.category(c) in {"Cf", "Cs"} for c in normalized)
    ):
        return None
    return plain


# A high OCR score cannot resolve a possible letter in the middle of a number.
# Never silently turn an O into a 0 or strip a sign, unit or leading zero.
_CONFUSABLE = re.compile(r"(?<![a-zA-Z])[oOiIl|BSZ]+(?=\d)|(?<=\d)[oOiIl|BSZ]+(?![a-zA-Z])")
_NUMERIC_AFFIX = re.compile(
    r"[-−–—+±%‰¥￥$€£.,:/]|^(?:元|万元|亿元|万|亿|角|分|美元|人民币|RMB|USD|CNY)$",
    re.IGNORECASE,
)
_FIELD_PUNCT = ":：=|｜-−–—·/()（）[]【】「」『』\"'“”‘’.,、 \t"
MIN_CONFIDENCE = 0.95
MAX_LINES = 250


def _same_visual_line(a, b):
    if not (isinstance(a, list) and isinstance(b, list) and len(a) == 4 and len(b) == 4):
        return False
    ay1, ay2 = min(p[1] for p in a), max(p[1] for p in a)
    by1, by2 = min(p[1] for p in b), max(p[1] for p in b)
    overlap = min(ay2, by2) - max(ay1, by1)
    height = min(ay2 - ay1, by2 - by1)
    return height > 0 and overlap >= 0.4 * height


def _has_field_value(line, label):
    normalized = unicodedata.normalize("NFKC", line).replace(" ", "")
    residual = normalized.replace(label, "", 1).strip(_FIELD_PUNCT)
    return bool(residual)


def excerpt(plain, request, score, review=False, regions=None):
    label = request["label"] or request["field"]
    mode = "numbers" if request["numbers"] else "field" if label else "literal"
    # A risky region elsewhere on the page can hide a second matching field.
    evidence = {"selection": mode, "lines": [], "result": "review"}
    review_msg = "识别置信度不足、图像不清或字符容易混淆。请查看原页人工核对，未猜测或补写。"
    if score is not None and (
        review or score < MIN_CONFIDENCE or _CONFUSABLE.search(unicodedata.normalize("NFKC", plain))
    ):
        return review_msg, evidence
    raw_lines = plain.split("\n")
    has_regions = score is not None and isinstance(regions, list) and len(regions) == len(raw_lines)
    rows = []
    for number, line in enumerate(raw_lines, 1):
        if not line.strip() or (mode == "numbers" and not re.search(r"\d", line)):
            continue
        if label and label not in unicodedata.normalize("NFKC", line).replace(" ", ""):
            continue
        rows.append((number, line))

    if not rows:
        what = "含阿拉伯数字的行" if mode == "numbers" else "包含该字段名的行"
        evidence["result"] = "missing"
        return f"在提取的文字中未找到{what}，请查看原页核对。", evidence
    if len(rows) > MAX_LINES:
        return "命中行数过多，请指定字段名或查看原页。未截取部分结果。", evidence

    if mode == "numbers" and has_regions:
        for number, _ in rows:
            box = regions[number - 1].get("box")
            for idx, other in enumerate(raw_lines, 1):
                if idx == number or not other.strip():
                    continue
                if (_same_visual_line(box, regions[idx - 1].get("box"))
                        and _NUMERIC_AFFIX.search(unicodedata.normalize("NFKC", other).strip())):
                    return review_msg, evidence
    if mode == "field":
        for number, line in rows:
            if not _has_field_value(line, label):
                return review_msg, evidence
            if has_regions:
                box = regions[number - 1].get("box")
                if any(
                    idx != number and other.strip() and _same_visual_line(box, regions[idx - 1].get("box"))
                    for idx, other in enumerate(raw_lines, 1)
                ):
                    return review_msg, evidence

    evidence.update(lines=[number for number, _ in rows], result="found")
    kind = {"numbers": "含阿拉伯数字的行", "field": "包含字段名的行", "literal": "逐行文字"}[mode]
    source = "识别结果" if score is not None else "文字层"
    lines = "\n".join(f"第 {number} 行　{line}" for number, line in rows)
    note = "。同名字段出现多次，请逐行人工核对" if label and len(rows) > 1 else ""
    return f"{kind} · 行号按{source}顺序排列，仅供对照原页{note}\n\n{lines}", evidence
