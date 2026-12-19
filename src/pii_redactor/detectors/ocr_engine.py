"""Lazy singleton offline RapidOCR wrapper with strict local model paths and thread caps."""

from __future__ import annotations

import logging
import os
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from pii_redactor.types import ModelPaths, Polygon, TextToken


def _order_polygon_clockwise(pts: list[list[float]]) -> Polygon:
    """Normalize 4-point polygon into strict clockwise [TL, TR, BR, BL] vertex order."""
    arr = np.asarray(pts, dtype=np.float64).reshape(4, 2)
    sums = arr.sum(axis=1)
    diffs = np.diff(arr, axis=1).reshape(4)
    tl = arr[int(np.argmin(sums))]
    br = arr[int(np.argmax(sums))]
    tr = arr[int(np.argmin(diffs))]
    bl = arr[int(np.argmax(diffs))]
    return (
        (float(tl[0]), float(tl[1])),
        (float(tr[0]), float(tr[1])),
        (float(br[0]), float(br[1])),
        (float(bl[0]), float(bl[1])),
    )


class OfflineOcrEngine:
    """Process-local lazy RapidOCR engine that never downloads models from the network."""

    def __init__(
        self,
        model_paths: ModelPaths,
        *,
        intra_op_num_threads: int | None = None,
    ) -> None:
        self._model_paths = model_paths
        self._intra_op_num_threads = intra_op_num_threads
        self._engine: Any = None

    @property
    def is_loaded(self) -> bool:
        return self._engine is not None

    def _ensure_loaded(self) -> Any:
        if self._engine is not None:
            return self._engine

        # Quiet rapidocr / onnxruntime verbose loggers
        for logger_name in ("rapidocr_onnxruntime", "RapidOCR", "onnxruntime"):
            logging.getLogger(logger_name).setLevel(logging.ERROR)

        from rapidocr_onnxruntime import RapidOCR

        if self._intra_op_num_threads is not None:
            intra_threads = max(1, int(self._intra_op_num_threads))
        else:
            intra_threads = min(4, os.cpu_count() or 4)
        self._engine = RapidOCR(
            det_model_path=str(self._model_paths.ocr_det),
            rec_model_path=str(self._model_paths.ocr_rec),
            cls_model_path=str(self._model_paths.ocr_cls),
            rec_keys_path=str(self._model_paths.ocr_keys),
            intra_op_num_threads=intra_threads,
            inter_op_num_threads=1,
            print_verbose=False,
        )
        return self._engine

    def recognize_tile(
        self,
        tile_rgb: NDArray[np.uint8],
        *,
        offset_x: int = 0,
        offset_y: int = 0,
    ) -> list[TextToken]:
        """Run OCR on one RGB tile (on-the-fly RGB->BGR) and map polygons to global coords."""
        engine = self._ensure_loaded()
        contig = (
            tile_rgb
            if (tile_rgb.dtype == np.uint8 and tile_rgb.flags["C_CONTIGUOUS"])
            else np.ascontiguousarray(tile_rgb, dtype=np.uint8)
        )
        bgr = cv2.cvtColor(contig, cv2.COLOR_RGB2BGR)
        result, _ = engine(bgr)
        del bgr

        if not result:
            return []

        tokens: list[TextToken] = []
        for item in result:
            if not item or len(item) < 3:
                continue
            raw_poly, raw_text, raw_conf = item[0], item[1], item[2]
            text = str(raw_text).strip()
            if not text:
                continue
            try:
                conf = float(raw_conf)
            except (TypeError, ValueError):
                conf = 0.0
            shifted = [[float(pt[0]) + offset_x, float(pt[1]) + offset_y] for pt in raw_poly]
            poly = _order_polygon_clockwise(shifted)
            tokens.append(
                TextToken(
                    polygon=poly,
                    text=text,
                    confidence=conf,
                    coord_space="pixel_px",
                )
            )
        return tokens
