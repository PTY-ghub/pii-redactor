"""Two-stage form printed-value capture and handwritten fill-zone OBB extension detector."""

from __future__ import annotations

import math
import re

from pii_redactor.config import PolicyConfig
from pii_redactor.detectors.regex_detector import (
    slice_token_polygon,
    token_aabb,
    token_char_height,
)
from pii_redactor.types import Point, Polygon, RawBox, TextToken

# High-sensitivity printed anchor labels (descending length)
_ALL_ANCHORS: tuple[str, ...] = tuple(
    sorted(
        (
            "患者姓名",
            "家庭住址",
            "联系地址",
            "就读学校",
            "身份证号",
            "受检者",
            "病案号",
            "门诊号",
            "住院号",
            "身份证",
            "姓名",
            "患者",
            "户名",
            "班级",
            "学号",
            "住址",
            "学校",
        ),
        key=len,
        reverse=True,
    )
)

_WIDE_ANCHORS: frozenset[str] = frozenset({"住址", "家庭住址", "联系地址", "学校", "就读学校"})

STRONG_ANCHORS: frozenset[str] = frozenset(
    {"姓名", "患者姓名", "患者", "身份证号", "身份证", "户名"}
)

_STOP_HEADER_TERMS: tuple[str, ...] = (
    "性别",
    "年龄",
    "出生",
    "日期",
    "时间",
    "科室",
    "床号",
    "医生",
    "成绩",
    "得分",
    "项目",
    "结果",
    "参考",
    "单位",
    "提示",
    "状态",
)

_PURE_LAB_VALUE_RE = re.compile(
    r"^[<>≤≥+-]?\d+(?:\.\d+)?(?:[-~]\d+(?:\.\d+)?)?"
    r"(?:%|mmol/L|g/L|U/L|mg/L|cm|mm|kg|mmHg|次/分|岁|分)?$",
    re.IGNORECASE,
)

_COLON_CHARS = (":", "：")


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _find_anchor_in_token(text: str) -> tuple[str, int, int] | None:
    """Find the first high-sensitivity anchor term inside a token."""
    for anchor in _ALL_ANCHORS:
        idx = text.find(anchor)
        if idx != -1:
            return anchor, idx, idx + len(anchor)
    return None


def _is_stop_or_numeric(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if _PURE_LAB_VALUE_RE.match(stripped):
        return True
    for stop in _STOP_HEADER_TERMS:
        if stripped.startswith(stop) or f"{stop}:" in stripped or f"{stop}：" in stripped:
            return True
    return False


def _find_stop_pos_in_tail(tail: str) -> int:
    best = len(tail)
    for stop in _STOP_HEADER_TERMS:
        idx = tail.find(stop)
        if idx != -1 and idx < best:
            best = idx
    return best


def _passes_context_gate(
    *,
    tok: TextToken,
    anchor_start: int,
    anchor_end: int,
    tok_idx: int,
    tokens: list[TextToken],
    aabbs: list[tuple[float, float, float, float]],
    heights: list[float],
    page_h: float,
    cfg: PolicyConfig,
) -> bool:
    """Exclude long-sentence embedded mentions; allow header/form label slots."""
    # Reject if immediately preceded by a CJK character inside the same token
    if anchor_start > 0 and _is_cjk(tok.text[anchor_start - 1]):
        return False

    lx0, ly0, lx1, ly1 = aabbs[tok_idx]
    ch_h = heights[tok_idx]

    # Reject if another CJK token sits tightly to the left within 1.2 * char_h on the same line
    if anchor_start == 0:
        for j, other in enumerate(tokens):
            if j == tok_idx:
                continue
            ox0, oy0, ox1, oy1 = aabbs[j]
            same_row = (min(ly1, oy1) - max(ly0, oy0)) >= 0.4 * ch_h
            gap_left = lx0 - ox1
            if same_row and -0.2 * ch_h <= gap_left <= 1.2 * ch_h:
                other_s = other.text.strip()
                if other_s and _is_cjk(other_s[-1]) and not _is_stop_or_numeric(other_s):
                    return False

    y_center = 0.5 * (ly0 + ly1)
    in_header = y_center < cfg.header_y_ratio * max(page_h, 1.0)
    tail = tok.text[anchor_end:].lstrip()
    has_colon = bool(tail) and tail[0] in _COLON_CHARS
    is_standalone_slot = anchor_end == len(tok.text.rstrip())

    return in_header or has_colon or is_standalone_slot


def _make_obb(
    origin: Point,
    v: Point,
    u: Point,
    start_along: float,
    end_along: float,
    half_h: float,
) -> Polygon:
    """Construct clockwise [TL, TR, BR, BL] rotated quad along unit axis v and downward normal u."""

    def _pt(s: float, t: float) -> Point:
        return (origin[0] + v[0] * s + u[0] * t, origin[1] + v[1] * s + u[1] * t)

    return (
        _pt(start_along, -half_h),
        _pt(end_along, -half_h),
        _pt(end_along, half_h),
        _pt(start_along, half_h),
    )


def _effective_char_height(tok: TextToken, fallback_h: float) -> float:
    """Use median single-char height when char_bboxes exist to prevent multi-line height blowup."""
    if tok.char_bboxes:
        char_hs = sorted(
            max(1.0, float(b[3] - b[1]))
            for b in tok.char_bboxes
            if (b[3] - b[1]) > 0.5
        )
        if char_hs:
            mid = len(char_hs) // 2
            return char_hs[mid]
    return fallback_h


def detect_form_fields(
    tokens: list[TextToken],
    page_shape: tuple[int, int],
    cfg: PolicyConfig,
) -> tuple[list[RawBox], set[str], list[tuple[TextToken, str]]]:
    """Detect form values (Stage A colon split + Stage B OBB capture/extension).

    Returns (raw_boxes, forbidden_tokens, matched_strong_anchors).
    """
    page_h, page_w = page_shape
    if not tokens:
        return [], set(), []

    aabbs = [token_aabb(t) for t in tokens]
    heights = [_effective_char_height(t, token_char_height(t)) for t in tokens]
    boxes: list[RawBox] = []
    forbidden: set[str] = set()
    strong_anchors: list[tuple[TextToken, str]] = []

    for i, tok in enumerate(tokens):
        found = _find_anchor_in_token(tok.text)
        if found is None:
            continue
        anchor, a_start, a_end = found

        if not _passes_context_gate(
            tok=tok,
            anchor_start=a_start,
            anchor_end=a_end,
            tok_idx=i,
            tokens=tokens,
            aabbs=aabbs,
            heights=heights,
            page_h=float(page_h),
            cfg=cfg,
        ):
            continue

        if anchor in STRONG_ANCHORS:
            strong_anchors.append((tok, anchor))

        # Stage A: Single-token colon split (e.g. "姓名：李四" or "姓名：李四 性别：男")
        after_anchor = tok.text[a_end:]
        colon_offset = -1
        for c in _COLON_CHARS:
            pos = after_anchor.find(c)
            if pos != -1 and (colon_offset == -1 or pos < colon_offset):
                colon_offset = pos

        if colon_offset != -1:
            val_start = a_end + colon_offset + 1
            tail = tok.text[val_start:]
            stop_rel = _find_stop_pos_in_tail(tail)
            val_slice = tail[:stop_rel]
            stripped_val = val_slice.strip()
            if stripped_val and not _PURE_LAB_VALUE_RE.match(stripped_val):
                leading_ws = len(val_slice) - len(val_slice.lstrip())
                trailing_ws = len(val_slice) - len(val_slice.rstrip())
                s_idx = val_start + leading_ws
                e_idx = val_start + len(val_slice) - trailing_ws
                boxes.append(
                    RawBox(
                        polygon=slice_token_polygon(tok, s_idx, e_idx),
                        rule_tag="label_obb",
                        confidence=tok.confidence,
                        coord_space=tok.coord_space,
                        metadata={"stage": "A", "anchor": anchor},
                    )
                )
                forbidden.add(stripped_val)
                continue

            # Stage A2: Blank or previously manually-redacted gap before an inline stop header
            # (e.g. "姓名：      性别：男") — truly redact the gap while protecting the stop header.
            if stop_rel > 0 and not stripped_val:
                gap_poly = slice_token_polygon(tok, val_start, val_start + stop_rel)
                g_tl, g_tr, g_br, g_bl = gap_poly
                gap_w = math.hypot(g_tr[0] - g_tl[0], g_tr[1] - g_tl[1])
                ch_h = heights[i]
                inset = 1.5 if tok.coord_space == "pdf_pt" else 4.0
                if gap_w >= 0.4 * ch_h and gap_w > inset + 1.0:
                    ratio = (gap_w - inset) / gap_w
                    safe_tr = (
                        g_tl[0] + (g_tr[0] - g_tl[0]) * ratio,
                        g_tl[1] + (g_tr[1] - g_tl[1]) * ratio,
                    )
                    safe_br = (
                        g_bl[0] + (g_br[0] - g_bl[0]) * ratio,
                        g_bl[1] + (g_br[1] - g_bl[1]) * ratio,
                    )
                    boxes.append(
                        RawBox(
                            polygon=(g_tl, safe_tr, safe_br, g_bl),
                            rule_tag="label_obb",
                            confidence=tok.confidence,
                            coord_space=tok.coord_space,
                            metadata={"stage": "A_gap", "anchor": anchor},
                        )
                    )
                    continue

        # Stage B: Adjacent printed value capture + handwritten blank OBB extension
        tl, tr, br, bl = tok.polygon
        dx = tr[0] - tl[0]
        dy = tr[1] - tl[1]
        norm = math.hypot(dx, dy)
        if norm < 1e-3:
            v: Point = (1.0, 0.0)
        else:
            v = (dx / norm, dy / norm)
        # Ensure v points generally rightward
        if v[0] < 0:
            v = (-v[0], -v[1])
        u: Point = (-v[1], v[0])  # downward normal in image/PDF y-down coords

        ch_h = heights[i]
        # Guard against multi-line / anomalous token polygons inflating box height
        if tok.coord_space == "pdf_pt":
            ch_h = min(ch_h, 22.0)
            max_half_h = min(0.75 * ch_h, 16.0)
        else:
            max_half_h = min(0.85 * ch_h, 0.08 * float(page_h))

        # Anchor baseline center using actual anchor char_bboxes when available
        if tok.char_bboxes and len(tok.char_bboxes) == len(tok.text) and a_end <= len(tok.text):
            anc_slice = tok.char_bboxes[a_start:a_end]
            anc_y_mid = 0.5 * (
                min(b[1] for b in anc_slice) + max(b[3] for b in anc_slice)
            )
            anc_x_right = max(b[2] for b in anc_slice)
            right_mid: Point = (anc_x_right, anc_y_mid)
        else:
            right_mid = (0.5 * (tr[0] + br[0]), 0.5 * (tr[1] + br[1]))
        center_mid: Point = (
            0.25 * (tl[0] + tr[0] + br[0] + bl[0]),
            0.25 * (tl[1] + tr[1] + br[1] + bl[1]),
        )

        max_w = (
            min(18.0 * ch_h, 0.55 * float(page_w))
            if anchor in _WIDE_ANCHORS
            else min(8.0 * ch_h, 0.28 * float(page_w))
        )
        right_space = float(page_w) - right_mid[0]

        if right_space < 1.5 * ch_h:
            # Mutually exclusive downward extension by 1 line (1.8 * ch_h)
            down_origin: Point = (
                center_mid[0] + u[0] * (1.2 * ch_h),
                center_mid[1] + u[1] * (1.2 * ch_h),
            )
            half_w = max(1.5 * ch_h, 0.5 * norm)
            poly = _make_obb(down_origin, v, u, -half_w, half_w, 0.9 * ch_h)
            boxes.append(
                RawBox(
                    polygon=poly,
                    rule_tag="label_obb",
                    confidence=tok.confidence,
                    coord_space=tok.coord_space,
                    metadata={"stage": "B_down", "anchor": anchor},
                )
            )
            continue

        # Project candidate tokens into anchor's local (v, u) coordinate frame
        corridor_items: list[tuple[float, float, TextToken]] = []
        for j, other in enumerate(tokens):
            if j == i:
                continue
            otl, otr, obr, obl = other.polygon
            o_cx = 0.25 * (otl[0] + otr[0] + obr[0] + obl[0])
            o_cy = 0.25 * (otl[1] + otr[1] + obr[1] + obl[1])
            rel_x = o_cx - right_mid[0]
            rel_y = o_cy - right_mid[1]
            proj_u = rel_x * u[0] + rel_y * u[1]
            if abs(proj_u) > 0.95 * ch_h:
                continue

            # Project all 4 corners along v to get exact along-axis span
            projs_v = [
                (pt[0] - right_mid[0]) * v[0] + (pt[1] - right_mid[1]) * v[1]
                for pt in other.polygon
            ]
            min_v, max_v = min(projs_v), max(projs_v)
            if max_v <= 0.0 or min_v > max_w:
                continue
            corridor_items.append((max(0.0, min_v), max_v, other))

        corridor_items.sort(key=lambda item: item[0])

        stop_limit = min(max_w, right_space)
        captured_printed_end = 0.0
        for min_v, max_v, other in corridor_items:
            if _is_stop_or_numeric(other.text):
                stop_limit = min(stop_limit, max(0.0, min_v - 2.0))
                break
            # Non-stop, non-pure-numeric printed token (including unknown names!)
            if min_v <= stop_limit:
                # Check if a stop header appears mid-token
                stop_rel = _find_stop_pos_in_tail(other.text)
                if stop_rel < len(other.text):
                    if stop_rel > 0:
                        val_text = other.text[:stop_rel].strip()
                        if val_text and not _PURE_LAB_VALUE_RE.match(val_text):
                            boxes.append(
                                RawBox(
                                    polygon=slice_token_polygon(other, 0, stop_rel),
                                    rule_tag="label_obb",
                                    confidence=other.confidence,
                                    coord_space=other.coord_space,
                                    metadata={"stage": "B_printed_partial", "anchor": anchor},
                                )
                            )
                            forbidden.add(val_text)
                    stop_limit = min(stop_limit, max(0.0, min_v - 2.0))
                    break

                captured_printed_end = max(captured_printed_end, min(max_v, stop_limit))
                forbidden.add(other.text.strip())

        if captured_printed_end > 2.0:
            # Printed value captured: cover cleanly from right_mid to printed value end
            end_along = min(captured_printed_end, stop_limit)
        else:
            # Blank handwritten slot: extend up to stop_limit (capped by max_w)
            end_along = stop_limit

        if end_along >= 0.4 * ch_h:
            poly = _make_obb(right_mid, v, u, 1.0, end_along, max_half_h)
            boxes.append(
                RawBox(
                    polygon=poly,
                    rule_tag="label_obb",
                    confidence=tok.confidence,
                    coord_space=tok.coord_space,
                    metadata={"stage": "B_obb", "anchor": anchor},
                )
            )

    return boxes, forbidden, strong_anchors
