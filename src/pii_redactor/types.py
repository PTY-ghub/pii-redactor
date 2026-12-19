"""Strongly typed contracts, enums, and exceptions for pii-redactor."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, BinaryIO, Literal, Protocol

import numpy as np
from numpy.typing import NDArray

Point = tuple[float, float]
Polygon = tuple[Point, Point, Point, Point]
CoordSpace = Literal["pdf_pt", "pixel_px"]


class EntryMode(str, Enum):
    INBOX_SWEEP = "inbox_sweep"
    DESKTOP_DROP = "desktop_drop"
    GUI_DROP = "gui_drop"
    CLIPBOARD = "clipboard"


class RouteTarget(str, Enum):
    OUTPUT = "output"
    REVIEW_NEEDED = "review_needed"
    FAILED = "failed"
    SKIPPED = "skipped"


class SkipReason(str, Enum):
    SKIP_FILE_LOCKED = "SKIP_FILE_LOCKED"
    SKIP_UNSUPPORTED_EXT = "SKIP_UNSUPPORTED_EXT"
    SKIP_CLIPBOARD_NO_IMAGE = "SKIP_CLIPBOARD_NO_IMAGE"
    SKIP_CLIPBOARD_TEXT_UNSUPPORTED = "SKIP_CLIPBOARD_TEXT_UNSUPPORTED"
    SKIP_CLIPBOARD_DUPLICATE = "SKIP_CLIPBOARD_DUPLICATE"


class ChatUiMode(str, Enum):
    NONE = "none"
    EXPLICIT = "explicit"


class ReviewReason(str, Enum):
    DOC_ZERO_CONTENT = "DOC_ZERO_CONTENT"
    HEADER_OR_PAGE_LOW_OCR_CONF = "HEADER_OR_PAGE_LOW_OCR_CONF"
    ANCHOR_WITHOUT_REDACTION = "ANCHOR_WITHOUT_REDACTION"
    CHAT_UI_SUSPECTED_UNROUTED = "CHAT_UI_SUSPECTED_UNROUTED"


class ErrorCode(str, Enum):
    ERR_PDF_ENCRYPTED = "ERR_PDF_ENCRYPTED"
    ERR_IMAGE_CORRUPT = "ERR_IMAGE_CORRUPT"
    ERR_IMAGE_TOO_LARGE = "ERR_IMAGE_TOO_LARGE"
    ERR_ANIMATED_UNSUPPORTED = "ERR_ANIMATED_UNSUPPORTED"
    ERR_MODEL_MISSING = "ERR_MODEL_MISSING"
    ERR_RUNTIME = "ERR_RUNTIME"


class RedactionError(Exception):
    """Domain exception carrying a structured non-sensitive ErrorCode."""

    def __init__(self, error_code: ErrorCode, message: str = "") -> None:
        self.error_code = error_code
        super().__init__(message or error_code.value)


class ModelIntegrityError(RedactionError):
    """Raised when offline model files are missing, empty, or fail SHA-256 verification."""

    def __init__(self, message: str = "Offline model integrity check failed") -> None:
        super().__init__(ErrorCode.ERR_MODEL_MISSING, message)


class AuditPlaintextLeakError(Exception):
    """Raised when an audit log payload is found to contain forbidden plaintext."""


@dataclass(frozen=True)
class ModelPaths:
    ocr_det: Path
    ocr_rec: Path
    ocr_cls: Path
    ocr_keys: Path
    face_yunet: Path


@dataclass(frozen=True)
class TextToken:
    """Unified text unit across native PDF (`pdf_pt`) and OCR (`pixel_px`).

    Polygon vertex order is strictly clockwise: [TL, TR, BR, BL].
    """

    polygon: Polygon
    text: str
    confidence: float
    coord_space: CoordSpace
    char_bboxes: tuple[tuple[float, float, float, float], ...] | None = None
    is_invisible: bool = False


@dataclass(frozen=True)
class RawBox:
    """Unnormalized detection region emitted by a detector."""

    polygon: Polygon
    rule_tag: str
    confidence: float
    coord_space: CoordSpace
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class PageFrame:
    """Single decoded and normalized RGB image frame."""

    index: int
    rgb_array: NDArray[np.uint8]
    source_dpi: float


@dataclass
class JobResult:
    """Zero-plaintext structured audit result for one processed file."""

    run_tag: str
    input_sha256_prefix: str
    input_ext: str
    output_filename: str | None
    entry_mode: EntryMode
    route_target: RouteTarget
    skip_reason: SkipReason | None = None
    review_reasons: list[ReviewReason] = field(default_factory=list)
    review_pages: dict[str, list[int]] = field(default_factory=dict)
    error_code: ErrorCode | None = None
    page_count: int = 0
    per_page_mode: list[str] = field(default_factory=list)
    chat_ui_mode: ChatUiMode = ChatUiMode.NONE
    hits_by_rule: dict[str, int] = field(
        default_factory=lambda: {
            "regex": 0,
            "custom_word": 0,
            "label_obb": 0,
            "zxing": 0,
            "yunet": 0,
            "chat_ui": 0,
        }
    )
    stage_latency_ms: dict[str, int] = field(
        default_factory=lambda: {
            "decode": 0,
            "ocr": 0,
            "vision": 0,
            "redact": 0,
            "write": 0,
        }
    )
    # Transient runtime field for UI/routing; explicitly excluded from to_audit_dict().
    output_path: Path | None = None

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "run_tag": self.run_tag,
            "input_sha256_prefix": self.input_sha256_prefix,
            "input_ext": self.input_ext,
            "output_filename": self.output_filename,
            "entry_mode": self.entry_mode.value,
            "route_target": self.route_target.value,
            "skip_reason": self.skip_reason.value if self.skip_reason else None,
            "review_reasons": [r.value for r in self.review_reasons],
            "review_pages": {k: list(v) for k, v in self.review_pages.items()},
            "error_code": self.error_code.value if self.error_code else None,
            "page_count": self.page_count,
            "per_page_mode": list(self.per_page_mode),
            "chat_ui_mode": self.chat_ui_mode.value,
            "hits_by_rule": dict(self.hits_by_rule),
            "stage_latency_ms": dict(self.stage_latency_ms),
        }


@dataclass
class ProcessOutcome:
    """Internal return contract from DocumentProcessor to Router."""

    result: JobResult
    out_ext: str
    forbidden_tokens: set[str] = field(default_factory=set)
    preview_rgb: NDArray[np.uint8] | None = None


@dataclass(frozen=True)
class WorkerTask:
    """Compute-only task dispatched from main process to spawn worker."""

    task_id: str
    file_path: Path | None
    raw_png_bytes: bytes | None
    orig_basename: str
    entry_mode: EntryMode
    force_chat: bool
    auto_chat: bool
    output_dir: Path
    rel_subdir: Path | None = None
    generate_thumbnail: bool = False


@dataclass
class CommitEnvelope:
    """Zero-plaintext envelope returned from worker to main process single-writer."""

    result: JobResult
    safe_stem: str
    out_ext: str
    tmp_path: Path | None
    rel_subdir_safe: tuple[str, ...] = ()
    thumb_png_bytes: bytes | None = None


@dataclass
class ClipboardProcessOutcome:
    """In-memory clipboard redaction outcome returned to GUI clipboard bridge."""

    result: JobResult
    redacted_png_bytes: bytes | None = None
    thumb_png_bytes: bytes | None = None


class DocumentProcessor(Protocol):
    """Decoupled processor interface consumed by router.py and implemented by pipeline.py."""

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
        """Process an open anonymous binary stream and write redacted output to tmp_output_path."""
        ...
