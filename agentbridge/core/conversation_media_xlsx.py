"""Isolated OOXML reader for one explicit label and one text identifier.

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
        _require(depth <= 24 and count <= 2500 and len(element.attrib) <= 40)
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
        _require(len(entries) == n and sum(item.file_size for item in entries) <= 512 * 1024)
        for item in entries:
            name = item.filename
            _require(name in REQUIRED | PARTS.keys() and name not in parts and name == item.orig_filename
                     and not item.extra and not item.comment and not item.flag_bits & ~0x800
                     and (item.external_attr >> 16) & 0o170000 in (0, 0o100000)
                     and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                     and 0 < item.file_size <= min(128 * 1024, item.compress_size * 100))
            with archive.open(item) as source:
                data = source.read(128 * 1024 + 1)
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
    sheet_id = None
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
            if path == SHEET:
                sheet_id = key
    _require(seen == PARTS.keys() & parts.keys())
    book = parts[BOOK]
    # Some writers emit an empty protection marker even for an unprotected workbook.
    protection = book.findall(MAIN + "workbookProtection")
    _require(len(protection) <= 1 and all(not (p.attrib or len(p) or p.text) for p in protection))
    _require(all(child.tag in {MAIN + tag for tag in ("fileVersion", "workbookPr", "workbookProtection",
                                                       "bookViews", "sheets", "definedNames", "calcPr")} for child in book))
    sheets, = book.findall(MAIN + "sheets")
    sheet, = sheets
    _require(list(book.iter(MAIN + "sheet")) == [sheet])
    _require(sheet.tag == MAIN + "sheet" and len(sheet) == 0 and sheet.get("state", "visible") == "visible"
             and sheet.get("{" + OFFICE + "}id") == sheet_id)


def _text(container):
    node, = container
    _require(node.tag == MAIN + "t" and len(node) == 0 and not node.attrib and node.text)
    return node.text


def _field(parts):
    strings = []
    if STRINGS in parts:
        for item in parts[STRINGS]:
            _require(item.tag == MAIN + "si")
            strings.append(_text(item))
        _require(len(strings) == 2)
    sheet = parts[SHEET]
    _require(all(node.tag in {MAIN + tag for tag in ("sheetPr", "dimension", "sheetViews", "sheetFormatPr",
                                                      "sheetData", "pageMargins")} for node in sheet))
    _require(not any(node.get("zeroHeight", "0") not in ("0", "false") for node in sheet.iter()))
    rows, = sheet.findall(MAIN + "sheetData")
    _require(1 <= len(rows) <= 2 and list(sheet.iter(MAIN + "row")) == list(rows)
             and len(list(sheet.iter(MAIN + "c"))) == 2)
    result = {}
    for index, row in enumerate(rows, 1):
        _require(row.tag == MAIN + "row" and row.get("r") == str(index) and 1 <= len(row) <= 2
                 and set(row.attrib) <= {"r", "spans"})
        for cell in row:
            ref = cell.attrib["r"]
            _require(cell.tag == MAIN + "c" and ref in ("A1", "A2", "B1") and ref[-1] == str(index)
                     and ref not in result and cell.get("s", "0") == "0" and set(cell.attrib) <= {"r", "s", "t"})
            data, = cell
            if strings:
                _require(cell.get("t") == "s" and data.tag == MAIN + "v" and len(data) == 0
                         and data.text in ("0", "1"))
                result[ref] = strings[int(data.text)]
            else:
                _require(cell.get("t") == "inlineStr" and data.tag == MAIN + "is")
                result[ref] = _text(data)
    _require(list(result) in (["A1", "A2"], ["A1", "B1"]))
    label, value = result.values()
    _require(re.fullmatch(r"(?:设备|终端|RTU)[ _-]{0,3}(?:编号|编码|代码|ID|CODE)", label, re.I | re.ASCII)
             and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", value) and re.search("[0-9]", value))
    return label, value, next(reversed(result))


def process(raw, page, operation):
    _require(page == 1 and operation in ("inspect", "lookup"))
    parts = _archive(raw)
    _package(parts)
    label, value, address = _field(parts)
    if operation == "inspect":
        return {"pages": 1}
    return dict(pages=1, method="xlsx", parser=VERSION, coverage="single-sheet-field", sheet=1,
                labelCell="A1", cell=address, text=f"{label}: {value}", sourceSha256=hashlib.sha256(raw).hexdigest())
