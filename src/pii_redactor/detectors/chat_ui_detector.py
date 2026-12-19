"""Explicit chat screenshot UI redactor and standard-mode lightweight unrouted detector."""

from __future__ import annotations

import re

import cv2
import numpy as np
from numpy.typing import NDArray

from pii_redactor.config import PolicyConfig
from pii_redactor.detectors.regex_detector import slice_token_polygon, token_aabb
from pii_redactor.types import ChatUiMode, Polygon, RawBox, TextToken

_PHONE_WIDTHS: tuple[int, ...] = (
    720,
    750,
    828,
    1080,
    1125,
    1170,
    1179,
    1206,
    1242,
    1284,
    1290,
    1440,
)

_CENTER_TIMESTAMP_RE = re.compile(
    r"^(?:(?:今天|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|"
    r"\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日|\d{4}[-/.]\d{1,2}[-/.]\d{1,2})\s*)?"
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*\d{1,2}[:：]\d{2}$"
)
_TIME_MINUTE_TAIL_RE = re.compile(r"^\d{2}(?:\s|$)")
_URL_SCHEMES: frozenset[str] = frozenset(
    {"http", "https", "ftp", "ftps", "mailto", "tel", "weixin"}
)
_INPUT_BAR_HINT_RE = re.compile(r"(?:按住|转文字|说话|发送|输入)")
_AT_MENTION_RE = re.compile(r"@[^\s\u2005]{1,12}")
_QUOTE_PREFIX_RE = re.compile(r"^([^\s:：]{1,15})[:：]")
_FORWARD_TITLE_RE = re.compile(r"(?:聊天记录|的聊天记录)$")


def _sample_edge_bg_and_std(proxy_rgb: NDArray[np.uint8]) -> tuple[NDArray[np.float32], float]:
    """Sample left/right 2% vertical edge strips (below top bar) for dominant bg color and std."""
    h, w = proxy_rgb.shape[:2]
    y0 = min(h - 1, int(0.24 * w))
    strip_w = max(2, int(0.02 * w))
    left_strip = proxy_rgb[y0:, :strip_w].reshape(-1, 3).astype(np.float32)
    right_strip = proxy_rgb[y0:, w - strip_w :].reshape(-1, 3).astype(np.float32)
    samples = np.concatenate([left_strip, right_strip], axis=0)
    if samples.size == 0:
        return np.array([255.0, 255.0, 255.0], dtype=np.float32), 255.0
    bg_color = np.median(samples, axis=0).astype(np.float32)
    # Trim extreme 15% outliers (e.g. scrollbars) before computing edge std
    dists = np.max(np.abs(samples - bg_color), axis=1)
    cutoff = float(np.percentile(dists, 85))
    inliers = samples[dists <= max(cutoff, 1.0)]
    bg_std = float(np.std(inliers)) if inliers.size > 0 else 255.0
    return bg_color, bg_std


def _is_phone_width(width: int) -> bool:
    return any(abs(width - pw) <= 4 for pw in _PHONE_WIDTHS)


def _is_timestamp_token(text: str) -> bool:
    return bool(_CENTER_TIMESTAMP_RE.match(text.strip()))


def _has_centered_timestamp(tokens: list[TextToken], page_w: float) -> bool:
    for tok in tokens:
        if not _is_timestamp_token(tok.text):
            continue
        x0, _, x1, _ = token_aabb(tok)
        cx = 0.5 * (x0 + x1)
        if 0.25 * page_w <= cx <= 0.75 * page_w:
            return True
    return False


def _rect_poly(x0: float, y0: float, x1: float, y1: float) -> Polygon:
    return ((x0, y0), (x1, y0), (x1, y1), (x0, y1))


def _is_token_on_chat_canvas_bg(
    proxy_rgb: NDArray[np.uint8],
    bg_color: NDArray[np.float32],
    bbox_px: tuple[float, float, float, float],
    scale: float,
    fg_threshold: float,
) -> bool:
    """Return True if pixels immediately surrounding the token match the chat canvas background.

    Text inside a message bubble (e.g. '收到' in a 1-on-1 white/green bubble) sits on bubble fill
    color, NOT bg_color, so this returns False and protects message body text from group_nick rule.
    """
    ph, pw = proxy_rgb.shape[:2]
    x0 = max(0, min(pw - 1, int(round(bbox_px[0] * scale))))
    y0 = max(0, min(ph - 1, int(round(bbox_px[1] * scale))))
    x1 = max(x0 + 1, min(pw, int(round(bbox_px[2] * scale))))
    y1 = max(y0 + 1, min(ph, int(round(bbox_px[3] * scale))))

    pad = 4
    oy0 = max(0, y0 - pad)
    oy1 = min(ph, y1 + pad)
    ox0 = max(0, x0 - pad)
    ox1 = min(pw, x1 + pad)

    ring_samples: list[NDArray[np.uint8]] = []
    if oy0 < y0:
        ring_samples.append(proxy_rgb[oy0:y0, ox0:ox1].reshape(-1, 3))
    if y1 < oy1:
        ring_samples.append(proxy_rgb[y1:oy1, ox0:ox1].reshape(-1, 3))
    if ox0 < x0:
        ring_samples.append(proxy_rgb[y0:y1, ox0:x0].reshape(-1, 3))
    if x1 < ox1:
        ring_samples.append(proxy_rgb[y0:y1, x1:ox1].reshape(-1, 3))

    if not ring_samples:
        return False
    ring = np.concatenate(ring_samples, axis=0).astype(np.float32)
    if ring.size == 0:
        return False
    diffs = np.max(np.abs(ring - bg_color), axis=1)
    # Require >= 70% of surrounding border pixels to match canvas bg_color
    return float((diffs <= fg_threshold).mean()) >= 0.70


def _detect_top_bar_and_title_boxes(
    proxy: NDArray[np.uint8],
    tokens: list[TextToken],
    *,
    w: int,
    h: int,
    inv: float,
) -> tuple[int, list[RawBox]]:
    """Locate the nav-bar bottom boundary and emit tight boxes covering only the contact title."""
    proxy_h, proxy_w = proxy.shape[:2]
    top_bar_h = min(h, int(round(0.20 * w)))

    search_lo = min(proxy_h - 3, max(4, int(round(0.10 * proxy_w))))
    search_hi = min(proxy_h - 2, int(round(0.27 * proxy_w)))
    if search_hi > search_lo + 4:
        top_gray = cv2.cvtColor(proxy[: search_hi + 2, :], cv2.COLOR_RGB2GRAY).astype(np.int16)
        cur_rows = top_gray[search_lo:search_hi, :]
        prev_rows = top_gray[search_lo - 1 : search_hi - 1, :]
        row_diff = np.abs(cur_rows - prev_rows).mean(axis=1)
        strong_rows = np.where(row_diff > 6.0)[0]
        if len(strong_rows) > 0:
            best_rel = int(strong_rows[-1])
            top_bar_h = int(round((search_lo + best_rel + 1) * inv))

    first_ts_y: float | None = None
    title_tokens: list[tuple[float, float, float, float]] = []
    for tok in tokens:
        tx0, ty0, tx1, ty1 = token_aabb(tok)
        if ty0 > 0.32 * w:
            continue
        if _is_timestamp_token(tok.text):
            if ty0 >= 0.08 * w and (first_ts_y is None or ty0 < first_ts_y):
                first_ts_y = ty0
            continue
        cx = 0.5 * (tx0 + tx1)
        if 0.06 * w <= ty0 <= 0.23 * w and 0.15 * w <= cx <= 0.85 * w:
            title_tokens.append((tx0, ty0, tx1, ty1))

    if title_tokens:
        title_bottom = max(b[3] for b in title_tokens)
        needed = int(round(title_bottom + 0.015 * w))
        if needed > top_bar_h:
            top_bar_h = needed

    if first_ts_y is not None:
        safe_cap = max(int(round(0.10 * w)), int(round(first_ts_y - 4.0)))
        if top_bar_h > safe_cap:
            top_bar_h = safe_cap

    top_bar_h = min(h, max(1, top_bar_h))

    # Paint ONLY the title text band (never a full-width black banner over the status bar)
    title_boxes: list[RawBox] = []
    if title_tokens:
        tx0 = max(0.08 * w, min(b[0] for b in title_tokens) - 0.02 * w)
        ty0 = max(0.0, min(b[1] for b in title_tokens) - 0.01 * w)
        tx1 = min(0.92 * w, max(b[2] for b in title_tokens) + 0.02 * w)
        ty1 = min(float(top_bar_h), max(b[3] for b in title_tokens) + 0.01 * w)
        title_boxes.append(
            RawBox(
                polygon=_rect_poly(tx0, ty0, tx1, ty1),
                rule_tag="chat_ui",
                confidence=1.0,
                coord_space="pixel_px",
                metadata={"subtype": "top_bar"},
            )
        )
    else:
        # Fallback when title is non-text/emoji: cover only center nav-bar title band
        nav_y0 = max(0.0, top_bar_h - 0.11 * w)
        title_boxes.append(
            RawBox(
                polygon=_rect_poly(0.18 * w, nav_y0, 0.82 * w, float(top_bar_h)),
                rule_tag="chat_ui",
                confidence=1.0,
                coord_space="pixel_px",
                metadata={"subtype": "top_bar"},
            )
        )

    return top_bar_h, title_boxes


def _detect_bottom_input_bar_y(
    proxy: NDArray[np.uint8],
    tokens: list[TextToken],
    *,
    w: int,
    h: int,
    scale: float,
    inv: float,
) -> int:
    """Detect top Y of the bottom chat input bar (voice / input box / emoji / +) to protect it."""
    bottom_limit = h
    scan_start_y = max(0, h - int(round(0.24 * w)))

    # 1. Text hints in bottom input bar (e.g. "可按住 转文字", "按住 说话", "发送")
    for tok in tokens:
        _, ty0, _, _ = token_aabb(tok)
        if ty0 >= scan_start_y and _INPUT_BAR_HINT_RE.search(tok.text):
            bottom_limit = min(bottom_limit, max(scan_start_y, int(round(ty0 - 0.04 * w))))

    # 2. Horizontal top divider of bottom toolbar in proxy image
    proxy_h, _ = proxy.shape[:2]
    p_lo = max(2, int(round(scan_start_y * scale)))
    p_hi = max(p_lo + 1, proxy_h - int(round(0.06 * w * scale)))
    if p_hi > p_lo + 4:
        bot_gray = cv2.cvtColor(proxy[p_lo - 1 : p_hi + 1, :], cv2.COLOR_RGB2GRAY).astype(np.int16)
        row_diff = np.abs(bot_gray[1:-1, :] - bot_gray[:-2, :]).mean(axis=1)
        strong = np.where(row_diff > 5.0)[0]
        if len(strong) > 0:
            div_y = int(round((p_lo + int(strong[0])) * inv))
            bottom_limit = min(bottom_limit, div_y)

    return max(0, min(h, bottom_limit))


def _has_bottom_input_hint(tokens: list[TextToken], w: int, h: int) -> bool:
    scan_start_y = max(0, h - int(round(0.24 * w)))
    for tok in tokens:
        _, ty0, _, _ = token_aabb(tok)
        if ty0 >= scan_start_y and _INPUT_BAR_HINT_RE.search(tok.text):
            return True
    return False


def _has_pc_avatar_bubble_geometry(
    proxy: NDArray[np.uint8],
    bg_color: NDArray[np.float32],
    *,
    w: int,
    h: int,
    scale: float,
    inv: float,
    cfg: PolicyConfig,
) -> bool:
    """Return True if an arbitrary-width PC chat snip shows avatar + adjacent bubble geometry."""
    if w < 300 or h < 180:
        return False

    fg_thresh = min(12.0, float(cfg.chat_fg_diff_threshold))
    diff = np.max(np.abs(proxy.astype(np.float32) - bg_color), axis=2)
    fg_mask = (diff > fg_thresh).astype(np.uint8)
    top_skip_proxy = int(round(0.08 * w * scale))
    if top_skip_proxy > 0:
        fg_mask[:top_skip_proxy, :] = 0

    close_k = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    fg_closed = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, close_k)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(fg_closed, connectivity=8)

    left_avatars_y0: list[float] = []
    right_avatars_y0: list[float] = []
    left_bubbles_y0: list[float] = []
    right_bubbles_y0: list[float] = []

    for lbl in range(1, num_labels):
        cx = int(stats[lbl, cv2.CC_STAT_LEFT])
        cy = int(stats[lbl, cv2.CC_STAT_TOP])
        cw = int(stats[lbl, cv2.CC_STAT_WIDTH])
        ch = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        if cw < 4 or ch < 4:
            continue

        x0 = cx * inv
        y0 = cy * inv
        x1 = (cx + cw) * inv
        y1 = (cy + ch) * inv
        bw = x1 - x0
        bh = y1 - y0
        rel_x0 = x0 / float(w)
        rel_x1 = x1 / float(w)
        rel_w = bw / float(w)
        rel_h = bh / float(w)
        aspect = bw / max(bh, 1e-6)

        is_left_av = rel_x0 >= 0.005 and rel_x1 <= 0.175
        is_right_av = rel_x0 >= 0.825 and rel_x1 <= 0.995
        if (
            (is_left_av or is_right_av)
            and 0.65 <= aspect <= 1.45
            and 0.03 <= rel_w <= 0.16
            and 0.03 <= rel_h <= 0.16
        ):
            if is_left_av:
                left_avatars_y0.append(y0)
            else:
                right_avatars_y0.append(y0)
            continue

        is_centered_card = (
            0.08 <= rel_x0 <= 0.25
            and 0.75 <= rel_x1 <= 0.92
            and abs(rel_x0 - (1.0 - rel_x1)) <= 0.06
        )
        if is_centered_card:
            continue

        if 0.08 <= rel_x0 <= 0.25 and rel_w >= 0.12 and rel_h >= 0.035:
            left_bubbles_y0.append(y0)
        elif 0.75 <= rel_x1 <= 0.92 and rel_w >= 0.12 and rel_h >= 0.035:
            right_bubbles_y0.append(y0)

    tol_y = 0.14 * w
    for ay0 in left_avatars_y0:
        if any(abs(by0 - ay0) <= tol_y for by0 in left_bubbles_y0):
            return True
    for ay0 in right_avatars_y0:
        if any(abs(by0 - ay0) <= tol_y for by0 in right_bubbles_y0):
            return True
    return False


def detect_chat_ui(
    rgb: NDArray[np.uint8],
    tokens: list[TextToken],
    *,
    force_chat: bool,
    auto_chat: bool = False,
    cfg: PolicyConfig,
) -> tuple[list[RawBox], ChatUiMode, bool, set[str]]:
    """Run explicit/auto chat UI redaction OR standard-mode lightweight unrouted detection.

    Returns (raw_boxes, chat_ui_mode, suspected_unrouted, forbidden_tokens).
    """
    h, w = rgb.shape[:2]
    scale = min(1.0, cfg.chat_proxy_w / float(max(w, 1)))
    proxy_w = max(32, int(round(w * scale)))
    proxy_h = max(32, int(round(h * scale)))
    proxy: NDArray[np.uint8] = (
        np.asarray(
            cv2.resize(rgb, (proxy_w, proxy_h), interpolation=cv2.INTER_AREA),
            dtype=np.uint8,
        )
        if scale < 1.0
        else rgb
    )
    bg_color, bg_std = _sample_edge_bg_and_std(proxy)
    inv = 1.0 / scale

    if not force_chat:
        low_var_bg = bg_std < cfg.chat_bg_std_max
        is_std_chat_geom = _is_phone_width(w) or (h / max(w, 1)) >= 1.6
        has_chat_cue = _has_centered_timestamp(tokens, float(w)) or _has_bottom_input_hint(
            tokens, w, h
        )
        if auto_chat:
            if low_var_bg and has_chat_cue:
                if is_std_chat_geom or _has_pc_avatar_bubble_geometry(
                    proxy, bg_color, w=w, h=h, scale=scale, inv=inv, cfg=cfg
                ):
                    pass  # Fall through to explicit chat UI redaction below
                else:
                    return [], ChatUiMode.NONE, (w >= 300), set()
            else:
                return [], ChatUiMode.NONE, False, set()
        else:
            suspected = _is_phone_width(w) and low_var_bg and has_chat_cue
            return [], ChatUiMode.NONE, suspected, set()

    # Explicit chat mode: top bar (incl. contact title), full avatar columns, group nicks, text PII
    boxes: list[RawBox] = []
    forbidden: set[str] = set()

    # 1. Top navigation bar (tight contact/group nickname box only, no giant status-bar banner)
    top_bar_h, title_boxes = _detect_top_bar_and_title_boxes(proxy, tokens, w=w, h=h, inv=inv)
    boxes.extend(title_boxes)

    # Detect bottom input bar so voice/emoji/+ icons are never mistaken for avatars
    bottom_bar_y = _detect_bottom_input_bar_y(proxy, tokens, w=w, h=h, scale=scale, inv=inv)

    # 2. Foreground connected components with morphological close so light-corner avatars stay solid
    # Use effective threshold <= 12 so white WeChat bubbles (255) stand out from #EDEDED bg (237).
    fg_thresh = min(12.0, float(cfg.chat_fg_diff_threshold))
    diff = np.max(np.abs(proxy.astype(np.float32) - bg_color), axis=2)
    fg_mask = (diff > fg_thresh).astype(np.uint8)
    top_bar_proxy = int(round(top_bar_h * scale))
    bottom_bar_proxy = int(round(bottom_bar_y * scale))
    fg_mask[:top_bar_proxy, :] = 0
    if bottom_bar_proxy < proxy_h:
        fg_mask[bottom_bar_proxy:, :] = 0

    close_k = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    fg_closed = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, close_k)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(fg_closed, connectivity=8)

    avatar_h_min = 0.115 * w
    v_pad = 0.008 * w
    left_avatars_y: list[tuple[float, float]] = []
    right_avatars_y: list[tuple[float, float]] = []
    left_bubbles: list[tuple[float, float, float, float]] = []
    right_bubbles: list[tuple[float, float, float, float]] = []

    # Pass 1: collect direct avatars in left/right columns and classify bubbles
    for lbl in range(1, num_labels):
        cx = int(stats[lbl, cv2.CC_STAT_LEFT])
        cy = int(stats[lbl, cv2.CC_STAT_TOP])
        cw = int(stats[lbl, cv2.CC_STAT_WIDTH])
        ch = int(stats[lbl, cv2.CC_STAT_HEIGHT])
        if cw < 4 or ch < 4:
            continue

        x0 = cx * inv
        y0 = cy * inv
        x1 = (cx + cw) * inv
        y1 = (cy + ch) * inv
        rel_x0 = x0 / float(w)
        rel_x1 = x1 / float(w)
        rel_w = (x1 - x0) / float(w)
        rel_h = (y1 - y0) / float(w)

        # Direct avatar square in left (0.005W..0.16W) or right (0.84W..0.995W) column
        is_left_col = rel_x0 >= 0.005 and rel_x1 <= 0.165 and 0.03 <= rel_w <= 0.155
        is_right_col = rel_x0 >= 0.835 and rel_x1 <= 0.995 and 0.03 <= rel_w <= 0.155
        if (is_left_col or is_right_col) and 0.03 <= rel_h <= 0.15:
            cy_mid = 0.5 * (y0 + y1)
            box_h = min(0.14 * w, max((y1 - y0) + 2.0 * v_pad, avatar_h_min))
            av_y0 = max(float(top_bar_h), cy_mid - 0.5 * box_h)
            av_y1 = min(float(bottom_bar_y), av_y0 + box_h)
            av_x0 = 0.015 * w if is_left_col else 0.85 * w
            av_x1 = 0.148 * w if is_left_col else 0.985 * w
            boxes.append(
                RawBox(
                    polygon=_rect_poly(av_x0, av_y0, av_x1, av_y1),
                    rule_tag="chat_ui",
                    confidence=0.95,
                    coord_space="pixel_px",
                    metadata={"subtype": "avatar_left" if is_left_col else "avatar_right"},
                )
            )
            if is_left_col:
                left_avatars_y.append((av_y0, av_y1))
            else:
                right_avatars_y.append((av_y0, av_y1))
            continue

        is_centered_card = 0.14 <= rel_x0 <= 0.25 and 0.75 <= rel_x1 <= 0.86
        if not is_centered_card and 0.14 <= rel_x0 <= 0.24 and rel_w >= 0.10 and rel_h >= 0.04:
            left_bubbles.append((x0, y0, x1, y1))
        elif not is_centered_card and 0.76 <= rel_x1 <= 0.87 and rel_w >= 0.10 and rel_h >= 0.04:
            right_bubbles.append((x0, y0, x1, y1))

    # Pass 2: emit fallback avatar slots ONLY when no direct avatar exists near bubble top y0
    # (never paint blind group_nick_band over photos/images; group nicks are handled by OCR 3d)
    for _x0, y0, _x1, _y1 in left_bubbles:
        if any(abs(y0 - ay0) <= 0.12 * w for ay0, _ in left_avatars_y):
            continue
        av_y0 = max(float(top_bar_h), y0 - 0.01 * w)
        av_y1 = min(float(bottom_bar_y), av_y0 + avatar_h_min)
        boxes.append(
            RawBox(
                polygon=_rect_poly(0.015 * w, av_y0, 0.148 * w, av_y1),
                rule_tag="chat_ui",
                confidence=0.9,
                coord_space="pixel_px",
                metadata={"subtype": "avatar_left_slot"},
            )
        )
        left_avatars_y.append((av_y0, av_y1))

    for _x0, y0, _x1, _y1 in right_bubbles:
        if any(abs(y0 - ay0) <= 0.12 * w for ay0, _ in right_avatars_y):
            continue
        av_y0 = max(float(top_bar_h), y0 - 0.01 * w)
        av_y1 = min(float(bottom_bar_y), av_y0 + avatar_h_min)
        boxes.append(
            RawBox(
                polygon=_rect_poly(0.85 * w, av_y0, 0.985 * w, av_y1),
                rule_tag="chat_ui",
                confidence=0.9,
                coord_space="pixel_px",
                metadata={"subtype": "avatar_right_slot"},
            )
        )
        right_avatars_y.append((av_y0, av_y1))

    # 3. Text-level chat PII (@mentions, quote prefix, forwarding title, canvas-bg group nicks)
    for tok in tokens:
        x0, y0, x1, y1 = token_aabb(tok)
        if y1 <= top_bar_h or y0 >= bottom_bar_y:
            continue
        text = tok.text.strip()
        if not text:
            continue

        # Never redact conversation timestamps (e.g. "昨天 14:30", "上午10:25", "14:32")
        if _is_timestamp_token(text):
            continue

        # 3a. @mention inside bubbles
        for m in _AT_MENTION_RE.finditer(tok.text):
            boxes.append(
                RawBox(
                    polygon=slice_token_polygon(tok, m.start(), m.end()),
                    rule_tag="chat_ui",
                    confidence=tok.confidence,
                    coord_space=tok.coord_space,
                    metadata={"subtype": "at_mention"},
                )
            )
            forbidden.add(m.group(0))

        # 3b. Merged forwarding card title
        if _FORWARD_TITLE_RE.search(text):
            boxes.append(
                RawBox(
                    polygon=tok.polygon,
                    rule_tag="chat_ui",
                    confidence=tok.confidence,
                    coord_space=tok.coord_space,
                    metadata={"subtype": "forward_title"},
                )
            )
            forbidden.add(text)

        # 3c. Quote reply prefix before colon (<= 15 chars, inside bubble, never timestamps/URLs)
        qm = _QUOTE_PREFIX_RE.match(tok.text)
        if qm and 0.16 * w <= x0 <= 0.65 * w:
            prefix = qm.group(1)
            after_colon = tok.text[qm.end() :]
            is_time_like = prefix.isdigit() or bool(_TIME_MINUTE_TAIL_RE.match(after_colon))
            is_url = after_colon.startswith("//") or prefix.lower() in _URL_SCHEMES
            if not is_time_like and not is_url:
                boxes.append(
                    RawBox(
                        polygon=slice_token_polygon(tok, qm.start(1), qm.end(1)),
                        rule_tag="chat_ui",
                        confidence=tok.confidence,
                        coord_space=tok.coord_space,
                        metadata={"subtype": "quote_nick"},
                    )
                )
                forbidden.add(prefix)

        # 3d. Group nickname token: MUST sit outside any bubble directly on chat canvas bg_color
        #     (protects 1-on-1 message body text like "收到" sitting inside white/green bubbles!)
        if 0.15 * w <= x0 <= 0.32 * w and (x1 - x0) <= 0.45 * w:
            for ay0, ay1 in left_avatars_y:
                av_h = max(1.0, ay1 - ay0)
                if ay0 - 0.15 * av_h <= y0 <= ay0 + 0.40 * av_h and (y1 - y0) <= 0.55 * av_h:
                    if _is_token_on_chat_canvas_bg(
                        proxy, bg_color, (x0, y0, x1, y1), scale, fg_thresh
                    ):
                        boxes.append(
                            RawBox(
                                polygon=tok.polygon,
                                rule_tag="chat_ui",
                                confidence=tok.confidence,
                                coord_space=tok.coord_space,
                                metadata={"subtype": "group_nick_token"},
                            )
                        )
                        forbidden.add(text)
                    break

    return boxes, ChatUiMode.EXPLICIT, False, forbidden
