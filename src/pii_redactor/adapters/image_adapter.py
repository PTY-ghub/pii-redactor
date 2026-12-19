"""Streaming image frame normalizer and zero-metadata image writer."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

import numpy as np
import pillow_heif
from numpy.typing import NDArray
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

from pii_redactor.config import PolicyConfig
from pii_redactor.types import ErrorCode, PageFrame, RedactionError

pillow_heif.register_heif_opener()
Image.MAX_IMAGE_PIXELS = 64_000_000


def _extract_dpi(img: Image.Image, default_dpi: float = 200.0) -> float:
    raw_dpi = img.info.get("dpi")
    if isinstance(raw_dpi, (tuple, list)) and len(raw_dpi) >= 1:
        try:
            val = float(raw_dpi[0])
            if 36.0 <= val <= 1200.0:
                return val
        except (TypeError, ValueError):
            pass
    return default_dpi


def _normalize_frame_to_rgb(frame: Image.Image, cfg: PolicyConfig) -> NDArray[np.uint8]:
    """Normalize EXIF orientation, high-res photo scale, 16-bit depth, and alpha transparency."""
    transposed = ImageOps.exif_transpose(frame)
    w, h = transposed.size
    if w * h > cfg.max_pixels:
        raise RedactionError(
            ErrorCode.ERR_IMAGE_TOO_LARGE,
            f"Image exceeds max_pixels limit ({w}x{h})",
        )

    # Downscale conventional high-res photos (H/W <= 2.5 and max_side > 3600) to control memory
    if h / max(w, 1) <= cfg.tile_aspect_threshold and max(w, h) > cfg.photo_max_long_side:
        scale = cfg.photo_max_long_side / float(max(w, h))
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        transposed = transposed.resize((new_w, new_h), Image.Resampling.LANCZOS)

    mode = transposed.mode
    if mode.startswith("I;16") or mode == "I":
        arr = np.asarray(transposed)
        if arr.dtype == np.uint16 or (arr.size > 0 and int(arr.max()) > 255):
            arr8 = np.clip(arr >> 8, 0, 255).astype(np.uint8)
        else:
            arr8 = np.clip(arr, 0, 255).astype(np.uint8)
        if arr8.ndim == 2:
            rgb = np.stack([arr8, arr8, arr8], axis=-1)
        else:
            rgb = arr8[:, :, :3].copy()
        del transposed
        return np.ascontiguousarray(rgb, dtype=np.uint8)

    has_transparency = mode in ("RGBA", "LA", "PA") or (
        mode == "P" and "transparency" in transposed.info
    )
    if has_transparency:
        rgba = transposed.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        composited = Image.alpha_composite(bg, rgba).convert("RGB")
        rgb = np.asarray(composited, dtype=np.uint8).copy()
        del rgba, bg, composited, transposed
        return np.ascontiguousarray(rgb, dtype=np.uint8)

    rgb_img = transposed.convert("RGB")
    rgb = np.asarray(rgb_img, dtype=np.uint8).copy()
    del rgb_img, transposed
    return np.ascontiguousarray(rgb, dtype=np.uint8)


def iter_image_frames(
    stream: BinaryIO,
    input_ext: str,
    cfg: PolicyConfig,
) -> tuple[Iterator[PageFrame], str]:
    """Open an image stream, validate safety limits, and return (streaming frames, out_ext)."""
    ext = input_ext.lower()
    stream.seek(0)
    try:
        img = Image.open(stream)
    except Image.DecompressionBombError as exc:
        raise RedactionError(ErrorCode.ERR_IMAGE_TOO_LARGE, "Decompression bomb blocked") from exc
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT, f"Image decode failed: {exc}") from exc

    try:
        w, h = img.size
        if w <= 0 or h <= 0:
            raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT, "Invalid zero image dimensions")
        if w * h > cfg.max_pixels:
            raise RedactionError(
                ErrorCode.ERR_IMAGE_TOO_LARGE,
                f"Image pixel count {w * h} exceeds {cfg.max_pixels}",
            )

        n_frames = int(getattr(img, "n_frames", 1) or 1)
        is_animated = bool(getattr(img, "is_animated", False))
        is_tiff = ext in {".tif", ".tiff"}

        if is_animated and not is_tiff:
            raise RedactionError(
                ErrorCode.ERR_ANIMATED_UNSUPPORTED,
                f"Animated image format not supported: {ext}",
            )

        if ext in {".heic", ".heif"}:
            out_ext = ".png"
        elif is_tiff:
            out_ext = ".pdf" if n_frames > 1 else ".png"
        else:
            out_ext = ext
    except Exception:
        img.close()
        raise

    def _frame_generator() -> Iterator[PageFrame]:
        try:
            if n_frames <= 1:
                dpi = _extract_dpi(img)
                try:
                    img.load()
                except Image.DecompressionBombError as exc:
                    raise RedactionError(ErrorCode.ERR_IMAGE_TOO_LARGE) from exc
                except (OSError, ValueError) as exc:
                    raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT) from exc
                rgb = _normalize_frame_to_rgb(img, cfg)
                yield PageFrame(index=0, rgb_array=rgb, source_dpi=dpi)
            else:
                for idx, raw_frame in enumerate(ImageSequence.Iterator(img)):
                    dpi = _extract_dpi(raw_frame)
                    try:
                        frame_copy = raw_frame.copy()
                    except Image.DecompressionBombError as exc:
                        raise RedactionError(ErrorCode.ERR_IMAGE_TOO_LARGE) from exc
                    except (OSError, ValueError) as exc:
                        raise RedactionError(ErrorCode.ERR_IMAGE_CORRUPT) from exc
                    rgb = _normalize_frame_to_rgb(frame_copy, cfg)
                    del frame_copy
                    yield PageFrame(index=idx, rgb_array=rgb, source_dpi=dpi)
        finally:
            img.close()

    return _frame_generator(), out_ext


def save_clean_image(rgb: NDArray[np.uint8], tmp_path: Path, out_ext: str) -> None:
    """Reconstruct a brand-new zero-metadata PIL image from RGB numpy array and fsync to disk."""
    ext = out_ext.lower()
    clean_img = Image.fromarray(np.ascontiguousarray(rgb, dtype=np.uint8))
    tmp_path.parent.mkdir(parents=True, exist_ok=True)
    with tmp_path.open("wb") as fh:
        if ext == ".png":
            clean_img.save(fh, format="PNG", compress_level=1)
        elif ext in {".jpg", ".jpeg"}:
            clean_img.save(fh, format="JPEG", quality=92, subsampling=0)
        elif ext == ".webp":
            clean_img.save(fh, format="WEBP", lossless=True)
        elif ext == ".bmp":
            clean_img.save(fh, format="BMP")
        else:
            clean_img.save(fh, format="PNG", compress_level=1)
        fh.flush()
        os.fsync(fh.fileno())
    clean_img.close()
