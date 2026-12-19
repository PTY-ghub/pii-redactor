"""Offline barcode/QR (zxing-cpp) and in-memory YuNet (FaceDetectorYN) visual detector."""

from __future__ import annotations

import threading
from typing import Any

import cv2
import numpy as np
import zxingcpp
from numpy.typing import NDArray

from pii_redactor.config import PolicyConfig
from pii_redactor.core.tiler import Tile, merge_tiled_boxes
from pii_redactor.types import ModelPaths, Polygon, RawBox


class OfflineVisionDetector:
    """Lazy singleton visual detector using zxing-cpp and in-memory OpenCV FaceDetectorYN."""

    def __init__(self, model_paths: ModelPaths) -> None:
        self._model_paths = model_paths
        self._face_detector: Any = None
        self._face_lock = threading.Lock()

    @property
    def is_face_loaded(self) -> bool:
        return self._face_detector is not None

    def _ensure_face_detector(self, width: int, height: int) -> Any:
        if self._face_detector is None:
            if hasattr(cv2, "utils") and hasattr(cv2.utils, "logging"):
                cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
            model_buf = np.frombuffer(self._model_paths.face_yunet.read_bytes(), dtype=np.uint8)
            empty_buf = np.empty(0, dtype=np.uint8)
            self._face_detector = cv2.FaceDetectorYN.create(
                "onnx",
                model_buf,
                empty_buf,
                (max(1, width), max(1, height)),
                0.75,
                0.3,
            )
        else:
            self._face_detector.setInputSize((max(1, width), max(1, height)))
        return self._face_detector

    def detect_barcodes(
        self,
        tile_rgb: NDArray[np.uint8],
        *,
        offset_x: int = 0,
        offset_y: int = 0,
    ) -> list[RawBox]:
        """Detect 1D barcodes and 2D QR codes via zxing-cpp."""
        contig = (
            tile_rgb
            if (tile_rgb.dtype == np.uint8 and tile_rgb.flags["C_CONTIGUOUS"])
            else np.ascontiguousarray(tile_rgb, dtype=np.uint8)
        )
        results = zxingcpp.read_barcodes(contig)
        boxes: list[RawBox] = []
        for item in results:
            pos = item.position
            poly: Polygon = (
                (float(pos.top_left.x + offset_x), float(pos.top_left.y + offset_y)),
                (float(pos.top_right.x + offset_x), float(pos.top_right.y + offset_y)),
                (float(pos.bottom_right.x + offset_x), float(pos.bottom_right.y + offset_y)),
                (float(pos.bottom_left.x + offset_x), float(pos.bottom_left.y + offset_y)),
            )
            boxes.append(
                RawBox(
                    polygon=poly,
                    rule_tag="zxing",
                    confidence=1.0,
                    coord_space="pixel_px",
                    metadata={"format": str(item.format)},
                )
            )
        return boxes

    def detect_faces(
        self,
        tile_rgb: NDArray[np.uint8],
        *,
        offset_x: int = 0,
        offset_y: int = 0,
    ) -> list[RawBox]:
        """Detect frontal/near-frontal human faces via in-memory YuNet ONNX."""
        h, w = tile_rgb.shape[:2]
        if w < 32 or h < 32:
            return []

        max_side = 960
        scale = min(1.0, max_side / float(max(w, h)))
        if scale < 1.0:
            det_w = max(32, int(round(w * scale)))
            det_h = max(32, int(round(h * scale)))
            resized = cv2.resize(tile_rgb, (det_w, det_h), interpolation=cv2.INTER_AREA)
            bgr = cv2.cvtColor(resized, cv2.COLOR_RGB2BGR)
            del resized
            inv_scale = 1.0 / scale
        else:
            det_w, det_h = w, h
            contig = (
                tile_rgb
                if (tile_rgb.dtype == np.uint8 and tile_rgb.flags["C_CONTIGUOUS"])
                else np.ascontiguousarray(tile_rgb, dtype=np.uint8)
            )
            bgr = cv2.cvtColor(contig, cv2.COLOR_RGB2BGR)
            inv_scale = 1.0

        with self._face_lock:
            detector = self._ensure_face_detector(det_w, det_h)
            _, faces = detector.detect(bgr)
        del bgr

        if faces is None or len(faces) == 0:
            return []

        boxes: list[RawBox] = []
        for row in faces:
            x = float(row[0]) * inv_scale
            y = float(row[1]) * inv_scale
            fw = float(row[2]) * inv_scale
            fh = float(row[3]) * inv_scale
            score = float(row[-1]) if len(row) >= 15 else 0.8
            if fw <= 2.0 or fh <= 2.0:
                continue
            x0 = x + offset_x
            y0 = y + offset_y
            x1 = x0 + fw
            y1 = y0 + fh
            poly: Polygon = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
            boxes.append(
                RawBox(
                    polygon=poly,
                    rule_tag="yunet",
                    confidence=score,
                    coord_space="pixel_px",
                )
            )
        return boxes

    def detect_across_tiles(
        self,
        rgb: NDArray[np.uint8],
        tiles: list[Tile],
        cfg: PolicyConfig,
    ) -> list[RawBox]:
        """Run barcode & face detection on all tiles + 1600px fallback for non-long multi-tile."""
        all_boxes: list[RawBox] = []
        for tile in tiles:
            all_boxes.extend(
                self.detect_barcodes(tile.rgb_slice, offset_x=tile.x0, offset_y=tile.y0)
            )
            all_boxes.extend(self.detect_faces(tile.rgb_slice, offset_x=tile.x0, offset_y=tile.y0))

        h, w = rgb.shape[:2]
        # Full-image downsampled fallback ONLY for non-long (H/W <= 2.5) tiled images
        if len(tiles) > 1 and (h / max(w, 1)) <= cfg.tile_aspect_threshold:
            max_side = 1600
            scale = min(1.0, max_side / float(max(w, h)))
            if scale < 1.0:
                small_w = max(32, int(round(w * scale)))
                small_h = max(32, int(round(h * scale)))
                small: NDArray[np.uint8] = np.asarray(
                    cv2.resize(rgb, (small_w, small_h), interpolation=cv2.INTER_AREA),
                    dtype=np.uint8,
                )
                inv = 1.0 / scale
                for box in self.detect_barcodes(small) + self.detect_faces(small):
                    scaled_poly: Polygon = (
                        (box.polygon[0][0] * inv, box.polygon[0][1] * inv),
                        (box.polygon[1][0] * inv, box.polygon[1][1] * inv),
                        (box.polygon[2][0] * inv, box.polygon[2][1] * inv),
                        (box.polygon[3][0] * inv, box.polygon[3][1] * inv),
                    )
                    all_boxes.append(
                        RawBox(
                            polygon=scaled_poly,
                            rule_tag=box.rule_tag,
                            confidence=box.confidence,
                            coord_space=box.coord_space,
                            metadata=dict(box.metadata),
                        )
                    )
                del small

        return merge_tiled_boxes(all_boxes, iou_threshold=0.5)
