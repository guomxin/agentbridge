"""Bounded relational operations over projected results. No database, network or evaluator."""
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import math

KEY = "analyze_results"
LIMIT = 2000
_NAME = {"type": "string", "minLength": 1, "maxLength": 128}
_NAMES = {"type": "array", "minItems": 1, "maxItems": 32, "items": _NAME, "uniqueItems": True}
_COLS = dict.fromkeys(("resultRef", "collection", "rightRef", "rightCollection", "leftKey", "rightKey",
                       "leftAlias", "rightAlias", "field", "sortBy", "filterField", "dateField"), _NAME)
_COLS.update(
    fields=_NAMES, groupBy=_NAMES, distinct=_NAMES, additionalRefs=_NAMES, rightAdditionalRefs=_NAMES,
    leftKeys=_NAMES, rightKeys=_NAMES, leftTime=_NAME, rightTime=_NAME,
    minGapSeconds={"type": "number"}, maxGapSeconds={"type": "number"},
    join={"type": "string", "enum": ["inner", "left", "unmatched"]},
    aggregate={"type": "string", "enum": ["count", "sum", "min", "max", "avg"]},
    period={"type": "string", "enum": ["day", "month", "week"]},
    scale={"type": "number"}, descending={"type": "boolean"},
    filterOp={"type": "string", "enum": ["eq", "ne", "lt", "le", "gt", "ge", "contains", "missing"]},
    filterValue={"type": "string", "maxLength": 512},
)


def definitions():
    return [dict(name=KEY,
                 description=("在本轮 resultRef 已返回的 items 或 rows 上计算，可指定 collection。"
                              "additionalRefs/rightAdditionalRefs 可分块追加各页。每侧及输出最多2000行，输出2MB，连接最多10万单元格。"
                              "按 leftKey/rightKey 或等长数组 leftKeys/rightKeys 与 rightRef 精确连接，可成对指定不同的 leftAlias 和 rightAlias 作为列名前缀。"
                              "可用 leftTime/rightTime 指定 ISO 时间列，minGapSeconds/maxGapSeconds 限定右减左秒数。"
                              "再用 filterField、"
                              "filterOp 和文本 filterValue 筛选，dateField 按 period 生成 period 列，"
                              "field 乘 scale，distinct 按列去重，按 groupBy 和 aggregate 汇总 field，"
                              "最后按 sortBy 排序和 fields 选列。仅代表输入已返回范围，缺页须先补查。"),
                 parameters=dict(type="object", required=["resultRef"], properties=_COLS, additionalProperties=False))]


def _check(ok):
    if not ok:
        raise ValueError("invalid analysis")


def validate(key, args):
    _check(key == KEY and isinstance(args, dict) and "resultRef" in args and not args.keys() - _COLS.keys())
    for name, value in args.items():
        spec = _COLS[name]
        if spec is _NAMES:
            _check(isinstance(value, list) and 0 < len(value) <= 32
                   and all(type(v) is str and 0 < len(v) <= 128 for v in value) and len(set(value)) == len(value))
        elif spec["type"] == "string":
            _check(type(value) is str and spec.get("minLength", 1) <= len(value) <= spec.get("maxLength", 128)
                   and ("enum" not in spec or value in spec["enum"]))
        elif spec["type"] == "number":
            _check(type(value) in (int, float) and abs(value) <= 10**12)
        else:
            _check(type(value) is bool)
    for names in (("rightRef", "join"), ("leftKey", "rightKey"), ("leftKeys", "rightKeys"),
                  ("leftTime", "rightTime"), ("filterField", "filterOp"), ("dateField", "period")):
        _check(len(set(names) & args.keys()) in (0, len(names)))
    _check(len({"leftKeys", "leftKey"} & args.keys()) == int("rightRef" in args))
    if "leftAlias" in args or "rightAlias" in args:
        _check("rightRef" in args and all(args.get(k, "").isidentifier() for k in ("leftAlias", "rightAlias"))
               and args["leftAlias"] != args["rightAlias"])
    if "leftKeys" in args:
        _check(len(args["leftKeys"]) == len(args["rightKeys"]))
    _check(("leftTime" in args) == bool({"minGapSeconds", "maxGapSeconds"} & args.keys()))
    _check(args.get("minGapSeconds", -math.inf) <= args.get("maxGapSeconds", math.inf))
    _check(("filterValue" in args) == ("filterOp" in args and args["filterOp"] != "missing"))
    _check(not {"rightCollection", "rightAdditionalRefs", "leftTime"} & args.keys() or "rightRef" in args)
    _check("groupBy" not in args or "aggregate" in args)
    _check("descending" not in args or "sortBy" in args)
    if "scale" in args or args.get("aggregate") not in (None, "count"):
        _check("field" in args)


def _table(state, ref, name):
    encoded = state["refs"].get(ref)
    _check(encoded and len(encoded) <= 4_000_000)
    raw = json.loads(encoded)
    _check(isinstance(raw, dict) and raw.get("status", "succeeded") == "succeeded")
    obj = raw.get("result", raw)
    _check(isinstance(obj, dict))
    rows = obj.get(name or ("rows" if "rows" in obj else "items"))
    _check(isinstance(rows, list) and len(rows) <= LIMIT and all(isinstance(r, dict) for r in rows))
    return rows, {"rowCount": len(rows), "partial": bool(
        obj.get("truncated") or obj.get("hasMore") or obj.get("has_more") or obj.get("nextCursor")
        or obj.get("nextOffset") or obj.get("next_cursor") or obj.get("next_offset") or obj.get("partial")
        or obj.get("complete") is False or obj.get("content_complete") is False
        or obj.get("coverage") in ("partial", "top_n") or type(obj.get("total")) is int and obj["total"] > len(rows)
        or isinstance(obj.get("coverage"), dict) and (
            obj["coverage"].get("complete") is False or obj["coverage"].get("status") == "partial"
            or obj["coverage"].get("hasMore")))}


def _pages(state, ref, extra, collection):
    refs = [ref, *extra]
    _check(len(refs) == len(set(refs)))
    rows, pages, size = [], [], 0
    for token in refs:
        size += len(state["refs"].get(token, ""))
        _check(size <= 4_000_000)
        batch, metadata = _table(state, token, collection)
        _check(len(rows) + len(batch) <= LIMIT)
        rows.extend(batch)
        pages.append(metadata)
    if not extra:
        return rows, pages[0]
    # No inference of exhaustive coverage from a set of page lengths. A
    # provider total could change between requests or hide a missing page.
    return rows, dict(rowCount=len(rows), pages=pages, partial=any(p["partial"] for p in pages))


def _scalar(value):
    _check(value is None or type(value) in (str, int, float, bool))
    _check(type(value) is not float or math.isfinite(value))
    return value


def _number(value):
    _check(type(value) in (int, float, str) and len(str(value)) <= 80)
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid number") from None
    _check(number.is_finite() and abs(number.adjusted()) < 80)
    return number


def _numeric(number):
    return int(number) if number == number.to_integral_value() else float(number)


def _tuple(row, fields):
    return tuple((type(row.get(k)), _scalar(row.get(k))) for k in fields)


def _keys(rows, keys):
    _check(not rows or set(keys) <= set().union(*(r.keys() for r in rows)))


def _times(rows, key):
    _keys(rows, [key])
    values = {}
    for row in rows:
        value = row.get(key)
        if value not in (None, ""):
            _check(isinstance(value, str))
            values[id(row)] = datetime.fromisoformat(value)
    return values


def _join(left, right, args, report):
    lk, rk = ((args["leftKeys"], args["rightKeys"]) if "leftKeys" in args
              else ([args["leftKey"]], [args["rightKey"]]))
    _keys(left, lk)
    _keys(right, rk)
    # Keep every prior join intact. Choose the first noncolliding namespace
    # and report it instead of forcing the host to drop earlier evidence.
    if "leftAlias" in args:
        report["leftPrefix"] = args["leftAlias"] + "."
        left = [{report["leftPrefix"] + k: v for k, v in r.items()} for r in left]
        lk = [report["leftPrefix"] + k for k in lk]
        if "leftTime" in args:
            args = dict(args, leftTime=report["leftPrefix"] + args["leftTime"])
    left_columns = {k for row in left for k in row}
    prefix = args.get("rightAlias", "right") + "."
    i = 1
    while any(k.startswith(prefix) for k in left_columns):
        i += 1
        prefix = f"right{i}."
    report["rightPrefix"] = prefix
    index = defaultdict(list)
    counts = Counter()
    for r in right:
        if all(r.get(k) not in (None, "") for k in rk):
            index[_tuple(r, rk)].append(r)
    timed = "leftTime" in args
    if timed:
        lt, rt = _times(left, args["leftTime"]), _times(right, args["rightTime"])
        minimum, maximum = args.get("minGapSeconds", -math.inf), args.get("maxGapSeconds", math.inf)
        report.update(leftMissingTime=len(left) - len(lt), rightMissingTime=len(right) - len(rt))
    matched_right, checks = set(), 0
    out, unmatched, missing, cells, byte_count = [], 0, 0, 0, 0
    sizes = {}
    for row in left:
        if any(row.get(k) in (None, "") for k in lk):
            missing += 1
            matches = ()
        else:
            key = _tuple(row, lk)
            counts[key] += 1
            matches = index.get(key, ())
            if timed:
                checks += len(matches)
                _check(checks <= 100_000)
                try:
                    matches = [r for r in matches if id(row) in lt and id(r) in rt
                               and minimum <= (rt[id(r)] - lt[id(row)]).total_seconds() <= maximum]
                except TypeError:
                    raise ValueError("mixed timezones") from None
                matched_right.update(map(id, matches))
        if not matches:
            unmatched += 1
            if args["join"] != "inner":
                out.append(row)
        elif args["join"] != "unmatched":
            _check(len(out) + len(matches) <= LIMIT)
            for other in matches:
                cells += len(row) + len(other)
                for source in (row, other):
                    if id(source) not in sizes:
                        sizes[id(source)] = len(json.dumps(source, ensure_ascii=False).encode())
                    byte_count += sizes[id(source)]
                _check(cells <= 100_000 and byte_count <= 4_000_000)
                out.append({**row, **{prefix + k: v for k, v in other.items()}})
        _check(len(out) <= LIMIT)
    matched = len(matched_right) if timed else sum(len(v) for k, v in index.items() if k in counts)
    report.update(leftMissing=missing, rightMissing=len(right) - sum(map(len, index.values())),
                  leftDuplicateKeys=sum(v > 1 for v in counts.values()),
                  rightDuplicateKeys=sum(len(v) > 1 for v in index.values()),
                  manyToManyKeys=sum(counts[k] > 1 and len(v) > 1 for k, v in index.items()),
                  unmatchedLeft=unmatched, unmatchedRight=len(right) - matched,
                  joinedRows=len(out))
    return out


def _predicate(value, op, literal):
    value = _scalar(value)
    if op == "missing":
        return value in (None, "")
    if value is None:
        return False
    if op == "contains":
        _check(isinstance(value, str))
        return literal in value
    if type(value) in (int, float):
        value, literal = _number(value), _number(literal)
    elif type(value) is bool:
        value = str(value).lower()
    return {"lt": value < literal, "le": value <= literal, "gt": value > literal,
            "ge": value >= literal, "eq": value == literal, "ne": value != literal}[op]


def _summarize(rows, args):
    keys, field, op = args.get("groupBy", []), args.get("field"), args["aggregate"]
    _keys(rows, keys)
    _check(not set(keys) & {"count", "nullCount", op})
    groups = defaultdict(list)
    if not keys:
        groups[()] = []
    for row in rows:
        groups[_tuple(row, keys)].append(row)
    for key, members in groups.items():
        item = {k: v[1] for k, v in zip(keys, key)}
        item["count"] = len(members)
        if op != "count":
            values = [_number(m[field]) for m in members if m.get(field) is not None]
            item["nullCount"] = len(members) - len(values)
            if values:
                result = {"sum": sum, "min": min, "max": max, "avg": sum}[op](values)
                item[op] = _numeric(result / len(values) if op == "avg" else result)
            else:
                item[op] = None
        yield item


def execute(state, args):
    validate(KEY, args)
    rows, left = _pages(state, args["resultRef"], args.get("additionalRefs", ()), args.get("collection"))
    report = {"left": left}
    if "rightRef" in args:
        other, report["right"] = _pages(state, args["rightRef"], args.get("rightAdditionalRefs", ()),
                                        args.get("rightCollection"))
        rows = _join(rows, other, args, report)
    if "filterOp" in args:
        _keys(rows, [args["filterField"]])
        rows = [r for r in rows if _predicate(r.get(args["filterField"]), args["filterOp"], args.get("filterValue"))]
    if "dateField" in args:
        _keys(rows, [args["dateField"]])
        for row in rows:
            value = row.get(args["dateField"])
            _check("period" not in row and isinstance(value, str))
            day = datetime.fromisoformat(value).date()
            row["period"] = {"day": day.isoformat(), "month": day.isoformat()[:7],
                             "week": day.strftime("%G-W%V")}[args["period"]]
    if "field" in args:
        field = args["field"]
        _keys(rows, [field])
        if "scale" in args:
            for row in rows:
                if row.get(field) is not None:
                    row[field] = _numeric(_number(row[field]) * _number(args["scale"]))
    if "distinct" in args:
        _keys(rows, args["distinct"])
        unique = {}
        for row in rows:
            unique.setdefault(_tuple(row, args["distinct"]), row)
        report["removedDuplicates"] = len(rows) - len(unique)
        rows = list(unique.values())
    if "aggregate" in args:
        rows = list(_summarize(rows, args))
    if "sortBy" in args:
        key = args["sortBy"]
        _keys(rows, [key])
        aa = [r for r in rows if r.get(key) is not None]
        try:
            aa.sort(key=lambda r: _scalar(r[key]), reverse=args.get("descending", False))
        except TypeError:
            raise ValueError("mixed column") from None
        rows = aa + [r for r in rows if r.get(key) is None]
    if "fields" in args:
        _keys(rows, args["fields"])
        rows = [{k: r[k] for k in args["fields"] if k in r} for r in rows]
    _check(sum(len(json.dumps(r, ensure_ascii=False, allow_nan=False).encode()) for r in rows) <= 2_000_000)
    partial = (any(report.get(k, {}).get("partial") for k in ("left", "right"))
               or report.get("leftMissingTime") or report.get("rightMissingTime"))
    return dict(status="succeeded", result=dict(rows=rows, counts=report, returnedItemCount=len(rows),
                                              coverage="partial" if partial else "input_rows_only"))
