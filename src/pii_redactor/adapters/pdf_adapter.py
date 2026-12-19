"""PDF anonymous-stream opener, per-page classifier, redactor, and deep object scrubber."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import cv2
import fitz
import numpy as np
from numpy.typing import NDArray

from pii_redactor.config import PolicyConfig
from pii_redactor.types import ErrorCode, PageFrame, Polygon, RedactionError, TextToken

# Silence MuPDF C-level stderr output to prevent leaking sensitive filenames or paths.
fitz.TOOLS.mupdf_display_errors(False)
fitz.TOOLS.mupdf_display_warnings(False)

_TR3_RE = re.compile(rb"(?:^|[\s\r\n])3\s+Tr(?:[\s\r\n]|$)")
_INLINE_IMAGE_RE = re.compile(rb"(?:^|[\s\r\n])BI[\s\r\n].*?[\s\r\n]ID[\s\r\n]", re.DOTALL)

_CATALOG_SCRUB_KEYS: tuple[str, ...] = (
    "StructTreeRoot",
    "PieceInfo",
    "Names",
    "PageLabels",
    "Perms",
    "AcroForm",
    "OCProperties",
    "MarkInfo",
    "Metadata",
    "Outlines",
)

_PAGE_SCRUB_KEYS: tuple[str, ...] = (
    "PieceInfo",
    "StructParents",
    "Tabs",
    "Metadata",
    "AA",
    "B",
)


@dataclass(frozen=True)
class EmbeddedImageInfo:
    """Placement metadata for a non-decorative embedded image on a PDF page."""

    xref: int
    bbox: tuple[float, float, float, float]
    width: int
    height: int
    transform: tuple[float, float, float, float, float, float]


def open_pdf_checked(raw_stream: BinaryIO) -> fitz.Document:
    """Open PDF from anonymous binary stream; Fail-Closed on encryption or corruption."""
    raw_stream.seek(0)
    data = raw_stream.read()
    if not data:
        raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT, "Empty PDF stream")
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT, f"Invalid PDF: {exc}") from exc

    if doc.is_encrypted or doc.needs_pass:
        doc.close()
        raise RedactionError(ErrorCode.ERR_PDF_ENCRYPTED, "Encrypted PDF blocked (Fail-Closed)")

    if doc.page_count <= 0:
        doc.close()
        raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT, "PDF contains zero pages")

    return doc


def _page_has_tr3_rendering(page: fitz.Page) -> bool:
    try:
        contents = page.read_contents()
    except Exception:
        return False
    return bool(_TR3_RE.search(contents))


def _page_has_inline_images(page: fitz.Page) -> bool:
    try:
        contents = page.read_contents()
    except Exception:
        return False
    return bool(_INLINE_IMAGE_RE.search(contents))


def extract_native_text_tokens(page: fitz.Page) -> tuple[list[TextToken], int, bool]:
    """Extract pdf_pt TextTokens with exact character bboxes, visible char count, and Tr 3 flag."""
    has_tr3 = _page_has_tr3_rendering(page)
    raw = page.get_text("rawdict", flags=fitz.TEXTFLAGS_RAWDICT)
    tokens: list[TextToken] = []
    visible_chars = 0

    for block in raw.get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            chars_text: list[str] = []
            char_bboxes: list[tuple[float, float, float, float]] = []
            line_invisible = True
            for span in line.get("spans", []):
                # MuPDF flags bit 4 (16) or alpha==0 or Tr 3 can indicate invisible text
                span_alpha = span.get("alpha", 255)
                span_invisible = has_tr3 or (span_alpha == 0)
                if not span_invisible:
                    line_invisible = False
                for ch in span.get("chars", []):
                    c = ch.get("c", "")
                    bbox = ch.get("bbox")
                    if not c or not bbox or len(bbox) != 4:
                        continue
                    chars_text.append(c)
                    char_bboxes.append(
                        (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
                    )
                    if not span_invisible and not c.isspace():
                        visible_chars += 1

            text = "".join(chars_text)
            if not text.strip() or not char_bboxes:
                continue

            x0 = min(b[0] for b in char_bboxes)
            y0 = min(b[1] for b in char_bboxes)
            x1 = max(b[2] for b in char_bboxes)
            y1 = max(b[3] for b in char_bboxes)
            poly: Polygon = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
            tokens.append(
                TextToken(
                    polygon=poly,
                    text=text,
                    confidence=1.0,
                    coord_space="pdf_pt",
                    char_bboxes=tuple(char_bboxes),
                    is_invisible=line_invisible,
                )
            )

    return tokens, visible_chars, has_tr3


def compute_document_image_refcounts(doc: fitz.Document) -> dict[int, int]:
    """Count how many times each image xref is referenced across all pages of the document."""
    refcounts: dict[int, int] = {}
    for page in doc:
        for info in page.get_image_info(xrefs=True):
            xref = int(info.get("xref", 0))
            if xref > 0:
                refcounts[xref] = refcounts.get(xref, 0) + 1
    return refcounts


def extract_dedup_embedded_images(
    doc: fitz.Document,
    page: fitz.Page,
    xref_rgb_cache: dict[int, NDArray[np.uint8] | None],
) -> list[EmbeddedImageInfo]:
    """Extract >=32x32 embedded image placements and cache decoded RGB arrays by xref."""
    infos: list[EmbeddedImageInfo] = []
    for raw_info in page.get_image_info(xrefs=True):
        xref = int(raw_info.get("xref", 0))
        width = int(raw_info.get("width", 0))
        height = int(raw_info.get("height", 0))
        bbox = raw_info.get("bbox")
        transform = raw_info.get("transform", (1.0, 0.0, 0.0, 1.0, 0.0, 0.0))
        if xref <= 0 or width < 32 or height < 32 or not bbox or len(bbox) != 4:
            continue
        t_tuple = tuple(float(v) for v in transform[:6])
        if len(t_tuple) != 6:
            t_tuple = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        infos.append(
            EmbeddedImageInfo(
                xref=xref,
                bbox=(float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])),
                width=width,
                height=height,
                transform=t_tuple,
            )
        )
        if xref not in xref_rgb_cache:
            xref_rgb_cache[xref] = _decode_xref_to_rgb(doc, xref)
    return infos


def _decode_xref_to_rgb(doc: fitz.Document, xref: int) -> NDArray[np.uint8] | None:
    try:
        pix = fitz.Pixmap(doc, xref)
        if pix.n - pix.alpha > 3:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        elif pix.n == 1 or pix.n == 2:
            pix = fitz.Pixmap(fitz.csRGB, pix)
        if pix.alpha:
            pix = fitz.Pixmap(pix, 0)
        arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
        rgb = np.ascontiguousarray(arr[:, :, :3].copy(), dtype=np.uint8)
        del pix
        return rgb
    except Exception:
        return None


def _compute_union_area_ratio(
    bboxes: list[tuple[float, float, float, float]],
    page_rect: fitz.Rect,
) -> float:
    """Compute union coverage ratio of image bounding boxes relative to page area."""
    page_w = max(float(page_rect.width), 1.0)
    page_h = max(float(page_rect.height), 1.0)
    page_area = page_w * page_h
    if not bboxes:
        return 0.0

    # Discretize onto a lightweight 200x200 coverage grid for exact union without Shapely overhead
    grid_w, grid_h = 200, 200
    mask = np.zeros((grid_h, grid_w), dtype=np.bool_)
    for x0, y0, x1, y1 in bboxes:
        gx0 = max(0, min(grid_w, int((x0 - page_rect.x0) / page_w * grid_w)))
        gx1 = max(0, min(grid_w, int(np.ceil((x1 - page_rect.x0) / page_w * grid_w))))
        gy0 = max(0, min(grid_h, int((y0 - page_rect.y0) / page_h * grid_h)))
        gy1 = max(0, min(grid_h, int(np.ceil((y1 - page_rect.y0) / page_h * grid_h))))
        if gx1 > gx0 and gy1 > gy0:
            mask[gy0:gy1, gx0:gx1] = True

    covered_ratio = float(mask.mean())
    if covered_ratio > 0.0:
        return covered_ratio
    # Fallback for tiny single box
    total = sum(max(0.0, x1 - x0) * max(0.0, y1 - y0) for x0, y0, x1, y1 in bboxes)
    return min(1.0, total / page_area)


def _is_axis_aligned_ctm(transform: tuple[float, float, float, float, float, float]) -> bool:
    a, b, c, d, _, _ = transform
    eps = 1e-3
    return (abs(b) <= eps and abs(c) <= eps) or (abs(a) <= eps and abs(d) <= eps)


def check_single_image_safe_in_place(
    doc: fitz.Document,
    page: fitz.Page,
    img_info: EmbeddedImageInfo,
    xref_refcounts: dict[int, int],
) -> bool:
    """Verify all 4 prerequisites for safe in-place image redaction without full-page raster."""
    if xref_refcounts.get(img_info.xref, 0) != 1:
        return False

    try:
        obj_str = doc.xref_object(img_info.xref, compressed=False)
    except Exception:
        return False

    if any(token in obj_str for token in ("/SMask", "/ImageMask true", "/Mask")):
        return False

    if not _is_axis_aligned_ctm(img_info.transform):
        return False

    # Ensure xref is directly referenced by this page (not hidden inside a nested Form XObject)
    direct_xrefs = {int(item[0]) for item in page.get_images(full=False)}
    if img_info.xref not in direct_xrefs:
        return False

    if _page_has_inline_images(page):
        return False

    return True


def page_has_hidden_ocg_or_outside_cropbox(
    doc: fitz.Document,
    page: fitz.Page,
    tokens: list[TextToken],
) -> bool:
    """Detect hidden Optional Content Groups (OCG) or text positioned outside page CropBox."""
    ocgs = doc.get_ocgs()
    if ocgs:
        for ocg_info in ocgs.values():
            if not ocg_info.get("on", True):
                return True

    crop = page.cropbox
    margin = 1.0
    # Query with flags=0 and INFINITE_RECT so text hidden outside CropBox is not clipped by MuPDF.
    try:
        all_blocks = page.get_text("blocks", flags=0, clip=fitz.INFINITE_RECT())
    except Exception:
        all_blocks = []
    for blk in all_blocks:
        if len(blk) >= 7 and blk[6] == 0 and str(blk[4]).strip():
            bx0, by0, bx1, by1 = float(blk[0]), float(blk[1]), float(blk[2]), float(blk[3])
            if (
                bx0 < crop.x0 - margin
                or bx1 > crop.x1 + margin
                or by0 < crop.y0 - margin
                or by1 > crop.y1 + margin
            ):
                return True

    for tok in tokens:
        xs = [p[0] for p in tok.polygon]
        ys = [p[1] for p in tok.polygon]
        if (
            min(xs) < crop.x0 - margin
            or max(xs) > crop.x1 + margin
            or min(ys) < crop.y0 - margin
            or max(ys) > crop.y1 + margin
        ):
            return True

    return False


def is_axis_aligned_polygon(poly: Polygon, eps: float = 0.5) -> bool:
    """Return True if a 4-point polygon is axis-aligned (safe for PyMuPDF Rect redaction)."""
    tl, tr, br, bl = poly
    return (
        abs(tl[1] - tr[1]) <= eps
        and abs(bl[1] - br[1]) <= eps
        and abs(tl[0] - bl[0]) <= eps
        and abs(tr[0] - br[0]) <= eps
    )


def estimate_page_raster_dpi(
    images: list[EmbeddedImageInfo],
    cfg: PolicyConfig,
) -> int:
    """Choose raster DPI capped at pdf_raster_dpi_max (default 220)."""
    best_dpi = 0.0
    for img in images:
        bw = max(img.bbox[2] - img.bbox[0], 1.0)
        bh = max(img.bbox[3] - img.bbox[1], 1.0)
        dpi_x = img.width / (bw / 72.0)
        dpi_y = img.height / (bh / 72.0)
        best_dpi = max(best_dpi, dpi_x, dpi_y)
    if best_dpi < 72.0:
        return cfg.pdf_raster_dpi_default
    return int(min(max(round(best_dpi), 150), cfg.pdf_raster_dpi_max))


def classify_pdf_page(
    *,
    doc: fitz.Document,
    page: fitz.Page,
    tokens: list[TextToken],
    visible_chars: int,
    has_tr3: bool,
    embedded_images: list[EmbeddedImageInfo],
    hit_image_xrefs: set[int],
    has_rotated_obb: bool,
    xref_refcounts: dict[int, int],
    cfg: PolicyConfig,
) -> str:
    """Classify a PDF page as 'native_redact' or 'raster_<dpi>dpi'."""
    dpi = estimate_page_raster_dpi(embedded_images, cfg)
    raster_label = f"raster_{dpi}dpi"

    union_ratio = _compute_union_area_ratio([img.bbox for img in embedded_images], page.rect)

    # Condition 1: Scanned or dual-layer searchable Tr 3 scan
    if union_ratio > 0.70 or visible_chars < 20 or (union_ratio > 0.50 and has_tr3):
        return raster_label

    # Condition 2: Non-horizontal rotated OBB hit
    if has_rotated_obb:
        return raster_label

    # Condition 3: Hidden OCG or text outside CropBox
    if page_has_hidden_ocg_or_outside_cropbox(doc, page, tokens):
        return raster_label

    # Condition 4: Hit embedded image fails any of the 4 in-place safety prerequisites
    if hit_image_xrefs:
        for img in embedded_images:
            if img.xref in hit_image_xrefs:
                if not check_single_image_safe_in_place(doc, page, img, xref_refcounts):
                    return raster_label

    return "native_redact"


def find_vector_barcode_clip_rect(page: fitz.Page) -> fitz.Rect | None:
    """Locate a tight clip rect around compact vector clusters (e.g. vector QR/Code128).

    Returns None for sparse page-wide table lines so ordinary native PDFs skip rasterization.
    """
    drawings = page.get_drawings()
    if not drawings:
        return None

    page_rect = page.rect
    page_w = max(1.0, float(page_rect.width))
    page_h = max(1.0, float(page_rect.height))

    compact_count = 0
    union_rect = fitz.Rect()

    for d in drawings:
        raw_rect = d.get("rect")
        if raw_rect is None:
            continue
        r = fitz.Rect(raw_rect)
        items = d.get("items") or ()
        if (
            r.width <= 0.50 * page_w
            and r.height <= 0.35 * page_h
            and r.width > 0.2
            and r.height > 0.2
        ):
            compact_count += max(1, len(items))
            union_rect |= r
        else:
            for item in items:
                if item and item[0] == "re" and len(item) >= 2:
                    sub_r = fitz.Rect(item[1])
                    if 0.2 < sub_r.width <= 36.0 and 0.2 < sub_r.height <= 36.0:
                        compact_count += 1
                        union_rect |= sub_r

    if compact_count < 10 or union_rect.is_empty:
        return None

    quiet_pt = 18.0
    clip_rect = (
        fitz.Rect(
            union_rect.x0 - quiet_pt,
            union_rect.y0 - quiet_pt,
            union_rect.x1 + quiet_pt,
            union_rect.y1 + quiet_pt,
        )
        & page_rect
    )
    if clip_rect.is_empty or clip_rect.width <= 1.0 or clip_rect.height <= 1.0:
        return None
    return clip_rect


def render_pdf_page_rgb(
    page: fitz.Page, dpi: int, *, clip: fitz.Rect | None = None
) -> NDArray[np.uint8]:
    """Render a PDF page (or clipped sub-region) to an RGB uint8 numpy array."""
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False, clip=clip)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3).copy()
    del pix
    return np.ascontiguousarray(arr, dtype=np.uint8)


def paint_polygons_black(rgb: NDArray[np.uint8], polygons: list[Polygon]) -> NDArray[np.uint8]:
    """Paint solid #000000 polygons in-place on an RGB image."""
    for poly in polygons:
        pts = np.array(
            [[int(round(x)), int(round(y))] for x, y in poly],
            dtype=np.int32,
        ).reshape((-1, 1, 2))
        cv2.fillPoly(rgb, [pts], (0, 0, 0))
    return rgb


def _insert_rgb_array_on_page(page: fitz.Page, rgb: NDArray[np.uint8]) -> None:
    """Embed RGB uint8 array into a PDF page via fitz.Pixmap (zero PIL PNG roundtrip)."""
    contig = (
        rgb
        if (rgb.dtype == np.uint8 and rgb.flags["C_CONTIGUOUS"])
        else np.ascontiguousarray(rgb, dtype=np.uint8)
    )
    h, w = contig.shape[:2]
    pix = fitz.Pixmap(fitz.csRGB, w, h, contig.tobytes(), False)
    try:
        page.insert_image(page.rect, pixmap=pix)
    finally:
        del pix


def _deep_scrub_document(doc: fitz.Document) -> None:
    """Erase links, annotations, Catalog/Page hidden keys, TOC, XMP, and embedded files."""
    doc.set_toc([])
    doc.set_metadata({})
    try:
        doc.del_xml_metadata()
    except Exception:
        pass
    try:
        doc.scrub(
            attached_files=True,
            embedded_files=True,
            metadata=True,
            xml_metadata=True,
            thumbnails=True,
            reset_fields=True,
            reset_responses=True,
        )
    except Exception:
        pass

    for page in doc:
        for link in list(page.get_links()):
            try:
                page.delete_link(link)
            except Exception:
                pass
        annot = page.first_annot
        while annot is not None:
            next_annot = annot.next
            try:
                page.delete_annot(annot)
            except Exception:
                pass
            annot = next_annot

        page_xref = page.xref
        for key in _PAGE_SCRUB_KEYS:
            try:
                doc.xref_set_key(page_xref, key, "null")
            except Exception:
                pass

    catalog_xref = doc.pdf_catalog()
    for key in _CATALOG_SCRUB_KEYS:
        try:
            doc.xref_set_key(catalog_xref, key, "null")
        except Exception:
            pass

    # Neutralize any /Sig signature dictionaries across xrefs
    for xref in range(1, doc.xref_length()):
        try:
            obj = doc.xref_object(xref, compressed=False)
            if "/Type /Sig" in obj or "/FT /Sig" in obj:
                doc.xref_set_key(xref, "V", "null")
                doc.xref_set_key(xref, "Contents", "null")
                doc.xref_set_key(xref, "Name", "null")
                doc.xref_set_key(xref, "Reason", "null")
                doc.xref_set_key(xref, "Location", "null")
        except Exception:
            continue

    doc.set_toc([])
    doc.set_metadata({})
    try:
        doc.del_xml_metadata()
    except Exception:
        pass


def redact_and_scrub_pdf(
    doc: fitz.Document,
    per_page_mode: list[str],
    per_page_polygons_pt: list[list[Polygon]],
    tmp_path: Path,
    *,
    pre_rendered_rgb: dict[int, NDArray[np.uint8]] | None = None,
) -> None:
    """Apply native redactions or full-page raster replacement, deep-scrub, and save cleanly."""
    pre_rendered = pre_rendered_rgb or {}
    out_doc = fitz.open()
    try:
        for page_idx in range(doc.page_count):
            mode = per_page_mode[page_idx]
            polys_pt = per_page_polygons_pt[page_idx]
            src_page = doc[page_idx]

            if mode == "native_redact":
                for poly in polys_pt:
                    xs = [p[0] for p in poly]
                    ys = [p[1] for p in poly]
                    rect = fitz.Rect(min(xs), min(ys), max(xs), max(ys))
                    if not rect.is_empty:
                        src_page.add_redact_annot(rect, fill=(0, 0, 0))
                src_page.apply_redactions(
                    images=fitz.PDF_REDACT_IMAGE_PIXELS,
                    graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED,
                )
                out_doc.insert_pdf(
                    doc,
                    from_page=page_idx,
                    to_page=page_idx,
                    links=False,
                    annots=False,
                )
            else:
                dpi_match = re.search(r"raster_(\d+)dpi", mode)
                dpi = int(dpi_match.group(1)) if dpi_match else 220
                scale = dpi / 72.0
                if page_idx in pre_rendered:
                    rgb = pre_rendered[page_idx]
                else:
                    rgb = render_pdf_page_rgb(src_page, dpi)
                polys_px: list[Polygon] = [
                    (
                        (p[0][0] * scale, p[0][1] * scale),
                        (p[1][0] * scale, p[1][1] * scale),
                        (p[2][0] * scale, p[2][1] * scale),
                        (p[3][0] * scale, p[3][1] * scale),
                    )
                    for p in polys_pt
                ]
                paint_polygons_black(rgb, polys_px)
                rect = src_page.rect
                new_page = out_doc.new_page(width=rect.width, height=rect.height)
                _insert_rgb_array_on_page(new_page, rgb)
                del rgb

        _deep_scrub_document(out_doc)
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        out_doc.save(
            str(tmp_path),
            incremental=False,
            garbage=4,
            deflate=True,
            clean=True,
        )
        with tmp_path.open("rb+") as fh:
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        out_doc.close()


def build_clean_pdf_from_frames(frames: Iterable[PageFrame], tmp_path: Path) -> int:
    """Build a zero-metadata multi-page PDF from streaming RGB frames (e.g. multi-frame TIFF)."""
    out_doc = fitz.open()
    page_count = 0
    try:
        for frame in frames:
            h, w = frame.rgb_array.shape[:2]
            dpi = frame.source_dpi if frame.source_dpi >= 36.0 else 200.0
            width_pt = w * 72.0 / dpi
            height_pt = h * 72.0 / dpi
            page = out_doc.new_page(width=width_pt, height=height_pt)
            _insert_rgb_array_on_page(page, frame.rgb_array)
            page_count += 1

        if page_count == 0:
            raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT, "No frames produced for PDF output")

        _deep_scrub_document(out_doc)
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        out_doc.save(
            str(tmp_path),
            incremental=False,
            garbage=4,
            deflate=True,
            clean=True,
        )
        with tmp_path.open("rb+") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        return page_count
    finally:
        out_doc.close()
