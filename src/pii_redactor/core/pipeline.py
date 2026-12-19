"""Stateless redaction core orchestrating adapters, 5 detectors, and 4 soft-triage signals."""

from __future__ import annotations

import concurrent.futures
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

import numpy as np
from numpy.typing import NDArray

from pii_redactor.adapters.image_adapter import iter_image_frames, save_clean_image
from pii_redactor.adapters.pdf_adapter import (
    build_clean_pdf_from_frames,
    classify_pdf_page,
    compute_document_image_refcounts,
    extract_dedup_embedded_images,
    extract_native_text_tokens,
    find_vector_barcode_clip_rect,
    is_axis_aligned_polygon,
    open_pdf_checked,
    paint_polygons_black,
    redact_and_scrub_pdf,
    render_pdf_page_rgb,
)
from pii_redactor.config import PolicyConfig
from pii_redactor.core.box_normalizer import normalize_boxes
from pii_redactor.core.secret_vault import load_vault, vault_file_signature
from pii_redactor.core.tiler import iter_tiles, merge_tiled_boxes
from pii_redactor.detectors.chat_ui_detector import detect_chat_ui
from pii_redactor.detectors.label_obb_detector import detect_form_fields
from pii_redactor.detectors.ocr_engine import OfflineOcrEngine
from pii_redactor.detectors.regex_detector import (
    detect_regex_pii,
    token_aabb,
    token_char_height,
)
from pii_redactor.detectors.vision_detector import OfflineVisionDetector
from pii_redactor.detectors.wordlist_detector import detect_wordlist_pii, load_wordlist
from pii_redactor.types import (
    ChatUiMode,
    EntryMode,
    JobResult,
    ModelPaths,
    PageFrame,
    Polygon,
    ProcessOutcome,
    RawBox,
    ReviewReason,
    RouteTarget,
    TextToken,
)


def _dedup_ocr_tokens(tokens: list[TextToken]) -> list[TextToken]:
    """Deduplicate identical/overlapping OCR tokens produced in tile overlap zones."""
    if len(tokens) <= 1:
        return tokens
    ordered = sorted(tokens, key=lambda t: t.confidence, reverse=True)
    kept: list[TextToken] = []
    kept_aabbs: list[tuple[float, float, float, float]] = []

    for tok in ordered:
        aabb = token_aabb(tok)
        dup = False
        for k_tok, k_aabb in zip(kept, kept_aabbs, strict=True):
            ix0 = max(aabb[0], k_aabb[0])
            iy0 = max(aabb[1], k_aabb[1])
            ix1 = min(aabb[2], k_aabb[2])
            iy1 = min(aabb[3], k_aabb[3])
            inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
            if inter <= 0.0:
                continue
            area_a = max(1.0, (aabb[2] - aabb[0]) * (aabb[3] - aabb[1]))
            area_b = max(1.0, (k_aabb[2] - k_aabb[0]) * (k_aabb[3] - k_aabb[1]))
            iou = inter / (area_a + area_b - inter)
            if iou >= 0.55 and (tok.text == k_tok.text or tok.text in k_tok.text):
                dup = True
                break
        if not dup:
            kept.append(tok)
            kept_aabbs.append(aabb)
    return kept


def _check_ocr_low_confidence(
    tokens: list[TextToken],
    page_h: int,
    cfg: PolicyConfig,
) -> bool:
    """Return True if header zone mean conf < 0.70 OR full-page low-conf ratio > 0.20."""
    if not tokens:
        return False

    header_confs: list[float] = []
    low_count = 0
    for tok in tokens:
        _, y0, _, y1 = token_aabb(tok)
        if 0.5 * (y0 + y1) < cfg.header_y_ratio * float(max(page_h, 1)):
            header_confs.append(tok.confidence)
        if tok.confidence < cfg.page_low_conf_threshold:
            low_count += 1

    if header_confs and (sum(header_confs) / len(header_confs)) < cfg.header_ocr_conf_min:
        return True
    if (low_count / len(tokens)) > cfg.page_low_conf_ratio_max:
        return True
    return False


def _has_uncovered_strong_anchor(
    strong_anchors: list[tuple[TextToken, str]],
    redaction_boxes: list[RawBox],
) -> bool:
    """Return True if a strong anchor lacks redaction within 4*char_h right or 2*char_h down."""
    if not strong_anchors:
        return False

    text_boxes = [b for b in redaction_boxes if b.rule_tag in ("regex", "custom_word", "label_obb")]
    box_aabbs = [
        (
            min(p[0] for p in b.polygon),
            min(p[1] for p in b.polygon),
            max(p[0] for p in b.polygon),
            max(p[1] for p in b.polygon),
        )
        for b in text_boxes
    ]

    for tok, _ in strong_anchors:
        ax0, ay0, ax1, ay1 = token_aabb(tok)
        ch_h = token_char_height(tok)
        # Search zone: inside anchor right half, up to 4*char_h right, or up to 2*char_h below
        zone_right = (ax0, ay0 - 0.5 * ch_h, ax1 + 4.0 * ch_h, ay1 + 0.5 * ch_h)
        zone_down = (ax0 - ch_h, ay1, ax1 + 2.0 * ch_h, ay1 + 2.0 * ch_h)

        covered = False
        for bx0, by0, bx1, by1 in box_aabbs:
            # Overlap with right zone or down zone
            r_hit = not (
                bx1 < zone_right[0]
                or bx0 > zone_right[2]
                or by1 < zone_right[1]
                or by0 > zone_right[3]
            )
            d_hit = not (
                bx1 < zone_down[0] or bx0 > zone_down[2] or by1 < zone_down[1] or by0 > zone_down[3]
            )
            if r_hit or d_hit:
                covered = True
                break
        if not covered:
            return True
    return False


class RedactionPipeline:
    """Stateless redaction orchestrator implementing DocumentProcessor."""

    def __init__(
        self,
        *,
        model_paths: ModelPaths,
        config_dir: Path,
        cfg: PolicyConfig,
        vault_path: Path | None = None,
        auto_chat: bool = False,
        intra_op_num_threads: int | None = None,
        overlap_vision: bool | None = None,
        ocr_engine: OfflineOcrEngine | None = None,
        vision_detector: OfflineVisionDetector | None = None,
    ) -> None:
        self._cfg = cfg
        self._auto_chat = auto_chat
        self._config_dir = config_dir
        self._vault_path = vault_path
        self._overlap_vision = (
            (intra_op_num_threads is None) if overlap_vision is None else bool(overlap_vision)
        )
        self._ocr = ocr_engine or OfflineOcrEngine(
            model_paths, intra_op_num_threads=intra_op_num_threads
        )
        self._vision = vision_detector or OfflineVisionDetector(model_paths)
        self._custom_words: list[str] = []
        self._allowlist: list[str] = []
        self._wordlist_sig = self._compute_wordlist_sig()
        self._load_wordlists_now()

    def _compute_wordlist_sig(self) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
        vault_sig = (
            vault_file_signature(self._vault_path) if self._vault_path is not None else (0, 0)
        )
        custom_sig = vault_file_signature(self._config_dir / "custom_words.txt")
        allow_sig = vault_file_signature(self._config_dir / "allowlist.txt")
        return (vault_sig, custom_sig, allow_sig)

    def _load_wordlists_now(self) -> None:
        vault_custom: list[str] = []
        vault_allow: list[str] = []
        if self._vault_path is not None and self._vault_path.is_file():
            vault_custom, vault_allow = load_vault(self._vault_path)

        txt_custom, _ = load_wordlist(self._config_dir / "custom_words.txt", min_len=2)
        txt_allow, _ = load_wordlist(self._config_dir / "allowlist.txt", min_len=1)

        self._custom_words = sorted(set(vault_custom) | set(txt_custom), key=len, reverse=True)
        self._allowlist = sorted(set(vault_allow) | set(txt_allow), key=len, reverse=True)

    @property
    def custom_words(self) -> tuple[str, ...]:
        """Read-only snapshot of active custom redaction terms."""
        return tuple(self._custom_words)

    def reload_wordlists_if_changed(self) -> tuple[int, int]:
        """Reload DPAPI vault and txt wordlists if file signatures changed (keeps ONNX session)."""
        current_sig = self._compute_wordlist_sig()
        if current_sig != self._wordlist_sig:
            self._load_wordlists_now()
            self._wordlist_sig = current_sig
        return (len(self._custom_words), len(self._allowlist))

    def _run_image_frame_detectors(
        self,
        rgb: NDArray[np.uint8],
        *,
        force_chat: bool,
        auto_chat: bool | None = None,
    ) -> tuple[
        list[Polygon],
        dict[str, int],
        set[str],
        int,
        bool,
        bool,
        bool,
        ChatUiMode,
        int,
        int,
    ]:
        """Run OCR + 5 detectors on a single RGB image frame.

        Returns (final_polys_px, rule_hits, forbidden, text_char_count,
                 low_ocr_conf, anchor_uncovered, chat_suspected, chat_mode,
                 ocr_ms, vision_ms).
        """
        h, w = rgb.shape[:2]
        tiles = list(iter_tiles(rgb, self._cfg))

        t_ocr = time.perf_counter()
        raw_tokens: list[TextToken] = []
        if self._overlap_vision:
            # In single-process mode, overlap lightweight C++ vision (zxing + YuNet)
            # behind sequential ONNX OCR without creating ONNX threadpool contention.
            def _run_vision() -> tuple[list[RawBox], int]:
                t_v = time.perf_counter()
                boxes = self._vision.detect_across_tiles(rgb, tiles, self._cfg)
                return boxes, int((time.perf_counter() - t_v) * 1000)

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                vision_fut = executor.submit(_run_vision)
                for tile in tiles:
                    raw_tokens.extend(
                        self._ocr.recognize_tile(tile.rgb_slice, offset_x=tile.x0, offset_y=tile.y0)
                    )
                ocr_ms = int((time.perf_counter() - t_ocr) * 1000)
                vision_boxes, vision_ms = vision_fut.result()
        else:
            for tile in tiles:
                raw_tokens.extend(
                    self._ocr.recognize_tile(tile.rgb_slice, offset_x=tile.x0, offset_y=tile.y0)
                )
            ocr_ms = int((time.perf_counter() - t_ocr) * 1000)
            t_vis = time.perf_counter()
            vision_boxes = self._vision.detect_across_tiles(rgb, tiles, self._cfg)
            vision_ms = int((time.perf_counter() - t_vis) * 1000)

        tokens = _dedup_ocr_tokens(raw_tokens)

        regex_boxes, regex_forb = detect_regex_pii(tokens)
        word_boxes, word_forb = detect_wordlist_pii(tokens, self._custom_words, self._allowlist)
        label_boxes, label_forb, strong_anchors = detect_form_fields(tokens, (h, w), self._cfg)
        effective_auto_chat = self._auto_chat if auto_chat is None else auto_chat
        chat_boxes, chat_mode, chat_suspected, chat_forb = detect_chat_ui(
            rgb, tokens, force_chat=force_chat, auto_chat=effective_auto_chat, cfg=self._cfg
        )

        all_raw = merge_tiled_boxes(
            regex_boxes + word_boxes + label_boxes + vision_boxes + chat_boxes,
            iou_threshold=0.5,
        )
        rule_hits = {
            "regex": sum(1 for b in all_raw if b.rule_tag == "regex"),
            "custom_word": sum(1 for b in all_raw if b.rule_tag == "custom_word"),
            "label_obb": sum(1 for b in all_raw if b.rule_tag == "label_obb"),
            "zxing": sum(1 for b in all_raw if b.rule_tag == "zxing"),
            "yunet": sum(1 for b in all_raw if b.rule_tag == "yunet"),
            "chat_ui": sum(1 for b in all_raw if b.rule_tag == "chat_ui"),
        }

        final_polys = normalize_boxes(
            all_raw,
            float(w),
            float(h),
            self._cfg,
            coord_space="pixel_px",
        )
        forbidden = regex_forb | word_forb | label_forb | chat_forb
        text_chars = sum(len(t.text.strip()) for t in tokens)
        low_conf = _check_ocr_low_confidence(tokens, h, self._cfg)
        anchor_uncovered = _has_uncovered_strong_anchor(strong_anchors, all_raw)

        return (
            final_polys,
            rule_hits,
            forbidden,
            text_chars,
            low_conf,
            anchor_uncovered,
            chat_suspected,
            chat_mode,
            ocr_ms,
            vision_ms,
        )

    def _process_image_stream(
        self,
        *,
        stream: BinaryIO,
        input_ext: str,
        run_tag: str,
        input_sha256_prefix: str,
        entry_mode: EntryMode,
        force_chat: bool,
        tmp_output_path: Path,
        auto_chat: bool | None = None,
    ) -> ProcessOutcome:
        t_dec = time.perf_counter()
        frames_iter, out_ext = iter_image_frames(stream, input_ext, self._cfg)
        decode_ms = int((time.perf_counter() - t_dec) * 1000)

        hits_total = {
            "regex": 0,
            "custom_word": 0,
            "label_obb": 0,
            "zxing": 0,
            "yunet": 0,
            "chat_ui": 0,
        }
        forbidden_all: set[str] = set()
        total_text_chars = 0
        total_visual_hits = 0
        low_conf_pages: list[int] = []
        anchor_uncovered_pages: list[int] = []
        chat_suspected_pages: list[int] = []
        chat_mode_out = ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE
        ocr_ms_total = 0
        vision_ms_total = 0
        redact_ms_total = 0
        write_ms_total = 0
        page_count = 0
        per_page_mode: list[str] = []
        preview_rgb: NDArray[np.uint8] | None = None

        if out_ext == ".pdf":
            # Multi-frame TIFF -> streaming frame-by-frame redaction into clean multi-page PDF
            def _redacted_frames() -> Iterator[PageFrame]:
                nonlocal total_text_chars, total_visual_hits, chat_mode_out
                nonlocal ocr_ms_total, vision_ms_total, redact_ms_total, page_count
                for frame in frames_iter:
                    (
                        polys,
                        hits,
                        forb,
                        t_chars,
                        low_conf,
                        anc_uncov,
                        chat_susp,
                        c_mode,
                        ocr_ms,
                        vis_ms,
                    ) = self._run_image_frame_detectors(
                        frame.rgb_array, force_chat=force_chat, auto_chat=auto_chat
                    )
                    t_red = time.perf_counter()
                    paint_polygons_black(frame.rgb_array, polys)
                    redact_ms_total += int((time.perf_counter() - t_red) * 1000)

                    for k, v in hits.items():
                        hits_total[k] += v
                    forbidden_all.update(forb)
                    total_text_chars += t_chars
                    total_visual_hits += hits["zxing"] + hits["yunet"] + hits["chat_ui"]
                    page_num = frame.index + 1
                    if low_conf:
                        low_conf_pages.append(page_num)
                    if anc_uncov:
                        anchor_uncovered_pages.append(page_num)
                    if chat_susp:
                        chat_suspected_pages.append(page_num)
                    chat_mode_out = c_mode
                    ocr_ms_total += ocr_ms
                    vision_ms_total += vis_ms
                    page_count += 1
                    per_page_mode.append(f"raster_{int(round(frame.source_dpi))}dpi")
                    yield frame

            t_wr = time.perf_counter()
            build_clean_pdf_from_frames(_redacted_frames(), tmp_output_path)
            write_ms_total = int((time.perf_counter() - t_wr) * 1000)
        else:
            frame = next(frames_iter)
            (
                polys,
                hits,
                forb,
                t_chars,
                low_conf,
                anc_uncov,
                chat_susp,
                c_mode,
                ocr_ms,
                vis_ms,
            ) = self._run_image_frame_detectors(
                frame.rgb_array, force_chat=force_chat, auto_chat=auto_chat
            )
            t_red = time.perf_counter()
            paint_polygons_black(frame.rgb_array, polys)
            redact_ms_total = int((time.perf_counter() - t_red) * 1000)

            t_wr = time.perf_counter()
            save_clean_image(frame.rgb_array, tmp_output_path, out_ext)
            write_ms_total = int((time.perf_counter() - t_wr) * 1000)
            preview_rgb = frame.rgb_array

            hits_total = hits
            forbidden_all = forb
            total_text_chars = t_chars
            total_visual_hits = hits["zxing"] + hits["yunet"] + hits["chat_ui"]
            if low_conf:
                low_conf_pages.append(1)
            if anc_uncov:
                anchor_uncovered_pages.append(1)
            if chat_susp:
                chat_suspected_pages.append(1)
            chat_mode_out = c_mode
            ocr_ms_total = ocr_ms
            vision_ms_total = vis_ms
            page_count = 1
            per_page_mode = [f"raster_{int(round(frame.source_dpi))}dpi"]

        review_reasons, review_pages = _aggregate_review_reasons(
            total_text_chars=total_text_chars,
            total_visual_hits=total_visual_hits,
            low_conf_pages=low_conf_pages,
            anchor_uncovered_pages=anchor_uncovered_pages,
            chat_suspected_pages=chat_suspected_pages,
        )
        route_target = RouteTarget.REVIEW_NEEDED if review_reasons else RouteTarget.OUTPUT

        result = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=input_sha256_prefix,
            input_ext=input_ext,
            output_filename=None,
            entry_mode=entry_mode,
            route_target=route_target,
            review_reasons=review_reasons,
            review_pages=review_pages,
            page_count=page_count,
            per_page_mode=per_page_mode,
            chat_ui_mode=chat_mode_out,
            hits_by_rule=hits_total,
            stage_latency_ms={
                "decode": decode_ms,
                "ocr": ocr_ms_total,
                "vision": vision_ms_total,
                "redact": redact_ms_total,
                "write": write_ms_total,
            },
        )
        forbidden_all.update(self._custom_words)
        return ProcessOutcome(
            result=result,
            out_ext=out_ext,
            forbidden_tokens=forbidden_all,
            preview_rgb=preview_rgb,
        )

    def _process_pdf_stream(
        self,
        *,
        stream: BinaryIO,
        input_ext: str,
        run_tag: str,
        input_sha256_prefix: str,
        entry_mode: EntryMode,
        force_chat: bool,
        tmp_output_path: Path,
        auto_chat: bool | None = None,
    ) -> ProcessOutcome:
        t_dec = time.perf_counter()
        doc = open_pdf_checked(stream)
        decode_ms = int((time.perf_counter() - t_dec) * 1000)

        hits_total = {
            "regex": 0,
            "custom_word": 0,
            "label_obb": 0,
            "zxing": 0,
            "yunet": 0,
            "chat_ui": 0,
        }
        forbidden_all: set[str] = set()
        total_text_chars = 0
        total_visual_hits = 0
        low_conf_pages: list[int] = []
        anchor_uncovered_pages: list[int] = []
        chat_suspected_pages: list[int] = []
        ocr_ms_total = 0
        vision_ms_total = 0
        per_page_mode: list[str] = []
        per_page_polys_pt: list[list[Polygon]] = []
        pre_rendered_rgb: dict[int, NDArray[np.uint8]] = {}

        try:
            xref_refcounts = compute_document_image_refcounts(doc)
            xref_rgb_cache: dict[int, NDArray[np.uint8] | None] = {}
            # Document-level xref detection cache: repeated header logos scanned only once
            xref_visual_hit_cache: dict[int, list[RawBox]] = {}

            per_page_polys_pt = [[] for _ in range(doc.page_count)]
            raster_jobs: list[
                tuple[
                    int,
                    int,
                    float,
                    float,
                    NDArray[np.uint8],
                    list[RawBox],
                    set[str],
                    int,
                ]
            ] = []

            for page_idx in range(doc.page_count):
                page = doc[page_idx]
                page_w, page_h = float(page.rect.width), float(page.rect.height)
                tokens, visible_chars, has_tr3 = extract_native_text_tokens(page)
                embedded_imgs = extract_dedup_embedded_images(doc, page, xref_rgb_cache)

                # Run native text detectors first (zero ONNX overhead on electronic PDFs!)
                regex_boxes, regex_forb = detect_regex_pii(tokens)
                word_boxes, word_forb = detect_wordlist_pii(
                    tokens, self._custom_words, self._allowlist
                )
                label_boxes, label_forb, strong_anchors = detect_form_fields(
                    tokens, (int(round(page_h)), int(round(page_w))), self._cfg
                )
                native_raw = regex_boxes + word_boxes + label_boxes
                has_rotated_obb = any(not is_axis_aligned_polygon(b.polygon) for b in native_raw)

                # Pre-classify before scanning embedded images so scanned pages (Conditions 1-3)
                # do not run YuNet + ZXing twice (once on embedded image, once on raster page).
                hit_image_xrefs: set[int] = set()
                embedded_vis_boxes_pt: list[RawBox] = []
                mode = classify_pdf_page(
                    doc=doc,
                    page=page,
                    tokens=tokens,
                    visible_chars=visible_chars,
                    has_tr3=has_tr3,
                    embedded_images=embedded_imgs,
                    hit_image_xrefs=hit_image_xrefs,
                    has_rotated_obb=has_rotated_obb,
                    xref_refcounts=xref_refcounts,
                    cfg=self._cfg,
                )

                if mode == "native_redact" and embedded_imgs:
                    t_vis = time.perf_counter()
                    for img_info in embedded_imgs:
                        if img_info.xref not in xref_visual_hit_cache:
                            img_rgb = xref_rgb_cache.get(img_info.xref)
                            if img_rgb is not None:
                                vis_hits = self._vision.detect_barcodes(
                                    img_rgb
                                ) + self._vision.detect_faces(img_rgb)
                                xref_visual_hit_cache[img_info.xref] = vis_hits
                            else:
                                xref_visual_hit_cache[img_info.xref] = []

                        cached_hits = xref_visual_hit_cache[img_info.xref]
                        if cached_hits:
                            hit_image_xrefs.add(img_info.xref)
                            bx0, by0, bx1, by1 = img_info.bbox
                            sx = (bx1 - bx0) / float(max(img_info.width, 1))
                            sy = (by1 - by0) / float(max(img_info.height, 1))
                            for vh in cached_hits:
                                mapped_poly: Polygon = (
                                    (bx0 + vh.polygon[0][0] * sx, by0 + vh.polygon[0][1] * sy),
                                    (bx0 + vh.polygon[1][0] * sx, by0 + vh.polygon[1][1] * sy),
                                    (bx0 + vh.polygon[2][0] * sx, by0 + vh.polygon[2][1] * sy),
                                    (bx0 + vh.polygon[3][0] * sx, by0 + vh.polygon[3][1] * sy),
                                )
                                embedded_vis_boxes_pt.append(
                                    RawBox(
                                        polygon=mapped_poly,
                                        rule_tag=vh.rule_tag,
                                        confidence=vh.confidence,
                                        coord_space="pdf_pt",
                                        metadata=dict(vh.metadata),
                                    )
                                )
                    vision_ms_total += int((time.perf_counter() - t_vis) * 1000)

                    if hit_image_xrefs:
                        mode = classify_pdf_page(
                            doc=doc,
                            page=page,
                            tokens=tokens,
                            visible_chars=visible_chars,
                            has_tr3=has_tr3,
                            embedded_images=embedded_imgs,
                            hit_image_xrefs=hit_image_xrefs,
                            has_rotated_obb=has_rotated_obb,
                            xref_refcounts=xref_refcounts,
                            cfg=self._cfg,
                        )
                per_page_mode.append(mode)

                if mode == "native_redact":
                    vector_vis_boxes_pt: list[RawBox] = []
                    try:
                        clip_rect = find_vector_barcode_clip_rect(page)
                    except Exception:
                        clip_rect = None
                    if clip_rect is not None:
                        t_vec = time.perf_counter()
                        vec_dpi = 144
                        vec_rgb = render_pdf_page_rgb(page, vec_dpi, clip=clip_rect)
                        vec_hits = self._vision.detect_barcodes(vec_rgb)
                        del vec_rgb
                        if vec_hits:
                            inv_vec = 72.0 / float(vec_dpi)
                            ox = float(clip_rect.x0)
                            oy = float(clip_rect.y0)
                            for vh in vec_hits:
                                vector_vis_boxes_pt.append(
                                    RawBox(
                                        polygon=(
                                            (
                                                ox + vh.polygon[0][0] * inv_vec,
                                                oy + vh.polygon[0][1] * inv_vec,
                                            ),
                                            (
                                                ox + vh.polygon[1][0] * inv_vec,
                                                oy + vh.polygon[1][1] * inv_vec,
                                            ),
                                            (
                                                ox + vh.polygon[2][0] * inv_vec,
                                                oy + vh.polygon[2][1] * inv_vec,
                                            ),
                                            (
                                                ox + vh.polygon[3][0] * inv_vec,
                                                oy + vh.polygon[3][1] * inv_vec,
                                            ),
                                        ),
                                        rule_tag=vh.rule_tag,
                                        confidence=vh.confidence,
                                        coord_space="pdf_pt",
                                        metadata=dict(vh.metadata),
                                    )
                                )
                        vision_ms_total += int((time.perf_counter() - t_vec) * 1000)

                    all_page_raw = native_raw + embedded_vis_boxes_pt + vector_vis_boxes_pt
                    for b in all_page_raw:
                        if b.rule_tag in hits_total:
                            hits_total[b.rule_tag] += 1
                    forbidden_all |= regex_forb | word_forb | label_forb
                    total_text_chars += visible_chars
                    total_visual_hits += len(embedded_vis_boxes_pt) + len(vector_vis_boxes_pt)
                    if _has_uncovered_strong_anchor(strong_anchors, all_page_raw):
                        anchor_uncovered_pages.append(page_idx + 1)
                    per_page_polys_pt[page_idx] = normalize_boxes(
                        all_page_raw,
                        page_w,
                        page_h,
                        self._cfg,
                        coord_space="pdf_pt",
                    )
                else:
                    dpi_m = re.search(r"raster_(\d+)dpi", mode)
                    dpi = int(dpi_m.group(1)) if dpi_m else self._cfg.pdf_raster_dpi_default
                    rgb = render_pdf_page_rgb(page, dpi)
                    pre_rendered_rgb[page_idx] = rgb
                    raster_jobs.append(
                        (
                            page_idx,
                            dpi,
                            page_w,
                            page_h,
                            rgb,
                            native_raw,
                            regex_forb | word_forb | label_forb,
                            visible_chars,
                        )
                    )

            if raster_jobs:
                raster_outputs = [
                    self._run_image_frame_detectors(
                        job[4],
                        force_chat=force_chat,
                        auto_chat=auto_chat,
                    )
                    for job in raster_jobs
                ]

                for (
                    page_idx,
                    dpi,
                    page_w,
                    page_h,
                    _rgb,
                    native_raw,
                    native_forb,
                    visible_chars,
                ), (
                    polys_px,
                    hits,
                    forb,
                    t_chars,
                    low_conf,
                    anc_uncov,
                    chat_susp,
                    _,
                    ocr_ms,
                    vis_ms,
                ) in zip(raster_jobs, raster_outputs, strict=True):
                    inv_scale = 72.0 / float(dpi)
                    polys_pt = [
                        (
                            (p[0][0] * inv_scale, p[0][1] * inv_scale),
                            (p[1][0] * inv_scale, p[1][1] * inv_scale),
                            (p[2][0] * inv_scale, p[2][1] * inv_scale),
                            (p[3][0] * inv_scale, p[3][1] * inv_scale),
                        )
                        for p in polys_px
                    ]
                    if native_raw:
                        polys_pt.extend(
                            normalize_boxes(
                                native_raw,
                                page_w,
                                page_h,
                                self._cfg,
                                coord_space="pdf_pt",
                            )
                        )

                    for k, v in hits.items():
                        hits_total[k] += v
                    forbidden_all |= forb | native_forb
                    total_text_chars += max(t_chars, visible_chars)
                    total_visual_hits += hits["zxing"] + hits["yunet"] + hits["chat_ui"]
                    if low_conf:
                        low_conf_pages.append(page_idx + 1)
                    if anc_uncov:
                        anchor_uncovered_pages.append(page_idx + 1)
                    if chat_susp:
                        chat_suspected_pages.append(page_idx + 1)
                    ocr_ms_total += ocr_ms
                    vision_ms_total += vis_ms
                    per_page_polys_pt[page_idx] = polys_pt

            t_red = time.perf_counter()
            redact_and_scrub_pdf(
                doc,
                per_page_mode,
                per_page_polys_pt,
                tmp_output_path,
                pre_rendered_rgb=pre_rendered_rgb,
            )
            redact_write_ms = int((time.perf_counter() - t_red) * 1000)
            page_count = doc.page_count
        finally:
            pre_rendered_rgb.clear()
            doc.close()

        review_reasons, review_pages = _aggregate_review_reasons(
            total_text_chars=total_text_chars,
            total_visual_hits=total_visual_hits,
            low_conf_pages=low_conf_pages,
            anchor_uncovered_pages=anchor_uncovered_pages,
            chat_suspected_pages=chat_suspected_pages,
        )
        route_target = RouteTarget.REVIEW_NEEDED if review_reasons else RouteTarget.OUTPUT

        result = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=input_sha256_prefix,
            input_ext=input_ext,
            output_filename=None,
            entry_mode=entry_mode,
            route_target=route_target,
            review_reasons=review_reasons,
            review_pages=review_pages,
            page_count=page_count,
            per_page_mode=per_page_mode,
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
            hits_by_rule=hits_total,
            stage_latency_ms={
                "decode": decode_ms,
                "ocr": ocr_ms_total,
                "vision": vision_ms_total,
                "redact": redact_write_ms,
                "write": 0,
            },
        )
        forbidden_all.update(self._custom_words)
        return ProcessOutcome(result=result, out_ext=".pdf", forbidden_tokens=forbidden_all)

    def process_stream(
        self,
        *,
        stream: BinaryIO,
        input_ext: str,
        run_tag: str,
        input_sha256_prefix: str,
        entry_mode: EntryMode,
        force_chat: bool,
        tmp_output_path: Path,
        auto_chat: bool | None = None,
    ) -> ProcessOutcome:
        if input_ext.lower() == ".pdf":
            return self._process_pdf_stream(
                stream=stream,
                input_ext=input_ext.lower(),
                run_tag=run_tag,
                input_sha256_prefix=input_sha256_prefix,
                entry_mode=entry_mode,
                force_chat=force_chat,
                tmp_output_path=tmp_output_path,
                auto_chat=auto_chat,
            )
        return self._process_image_stream(
            stream=stream,
            input_ext=input_ext.lower(),
            run_tag=run_tag,
            input_sha256_prefix=input_sha256_prefix,
            entry_mode=entry_mode,
            force_chat=force_chat,
            tmp_output_path=tmp_output_path,
            auto_chat=auto_chat,
        )


def _aggregate_review_reasons(
    *,
    total_text_chars: int,
    total_visual_hits: int,
    low_conf_pages: list[int],
    anchor_uncovered_pages: list[int],
    chat_suspected_pages: list[int],
) -> tuple[list[ReviewReason], dict[str, list[int]]]:
    reasons: list[ReviewReason] = []
    pages_map: dict[str, list[int]] = {}
    if total_text_chars == 0 and total_visual_hits == 0:
        reasons.append(ReviewReason.DOC_ZERO_CONTENT)
    if low_conf_pages:
        reasons.append(ReviewReason.HEADER_OR_PAGE_LOW_OCR_CONF)
        pages_map[ReviewReason.HEADER_OR_PAGE_LOW_OCR_CONF.value] = sorted(set(low_conf_pages))
    if anchor_uncovered_pages:
        reasons.append(ReviewReason.ANCHOR_WITHOUT_REDACTION)
        pages_map[ReviewReason.ANCHOR_WITHOUT_REDACTION.value] = sorted(
            set(anchor_uncovered_pages)
        )
    if chat_suspected_pages:
        reasons.append(ReviewReason.CHAT_UI_SUSPECTED_UNROUTED)
        pages_map[ReviewReason.CHAT_UI_SUSPECTED_UNROUTED.value] = sorted(
            set(chat_suspected_pages)
        )
    return reasons, pages_map
