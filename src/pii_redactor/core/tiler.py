"""2D grid and content-aware low-energy seam vertical tiler + cross-tile NMS."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import cv2
import numpy as np
from numpy.typing import NDArray

from pii_redactor.config import PolicyConfig
from pii_redactor.types import Polygon, RawBox


@dataclass(frozen=True)
class Tile:
    """One cropped RGB tile with its top-left offset in the full image."""

    x0: int
    y0: int
    x1: int
    y1: int
    rgb_slice: NDArray[np.uint8]


def _find_best_seam_cut(
    gray: NDArray[np.uint8],
    y_nom: int,
    search_px: int,
) -> tuple[int, bool]:
    """Search [y_nom - search_px, y_nom + search_px] for the lowest horizontal edge energy row.

    Returns (best_y, is_clean_blank_seam).
    """
    h = gray.shape[0]
    lo = max(1, y_nom - search_px)
    hi = min(h - 2, y_nom + search_px)
    if hi <= lo:
        return min(max(1, y_nom), h - 1), False

    band = gray[lo - 1 : hi + 2, :].astype(np.int16)
    # Edge energy per row: mean abs diff horizontally + vertically
    dx = np.abs(band[1:-1, 1:] - band[1:-1, :-1]).mean(axis=1)
    dy = np.abs(band[2:, :] - band[:-2, :]).mean(axis=1)
    energy = dx + dy

    # Smooth over 5-pixel band so a true blank gap wins over a 1px lucky line
    kernel = np.ones(5, dtype=np.float32) / 5.0
    smoothed = np.convolve(energy, kernel, mode="same")
    best_rel = int(np.argmin(smoothed))
    best_energy = float(smoothed[best_rel])
    best_y = lo + best_rel
    is_blank_seam = best_energy < 3.5
    return best_y, is_blank_seam


def _iter_vertical_seam_tiles(
    rgb: NDArray[np.uint8],
    cfg: PolicyConfig,
    x0: int,
    x1: int,
) -> Iterator[Tile]:
    h, w_slice = rgb.shape[0], x1 - x0
    win_h = min(int(2.0 * w_slice), cfg.tile_max_h)
    if win_h <= 0:
        win_h = cfg.tile_max_h
    if h <= win_h:
        yield Tile(x0=x0, y0=0, x1=x1, y1=h, rgb_slice=rgb[:, x0:x1])
        return

    gray: NDArray[np.uint8] = np.asarray(
        cv2.cvtColor(rgb[:, x0:x1], cv2.COLOR_RGB2GRAY), dtype=np.uint8
    )
    normal_overlap = min(96, max(32, int(0.08 * w_slice)))
    fallback_overlap = min(int(0.45 * w_slice), cfg.fallback_overlap_max)

    y_start = 0
    while y_start < h:
        y_nom = y_start + win_h
        if y_nom >= h:
            yield Tile(x0=x0, y0=y_start, x1=x1, y1=h, rgb_slice=rgb[y_start:h, x0:x1])
            break

        seam_y, is_clean = _find_best_seam_cut(gray, y_nom, cfg.seam_search_px)
        y_end = min(h, max(y_start + 256, seam_y))
        yield Tile(x0=x0, y0=y_start, x1=x1, y1=y_end, rgb_slice=rgb[y_start:y_end, x0:x1])

        if y_end >= h:
            break

        overlap = normal_overlap if is_clean else fallback_overlap
        next_y = max(y_start + 128, y_end - overlap)
        if next_y <= y_start:
            next_y = y_end
        y_start = next_y


def iter_tiles(rgb: NDArray[np.uint8], cfg: PolicyConfig) -> Iterator[Tile]:
    """Yield full image or 2D grid / content-aware vertical seam tiles."""
    h, w = rgb.shape[:2]
    is_long = (h / max(w, 1)) > cfg.tile_aspect_threshold
    needs_x_split = w > cfg.tile_max_side

    if not is_long and not needs_x_split and h <= cfg.tile_max_h:
        yield Tile(x0=0, y0=0, x1=w, y1=h, rgb_slice=rgb)
        return

    if not needs_x_split:
        yield from _iter_vertical_seam_tiles(rgb, cfg, 0, w)
        return

    # 2D grid tiling for ultra-wide images (W > 3000)
    x_overlap = min(int(0.15 * cfg.tile_max_side), cfg.fallback_overlap_max)
    x_step = max(256, cfg.tile_max_side - x_overlap)
    x_starts: list[int] = []
    cur_x = 0
    while cur_x < w:
        x_starts.append(cur_x)
        if cur_x + cfg.tile_max_side >= w:
            break
        cur_x += x_step

    for xs in x_starts:
        xe = min(w, xs + cfg.tile_max_side)
        yield from _iter_vertical_seam_tiles(rgb, cfg, xs, xe)


def _poly_aabb(poly: Polygon) -> tuple[float, float, float, float]:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return (min(xs), min(ys), max(xs), max(ys))


def _aabb_iou(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = area_a + area_b - inter
    return inter / denom if denom > 0.0 else 0.0


def merge_tiled_boxes(boxes: list[RawBox], iou_threshold: float = 0.5) -> list[RawBox]:
    """Deduplicate overlapping RawBoxes emitted across adjacent tiles via per-rule IoU NMS."""
    if len(boxes) <= 1:
        return list(boxes)

    # Sort by confidence desc, then area desc
    def _sort_key(box: RawBox) -> tuple[float, float]:
        x0, y0, x1, y1 = _poly_aabb(box.polygon)
        return (box.confidence, (x1 - x0) * (y1 - y0))

    ordered = sorted(boxes, key=_sort_key, reverse=True)
    kept: list[RawBox] = []
    kept_aabbs: list[tuple[float, float, float, float]] = []

    for box in ordered:
        aabb = _poly_aabb(box.polygon)
        duplicate = False
        for k_box, k_aabb in zip(kept, kept_aabbs, strict=True):
            if k_box.coord_space != box.coord_space:
                continue
            if k_box.rule_tag != box.rule_tag:
                continue
            if _aabb_iou(aabb, k_aabb) >= iou_threshold:
                duplicate = True
                break
        if not duplicate:
            kept.append(box)
            kept_aabbs.append(aabb)

    return kept
