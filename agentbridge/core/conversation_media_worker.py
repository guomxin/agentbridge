"""Single-use document worker. Read one pipe, write one bounded response.

Start this script with an isolated interpreter. Never pass the user's filename,
file path, session key, network configuration or any other application state.
"""

import base64
import ctypes
import io
import json
import math
import numbers
import os
import re
import resource
import socket
import sys
import warnings
from contextlib import closing
from pathlib import Path

MAX_BYTES = 6 * 1024 * 1024
MAX_PIXELS = 12_000_000
MAX_PAGES = 60
MAX_EDGE = 1600
MAX_RENDER = 1_048_576
MAX_CHARS = 4000
MAX_TEXT_LINE = 24_000
MAX_REGIONS = 250
FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP", "application/pdf": "PDF"}
VERSION = "local-page/3:pdfium-5.15.2:pillow-13.0.0:rapidocr-3.10.1:ort-1.32.0"


class Refuse(Exception):
    pass


def _linux(roots):
    # Restrict file lookup to installed library directories before loading any
    # decoder. This process cannot inherit web connections or access user data.
    libc = ctypes.CDLL(None, use_errno=True)
    syscall = libc.syscall
    syscall.restype = ctypes.c_long
    if os.uname().machine not in ("x86_64", "aarch64") or libc.prctl(38, 1, 0, 0, 0):
        raise Refuse("sandbox")
    abi = syscall(444, 0, 0, 1)
    if abi < 1:
        raise Refuse("sandbox")
    rights = ctypes.c_uint64((1 << (16 if abi >= 5 else 15 if abi >= 3 else 14 if abi >= 2 else 13)) - 1)
    rules = syscall(444, ctypes.byref(rights), 8, 0)
    if rules < 0:
        raise Refuse("sandbox")
    try:

        class PathRule(ctypes.Structure):
            _pack_ = 1
            _fields_ = [("access", ctypes.c_uint64), ("fd", ctypes.c_int)]

        for root in roots + [
            "/lib",
            "/lib64",
            "/usr/lib",
            "/usr/lib64",
            "/usr/share/zoneinfo",
            "/proc/self/status",
            "/proc/self/stat",
            "/proc/self/maps",
            "/sys/devices/system/cpu",
            "/dev/urandom",
            "/dev/null",
            "/etc/ld.so.cache",
            "/etc/localtime",
        ]:
            if not os.path.exists(root):
                continue
            fd = os.open(root, os.O_PATH | os.O_CLOEXEC)
            try:
                item = PathRule(12 if os.path.isdir(root) else 4, fd)
                if syscall(445, rules, 1, ctypes.byref(item), 0):
                    raise Refuse("sandbox")
            finally:
                os.close(fd)
        if syscall(446, rules, 0):
            raise Refuse("sandbox")
    finally:
        os.close(rules)
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    root = ctypes.c_void_p(lib.seccomp_init(0x7FFF0000))
    if not root:
        raise Refuse("sandbox")
    try:
        for name in (
            "socket",
            "socketpair",
            "connect",
            "listen",
            "accept",
            "accept4",
            "bind",
            "sendto",
            "sendmsg",
            "sendmmsg",
            "execve",
            "execveat",
            "fork",
            "vfork",
            "ptrace",
            "process_vm_readv",
            "process_vm_writev",
            "open_by_handle_at",
            "io_uring_setup",
            "mount",
            "unshare",
            "setns",
        ):
            nr = lib.seccomp_syscall_resolve_name(name.encode())
            if nr >= 0 and lib.seccomp_rule_add(root, 0x50001, nr, 0):
                raise Refuse("sandbox")
        if lib.seccomp_load(root):
            raise Refuse("sandbox")
    finally:
        lib.seccomp_release(root)
    resource.setrlimit(resource.RLIMIT_AS, (2**31, 2**31))


def _mac(roots):
    lib = ctypes.CDLL("/usr/lib/libsandbox.dylib")
    profile = """(version 1) (deny default) (allow sysctl-read) (allow mach-lookup)
      (allow file-read-metadata) (allow file-read* (subpath "/System") (subpath "/usr/lib")
      (subpath "/usr/share") (subpath "/private/var/db/timezone") (literal "/dev/urandom")
      (literal "/dev/null") """
    profile += " ".join("(subpath " + json.dumps(root, ensure_ascii=False) + ")" for root in roots)
    profile += ") (deny network*) (deny process-exec) (deny process-fork)"
    if lib.sandbox_init(profile.encode(), 0, ctypes.byref(ctypes.c_char_p())):
        raise Refuse("sandbox")


def _sandbox():
    for key, limit in [
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 0),
        (resource.RLIMIT_CPU, 18),
        (resource.RLIMIT_NOFILE, 96),
    ]:
        resource.setrlimit(key, (limit, limit))
    libraries = (
        Path(sys.executable).parent.parent
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    if not libraries.is_dir():
        raise Refuse("sandbox")
    sys.path.append(str(libraries))
    roots = list(dict.fromkeys([str(libraries.resolve()), str(Path(os.__file__).resolve().parent)]))
    if sys.platform == "darwin":
        _mac(roots)
    elif sys.platform == "linux":
        _linux(roots)
    else:
        raise Refuse("sandbox")


def _area(w, h):
    if not all(math.isfinite(v) and 0 < v <= 16000 for v in (w, h)) or w * h > MAX_PIXELS:
        raise Refuse("pixels")


def _picture(raw, mime):
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    expected = FORMATS[mime]
    if (
        expected == "JPEG"
        and not raw.endswith(b"\xff\xd9")
        or expected == "PNG"
        and not raw.endswith(b"IEND\xaeB\x60\x82")
        or expected == "WEBP"
        and (raw[:4] != b"RIFF" or raw[8:12] != b"WEBP" or int.from_bytes(raw[4:8], "little") != len(raw) - 8)
    ):
        raise Refuse("invalid")

    def load():
        return Image.open(io.BytesIO(raw), formats=[expected])

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            with load() as source:
                _area(*source.size)
                if getattr(source, "n_frames", 1) != 1:
                    raise Refuse("animated")
                source.verify()
            with load() as source:
                fixed = ImageOps.exif_transpose(source)
                if "A" in fixed.getbands() or "transparency" in fixed.info:
                    fixed = fixed.convert("RGBA")
                    result = Image.new("RGB", fixed.size, "white")
                    result.paste(fixed, mask=fixed.getchannel("A"))
                    return result
                return fixed.convert("RGB")
        except (Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise Refuse("pixels") from None


def _review_region(image, box, text, detector, budget):
    # Conservative review gates on the actual raster passed to the detector.
    # A small or skewed box can still get a near-perfect recognition score.
    if len(box) != 4 or any(not 0 <= x <= image.width or not 0 <= y <= image.height for x, y in box):
        raise Refuse("unclear")
    (x1, y1), (x2, y2), (x3, y3), (x4, y4) = box
    if min(y4 - y1, y3 - y2) < 24 or min(x2 - x1, x3 - x4) < 1:
        return True
    if abs(y2 - y1) > 0.08 * (x2 - x1) or abs(y3 - y4) > 0.08 * (x3 - x4):
        return True
    # Work from the original raster, including labels in the same box.
    # Align only substantial glyphs. Never guess which strokes to drop.
    if not any(c in text for c in "01"):
        return False
    import cv2
    import numpy as np

    crop = image.crop((min(x1, x4), min(y1, y2), max(x2, x3), max(y3, y4))).convert("L")
    pixels = np.asarray(crop)
    _, mask = cv2.threshold(pixels, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    glyphs = sorted((x, width, height) for x, _, width, height, _ in stats[1:] if height >= crop.height / 4)
    chars = "".join(c for c in text if c.isalnum())
    if len(glyphs) != len(chars) or any(
        (ch == "0" and width / height > 0.85) or (ch == "1" and width / height < 0.25)
        for ch, (_, width, height) in zip(chars, glyphs, strict=True)
    ):
        return True
    for run in re.finditer("[0-9]+", chars):
        if not any(c in run[0] for c in "01"):
            continue
        if budget[0] <= 0:
            return True
        budget[0] -= 1
        left = glyphs[run.start()][0]
        x, w, _ = glyphs[run.end() - 1]
        number = cv2.copyMakeBorder(pixels[:, left:x+w], 8, 8, 8, 8, cv2.BORDER_CONSTANT, value=255)
        check = detector(cv2.cvtColor(number, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False)
        if (tuple(check.txts or ()) != (run[0],) or len(check.scores) != 1
                or not 0.95 <= check.scores[0] <= 1):
            return True
    return False


def _mark_uncovered_numeric_ink(image, regions, texts):
    if not any(re.search(r"\d", text) for text in texts):
        return
    import cv2
    import numpy as np

    pixels = np.asarray(image.convert("L"))
    if pixels.size == 0 or int(pixels.max()) - int(pixels.min()) < 30:
        return
    if float(np.median(pixels)) < 128.0:
        pixels = 255 - pixels
    _, mask = cv2.threshold(pixels, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    for region in regions:
        poly = np.array(region["box"], dtype=np.int32)
        cv2.fillPoly(mask, [poly], 0)
        cv2.polylines(mask, [poly], True, 0, thickness=3)
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    h_img, w_img = pixels.shape
    components = [
        (int(x), int(y), int(w), int(h))
        for x, y, w, h, area in stats[1:]
        if area >= 12 and max(w, h) >= 3 and w < w_img * 0.5 and h < h_img * 0.5
    ]
    if not components:
        return
    for region, text in zip(regions, texts, strict=True):
        if region["review"] or not re.search(r"\d", text):
            continue
        xs = [p[0] for p in region["box"]]
        ys = [p[1] for p in region["box"]]
        bx1, bx2 = min(xs), max(xs)
        by1, by2 = min(ys), max(ys)
        band = max(1, by2 - by1) * 1.5
        for cx, cy, cw, ch in components:
            if cy + ch >= by1 and cy <= by2 and cx + cw >= bx1 - band and cx <= bx2 + band:
                region["review"] = True
                break


def _ocr(image):
    import onnxruntime

    onnxruntime.disable_telemetry_events()
    import cv2
    import numpy as np
    from rapidocr import RapidOCR

    cv2.setNumThreads(1)
    detector = RapidOCR(
        params={
            "Global.text_score": 0.1,
            "Global.log_level": "error",
            "EngineConfig.onnxruntime.intra_op_num_threads": 1,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        }
    )
    result = detector(np.asarray(image)[:, :, ::-1].copy())
    if not result.txts:
        raise Refuse("empty")
    if (getattr(result, "boxes", None) is None or getattr(result, "scores", None) is None
            or not len(result.txts) == len(result.scores) == len(result.boxes)):
        raise Refuse("unclear")
    if len(result.txts) > MAX_REGIONS:
        raise Refuse("length")
    lines = []
    budget = [16]
    for content, score, box in zip(result.txts, result.scores, result.boxes, strict=True):
        if (
            isinstance(score, bool)
            or not isinstance(score, numbers.Real)
            or not 0 <= score <= 1
            or not math.isfinite(score)
            or not isinstance(content, str)
            or not content.strip()
            or len(content.splitlines()) != 1
        ):
            raise Refuse("unclear")
        points = [[round(float(x)), round(float(y))] for x, y in box]
        lines.append(
            {
                "box": points,
                "score": float(score),
                "characters": len(content),
                "review": _review_region(image, points, content, detector, budget),
            }
        )
    _mark_uncovered_numeric_ink(image, lines, list(result.txts))
    return _text("\n".join(result.txts), "ocr", lines, image.size)


def _text(value, method, lines, size):
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value:
        raise Refuse("empty")
    limit = MAX_TEXT_LINE if method == "utf8" else MAX_CHARS
    if len(value) > limit or len(value.encode()) > 3 * limit:
        raise Refuse("length")
    if any(ord(c) < 32 and c not in "\n\t" for c in value) or "\ufffd" in value:
        raise Refuse("unclear")
    return {
        "method": method,
        "coverage": {"pdf": "text-layer", "ocr": "ocr-regions", "utf8": "utf8-lines"}[method],
        "text": value,
        "regions": lines,
        "size": size,
        "confidence": min((line["score"] for line in lines), default=None),
    }


def _plain(raw, page, operation):
    # All document types arrive here as inert UTF-8. Never parse markup,
    # resolve references, open spreadsheets or evaluate document expressions.
    if operation not in ("inspect", "text"):
        raise Refuse("type")
    value = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    if (not value.strip() or value.startswith("%PDF-")
            or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]", value)):
        raise Refuse("invalid")
    # Never split a field, number or credential across page boundaries.
    # A long physical line occupies its own page. Preserve the old total
    # resource ceiling even if every line is longer than a normal page.
    if len(value) > MAX_CHARS * MAX_PAGES or len(value.encode()) > 12000 * MAX_PAGES:
        raise Refuse("text_length")
    pages = []
    lines = []
    length = size = 0
    for line in io.StringIO(value):
        count = len(line.encode())
        if len(line.rstrip("\n")) > MAX_TEXT_LINE or count - int(line.endswith("\n")) > 3 * MAX_TEXT_LINE:
            raise Refuse("text_length")
        if lines and (length + len(line) > MAX_CHARS or size + count > 12000):
            pages.append("".join(lines))
            if len(pages) >= MAX_PAGES:
                raise Refuse("text_length")
            lines, length, size = [], 0, 0
        lines.append(line)
        length += len(line)
        size += count
    pages.append("".join(lines))
    if not 1 <= page <= len(pages):
        raise Refuse("page")
    result = {"pages": len(pages)}
    if operation == "text":
        result.update(_text(pages[page - 1], "utf8", [], None))
    return result


def _process(raw, mime, page, operation):
    if not raw or len(raw) > MAX_BYTES:
        raise Refuse("size")
    if mime == "text/plain":
        return _plain(raw, page, operation)
    if mime not in FORMATS or operation not in {"inspect", "text", "render", "mixed"}:
        raise Refuse("type")
    count = 1
    layer = None
    if mime == "application/pdf":
        import pypdfium2 as pdf

        if not raw.startswith(b"%PDF-") or not raw.rstrip().endswith(b"%%EOF"):
            raise Refuse("invalid")
        try:
            doc = pdf.PdfDocument(raw)
        except pdf.PdfiumError as exc:
            if "password" in str(exc).lower() or "security" in str(exc).lower():
                raise Refuse("encrypted") from None
            raise Refuse("invalid") from None
        with doc:
            if pdf.raw.FPDF_GetSecurityHandlerRevision(doc) >= 0:
                raise Refuse("encrypted")
            count = len(doc)
            if not 1 <= count <= MAX_PAGES:
                raise Refuse("pages")
            if not 1 <= page <= count:
                raise Refuse("page")
            if operation == "inspect":
                return {"pages": count}
            with closing(doc[page - 1]) as selected:
                w, h = selected.get_size()
                _area(w, h)
                if operation in ("text", "mixed"):
                    with closing(selected.get_textpage()) as textpage:
                        if textpage.count_chars() > MAX_CHARS * 2:
                            raise Refuse("length")
                        text = textpage.get_text_bounded()
                        if text and text.strip():
                            layer = _text(text, "pdf", [], [w, h])
                            if operation == "text":
                                return {"pages": count, **layer}
                scale = min(2.0, MAX_EDGE / max(w, h))
                with closing(selected.render(scale=scale)) as bitmap:
                    image = bitmap.to_pil().convert("RGB")
    else:
        if page != 1:
            raise Refuse("page")
        image = _picture(raw, mime)
        if operation == "inspect":
            return {"pages": count}
        image.thumbnail((MAX_EDGE, MAX_EDGE))
    if operation == "text":
        return {"pages": count, **_ocr(image)}
    if operation == "mixed" and not layer:
        try:
            layer = _ocr(image)
        except Refuse as exc:
            if str(exc) not in {"empty", "unclear"}:
                raise
            layer = {"method": "no-text"}
    # Render only a single static raster. No original bytes, EXIF, URLs or PDF
    # object graph leave this process. No fallback or partial upload.
    output = io.BytesIO()
    image.info.clear()
    image.save(output, "JPEG", quality=90, optimize=True)
    if output.tell() > MAX_RENDER:
        raise Refuse("render_size")
    return {
        "pages": count,
        "method": "jpeg",
        "coverage": "rendered-page",
        **({"layer": layer} if layer else {}),
        "size": image.size,
        "content": base64.b64encode(output.getvalue()).decode("ascii"),
    }


def _probe():
    """Non-networking startup check with a directory outside the allowlist."""
    try:
        with socket.socket(socket.AF_INET) as sock:
            sock.bind(("127.0.0.1", 0))
            return {"network": "open"}
    except PermissionError:
        pass
    try:
        os.close(os.open("/dev/zero", os.O_RDONLY))
    except PermissionError:
        return {"isolated": True}
    return {"isolated": False}


if __name__ == "__main__":
    response = os.dup(1)
    os.dup2(2, 1)
    try:
        mode, format_name, number = sys.argv[1:4]
        sheet = None
        if format_name == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
            # -I -S excludes the application. Load only our fixed sibling
            # before locking down the filesystem, never an input-supplied path.
            from runpy import run_path
            sheet = run_path(str(Path(__file__).with_name("conversation_media_xlsx.py")))["process"]
        _sandbox()
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if sheet:
            try:
                payload = sheet(raw, int(number), mode)
            except Exception:
                raise Refuse("sheet") from None
        else:
            payload = _probe() if mode == "probe" else _process(raw, format_name, int(number), mode)
        payload["version"] = VERSION
    except Refuse as exc:
        payload = {"error": str(exc)}
    except (ImportError, OSError):
        payload = {"error": "unavailable"}
    except Exception:  # noqa: BLE001 - decoder errors must not escape the isolated process
        payload = {"error": "invalid"}
    with os.fdopen(response, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, allow_nan=False)
