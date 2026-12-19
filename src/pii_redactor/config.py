"""Policy configuration, runtime directory bootstrap, and offline model verification."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from pii_redactor.paths import is_frozen
from pii_redactor.types import ModelIntegrityError, ModelPaths

SUPPORTED_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".heic", ".heif", ".tif", ".tiff"}
)
SUPPORTED_EXTENSIONS: frozenset[str] = SUPPORTED_IMAGE_EXTENSIONS | frozenset({".pdf"})

REQUIRED_MODEL_KEYS: tuple[str, ...] = (
    "ocr_det",
    "ocr_rec",
    "ocr_cls",
    "ocr_keys",
    "face_yunet",
)

_EMPTY_CUSTOM_WORDS_TEMPLATE = (
    "# 私有敏感词表（每行一个词条，长度 >= 2 字符，# 开头为注释）\n"
    "# 本文件仅存本机，已由 .gitignore 排除，绝不入库。\n"
)

_EMPTY_ALLOWLIST_TEMPLATE = (
    "# 业务白名单（每行一个词条，# 开头为注释，不覆盖身份证/银行卡等强格式正则）\n"
    "# 本文件仅存本机，已由 .gitignore 排除，绝不入库。\n"
)


@dataclass(frozen=True)
class PolicyConfig:
    """All tunable detection, tiling, routing, and rendering thresholds."""

    active_mtime_window_s: float = 1.0
    debounce_ms: int = 500
    max_pixels: int = 64_000_000
    photo_max_long_side: int = 3600
    tile_aspect_threshold: float = 2.5
    tile_max_side: int = 3000
    tile_max_h: int = 2048
    seam_search_px: int = 128
    fallback_overlap_max: int = 512
    pad_px: int = 3
    header_y_ratio: float = 0.28
    header_ocr_conf_min: float = 0.70
    page_low_conf_threshold: float = 0.65
    page_low_conf_ratio_max: float = 0.20
    chat_proxy_w: int = 480
    chat_bg_std_max: float = 3.0
    chat_fg_diff_threshold: int = 18
    pdf_raster_dpi_default: int = 220
    pdf_raster_dpi_max: int = 250
    in_memory_max_bytes: int = 50 * 1024 * 1024
    archive_max_path_len: int = 240
    max_workers: int = 4
    worker_idle_ttl_s: float = 30.0
    warm_idle_ttl_s: float = 900.0
    thumb_width_px: int = 320
    thumb_height_px: int = 420
    thumb_tall_aspect: float = 1.5


def ensure_runtime_dirs(
    root: Path,
    *,
    data_dir: Path | None = None,
    output_dir: Path | None = None,
    include_cli_dirs: bool = False,
) -> None:
    """Idempotently create writable runtime directories (never writes to app_dir/models)."""
    legacy_dev_call = data_dir is None and output_dir is None and not is_frozen()
    target_data = data_dir if data_dir is not None else root
    target_output = output_dir if output_dir is not None else (target_data / "output")

    dirs: list[Path] = [
        target_data / "logs",
        target_data / "config",
        target_output,
    ]
    if include_cli_dirs or legacy_dev_call:
        dirs.extend(
            [
                target_data / "inbox",
                target_data / "inbox" / "chat",
                target_data / "archive",
                target_data / "failed",
            ]
        )

    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)


def _load_manifest(models_dir: Path) -> dict[str, dict[str, str]]:
    manifest_path = models_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ModelIntegrityError(f"Model manifest not found: {manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelIntegrityError(f"Invalid model manifest JSON: {exc}") from exc

    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ModelIntegrityError("Unsupported or missing manifest schema_version (expected 1)")

    models = data.get("models")
    if not isinstance(models, dict):
        raise ModelIntegrityError("Manifest 'models' section must be a JSON object")

    parsed: dict[str, dict[str, str]] = {}
    for key in REQUIRED_MODEL_KEYS:
        entry = models.get(key)
        if not isinstance(entry, dict):
            raise ModelIntegrityError(f"Manifest missing required model entry: {key}")
        filename = entry.get("file")
        sha256 = entry.get("sha256")
        if not isinstance(filename, str) or not filename.strip():
            raise ModelIntegrityError(f"Manifest entry '{key}' missing valid 'file'")
        if not isinstance(sha256, str) or len(sha256.strip()) != 64:
            raise ModelIntegrityError(f"Manifest entry '{key}' missing valid 64-hex 'sha256'")
        parsed[key] = {"file": filename.strip(), "sha256": sha256.strip().lower()}
    return parsed


def check_models_fast(models_dir: Path) -> ModelPaths:
    """Fast startup check (<5ms): verify manifest and 5 non-empty model files."""
    manifest = _load_manifest(models_dir)
    resolved: dict[str, Path] = {}
    for key in REQUIRED_MODEL_KEYS:
        path = models_dir / manifest[key]["file"]
        if not path.is_file() or path.stat().st_size <= 0:
            raise ModelIntegrityError(
                f"Required offline model missing or empty: {key} ({path.name})"
            )
        resolved[key] = path

    return ModelPaths(
        ocr_det=resolved["ocr_det"],
        ocr_rec=resolved["ocr_rec"],
        ocr_cls=resolved["ocr_cls"],
        ocr_keys=resolved["ocr_keys"],
        face_yunet=resolved["face_yunet"],
    )


def compute_sha256(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a file in streaming chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def verify_models_strict(models_dir: Path) -> ModelPaths:
    """Strict diagnostic check: verify file existence and full SHA-256 against manifest.json."""
    manifest = _load_manifest(models_dir)
    paths = check_models_fast(models_dir)
    key_to_path = {
        "ocr_det": paths.ocr_det,
        "ocr_rec": paths.ocr_rec,
        "ocr_cls": paths.ocr_cls,
        "ocr_keys": paths.ocr_keys,
        "face_yunet": paths.face_yunet,
    }
    for key, path in key_to_path.items():
        actual = compute_sha256(path)
        expected = manifest[key]["sha256"]
        if actual != expected:
            raise ModelIntegrityError(
                f"SHA-256 mismatch for model '{key}' ({path.name}): "
                f"expected {expected[:12]}..., got {actual[:12]}..."
            )
    return paths
