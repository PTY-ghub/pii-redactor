"""Plain-text dual wordlist loader (custom_words + allowlist) and substring matcher."""

from __future__ import annotations

from pathlib import Path

from pii_redactor.detectors.regex_detector import (
    _emit_boxes_for_raw_span,
    build_merged_lines,
)
from pii_redactor.types import RawBox, TextToken


def load_wordlist(path: Path, *, min_len: int = 2) -> tuple[list[str], int]:
    """Load UTF-8/UTF-8-BOM plain-text wordlist sorted by descending length.

    Returns (words, skipped_short_count). Never returns skipped words to prevent plaintext logs.
    """
    if not path.is_file():
        return [], 0

    seen: set[str] = set()
    words: list[str] = []
    skipped_short = 0

    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        cleaned = raw_line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        if len(cleaned) < min_len:
            skipped_short += 1
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            words.append(cleaned)

    words.sort(key=len, reverse=True)
    return words, skipped_short


def _find_all_spans(haystack: str, needle: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    step = len(needle)
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        spans.append((idx, idx + step))
        start = idx + 1
    return spans


def detect_wordlist_pii(
    tokens: list[TextToken],
    custom_words: list[str],
    allowlist: list[str],
) -> tuple[list[RawBox], set[str]]:
    """Match custom sensitive words (descending length) with allowlist containment exemption."""
    if not tokens or not custom_words:
        return [], set()

    boxes: list[RawBox] = []
    forbidden: set[str] = set()
    lines = build_merged_lines(tokens)

    for line in lines:
        text = line.raw_text
        if not text:
            continue

        # Compute all allowlist spans on this line for full-containment exemption
        allow_spans: list[tuple[int, int]] = []
        for allow_word in allowlist:
            if allow_word:
                allow_spans.extend(_find_all_spans(text, allow_word))

        occupied = [False] * len(text)
        for word in custom_words:
            if len(word) < 2:
                continue
            for s, e in _find_all_spans(text, word):
                if any(occupied[s:e]):
                    continue
                if any(a_s <= s and e <= a_e for a_s, a_e in allow_spans):
                    continue
                for pos in range(s, e):
                    occupied[pos] = True
                boxes.extend(_emit_boxes_for_raw_span(line, s, e, "custom_word", "wordlist"))
                forbidden.add(word)

    return boxes, forbidden
