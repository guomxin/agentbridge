"""Synthetic test files with an independent, visible marker on each page."""

import base64
import io


def pdf(*labels, images=None):
    """Use plain text rows and optional independent 800x200 JPEG illustrations."""
    images = images or {}
    assert all(0 <= index < len(labels) for index in images)
    sections = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {len(labels)} /Kids [{' '.join(str(4 + i * 2) + ' 0 R' for i in range(len(labels)))}] >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for index, label in enumerate(labels):
        assert label.isascii() and not any(ch in label for ch in "()\\")
        content = b"".join(
            f"BT /F1 32 Tf 28 {190 - 48 * pos} Td ({row}) Tj ET\n".encode("ascii")
            for pos, row in enumerate(label.splitlines())
        )
        resource = b""
        if index in images:
            ref = 4 + len(labels) * 2 + sorted(images).index(index)
            resource = f"/XObject << /Graphic {ref} 0 R >> ".encode()
            content += b"q 520 0 0 130 28 8 cm /Graphic Do Q\n"
        sections.extend(
            [
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 760 240] /Resources << /Font << /F1 3 0 R >> "
                + resource + f">> /Contents {5 + 2 * index} 0 R >>".encode(),
                f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
            ]
        )
    for index in sorted(images):
        body = images[index]
        sections.append(
            b"<< /Type /XObject /Subtype /Image /Width 800 /Height 200 "
            b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
            + f"/Length {len(body)} >>\nstream\n".encode()
            + body + b"\nendstream"
        )
    result = b"%PDF-1.4\n"
    offsets = b"0000000000 65535 f \n"
    for number, section in enumerate(sections, 1):
        offsets += f"{len(result):010d} 00000 n \n".encode()
        result += f"{number} 0 obj\n".encode() + section + b"\nendobj\n"
    start = len(result)
    return (
        result
        + f"xref\n0 {len(sections) + 1}\n".encode()
        + offsets
        + (f"trailer\n<< /Root 1 0 R /Size {len(sections) + 1} >>\nstartxref\n{start}\n%%EOF\n").encode()
    )


def picture(label="ZEBRA 4628", fmt="PNG", *, angle=0, bounds=None, **params):
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (800, 200), "white")
    ImageDraw.Draw(image).text((45, 45), label, font=ImageFont.load_default(size=76), fill="black")
    if angle:
        image = image.rotate(angle, expand=True, fillcolor="white")
    if bounds:
        image.thumbnail(bounds)
    result = io.BytesIO()
    image.save(result, format=fmt, **params)
    return result.getvalue()


def attachment(body, name="same.pdf", mime="application/pdf"):
    return {"fileName": name, "mimeType": mime, "content": base64.b64encode(body).decode("ascii")}


def telegram_document(bot, document):
    key = "SyntheticMedia" + str(len(bot.media_files) + 1)
    raw = base64.b64decode(document["content"])
    bot.media_files[key + "." + document["fileName"].rsplit(".", 1)[-1]] = raw
    return {
        "file_id": key,
        "file_unique_id": key,
        "file_size": len(raw),
        "mime_type": document["mimeType"],
        "file_name": document["fileName"],
    }
