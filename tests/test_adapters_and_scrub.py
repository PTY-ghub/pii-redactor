"""Phase 2 unit tests: streaming image adapter, PDF classification, and deep object scrubbing."""

from __future__ import annotations

import io
from pathlib import Path

import fitz
import numpy as np
import pillow_heif
import pytest
from PIL import Image, PngImagePlugin

from pii_redactor.adapters.image_adapter import iter_image_frames, save_clean_image
from pii_redactor.adapters.pdf_adapter import (
    build_clean_pdf_from_frames,
    classify_pdf_page,
    compute_document_image_refcounts,
    extract_dedup_embedded_images,
    extract_native_text_tokens,
    open_pdf_checked,
    redact_and_scrub_pdf,
)
from pii_redactor.config import PolicyConfig
from pii_redactor.types import ErrorCode, RedactionError


def _audit_pdf_zero_residue(pdf_path: Path, secret_strings: list[str]) -> list[str]:
    """Multi-layer PDF audit: text + decompressed streams (UTF-8/UTF-16BE/latin1) + keys."""
    leaks: list[str] = []
    doc = fitz.open(str(pdf_path))
    try:
        # 1. Text layer + TOC + Metadata + Links + Annots
        meta_str = str(doc.metadata) + str(doc.get_toc()) + str(doc.get_xml_metadata())
        for secret in secret_strings:
            if secret in meta_str:
                leaks.append(f"metadata/toc:{secret}")

        for p_idx, page in enumerate(doc):
            txt = page.get_text("text")
            for secret in secret_strings:
                if secret in txt:
                    leaks.append(f"page{p_idx}_text:{secret}")
            for link in page.get_links():
                for secret in secret_strings:
                    if secret in str(link):
                        leaks.append(f"page{p_idx}_link:{secret}")
            annot = page.first_annot
            while annot is not None:
                for secret in secret_strings:
                    if secret in str(annot.info):
                        leaks.append(f"page{p_idx}_annot:{secret}")
                annot = annot.next

        # 2. Catalog hidden keys
        cat_obj = doc.xref_object(doc.pdf_catalog(), compressed=False)
        for forbidden_key in ("/StructTreeRoot", "/PieceInfo", "/PageLabels", "/Perms"):
            if forbidden_key in cat_obj and f"{forbidden_key} null" not in cat_obj:
                leaks.append(f"catalog_key:{forbidden_key}")

        # 3. Raw xrefs & decompressed streams across encodings
        for xref in range(1, doc.xref_length()):
            try:
                obj_txt = doc.xref_object(xref, compressed=False)
            except Exception:
                obj_txt = ""
            raw_stream = b""
            if doc.xref_is_stream(xref):
                try:
                    raw_stream = doc.xref_stream(xref)
                except Exception:
                    raw_stream = b""

            for secret in secret_strings:
                if secret in obj_txt:
                    leaks.append(f"xref{xref}_obj:{secret}")
                for enc in ("utf-8", "utf-16-be", "latin-1"):
                    try:
                        encoded = secret.encode(enc)
                    except UnicodeEncodeError:
                        continue
                    if encoded and encoded in raw_stream:
                        leaks.append(f"xref{xref}_stream_{enc}:{secret}")
    finally:
        doc.close()
    return leaks


def _make_png_bytes(w: int, h: int, color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def test_adversarial_pdf_deep_scrub_zero_residue(tmp_path: Path) -> None:
    secret_id = "110101199003077777"
    secret_uri = "https://example.invalid/patient/SECRET_URI_TOKEN"
    secret_alt = "SECRET_ACTUALTEXT_LEAK"
    secret_annot = "SECRET_ANNOT_NOTE"
    secret_toc = "SECRET_TOC_BOOKMARK"

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    # Normal body text (>=20 visible chars) + header logo image (non-hit)
    page.insert_text(
        (50, 100),
        "Medical Report Body Line One With Enough Visible Text",
        fontsize=12,
    )
    page.insert_text((50, 140), f"ID: {secret_id}", fontsize=12)
    logo_bytes = _make_png_bytes(64, 64, (20, 120, 200))
    page.insert_image(fitz.Rect(450, 20, 550, 80), stream=logo_bytes)

    # Adversarial Link URI, FreeText annot, TOC, metadata, and Catalog /StructTreeRoot
    page.insert_link(
        {"kind": fitz.LINK_URI, "from": fitz.Rect(50, 160, 200, 180), "uri": secret_uri}
    )
    page.add_freetext_annot(fitz.Rect(50, 200, 250, 230), secret_annot)
    doc.set_toc([[1, secret_toc, 1]])
    doc.set_metadata({"author": secret_alt, "title": secret_toc})

    struct_xref = doc.get_new_xref()
    struct_obj = (
        f"<< /Type /StructTreeRoot /K << /S /P /ActualText ({secret_alt}) /Alt ({secret_alt}) >> >>"
    )
    doc.update_object(struct_xref, struct_obj)
    doc.xref_set_key(doc.pdf_catalog(), "StructTreeRoot", f"{struct_xref} 0 R")
    doc.xref_set_key(doc.pdf_catalog(), "PieceInfo", "<< /App (SECRET_PIECEINFO) >>")

    raw_bytes = doc.tobytes()
    doc.close()

    opened = open_pdf_checked(io.BytesIO(raw_bytes))
    cfg = PolicyConfig()
    tokens, visible_chars, has_tr3 = extract_native_text_tokens(opened[0])
    cache: dict[int, np.ndarray | None] = {}
    imgs = extract_dedup_embedded_images(opened, opened[0], cache)
    refcounts = compute_document_image_refcounts(opened)

    mode = classify_pdf_page(
        doc=opened,
        page=opened[0],
        tokens=tokens,
        visible_chars=visible_chars,
        has_tr3=has_tr3,
        embedded_images=imgs,
        hit_image_xrefs=set(),
        has_rotated_obb=False,
        xref_refcounts=refcounts,
        cfg=cfg,
    )
    # Header logo must NOT cause false raster downgrade
    assert mode == "native_redact"

    # Find bbox of secret_id token and redact it
    secret_polys = [t.polygon for t in tokens if secret_id in t.text]
    assert len(secret_polys) == 1

    out_pdf = tmp_path / "scrubbed.pdf"
    redact_and_scrub_pdf(opened, [mode], [secret_polys], out_pdf)
    opened.close()

    leaks = _audit_pdf_zero_residue(
        out_pdf,
        [secret_id, secret_uri, secret_alt, secret_annot, secret_toc, "SECRET_PIECEINFO"],
    )
    assert leaks == []


def test_dual_layer_four_strip_tr3_scan_pdf_triggers_raster() -> None:
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    # Insert 4 horizontal image strips covering > 60% of page area
    strip_bytes = _make_png_bytes(600, 150, (240, 240, 240))
    for i in range(4):
        y0 = 20 + i * 160
        page.insert_image(fitz.Rect(20, y0, 580, y0 + 150), stream=strip_bytes)
    # Add invisible Tr 3 OCR text layer (render_mode=3)
    page.insert_text(
        (50, 100),
        "Invisible OCR Layer Text With More Than Twenty Characters 110101199003077777",
        fontsize=12,
        render_mode=3,
    )
    raw_bytes = doc.tobytes()
    doc.close()

    opened = open_pdf_checked(io.BytesIO(raw_bytes))
    try:
        tokens, visible_chars, has_tr3 = extract_native_text_tokens(opened[0])
        cache: dict[int, np.ndarray | None] = {}
        imgs = extract_dedup_embedded_images(opened, opened[0], cache)
        refcounts = compute_document_image_refcounts(opened)
        mode = classify_pdf_page(
            doc=opened,
            page=opened[0],
            tokens=tokens,
            visible_chars=visible_chars,
            has_tr3=has_tr3,
            embedded_images=imgs,
            hit_image_xrefs=set(),
            has_rotated_obb=False,
            xref_refcounts=refcounts,
            cfg=PolicyConfig(),
        )
        assert has_tr3 is True
        assert mode.startswith("raster_")
    finally:
        opened.close()


def test_outside_cropbox_text_triggers_raster() -> None:
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    page.set_cropbox(fitz.Rect(0, 0, 400, 600))
    page.insert_text((50, 100), "Visible Body Text Inside CropBox With Enough Chars", fontsize=12)
    page.insert_text((450, 700), "Hidden Outside CropBox PII", fontsize=12)
    raw_bytes = doc.tobytes()
    doc.close()

    opened = open_pdf_checked(io.BytesIO(raw_bytes))
    try:
        tokens, visible_chars, has_tr3 = extract_native_text_tokens(opened[0])
        mode = classify_pdf_page(
            doc=opened,
            page=opened[0],
            tokens=tokens,
            visible_chars=visible_chars,
            has_tr3=has_tr3,
            embedded_images=[],
            hit_image_xrefs=set(),
            has_rotated_obb=False,
            xref_refcounts={},
            cfg=PolicyConfig(),
        )
        assert mode.startswith("raster_")
    finally:
        opened.close()


def test_encrypted_pdf_blocked_fail_closed() -> None:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 50), "Confidential bank statement")
    enc_bytes = doc.tobytes(
        encryption=fitz.PDF_ENCRYPT_AES_256,
        user_pw="secret123",
        owner_pw="owner123",
    )
    doc.close()

    with pytest.raises(RedactionError) as exc_info:
        open_pdf_checked(io.BytesIO(enc_bytes))
    assert exc_info.value.error_code == ErrorCode.ERR_PDF_ENCRYPTED


def test_image_adapter_16bit_tiff_and_palette_transparency(tmp_path: Path) -> None:
    cfg = PolicyConfig()

    # 1. 16-bit grayscale TIFF (mid-gray ~32768 -> ~128, must NOT clip to 255 white)
    arr16 = np.full((64, 64), 32768, dtype=np.uint16)
    img16 = Image.fromarray(arr16, mode="I;16")
    buf16 = io.BytesIO()
    img16.save(buf16, format="TIFF")
    frames_iter, out_ext = iter_image_frames(buf16, ".tiff", cfg)
    frames = list(frames_iter)
    assert out_ext == ".png"
    assert len(frames) == 1
    assert frames[0].rgb_array.dtype == np.uint8
    assert 120 <= int(frames[0].rgb_array[0, 0, 0]) <= 135

    # 2. P-mode PNG with transparency + PNG text chunk metadata
    rgba = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    for x in range(20):
        for y in range(20):
            rgba.putpixel((x, y), (10, 20, 30, 255))
    p_img = rgba.convert("P", palette=Image.Palette.ADAPTIVE)
    p_img.info["transparency"] = p_img.getpixel((35, 35))
    png_meta = PngImagePlugin.PngInfo()
    png_meta.add_text("Author", "SECRET_PNG_META")
    buf_p = io.BytesIO()
    p_img.save(buf_p, format="PNG", pnginfo=png_meta)

    p_frames_iter, p_out_ext = iter_image_frames(buf_p, ".png", cfg)
    p_frames = list(p_frames_iter)
    assert p_out_ext == ".png"
    # Transparent corner must be composited onto pure white (255, 255, 255)
    assert tuple(int(c) for c in p_frames[0].rgb_array[35, 35]) == (255, 255, 255)

    out_png = tmp_path / "clean.png"
    save_clean_image(p_frames[0].rgb_array, out_png, ".png")
    with Image.open(out_png) as reloaded:
        assert "Author" not in reloaded.info
        assert b"SECRET_PNG_META" not in out_png.read_bytes()


def test_heic_and_multiframe_tiff_outputs(tmp_path: Path) -> None:
    cfg = PolicyConfig()

    # 1. HEIC with EXIF -> normalized to lossless .png with zero EXIF
    src_rgb = Image.new("RGB", (80, 60), (40, 80, 120))
    exif = Image.Exif()
    exif[0x013B] = "SECRET_HEIC_ARTIST"
    heif_file = pillow_heif.from_pillow(src_rgb)
    heic_buf = io.BytesIO()
    heif_file.save(heic_buf, format="HEIF", exif=exif.tobytes())

    heic_frames_iter, heic_out_ext = iter_image_frames(heic_buf, ".heic", cfg)
    heic_frames = list(heic_frames_iter)
    assert heic_out_ext == ".png"
    assert len(heic_frames) == 1
    out_heic_png = tmp_path / "from_heic.png"
    save_clean_image(heic_frames[0].rgb_array, out_heic_png, heic_out_ext)
    assert b"SECRET_HEIC_ARTIST" not in out_heic_png.read_bytes()

    # 2. Multi-frame TIFF -> out_ext == ".pdf" and builds 3-page clean PDF
    tiff_buf = io.BytesIO()
    pages = [
        Image.new("RGB", (100, 120), (200, 200, 200)),
        Image.new("RGB", (100, 120), (180, 180, 180)),
        Image.new("RGB", (100, 120), (160, 160, 160)),
    ]
    pages[0].save(tiff_buf, format="TIFF", save_all=True, append_images=pages[1:], dpi=(200, 200))
    tiff_frames_iter, tiff_out_ext = iter_image_frames(tiff_buf, ".tif", cfg)
    assert tiff_out_ext == ".pdf"
    out_pdf = tmp_path / "multipage.pdf"
    count = build_clean_pdf_from_frames(tiff_frames_iter, out_pdf)
    assert count == 3
    with fitz.open(str(out_pdf)) as pdf:
        assert pdf.page_count == 3


def test_animated_webp_and_over_64mp_blocked() -> None:
    cfg = PolicyConfig()

    # Animated WebP -> ERR_ANIMATED_UNSUPPORTED
    webp_buf = io.BytesIO()
    f1 = Image.new("RGB", (32, 32), (255, 0, 0))
    f2 = Image.new("RGB", (32, 32), (0, 255, 0))
    f1.save(webp_buf, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)
    with pytest.raises(RedactionError) as anim_exc:
        iter_image_frames(webp_buf, ".webp", cfg)
    assert anim_exc.value.error_code == ErrorCode.ERR_ANIMATED_UNSUPPORTED

    # Oversized pixel count -> ERR_IMAGE_TOO_LARGE (small max_pixels avoids huge RAM)
    small_buf = io.BytesIO()
    Image.new("RGB", (200, 200), (128, 128, 128)).save(small_buf, format="PNG")
    tight_cfg = PolicyConfig(max_pixels=10_000)
    with pytest.raises(RedactionError) as bomb_exc:
        iter_image_frames(small_buf, ".png", tight_cfg)
    assert bomb_exc.value.error_code == ErrorCode.ERR_IMAGE_TOO_LARGE


def test_vector_barcode_clipped_scan_skips_plain_table_and_catches_vector_qr(
    tmp_path: Path,
) -> None:
    import zxingcpp

    from pii_redactor.adapters.pdf_adapter import (
        find_vector_barcode_clip_rect,
        render_pdf_page_rgb,
    )
    from pii_redactor.core.pipeline import RedactionPipeline
    from pii_redactor.types import EntryMode, ModelPaths, RouteTarget

    # 1. Native PDF page with 20 page-wide table lines -> find_vector_barcode_clip_rect returns None
    table_doc = fitz.open()
    tpage = table_doc.new_page(width=595, height=842)
    tpage.insert_text((50, 50), "Normal electronic report table")
    for idx in range(20):
        y = 100 + idx * 30
        tpage.draw_line((40, y), (555, y), color=(0, 0, 0), width=0.8)
    assert find_vector_barcode_clip_rect(tpage) is None
    table_doc.close()

    # 2. Native PDF page with a vector-drawn QR code cluster in top-right corner
    qr_doc = fitz.open()
    qpage = qr_doc.new_page(width=595, height=842)
    qpage.insert_text((50, 80), "Medical Report ID 2026-001")
    qr_mat = np.asarray(
        zxingcpp.write_barcode(
            zxingcpp.BarcodeFormat.QRCode, "PII-VECTOR-QR-12345", width=0, height=0
        )
    )
    if qr_mat.ndim == 3:
        qr_mat = qr_mat[:, :, 0]
    rows, cols = qr_mat.shape
    cell_pt = 2.6
    ox, oy = 420.0, 60.0
    shape = qpage.new_shape()
    for r in range(rows):
        for c in range(cols):
            if int(qr_mat[r, c]) < 128:
                shape.draw_rect(
                    fitz.Rect(
                        ox + c * cell_pt,
                        oy + r * cell_pt,
                        ox + (c + 1) * cell_pt,
                        oy + (r + 1) * cell_pt,
                    )
                )
    shape.finish(fill=(0, 0, 0), color=None)
    shape.commit()

    clip = find_vector_barcode_clip_rect(qpage)
    assert clip is not None
    assert clip.get_area() < 0.40 * qpage.rect.get_area()

    pdf_bytes = qr_doc.tobytes()
    qr_doc.close()

    class _NoopOcr:
        def recognize_tile(self, _rgb: np.ndarray) -> list[object]:
            return []

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    dummy_models = ModelPaths(
        ocr_det=tmp_path / "det.onnx",
        ocr_rec=tmp_path / "rec.onnx",
        ocr_cls=tmp_path / "cls.onnx",
        ocr_keys=tmp_path / "keys.txt",
        face_yunet=tmp_path / "yunet.onnx",
    )
    pipeline = RedactionPipeline(
        model_paths=dummy_models,
        config_dir=cfg_dir,
        cfg=PolicyConfig(),
        ocr_engine=_NoopOcr(),  # type: ignore[arg-type]
    )
    out_pdf = tmp_path / "vector_qr_out.pdf"
    outcome = pipeline.process_stream(
        stream=io.BytesIO(pdf_bytes),
        input_ext=".pdf",
        run_tag="20261216_000001_000_beef",
        input_sha256_prefix="beef1234",
        entry_mode=EntryMode.GUI_DROP,
        force_chat=False,
        tmp_output_path=out_pdf,
    )
    assert outcome.result.route_target == RouteTarget.OUTPUT
    assert outcome.result.hits_by_rule["zxing"] >= 1

    # Verify actual QR symbol bounding box in output PDF is >= 95% solid black
    dark_ys, dark_xs = np.where(qr_mat < 128)
    with fitz.open(str(out_pdf)) as out_doc:
        out_rgb = render_pdf_page_rgb(out_doc[0], dpi=144)
        scale = 144.0 / 72.0
        x0 = int(round((ox + int(dark_xs.min()) * cell_pt) * scale))
        y0 = int(round((oy + int(dark_ys.min()) * cell_pt) * scale))
        x1 = int(round((ox + (int(dark_xs.max()) + 1) * cell_pt) * scale))
        y1 = int(round((oy + (int(dark_ys.max()) + 1) * cell_pt) * scale))
        region = out_rgb[y0:y1, x0:x1]
        black_ratio = float((region.max(axis=2) <= 10).mean())
        assert black_ratio >= 0.95

