"""Synthetic page ground truth independent of extraction, with no live model."""

import base64
import io
import math
import re
import sys
from hashlib import sha256
from types import SimpleNamespace

import pytest
from PIL import Image

from agentbridge.core import conversation_media as media
from agentbridge.core import conversation_media_worker as worker
from tests import test_conversation_media as shared
from tests.support.shared_media_samples import attachment, pdf, picture

chat, projection = shared.chat, shared.projection


def exact(result, what="数字"):
    request = media.EXACT.fullmatch("核对第一个文件第1页的" + what)
    assert request
    return media._text_decision({"slot": 1}, 1, result, request)


def rows(answer):
    return [line.split("　", 1)[1] for line in answer.splitlines() if "　" in line]


def fake_ocr(monkeypatch, scores, texts=("4628", "9865")):
    result = SimpleNamespace(
        boxes=[[(0, 0), (64, 0), (64, 32), (0, 32)], [(0, 32), (64, 32), (64, 64), (0, 64)]],
        txts=texts,
        scores=scores,
    )
    monkeypatch.setitem(sys.modules, "rapidocr", SimpleNamespace(RapidOCR=lambda **kw: lambda _: result))
    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(disable_telemetry_events=lambda: None))
    return worker._ocr(Image.new("RGB", (64, 64), "white"))


@pytest.mark.parametrize("score, accepted", [(0.9496, False), (math.nextafter(0.95, 0), False),
                                             (0.95, True), (0.978945, True)])
def test_ocr_keeps_original_minimum_through_exact_decision(monkeypatch, score, accepted):
    result = fake_ocr(monkeypatch, [0.999, score])
    assert result["regions"][1]["score"] == result["confidence"] == score
    decision = exact(result)
    excerpt = decision["evidence"][-1]["excerpt"]
    if accepted:
        assert excerpt["result"] == "found" and rows(decision["reply"]) == ["4628", "9865"]
    else:
        assert excerpt["result"] == "review" and "人工核对" in decision["reply"]
        assert "95.0%" not in decision["reply"] and not rows(decision["reply"])


@pytest.mark.parametrize("scores", [None, [], [0.99], [1, None], [1, True], [1, math.nan],
                                    [1, math.inf], [1, -0.0001], ["1", 1], [1, 1.0001]])
def test_missing_mismatched_and_invalid_raw_scores_are_refused(monkeypatch, scores):
    with pytest.raises(worker.Refuse, match="unclear"):
        fake_ocr(monkeypatch, scores)


def test_full_page_gates_apply_before_filtering_even_at_high_confidence(monkeypatch):
    first = fake_ocr(monkeypatch, [0.95, 1.0], ("Amount 4628", "1O07"))
    review = exact(first, "字段「Amount」")
    assert review["evidence"][-1]["excerpt"]["result"] == "review" and "4628" not in review["reply"]
    second = fake_ocr(monkeypatch, [0.95, 1.0], ("Amount 4628", "验证码"))
    with pytest.raises(media.Refused, match="未在聊天显示"):
        exact(second, "字段「Amount」")
    third = fake_ocr(monkeypatch, [0.92, 0.99])
    for edit in [{"confidence": 0.99}, {"regions": []}, {"regions": third["regions"][:1]}]:
        with pytest.raises(media.Refused, match="人工核对"):
            exact({**third, **edit})


# Five independent originals per class. Expected values are author labels, not
# text learned by a prior extraction run. Risky originals must never yield rows.
@pytest.mark.parametrize("label", ["4628", "03749", "19325", "00874", "7841"])
def test_clear_numeric_scans_match_every_character(label):
    result = media._run(picture(label), "image/png", 1, "text")
    assert result["coverage"] == "ocr-regions" and result["confidence"] >= 0.95
    decision = exact(result)
    assert rows(decision["reply"]) == [label] and "仅含识别区域" in decision["reply"]
    assert decision["evidence"][-1]["excerpt"]["result"] == "found"


@pytest.mark.parametrize("label, bounds, angle", [
    ("8735", (100, 25), 0), ("59673", (92, 23), 0), ("20581", (80, 20), 0),
    ("33249", (96, 24), 0), ("0782", (72, 18), 0),
    ("2736", None, 13), ("32105", None, -12), ("54622", None, 15),
    ("98265", None, -11), ("5629", None, 14),
    ("1O07", None, 0), ("O128", None, 0), ("07I4", None, 0),
    ("5S47", None, 0), ("4B70", None, 0),
])
def test_low_resolution_skew_and_confusable_glyphs_require_manual_review(label, bounds, angle):
    raw = picture(label, bounds=bounds, angle=angle)
    try:
        result = media._run(raw, "image/png", 1, "text")
    except media.Refused as exc:
        assert "人工核对" in str(exc)
    else:
        decision = exact(result)
        assert "人工核对" in decision["reply"] and not rows(decision["reply"])
        assert decision["evidence"][-1]["excerpt"]["result"] == "review"


@pytest.mark.parametrize("table", [
    ["AMT | USD | -1,234.50", "TAX | USD | 0.00"],
    ["FROM | 2026-04-30", "TO | 2026-07-11"],
    ["QTY | +003.00", "UNIT | 019"],
    ["TASK | A-00001", "STATUS | 82%"],
    ["COST | 1.25", "COUNT | 08", "TOTAL | 10.00"],
])
def test_text_table_never_moves_or_merges_cells_between_rows(table):
    result = media._run(pdf("\n".join(table)), "application/pdf", 1, "text")
    assert rows(exact(result)["reply"]) == table
    assert rows(exact(result, "字段「" + table[0].split()[0] + "」")["reply"]) == [table[0]]


@pytest.mark.parametrize("name, original, correction", [
    ("AMT", "-007.00", "7.00"), ("DATE", "2026-12-01", "2026-12-10"),
    ("ID", "03456", "03465"), ("RATE", "0.50%", "5.00%"), ("TAX", "0.99", "9.90"),
])
def test_duplicate_labels_show_both_literal_rows_and_request_review(name, original, correction):
    both = [name + " " + original, name + " " + correction]
    result = media._run(pdf("\nOTHER 0777\n".join(both)), "application/pdf", 1, "text")
    decision = exact(result, "字段「" + name + "」")
    assert rows(decision["reply"]) == both and "人工核对" in decision["reply"]
    assert decision["evidence"][-1]["excerpt"]["lines"] == [1, 3]


@pytest.mark.parametrize("as_text", [True, False])
def test_pdf_illustration_fields_are_not_in_text_and_only_confirmed_page_is_sent(chat, projection, as_text):
    labels = ("BLOCKED 3179", "AMT 1234", "BLOCKED 7085")
    # The drawing has one conflicting field and one absent from the text layer.
    raw = pdf(*labels, images={1: picture("AMT 0999 ID 087", fmt="JPEG")})
    shared.upload(chat, 10, [attachment(raw)])
    page = "第1个文件第2页"
    for n, field in [(20, "AMT"), (30, "ID")]:
        reply = shared.send(chat, n, "核对" + page + "的字段「" + field + "」", host="nanobot")
        text = reply["directReply"]
        assert "仅 PDF 文字层" in text and "遗漏" in text and "冲突" in text
        # A random UUID or snapshot digest may itself contain 087. Check the
        # envelope separately and permit no second payload or history.
        assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", reply["turnId"])
        assert re.fullmatch(r"[0-9a-f]{64}", reply["snapshotId"])
        content = {k: v for k, v in reply.items() if k not in ("turnId", "snapshotId")}
        assert content == {"mode": "shared", "history": [], "directReply": text}
        assert all(forbidden not in text for forbidden in ("BLOCKED", "0999", "087"))
        if field == "AMT":
            assert rows(text) == ["AMT 1234"]
        else:
            assert "未找到" in text and not rows(text)
        assert shared.visible(chat)[-1]["contextUsage"]["media"]["coverage"] == "text-layer"
    suffix = "的文字" if as_text else ""
    offer = shared.media_turn(chat, 40, "把" + page + suffix + "发给模型")
    assert ("可能遗漏" if as_text else "整页渲染") in offer and not projection["calls"]
    code = re.search(r"确认发送本页 [A-F0-9]{8}", offer)[0]
    response = shared.media_turn(chat, 50, code, finish=False)
    material = response["media"]
    assert material["proof"]["page"] == 2 and "BLOCKED" not in material["prompt"]
    if as_text:
        assert "未读取插图" in material["prompt"] and material["prompt"].endswith("AMT 1234")
        assert "content" not in material
        expected = b"AMT 1234"
    else:
        expected = base64.b64decode(material["content"], validate=True)
        # Render the authored single page independently with PDFium; ensure
        # that the actual transmitted raster includes the illustration.
        import pypdfium2 as pdfium
        with pdfium.PdfDocument(raw) as document:
            raster = document[1].render(scale=2).to_pil().convert("RGB")
        with Image.open(io.BytesIO(expected)) as image:
            assert image.size == raster.size
            assert image.crop((0, 208, image.width, image.height)).convert("L").getextrema()[0] < 32
        buffer = io.BytesIO()
        raster.save(buffer, "JPEG", quality=90, optimize=True)
        assert expected == buffer.getvalue()
    assert material["proof"]["sha256"] == sha256(expected).hexdigest()


def test_media_acceptance_rejects_swapped_images_wrong_origin_and_blanket_denial():
    from tests.support.conversation_matrix_media import assert_image, assert_literal, expected_jpeg

    expected = expected_jpeg(picture())
    other = expected_jpeg(picture("MANGO 5679"))
    body = [
        {"type": "text", "text": "请概括第 4 个文件的第 1 页。"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + other}},
    ]
    with pytest.raises(AssertionError):
        assert_image(body, expected, 4)
    body[1]["image_url"]["url"] = "data:image/jpeg;base64," + expected
    assert_image(body, expected, 4)
    correct = "第 4 个文件 · 第 3 页 · 仅 PDF 文字层，未识别插图，可能遗漏或冲突\n\n第 1 行　AMT -1.23"
    assert_literal(correct, "AMT -1.23", 4)
    for wrong in ("请重新选择。", correct.replace("4 个", "3 个"), correct[:-1], correct + "\n第 2 行　OTHER"):
        with pytest.raises(AssertionError):
            assert_literal(wrong, "AMT -1.23", 4)


@pytest.mark.parametrize("text", ["ID 1O07", "ID 0I2", "ID 01O7", "AMT 1O07", "ID 0I21"])
def test_labeled_ambiguous_number_never_becomes_an_exact_hit(text):
    try:
        result = media._run(picture(text), "image/png", 1, "text")
    except media.Refused as exc:
        assert "人工核对" in str(exc)
    else:
        assert not rows(exact(result)["reply"]) and "人工核对" in exact(result)["reply"]


@pytest.mark.parametrize("text", ["ID 4628", "ID 1007", "ID 012"])
def test_labeled_true_digits_are_usable(text):
    result = media._run(picture(text), "image/png", 1, "text")
    # The detector may split the field label into its own (non-numeric) box.
    assert rows(exact(result)["reply"]) == (["4628"] if text == "ID 4628" else [text])


@pytest.mark.parametrize("text", ["AMT  -  8735", "-  8735", "RATE 37.4  %", "ID 4628\n37.4  %"])
def test_detached_sign_or_percent_triggers_manual_review(text):
    result = media._run(picture(text), "image/png", 1, "text")
    checked = exact(result)
    assert checked["evidence"][-1]["excerpt"]["result"] == "review"
    assert not rows(checked["reply"]) and "人工核对" in checked["reply"]


def test_field_check_rejects_label_only_hit_without_value():
    result = media._run(picture("ID 4628"), "image/png", 1, "text")
    checked = exact(result, "字段「ID」")
    assert checked["evidence"][-1]["excerpt"]["result"] == "review"
    assert "人工核对" in checked["reply"]
