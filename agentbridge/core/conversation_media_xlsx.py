"""Isolated OOXML reader for visible text columns and exact device identifiers.

No filesystem extraction, link resolution, formula evaluation, rendering or
generic text output. This module is loaded directly by the document worker.
"""

import hashlib
import io
import re
import struct
import xml.etree.ElementTree as ET
import zipfile

MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
VERSION = "local-xlsx/1"
MAX_BYTES = 256 * 1024
SIGNATURE = b"PK\x03\x04"
MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/"
TYPES = "{" + PACKAGE + "content-types}"
RELS = "{" + PACKAGE + "relationships}"
SHEET = "xl/worksheets/sheet1.xml"
STRINGS = "xl/sharedStrings.xml"
BOOK = "xl/workbook.xml"
MANIFEST = "[Content_Types].xml"
ROOT_REL = "_rels/.rels"
BOOK_REL = "xl/_rels/workbook.xml.rels"
PREFIX = "application/vnd.openxmlformats-"
# Entry -> manifest content type, package relationship type and XML root.
PARTS = {
    BOOK: ("officedocument.spreadsheetml.sheet.main", OFFICE + "/officeDocument", MAIN + "workbook"),
    SHEET: ("officedocument.spreadsheetml.worksheet", OFFICE + "/worksheet", MAIN + "worksheet"),
    STRINGS: ("officedocument.spreadsheetml.sharedStrings", OFFICE + "/sharedStrings", MAIN + "sst"),
    "xl/styles.xml": ("officedocument.spreadsheetml.styles", OFFICE + "/styles", MAIN + "styleSheet"),
    "xl/theme/theme1.xml": ("officedocument.theme", OFFICE + "/theme",
                            "{http://schemas.openxmlformats.org/drawingml/2006/main}theme"),
    "docProps/app.xml": ("officedocument.extended-properties", OFFICE + "/extended-properties",
                         "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}Properties"),
    "docProps/core.xml": ("package.core-properties", PACKAGE + "relationships/metadata/core-properties",
                          "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}coreProperties"),
}
MAX_SHEETS = 8
MAX_ROWS = 200
MAX_TEXT_BYTES = 64 * 1024
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_NUM_RE = re.compile(r"^-?(?:[0-9]+(?:\.[0-9]+)?|[0-9]*\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
SHEETS = {f"xl/worksheets/sheet{i}.xml" for i in range(1, MAX_SHEETS + 1)}
PARTS.update(dict.fromkeys(SHEETS, PARTS[SHEET]))
REQUIRED = {MANIFEST, ROOT_REL, BOOK_REL, BOOK, SHEET}


def _require(valid):
    if not valid:
        raise ValueError("unsupported workbook")


def _xml(data):
    text = data.decode("utf-8-sig")
    _require("<!" not in text and "\0" not in text)
    if text.startswith("<?xml "):
        decl, end, text = text.partition("?>")
        _require(end and re.fullmatch(r"""<\?xml\s+version=["']1\.0["'](?:\s+encoding=["']utf-8["'])?"""
                                      r"""(?:\s+standalone=["'](?:yes|no)["'])?\s*""", decl, re.I))
    _require("<?" not in text)
    root = ET.fromstring(text)
    stack = [(root, 1)]
    count = 0
    while stack:
        element, depth = stack.pop()
        count += 1
        _require(depth <= 24 and count <= 15000 and len(element.attrib) <= 40)
        tag = element.tag.rsplit("}", 1)[-1].lower()
        _require(tag not in {"f", "formula", "formula1", "formula2", "hyperlink", "hyperlinks", "oleobjects",
                             "externalreferences", "externalreference", "externalbook", "externaldata", "extlst",
                             "blip", "controls", "webpublishitems", "definedname", "conditionalformatting"})
        _require(not any(key in {"TargetMode", "href", "macro"} or key.endswith(("}embed", "}link", "}href"))
                         for key in element.attrib))
        stack.extend((child, depth + 1) for child in element)
    return root


def _archive(raw):
    _require(22 <= len(raw) <= MAX_BYTES and raw.startswith(SIGNATURE))
    # Bound the directory before constructing ZipInfo objects. No ZIP64,
    # split archives, trailing data, ambiguous names, path aliases or extras.
    sig, disk, first, n, total, size, offset, comment = struct.unpack_from("<4s4H2LH", raw, len(raw) - 22)
    _require(sig == b"PK\x05\x06" and not (disk or first or comment) and n == total
             and len(REQUIRED) <= n <= len(PARTS) + 3 and offset + size == len(raw) - 22)
    parts = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        _require(len(entries) == n and sum(item.file_size for item in entries) <= 1024 * 1024)
        for item in entries:
            name = item.filename
            _require(name in REQUIRED | PARTS.keys() and name not in parts and name == item.orig_filename
                     and not item.extra and not item.comment and not item.flag_bits & ~0x800
                     and (item.external_attr >> 16) & 0o170000 in (0, 0o100000)
                     and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                     and 0 < item.file_size <= min(512 * 1024, item.compress_size * 100))
            with archive.open(item) as source:
                data = source.read(512 * 1024 + 1)
            _require(len(data) == item.file_size)
            parts[name] = _xml(data)
    _require(REQUIRED <= parts.keys())
    return parts


def _package(parts):
    manifest = parts[MANIFEST]
    defaults = {"xml": "application/xml", "rels": PREFIX + "package.relationships+xml"}
    expected = {"/" + path: PREFIX + PARTS[path][0] + "+xml" for path in PARTS if path in parts}
    _require(manifest.tag == TYPES + "Types")
    for part in manifest:
        _require(len(part) == 0 and len(part.attrib) == 2)
        if part.tag == TYPES + "Default":
            _require(defaults.pop(part.attrib["Extension"]) == part.attrib["ContentType"])
        else:
            _require(part.tag == TYPES + "Override" and
                     expected.pop(part.attrib["PartName"]) == part.attrib["ContentType"])
    _require(not defaults and not expected)
    seen = set()
    sheet_ids = {}
    for name in (ROOT_REL, BOOK_REL):
        relationships = parts[name]
        _require(relationships.tag == RELS + "Relationships")
        ids = set()
        for link in relationships:
            _require(link.tag == RELS + "Relationship" and set(link.attrib) == {"Id", "Type", "Target"}
                     and len(link) == 0)
            target = link.attrib["Target"]
            path = target[1:] if target.startswith("/") else ("xl/" if name == BOOK_REL else "") + target
            key = link.attrib["Id"]
            _require(path in PARTS and path in parts and path not in seen and key and key not in ids
                     and (name == ROOT_REL) == (path == BOOK or path.startswith("docProps/"))
                     and link.attrib["Type"] == PARTS[path][1] and parts[path].tag == PARTS[path][2])
            seen.add(path)
            ids.add(key)
            if path in SHEETS:
                sheet_ids[key] = path
    _require(seen == PARTS.keys() & parts.keys())
    book = parts[BOOK]
    # Some writers emit an empty protection marker even for an unprotected workbook.
    protection = book.findall(MAIN + "workbookProtection")
    _require(len(protection) <= 1 and all(not (p.attrib or len(p) or p.text) for p in protection))
    _require(all(child.tag in {MAIN + tag for tag in ("fileVersion", "workbookPr", "workbookProtection",
                                                       "bookViews", "sheets", "definedNames", "calcPr")} for child in book))
    sheets, = book.findall(MAIN + "sheets")
    _require(1 <= len(sheets) == len(sheet_ids) <= MAX_SHEETS and list(book.iter(MAIN + "sheet")) == list(sheets))
    order = []
    names, numbers = set(), set()
    for sheet in sheets:
        name, number = sheet.attrib["name"].casefold(), int(sheet.attrib["sheetId"])
        _require(sheet.tag == MAIN + "sheet" and len(sheet) == 0 and sheet.get("state", "visible") == "visible"
                 and name and number > 0 and name not in names and number not in numbers)
        names.add(name)
        numbers.add(number)
        order.append(sheet_ids.pop(sheet.attrib["{" + OFFICE + "}id"]))
    return order


def _text(container):
    node, = container
    _require(node.tag == MAIN + "t" and len(node) == 0 and set(node.attrib) <= {_XML_SPACE} and node.text)
    return node.text


def _rows(sheet, strings):
    _require(all(node.tag in {MAIN + tag for tag in ("sheetPr", "dimension", "sheetViews", "sheetFormatPr",
                                                      "cols", "sheetData", "pageMargins")} for node in sheet))
    _require(not any(node.get("zeroHeight", "0") not in ("0", "false")
                     or node.get("hidden", "0") not in ("0", "false") for node in sheet.iter()))
    rows, = sheet.findall(MAIN + "sheetData")
    _require(1 <= len(rows) <= MAX_ROWS + 1 and list(sheet.iter(MAIN + "row")) == list(rows)
             and len(list(sheet.iter(MAIN + "c"))) == sum(map(len, rows)))
    entries = []
    last = 0
    for row in rows:
        n = int(row.attrib["r"])
        _require(row.tag == MAIN + "row" and last < n <= 99999 and 1 <= len(row) <= 26
                 and set(row.attrib) <= {"r", "spans", "ht", "customHeight", "s", "customFormat"})
        last = n
        cells = {}
        for cell in row:
            ref = cell.attrib["r"]
            style = cell.get("s")
            _require(cell.tag == MAIN + "c" and re.fullmatch(r"[A-Z]" + str(n), ref)
                     and ref[0] not in cells and (style is None or re.fullmatch(r"[0-9]{1,5}", style))
                     and set(cell.attrib) <= {"r", "s", "t"})
            if len(cell) == 0:
                continue
            data, = cell
            ctype = cell.get("t")
            if ctype == "s":
                _require(data.tag == MAIN + "v" and len(data) == 0 and data.text is not None
                         and re.fullmatch("[0-9]{1,5}", data.text))
                value = strings[int(data.text)]
            elif ctype == "inlineStr":
                _require(data.tag == MAIN + "is")
                value = _text(data)
            elif ctype in (None, "n"):
                _require(data.tag == MAIN + "v" and len(data) == 0 and data.text is not None
                         and _NUM_RE.fullmatch(data.text.strip()))
                value = data.text.strip()
            elif ctype == "b":
                _require(data.tag == MAIN + "v" and len(data) == 0 and data.text in ("0", "1"))
                value = "TRUE" if data.text == "1" else "FALSE"
            else:
                raise ValueError("unsupported cell type")
            _require(0 < len(value) <= 256 and not re.search(r"[\x00-\x1f\x7f]", value))
            cells[ref[0]] = value
        if cells:
            entries.append((n, cells))
    _require(bool(entries))
    return entries


_IDENTIFIER = re.compile(r"(?:设备|终端|RTU)[ _-]{0,3}(?:编号|编码|代码|ID|CODE)", re.I | re.ASCII)
_STATUS = re.compile(r"(?:设备|巡检|检查|运行|处理|检测)?(?:结果|状态|情况|结论)|是否异常|异常类型|异常现象")


def _field(table, number):
    (head_row, headers), *rows = table
    # Retain the original horizontal, single-field workbook layout.
    if not rows and set(headers) == {"A", "B"}:
        rows, headers = [(head_row, {"B": headers["B"]})], {"A": headers["A"]}
        col = "B"
    else:
        col = None
    key, = [k for k, v in headers.items() if _IDENTIFIER.fullmatch(v)]
    _require(rows and len(set(headers.values())) == len(headers))
    selected = {k: v for k, v in headers.items() if _STATUS.fullmatch(v)}
    entries = []
    for row, data in rows:
        _require(col or data.keys() <= headers.keys())
        value = data[col or key]
        _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", value) and re.search("[0-9]", value))
        fields = [dict(cell=k + str(row), label=label, value=data[k])
                  for k, label in selected.items() if k in data]
        entries.append(dict(sheet=number, row=row, labelCell=key + str(head_row), label=headers[key],
                            cell=(col or key) + str(row), code=value, fields=fields))
    return entries


def process(raw, page, operation):
    _require(operation in ("inspect", "lookup", "inventory", "structure", "sheet"))
    parts = _archive(raw)
    order = _package(parts)
    _require(1 <= page <= len(order))
    strings = []
    if STRINGS in parts:
        for item in parts[STRINGS]:
            _require(item.tag == MAIN + "si")
            strings.append(_text(item))
    tables = []
    size = 0
    for path in order:
        table = _rows(parts[path], strings)
        # The expanded cell values, including repetitions of a shared string,
        # are charged once per occurrence along with tab and row separators.
        size += sum(len(v.encode("utf-8")) + 1 for _, cells in table for v in cells.values())
        _require(size <= MAX_TEXT_BYTES)
        tables.append(table)
    _require(sum(len(t) - 1 for t in tables) <= MAX_ROWS)
    if operation in ("structure", "sheet"):
        if operation == "structure":
            return {"pages": len(order)}
        return dict(pages=len(order), method="xlsx", sheet=page, rows=tables[page - 1])
    tables = [_field(table, i) for i, table in enumerate(tables, 1)]
    _require(sum(map(len, tables)) <= MAX_ROWS)
    if operation == "inspect":
        return {"pages": len(order)}
    source = dict(pages=len(order), method="xlsx", parser=VERSION, sourceSha256=hashlib.sha256(raw).hexdigest())
    if operation == "lookup" and len(tables) == len(tables[0]) == 1:
        entry = tables[0][0]
        if entry["labelCell"] == "A1" and entry["cell"] in ("A2", "B1") and not entry["fields"]:
            return dict(source, coverage="single-sheet-field", sheet=1, labelCell="A1", cell=entry["cell"],
                        text=entry["label"] + ": " + entry["code"])
    selected = tables[page - 1] if operation == "lookup" else [r for table in tables for r in table]
    return dict(source, coverage="device-fields", entries=selected)
