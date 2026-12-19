"""Uniform-padding box normalizer (no step-width quantization)."""

from __future__ import annotations

import math

from pii_redactor.adapters.pdf_adapter import is_axis_aligned_polygon
from pii_redactor.config import PolicyConfig
from pii_redactor.types import Polygon, RawBox


def _expand_polygon(poly: Polygon, pad: float, page_w: float, page_h: float) -> Polygon:
    """Expand a clockwise [TL, TR, BR, BL] polygon outward by pad along its local axes."""
    if is_axis_aligned_polygon(poly):
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        x0 = max(0.0, min(xs) - pad)
        y0 = max(0.0, min(ys) - pad)
        x1 = min(page_w, max(xs) + pad)
        y1 = min(page_h, max(ys) + pad)
        return ((x0, y0), (x1, y0), (x1, y1), (x0, y1))

    tl, tr, br, bl = poly
    vx, vy = tr[0] - tl[0], tr[1] - tl[1]
    vn = math.hypot(vx, vy) or 1.0
    vx, vy = vx / vn, vy / vn
    ux, uy = bl[0] - tl[0], bl[1] - tl[1]
    un = math.hypot(ux, uy) or 1.0
    ux, uy = ux / un, uy / un

    def _clip(x: float, y: float) -> tuple[float, float]:
        return (max(0.0, min(page_w, x)), max(0.0, min(page_h, y)))

    return (
        _clip(tl[0] - vx * pad - ux * pad, tl[1] - vy * pad - uy * pad),
        _clip(tr[0] + vx * pad - ux * pad, tr[1] + vy * pad - uy * pad),
        _clip(br[0] + vx * pad + ux * pad, br[1] + vy * pad + uy * pad),
        _clip(bl[0] - vx * pad + ux * pad, bl[1] - vy * pad + uy * pad),
    )


def _should_merge_aabbs(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    tol: float = 1.0,
) -> bool:
    """Only merge overlapping boxes if their union does not inflate into unrelated empty space."""
    if a[2] + tol < b[0] or b[2] + tol < a[0] or a[3] + tol < b[1] or b[3] + tol < a[1]:
        return False
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
    iw = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    ih = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    covered = area_a + area_b - iw * ih
    union_area = (max(a[2], b[2]) - min(a[0], b[0])) * (max(a[3], b[3]) - min(a[1], b[1]))
    return union_area <= 1.15 * covered


def normalize_boxes(
    boxes: list[RawBox],
    page_w: float,
    page_h: float,
    cfg: PolicyConfig,
    *,
    coord_space: str = "pixel_px",
) -> list[Polygon]:
    """Expand RawBoxes by uniform cfg.pad_px and merge overlapping axis-aligned boxes.

    Never applies step-width quantization so adjacent lab values are never swallowed.
    """
    if not boxes:
        return []

    pad = float(cfg.pad_px) if coord_space == "pixel_px" else float(cfg.pad_px) * 72.0 / 220.0
    aabb_list: list[tuple[float, float, float, float]] = []
    rotated_list: list[Polygon] = []

    for box in boxes:
        expanded = _expand_polygon(box.polygon, pad, page_w, page_h)
        if is_axis_aligned_polygon(expanded):
            xs = [p[0] for p in expanded]
            ys = [p[1] for p in expanded]
            if max(xs) > min(xs) and max(ys) > min(ys):
                aabb_list.append((min(xs), min(ys), max(xs), max(ys)))
        else:
            rotated_list.append(expanded)

    # Iteratively merge overlapping axis-aligned rectangles
    merged: list[tuple[float, float, float, float]] = []
    for rect in aabb_list:
        cur = rect
        changed = True
        while changed:
            changed = False
            next_merged: list[tuple[float, float, float, float]] = []
            for existing in merged:
                if _should_merge_aabbs(cur, existing, tol=1.0):
                    cur = (
                        min(cur[0], existing[0]),
                        min(cur[1], existing[1]),
                        max(cur[2], existing[2]),
                        max(cur[3], existing[3]),
                    )
                    changed = True
                else:
                    next_merged.append(existing)
            merged = next_merged
        merged.append(cur)

    result: list[Polygon] = [((x0, y0), (x1, y0), (x1, y1), (x0, y1)) for x0, y0, x1, y1 in merged]
    result.extend(rotated_list)
    return result
