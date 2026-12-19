"""Cross-token normalized checksum regex detector and exact substring polygon slicer."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from pii_redactor.types import Point, Polygon, RawBox, TextToken

# 18-digit Chinese ID Mod 11-2 weights & checksum map
_ID_WEIGHTS: tuple[int, ...] = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK_CHARS = "10X98765432"

# Unified Social Credit Code (GB 32100-2015) Mod 31 alphabet & weights
_USCC_CHARS = "0123456789ABCDEFGHJKLMNPQRTUWXY"
_USCC_WEIGHTS: tuple[int, ...] = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)

_ID_CARD_RE = re.compile(
    r"(?<![0-9A-Za-z])([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?![0-9A-Za-z])"
)
_BANK_CARD_RE = re.compile(r"(?<!\d)(\d{16,19})(?!\d)")
_MOBILE_RE = re.compile(r"(?<!\d)((?:\+?86)?1[3-9]\d{9})(?!\d)")
_LANDLINE_RE = re.compile(r"(?<!\d)(0\d{2,3}-\d{7,8})(?!\d)")
_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_USCC_RE = re.compile(
    r"(?<![0-9A-Za-z])([0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10})(?![0-9A-Za-z])"
)

_CONTEXT_LABEL_RE = re.compile(
    r"(?:医保号|社保号|微信号|微信|病案号|门诊号|住院号|体检号|条码号|卡号)"
)
_CONTEXT_VALUE_RE = re.compile(r"[A-Za-z0-9_-]{6,24}")


def is_valid_cn_id(value: str) -> bool:
    """Validate 18-digit Chinese Resident ID with GB 11643-1999 Mod 11-2 checksum."""
    if len(value) != 18:
        return False
    body = value[:17]
    if not body.isdigit():
        return False
    total = sum(int(ch) * w for ch, w in zip(body, _ID_WEIGHTS, strict=True))
    expected = _ID_CHECK_CHARS[total % 11]
    return value[17].upper() == expected


def is_valid_luhn(digits: str) -> bool:
    """Validate 16-19 digit bank card number with Luhn algorithm."""
    if not (16 <= len(digits) <= 19) or not digits.isdigit():
        return False
    if len(set(digits)) == 1:
        return False
    total = 0
    rev = digits[::-1]
    for idx, ch in enumerate(rev):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def is_valid_uscc(code: str) -> bool:
    """Validate 18-character Chinese Unified Social Credit Code (Mod 31)."""
    if len(code) != 18:
        return False
    total = 0
    for ch, w in zip(code[:17], _USCC_WEIGHTS, strict=True):
        idx = _USCC_CHARS.find(ch)
        if idx < 0:
            return False
        total += idx * w
    rem = 31 - (total % 31)
    check_idx = 0 if rem == 31 else rem
    return check_idx < len(_USCC_CHARS) and code[17] == _USCC_CHARS[check_idx]


def _char_display_weight(ch: str) -> float:
    return 2.0 if ord(ch) > 127 else 1.0


def _lerp(p0: Point, p1: Point, t: float) -> Point:
    return (p0[0] + (p1[0] - p0[0]) * t, p0[1] + (p1[1] - p0[1]) * t)


def slice_token_polygon(token: TextToken, start_idx: int, end_idx: int) -> Polygon:
    """Map substring [start_idx, end_idx) inside a TextToken to an exact polygon."""
    n = len(token.text)
    s = max(0, min(start_idx, n))
    e = max(s + 1, min(end_idx, n)) if n > 0 else 0
    if n == 0 or (s == 0 and e >= n):
        return token.polygon

    if token.char_bboxes is not None and len(token.char_bboxes) == n:
        subset = token.char_bboxes[s:e]
        x0 = min(b[0] for b in subset)
        y0 = min(b[1] for b in subset)
        x1 = max(b[2] for b in subset)
        y1 = max(b[3] for b in subset)
        return ((x0, y0), (x1, y0), (x1, y1), (x0, y1))

    weights = [_char_display_weight(c) for c in token.text]
    total_w = sum(weights) or 1.0
    t0 = sum(weights[:s]) / total_w
    t1 = sum(weights[:e]) / total_w

    tl, tr, br, bl = token.polygon
    new_tl = _lerp(tl, tr, t0)
    new_tr = _lerp(tl, tr, t1)
    new_bl = _lerp(bl, br, t0)
    new_br = _lerp(bl, br, t1)
    return (new_tl, new_tr, new_br, new_bl)


def token_char_height(token: TextToken) -> float:
    tl, _, _, bl = token.polygon
    return max(1.0, math.hypot(bl[0] - tl[0], bl[1] - tl[1]))


def token_aabb(token: TextToken) -> tuple[float, float, float, float]:
    xs = [p[0] for p in token.polygon]
    ys = [p[1] for p in token.polygon]
    return (min(xs), min(ys), max(xs), max(ys))


@dataclass(frozen=True)
class MergedLine:
    """Adjacent same-line tokens merged for cross-token regex/wordlist matching."""

    tokens: list[TextToken]
    raw_text: str
    char_map: list[tuple[int, int]]  # index in raw_text -> (token_idx_in_line, local_char_idx)


def build_merged_lines(tokens: list[TextToken]) -> list[MergedLine]:
    """Group horizontally adjacent same-line tokens into MergedLines."""
    if not tokens:
        return []

    indexed = [
        (idx, tok, token_aabb(tok), token_char_height(tok)) for idx, tok in enumerate(tokens)
    ]
    indexed.sort(key=lambda item: (item[2][1], item[2][0]))

    groups: list[list[tuple[int, TextToken, tuple[float, float, float, float], float]]] = []
    for item in indexed:
        _, _, aabb, ch_h = item
        placed = False
        for grp in groups:
            ref_aabb = grp[-1][2]
            ref_h = grp[-1][3]
            y_overlap = min(aabb[3], ref_aabb[3]) - max(aabb[1], ref_aabb[1])
            min_h = max(1.0, min(ch_h, ref_h))
            if y_overlap / min_h >= 0.45:
                grp.append(item)
                placed = True
                break
        if not placed:
            groups.append([item])

    merged_lines: list[MergedLine] = []
    for grp in groups:
        grp.sort(key=lambda item: item[2][0])
        sub_runs: list[list[TextToken]] = [[grp[0][1]]]
        prev_aabb = grp[0][2]
        prev_h = grp[0][3]
        for _, tok, aabb, ch_h in grp[1:]:
            gap = aabb[0] - prev_aabb[2]
            if gap <= 2.5 * max(prev_h, ch_h):
                sub_runs[-1].append(tok)
            else:
                sub_runs.append([tok])
            prev_aabb = aabb
            prev_h = ch_h

        for run in sub_runs:
            chars: list[str] = []
            cmap: list[tuple[int, int]] = []
            for t_i, tok in enumerate(run):
                if t_i > 0:
                    chars.append(" ")
                    cmap.append((-1, -1))
                for c_i, ch in enumerate(tok.text):
                    chars.append(ch)
                    cmap.append((t_i, c_i))
            merged_lines.append(MergedLine(tokens=run, raw_text="".join(chars), char_map=cmap))

    return merged_lines


def _emit_boxes_for_raw_span(
    line: MergedLine,
    raw_start: int,
    raw_end: int,
    rule_tag: str,
    subtype: str,
) -> list[RawBox]:
    """Convert a character span on a MergedLine into one RawBox per covered token."""
    per_token_bounds: dict[int, list[int]] = {}
    for pos in range(max(0, raw_start), min(len(line.char_map), raw_end)):
        t_i, c_i = line.char_map[pos]
        if t_i < 0:
            continue
        if t_i not in per_token_bounds:
            per_token_bounds[t_i] = [c_i, c_i + 1]
        else:
            per_token_bounds[t_i][0] = min(per_token_bounds[t_i][0], c_i)
            per_token_bounds[t_i][1] = max(per_token_bounds[t_i][1], c_i + 1)

    boxes: list[RawBox] = []
    for t_i, (s_idx, e_idx) in per_token_bounds.items():
        tok = line.tokens[t_i]
        poly = slice_token_polygon(tok, s_idx, e_idx)
        boxes.append(
            RawBox(
                polygon=poly,
                rule_tag=rule_tag,
                confidence=tok.confidence,
                coord_space=tok.coord_space,
                metadata={"subtype": subtype},
            )
        )
    return boxes


def _build_normalized_with_map(raw_text: str) -> tuple[str, list[int]]:
    """Strip spaces/hyphens for cross-token matching while tracking raw_text indices."""
    norm_chars: list[str] = []
    norm_to_raw: list[int] = []
    for idx, ch in enumerate(raw_text):
        if ch in (" ", "\t", "-", "\u3000", "\u00a0"):
            continue
        norm_chars.append(ch)
        norm_to_raw.append(idx)
    return "".join(norm_chars), norm_to_raw


def detect_regex_pii(tokens: list[TextToken]) -> tuple[list[RawBox], set[str]]:
    """Run strong-format checksum regexes and context-constrained IDs over unified TextTokens."""
    boxes: list[RawBox] = []
    forbidden: set[str] = set()
    lines = build_merged_lines(tokens)

    for line in lines:
        norm_text, norm_to_raw = _build_normalized_with_map(line.raw_text)
        if not norm_text:
            continue

        def _record_norm_match(
            start: int,
            end: int,
            subtype: str,
            matched_str: str,
            *,
            cur_line: MergedLine = line,
            cur_map: list[int] = norm_to_raw,
        ) -> None:
            raw_s = cur_map[start]
            raw_e = cur_map[end - 1] + 1
            boxes.extend(_emit_boxes_for_raw_span(cur_line, raw_s, raw_e, "regex", subtype))
            forbidden.add(matched_str)
            forbidden.add(cur_line.raw_text[raw_s:raw_e].strip())

        # 1. 18-digit Chinese ID (Mod 11-2)
        for m in _ID_CARD_RE.finditer(norm_text):
            val = m.group(1)
            if is_valid_cn_id(val):
                _record_norm_match(m.start(1), m.end(1), "cn_id", val)

        # 2. 16-19 digit Bank Card (Luhn)
        for m in _BANK_CARD_RE.finditer(norm_text):
            val = m.group(1)
            if is_valid_luhn(val):
                _record_norm_match(m.start(1), m.end(1), "bank_card", val)

        # 3. Mobile Phone (+86 / 86 optional)
        for m in _MOBILE_RE.finditer(norm_text):
            val = m.group(1)
            _record_norm_match(m.start(1), m.end(1), "mobile", val)

        # 4. USCC (Mod 31)
        for m in _USCC_RE.finditer(norm_text):
            val = m.group(1)
            if is_valid_uscc(val):
                _record_norm_match(m.start(1), m.end(1), "uscc", val)

        # 5. Landline & Email on raw_text (preserving separators)
        for m in _LANDLINE_RE.finditer(line.raw_text):
            boxes.extend(_emit_boxes_for_raw_span(line, m.start(1), m.end(1), "regex", "landline"))
            forbidden.add(m.group(1))

        for m in _EMAIL_RE.finditer(line.raw_text):
            boxes.extend(_emit_boxes_for_raw_span(line, m.start(1), m.end(1), "regex", "email"))
            forbidden.add(m.group(1))

    # 6. Context-label constrained PII (医保号/社保号/微信号/病案号 etc.)
    aabbs = [token_aabb(t) for t in tokens]
    heights = [token_char_height(t) for t in tokens]
    for i, tok in enumerate(tokens):
        label_match = _CONTEXT_LABEL_RE.search(tok.text)
        if not label_match:
            continue

        # 6a. Value inside the same token after the label
        tail = tok.text[label_match.end() :]
        val_m = _CONTEXT_VALUE_RE.search(tail)
        if val_m:
            s = label_match.end() + val_m.start()
            e = label_match.end() + val_m.end()
            boxes.append(
                RawBox(
                    polygon=slice_token_polygon(tok, s, e),
                    rule_tag="regex",
                    confidence=tok.confidence,
                    coord_space=tok.coord_space,
                    metadata={"subtype": "context_id"},
                )
            )
            forbidden.add(val_m.group(0))
            continue

        # 6b. Value in adjacent right (<= 6*char_h) or below (<= 2*char_h) token
        lx0, ly0, lx1, ly1 = aabbs[i]
        ch_h = heights[i]
        for j, cand in enumerate(tokens):
            if j == i:
                continue
            cx0, cy0, cx1, cy1 = aabbs[j]
            same_row = (min(ly1, cy1) - max(ly0, cy0)) >= 0.4 * ch_h
            right_near = same_row and (0.0 <= (cx0 - lx1) <= 6.0 * ch_h)
            below_near = (
                (0.0 <= (cy0 - ly1) <= 2.0 * ch_h)
                and (cx0 <= lx1 + 2.0 * ch_h)
                and (cx1 >= lx0 - 2.0 * ch_h)
            )
            if not (right_near or below_near):
                continue
            for vm in _CONTEXT_VALUE_RE.finditer(cand.text):
                boxes.append(
                    RawBox(
                        polygon=slice_token_polygon(cand, vm.start(), vm.end()),
                        rule_tag="regex",
                        confidence=cand.confidence,
                        coord_space=cand.coord_space,
                        metadata={"subtype": "context_id"},
                    )
                )
                forbidden.add(vm.group(0))
                break

    return boxes, forbidden
