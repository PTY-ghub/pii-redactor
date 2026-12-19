"""Allowlist-only safe output filename builder and long-path archive path guard."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from pii_redactor.detectors.regex_detector import is_valid_cn_id, is_valid_luhn

# Controlled multi-character business terms only (never single characters).
# Sorted by descending length at runtime so longer terms match first.
_SAFE_BUSINESS_TERMS: tuple[str, ...] = tuple(
    sorted(
        (
            "体检报告",
            "体检单",
            "体检",
            "门诊单",
            "门诊",
            "检查报告",
            "检验报告",
            "化验单",
            "病历",
            "合同",
            "协议",
            "发票",
            "银行回单",
            "回单",
            "缴费凭证",
            "凭证",
            "缴费",
            "银行",
            "作业",
            "试卷",
            "口算",
            "错题",
            "聊天记录",
            "聊天截图",
            "截图",
            "证件",
        ),
        key=len,
        reverse=True,
    )
)

_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_ID_CANDIDATE_RE = re.compile(
    r"(?<![0-9A-Za-z])([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?![0-9A-Za-z])"
)
_BANK_CANDIDATE_RE = re.compile(r"(?<!\d)(\d(?:[\s-]?\d){15,18})(?!\d)")
_MOBILE_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\+?86[\s-]?)?1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}(?!\d)")
_EMAIL_CANDIDATE_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_MULTI_SEP_RE = re.compile(r"[\s_\-]{2,}")
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _normalize_ext(out_ext: str) -> str:
    ext = out_ext.strip().lower()
    if not ext.startswith("."):
        ext = f".{ext}"
    ext = _INVALID_WIN_CHARS_RE.sub("", ext)
    return ext if len(ext) > 1 else ".bin"


def _extract_safe_terms(orig_basename: str, max_terms: int = 2, max_stem_chars: int = 24) -> str:
    """Positively extract up to 2 deduplicated safe multi-char business terms."""
    stem = Path(orig_basename).stem
    occupied = [False] * len(stem)
    found: list[tuple[int, str]] = []

    for term in _SAFE_BUSINESS_TERMS:
        start = 0
        while True:
            idx = stem.find(term, start)
            if idx == -1:
                break
            end = idx + len(term)
            if not any(occupied[idx:end]):
                for pos in range(idx, end):
                    occupied[pos] = True
                found.append((idx, term))
                break
            start = idx + 1

    # Preserve natural appearance order in filename, deduplicated
    found.sort(key=lambda item: item[0])
    chosen: list[str] = []
    seen: set[str] = set()
    total_len = 0

    for _, term in found:
        if term in seen:
            continue
        sep_len = 1 if chosen else 0
        if total_len + sep_len + len(term) > max_stem_chars:
            continue
        chosen.append(term)
        seen.add(term)
        total_len += sep_len + len(term)
        if len(chosen) >= max_terms:
            break

    if not chosen:
        return "doc"

    joined = "_".join(chosen)
    joined = _INVALID_WIN_CHARS_RE.sub("", joined).strip(" .")
    if not joined or joined.upper() in _WINDOWS_RESERVED_NAMES:
        return "doc"
    return joined


def _scrub_stem_pii(stem: str, redact_terms: Iterable[str] | None = None) -> str:
    """Remove known sensitive words and strong-format PII patterns from an original stem."""
    cleaned = stem

    # 1. Strip known sensitive terms (custom_words + detected document PII) by descending length
    if redact_terms:
        ordered_terms = sorted(
            {t.strip() for t in redact_terms if t and len(t.strip()) >= 2},
            key=len,
            reverse=True,
        )
        for term in ordered_terms:
            if term in cleaned:
                cleaned = cleaned.replace(term, "")

    # 2. Strip strong-format PII regexes from filename
    cleaned = _ID_CANDIDATE_RE.sub(
        lambda m: "" if is_valid_cn_id(m.group(1)) else m.group(0), cleaned
    )
    cleaned = _BANK_CANDIDATE_RE.sub(
        lambda m: "" if is_valid_luhn(re.sub(r"[\s-]", "", m.group(1))) else m.group(0),
        cleaned,
    )
    cleaned = _MOBILE_CANDIDATE_RE.sub("", cleaned)
    cleaned = _EMAIL_CANDIDATE_RE.sub("", cleaned)

    # 3. Clean up leftover separators and invalid Windows filename chars
    cleaned = _INVALID_WIN_CHARS_RE.sub("", cleaned)
    cleaned = _MULTI_SEP_RE.sub("_", cleaned)
    cleaned = cleaned.strip(" _-.")
    if len(cleaned) > 120:
        cleaned = cleaned[:120].rstrip(" _-.")

    if not cleaned or cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        return "doc"
    return cleaned


def build_safe_filename(
    orig_basename: str,
    run_tag: str,
    out_ext: str,
    *,
    redact_terms: Iterable[str] | None = None,
) -> str:
    """Build `<scrubbed_orig_stem>_TM.<out_ext>` while stripping known PII/regexes."""
    _ = run_tag
    orig_stem = Path(orig_basename).stem
    safe_stem = _scrub_stem_pii(orig_stem, redact_terms=redact_terms)
    ext = _normalize_ext(out_ext)
    if safe_stem.upper().endswith("_TM"):
        return f"{safe_stem}{ext}"
    return f"{safe_stem}_TM{ext}"


def build_archive_name(
    archive_dir: Path,
    run_tag: str,
    orig_basename: str,
    *,
    max_path_len: int = 240,
) -> Path:
    """Build archive path, truncating original stem to keep full path <= max_path_len."""
    clean_tag = _INVALID_WIN_CHARS_RE.sub("_", run_tag.strip())
    orig_path = Path(orig_basename)
    ext = _INVALID_WIN_CHARS_RE.sub("", orig_path.suffix)
    stem = _INVALID_WIN_CHARS_RE.sub("_", orig_path.stem).strip(" .")
    if not stem or stem.upper() in _WINDOWS_RESERVED_NAMES:
        stem = "file"

    prefix = f"{clean_tag}_"
    candidate = archive_dir / f"{prefix}{stem}{ext}"
    if len(str(candidate)) <= max_path_len:
        return candidate

    # Reserve space for directory + separator + prefix + ext + potential _99 collision suffix
    base_overhead = len(str(archive_dir)) + 1 + len(prefix) + len(ext) + 4
    allowed_stem_len = max(1, max_path_len - base_overhead)
    truncated_stem = stem[:allowed_stem_len].rstrip(" .") or "f"
    return archive_dir / f"{prefix}{truncated_stem}{ext}"
