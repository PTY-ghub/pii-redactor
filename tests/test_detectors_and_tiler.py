"""Phase 3 unit tests: regex, wordlist, 2-stage label OBB, seam tiler, chat UI, and normalizer."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from pii_redactor.config import PolicyConfig
from pii_redactor.core.box_normalizer import normalize_boxes
from pii_redactor.core.tiler import iter_tiles, merge_tiled_boxes
from pii_redactor.detectors.chat_ui_detector import detect_chat_ui
from pii_redactor.detectors.label_obb_detector import detect_form_fields
from pii_redactor.detectors.regex_detector import detect_regex_pii, is_valid_cn_id, is_valid_luhn
from pii_redactor.detectors.wordlist_detector import detect_wordlist_pii, load_wordlist
from pii_redactor.types import ChatUiMode, Polygon, TextToken


def _tok(
    text: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    conf: float = 0.98,
    space: str = "pixel_px",
) -> TextToken:
    poly: Polygon = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    return TextToken(
        polygon=poly,
        text=text,
        confidence=conf,
        coord_space="pixel_px" if space == "pixel_px" else "pdf_pt",
    )


def _poly_aabb(poly: Polygon) -> tuple[float, float, float, float]:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return (min(xs), min(ys), max(xs), max(ys))


def _overlap_ratio(
    target: tuple[float, float, float, float],
    boxes: list[Polygon],
) -> float:
    tx0, ty0, tx1, ty1 = target
    t_area = max(1.0, (tx1 - tx0) * (ty1 - ty0))
    covered = 0.0
    for poly in boxes:
        bx0, by0, bx1, by1 = _poly_aabb(poly)
        iw = max(0.0, min(tx1, bx1) - max(tx0, bx0))
        ih = max(0.0, min(ty1, by1) - max(ty0, by0))
        covered += iw * ih
    return min(1.0, covered / t_area)


def test_cross_token_regex_bank_card_mobile_lowercase_x_id() -> None:
    # 1. Valid lowercase 'x' ID card (11010519491231002X -> lowercase x)
    assert is_valid_cn_id("11010519491231002x")
    # 2. Valid Luhn 19-digit card: 6222020200001234562
    assert is_valid_luhn("6222020200001234562")

    tokens = [
        # Bank card split across 5 tokens with spaces
        _tok("6222", 10, 10, 60, 30),
        _tok("0202", 70, 10, 120, 30),
        _tok("0000", 130, 10, 180, 30),
        _tok("1234", 190, 10, 240, 30),
        _tok("562", 250, 10, 290, 30),
        # +86 mobile with hyphens
        _tok("电话:+86 138-0013-8000", 10, 60, 260, 80),
        # Lowercase x ID card
        _tok("身份证:11010519491231002x", 10, 110, 280, 130),
        # Context-constrained medical record ID
        _tok("病案号:", 10, 160, 80, 180),
        _tok("MR202600987", 100, 160, 220, 180),
    ]

    boxes, forbidden = detect_regex_pii(tokens)
    subtypes = {b.metadata.get("subtype") for b in boxes}
    assert {"bank_card", "mobile", "cn_id", "context_id"}.issubset(subtypes)
    assert "6222020200001234562" in forbidden
    assert "11010519491231002x" in forbidden
    assert "MR202600987" in forbidden


def test_wordlist_loader_rejects_short_and_respects_allowlist(tmp_path: Path) -> None:
    cw = tmp_path / "custom_words.txt"
    cw.write_text("\ufeff# comment\n张\n张三丰\n常规\n", encoding="utf-8")
    al = tmp_path / "allowlist.txt"
    al.write_text("血常规检验\n", encoding="utf-8")

    custom_words, skipped = load_wordlist(cw, min_len=2)
    allowlist, _ = load_wordlist(al, min_len=1)
    assert skipped == 1
    assert "张" not in custom_words
    assert custom_words == ["张三丰", "常规"]

    tokens = [
        _tok("患者张三丰 血常规检验正常", 10, 10, 300, 35),
    ]
    boxes, forbidden = detect_wordlist_pii(tokens, custom_words, allowlist)
    assert len(boxes) == 1
    assert "张三丰" in forbidden
    assert "常规" not in forbidden


def test_label_obb_two_stage_captures_unknown_name_without_swallowing_neighbors() -> None:
    cfg = PolicyConfig()

    # Case 1: Single-token colon split ("姓名：陌生人 性别：男")
    t_single = _tok("姓名：陌生人 性别：男", 40, 40, 280, 65)
    boxes_a, forb_a, _ = detect_form_fields([t_single], (1200, 900), cfg)
    assert len(boxes_a) == 1
    assert "陌生人" in forb_a
    # Ensure box covers only middle substring, not "性别：男" at the right end
    aabb_a = _poly_aabb(boxes_a[0].polygon)
    assert aabb_a[2] < 210.0

    # Case 1b: Single-token pre-redacted / blank gap ("姓名：      性别：男")
    # Must truly re-redact the gap without overlapping "性别：男"
    t_gap = _tok("姓名：      性别：男", 40, 90, 300, 115)
    boxes_gap, _, strong_gap = detect_form_fields([t_gap], (1200, 900), cfg)
    assert len(boxes_gap) == 1
    assert boxes_gap[0].metadata.get("stage") == "A_gap"
    assert len(strong_gap) == 1
    aabb_gap = _poly_aabb(boxes_gap[0].polygon)
    # Must stop strictly before "性别：男" (which starts around x=200)
    assert aabb_gap[2] < 205.0

    # Case 2: Dual-token printed unknown name (high conf!) + adjacent stop header & lab numeric
    tokens_b = [
        _tok("姓名：", 40, 50, 100, 74, conf=0.99),
        _tok("宇文拓", 108, 50, 178, 74, conf=0.99),
        _tok("性别：男", 200, 50, 280, 74, conf=0.99),
        _tok("5.6mmol/L", 310, 50, 410, 74, conf=0.99),
    ]
    boxes_b, forb_b, _ = detect_form_fields(tokens_b, (1200, 900), cfg)
    assert len(boxes_b) == 1
    assert "宇文拓" in forb_b

    norm_polys = normalize_boxes(boxes_b, 900.0, 1200.0, cfg, coord_space="pixel_px")
    # Unknown name 100% covered
    assert _overlap_ratio((108.0, 50.0, 178.0, 74.0), norm_polys) >= 0.95
    # Adjacent "性别：男" and "5.6mmol/L" have 0 mis-redaction!
    assert _overlap_ratio((200.0, 50.0, 280.0, 74.0), norm_polys) == 0.0
    assert _overlap_ratio((310.0, 50.0, 410.0, 74.0), norm_polys) == 0.0


def test_label_obb_tilted_10_deg_handwritten_extension() -> None:
    cfg = PolicyConfig()
    angle = math.radians(10.0)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    w_tok, h_tok = 60.0, 24.0
    tl = (100.0, 100.0)
    tr = (tl[0] + w_tok * cos_a, tl[1] + w_tok * sin_a)
    bl = (tl[0] - h_tok * sin_a, tl[1] + h_tok * cos_a)
    br = (tr[0] - h_tok * sin_a, tr[1] + h_tok * cos_a)

    tilted_anchor = TextToken(
        polygon=(tl, tr, br, bl),
        text="姓名：",
        confidence=0.96,
        coord_space="pixel_px",
    )
    boxes, _, _ = detect_form_fields([tilted_anchor], (1600, 1200), cfg)
    assert len(boxes) == 1
    b_tl, b_tr, _, _ = boxes[0].polygon
    # Extended OBB direction matches anchor tilt angle (~10 deg)
    ext_angle = math.degrees(math.atan2(b_tr[1] - b_tl[1], b_tr[0] - b_tl[0]))
    assert abs(ext_angle - 10.0) < 1.0


def test_seam_tiler_never_bisects_400px_qr_on_1080x16000_long_image() -> None:
    cfg = PolicyConfig()
    # Create 1080x16000 canvas with a dense 400x400 QR-like checkerboard across nominal cut y=2048
    img = np.full((16000, 1080, 3), 245, dtype=np.uint8)
    qr_y0, qr_y1 = 1860, 2260
    qr_x0, qr_x1 = 340, 740
    # Draw high-contrast checkerboard inside [qr_y0:qr_y1, qr_x0:qr_x1]
    yy, xx = np.mgrid[qr_y0:qr_y1, qr_x0:qr_x1]
    checker = (((yy // 10) + (xx // 10)) % 2 == 0).astype(np.uint8) * 255
    img[qr_y0:qr_y1, qr_x0:qr_x1, :] = checker[:, :, None]

    tiles = list(iter_tiles(img, cfg))
    assert len(tiles) >= 7
    # At least one tile must completely contain the 400px QR block vertically!
    fully_contained = any(t.y0 <= qr_y0 and t.y1 >= qr_y1 for t in tiles)
    assert fully_contained is True


def test_chat_ui_standard_mode_zero_false_trigger_and_unrouted_detection() -> None:
    cfg = PolicyConfig()

    # 1. Vertical homework photo (1080x1920) with natural lighting noise -> 0 boxes, NOT suspected
    rng = np.random.default_rng(42)
    homework = rng.integers(210, 250, size=(1920, 1080, 3), dtype=np.uint8)
    hw_tokens = [_tok("一年级数学口算练习", 300, 80, 760, 130)]
    boxes_hw, mode_hw, susp_hw, _ = detect_chat_ui(homework, hw_tokens, force_chat=False, cfg=cfg)
    assert boxes_hw == []
    assert mode_hw == ChatUiMode.NONE
    assert susp_hw is False

    # 2. Unrouted phone chat screenshot (1080x2400, uniform bg, centered timestamp)
    chat_img = np.full((2400, 1080, 3), 237, dtype=np.uint8)
    # Top bar + left/right avatars + left/right bubbles
    chat_img[:120, :, :] = 225
    chat_img[240:340, 28:128, :] = (60, 130, 220)  # left avatar
    chat_img[290:420, 155:760, :] = (255, 255, 255)  # left bubble (below avatar top -> group nick)
    chat_img[500:600, 950:1050, :] = (180, 80, 90)  # right avatar
    chat_img[500:620, 320:920, :] = (149, 236, 105)  # right bubble

    chat_tokens = [
        _tok("14:32", 490, 170, 590, 200),
        _tok("群友老王", 155, 245, 280, 278),
        _tok("你好 @小明 请查收", 175, 320, 520, 360),
    ]

    # Standard mode: ZERO UI boxes, but triggers suspected_unrouted=True
    boxes_std, mode_std, susp_std, _ = detect_chat_ui(
        chat_img, chat_tokens, force_chat=False, cfg=cfg
    )
    assert boxes_std == []
    assert mode_std == ChatUiMode.NONE
    assert susp_std is True

    # Explicit chat mode: redacts top bar, avatars, group nick, and @小明
    boxes_exp, mode_exp, susp_exp, forb_exp = detect_chat_ui(
        chat_img, chat_tokens, force_chat=True, cfg=cfg
    )
    assert mode_exp == ChatUiMode.EXPLICIT
    assert susp_exp is False
    subtypes = {b.metadata.get("subtype") for b in boxes_exp}
    assert "top_bar" in subtypes
    assert "at_mention" in subtypes
    assert "@小明" in forb_exp
    assert len(merge_tiled_boxes(boxes_exp)) >= 4


def test_chat_ui_protects_timestamps_and_1on1_bubble_text_covers_top_nick_and_full_avatars() -> (
    None
):
    cfg = PolicyConfig()
    # Realistic 1080x2340 notched phone 1-on-1 light-mode chat screenshot
    img = np.full((2340, 1080, 3), 237, dtype=np.uint8)
    # Status bar (0..110) + Nav bar (110..225) with bottom divider at y=225
    img[:225, :, :] = 235
    img[224:226, :, :] = 205  # subtle nav bar divider
    # Left avatar with light outer frame (24..144) and smaller dark inner photo (48..118)
    img[340:460, 24:144, :] = (232, 232, 232)  # light border close to bg
    img[365:435, 48:118, :] = (60, 110, 180)  # dark center
    # 1-on-1 left white bubble starting at same Y as left avatar (contains "收到")
    img[340:440, 175:320, :] = (255, 255, 255)
    # Right avatar (936..1056) and green bubble
    img[560:680, 936:1056, :] = (190, 90, 90)
    img[560:660, 620:905, :] = (149, 236, 105)
    # Bottom chat input bar (y=2140..2340) with voice icon, white input box, and + icon
    img[2140:, :, :] = 245
    img[2140:2142, :, :] = 210
    img[2170:2260, 30:120, :] = (60, 60, 60)  # voice icon in left avatar column
    img[2165:2265, 160:840, :] = (255, 255, 255)  # white input box
    img[2170:2260, 960:1050, :] = (60, 60, 60)  # + icon in right avatar column

    tokens = [
        _tok("16:20", 60, 35, 160, 68),  # status bar clock
        _tok("李老师", 470, 148, 610, 196),  # top nav bar contact nickname
        _tok("昨天14:30", 450, 270, 630, 305),  # conversation timestamp (no space!)
        _tok("收到", 200, 368, 285, 412),  # 1-on-1 left message inside white bubble
        _tok("上午10:25", 450, 490, 630, 525),  # second timestamp
        _tok("https://u.jd.com/mg4pW97", 350, 590, 860, 630),  # URL inside green bubble
        _tok("可按住 转文字", 380, 2195, 620, 2235),  # bottom input bar hint
    ]

    boxes, mode, _, _ = detect_chat_ui(img, tokens, force_chat=True, cfg=cfg)
    assert mode == ChatUiMode.EXPLICIT
    norm_polys = normalize_boxes(boxes, 1080.0, 2340.0, cfg, coord_space="pixel_px")

    # 1. Top contact nickname ("李老师") covered tightly WITHOUT blacking out status bar!
    assert _overlap_ratio((470.0, 148.0, 610.0, 196.0), norm_polys) >= 0.99
    assert _overlap_ratio((60.0, 35.0, 160.0, 68.0), norm_polys) == 0.0
    # 2. Both full avatar squares (including light outer border) 100% covered
    assert _overlap_ratio((24.0, 340.0, 144.0, 460.0), norm_polys) >= 0.95
    assert _overlap_ratio((936.0, 560.0, 1056.0, 680.0), norm_polys) >= 0.95
    # 3. Conversation timestamps ("昨天14:30", "上午10:25") 0% covered!
    assert _overlap_ratio((450.0, 270.0, 630.0, 305.0), norm_polys) == 0.0
    assert _overlap_ratio((450.0, 490.0, 630.0, 525.0), norm_polys) == 0.0
    # 4. 1-on-1 bubble message ("收到") and URL ("https://...") 0% covered!
    assert _overlap_ratio((200.0, 368.0, 285.0, 412.0), norm_polys) == 0.0
    assert _overlap_ratio((350.0, 590.0, 860.0, 630.0), norm_polys) == 0.0
    # 5. Bottom input bar icons (voice & +) 0% covered!
    assert _overlap_ratio((30.0, 2170.0, 120.0, 2260.0), norm_polys) == 0.0
    assert _overlap_ratio((960.0, 2170.0, 1050.0, 2260.0), norm_polys) == 0.0

    # 6. Auto-chat mode activates automatically on chat screenshots without force_chat=True
    auto_boxes, auto_mode, auto_susp, _ = detect_chat_ui(
        img, tokens, force_chat=False, auto_chat=True, cfg=cfg
    )
    assert auto_mode == ChatUiMode.EXPLICIT
    assert auto_susp is False
    assert len(auto_boxes) == len(boxes)


def test_auto_chat_pc_arbitrary_width_snip_and_ambiguous_fallback() -> None:
    cfg = PolicyConfig()

    # 1. 780x520 PC WeChat snip (non-phone width, H/W < 1.6) with avatars + bubbles + timestamp
    pc_img = np.full((520, 780, 3), 237, dtype=np.uint8)
    pc_img[:58, :, :] = 235
    pc_img[57:59, :, :] = 205
    # Left avatar (x=20..64, y=130..174) + left white bubble (x=80..320, y=130..195)
    pc_img[130:174, 20:64, :] = (60, 110, 180)
    pc_img[130:195, 80:320, :] = (255, 255, 255)
    # Right avatar (x=716..760, y=260..304) + right green bubble (x=470..700, y=260..325)
    pc_img[260:304, 716:760, :] = (180, 90, 90)
    pc_img[260:325, 470:700, :] = (149, 236, 105)

    pc_tokens = [
        _tok("项目沟通群", 310, 18, 460, 44),
        _tok("昨天 14:30", 330, 82, 450, 104),
        _tok("好的收到", 100, 148, 220, 176),
    ]
    boxes, mode, susp, _ = detect_chat_ui(
        pc_img, pc_tokens, force_chat=False, auto_chat=True, cfg=cfg
    )
    assert mode == ChatUiMode.EXPLICIT
    assert susp is False
    assert len(boxes) >= 3

    # 2. Ambiguous 780x420 fragment: solid chat bg + centered timestamp, NO avatars
    frag_img = np.full((420, 780, 3), 237, dtype=np.uint8)
    frag_img[140:210, 140:640, :] = (255, 255, 255)
    frag_tokens = [_tok("昨天 14:30", 330, 60, 450, 84)]
    f_boxes, f_mode, f_susp, _ = detect_chat_ui(
        frag_img, frag_tokens, force_chat=False, auto_chat=True, cfg=cfg
    )
    assert f_boxes == []
    assert f_mode == ChatUiMode.NONE
    assert f_susp is True

    # 3. 780x520 document photo crop with natural lighting gradient/noise -> 0 false positives
    rng = np.random.default_rng(42)
    doc_img = np.clip(
        225 + rng.integers(-18, 18, size=(520, 780, 3), dtype=np.int16), 0, 255
    ).astype(np.uint8)
    d_boxes, d_mode, d_susp, _ = detect_chat_ui(
        doc_img, frag_tokens, force_chat=False, auto_chat=True, cfg=cfg
    )
    assert d_boxes == []
    assert d_mode == ChatUiMode.NONE
    assert d_susp is False


def test_single_frame_image_pipeline_honors_auto_chat(tmp_path: Path) -> None:
    import io

    from PIL import Image

    from pii_redactor.core.pipeline import RedactionPipeline
    from pii_redactor.types import EntryMode, ModelPaths, RouteTarget

    # Build a synthetic 780x520 PC chat PNG
    pc_img = np.full((520, 780, 3), 237, dtype=np.uint8)
    pc_img[:58, :, :] = 235
    pc_img[57:59, :, :] = 205
    pc_img[130:174, 20:64, :] = (60, 110, 180)
    pc_img[130:195, 80:320, :] = (255, 255, 255)
    pc_img[260:304, 716:760, :] = (180, 90, 90)
    pc_img[260:325, 470:700, :] = (149, 236, 105)
    buf = io.BytesIO()
    Image.fromarray(pc_img).save(buf, format="PNG")
    buf.seek(0)

    class _StubOcr:
        def recognize_tile(
            self, _rgb: np.ndarray, *, offset_x: int = 0, offset_y: int = 0
        ) -> list[TextToken]:
            _ = (offset_x, offset_y)
            return [
                _tok("项目沟通群", 310, 18, 460, 44),
                _tok("昨天 14:30", 330, 82, 450, 104),
                _tok("好的收到", 100, 148, 220, 176),
            ]

    class _StubVision:
        def detect_across_tiles(
            self, _rgb: np.ndarray, _tiles: list[object], _cfg: PolicyConfig
        ) -> list[object]:
            return []

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    dummy_models = ModelPaths(
        ocr_det=tmp_path / "det.onnx",
        ocr_rec=tmp_path / "rec.onnx",
        ocr_cls=tmp_path / "cls.onnx",
        ocr_keys=tmp_path / "keys.txt",
        face_yunet=tmp_path / "yunet.onnx",
    )
    pipeline = RedactionPipeline(
        model_paths=dummy_models,
        config_dir=cfg_dir,
        cfg=PolicyConfig(),
        ocr_engine=_StubOcr(),  # type: ignore[arg-type]
        vision_detector=_StubVision(),  # type: ignore[arg-type]
    )
    out_tmp = tmp_path / "out.tmp"
    outcome = pipeline.process_stream(
        stream=buf,
        input_ext=".png",
        run_tag="20261216_000000_000_abcd",
        input_sha256_prefix="abcd1234",
        entry_mode=EntryMode.CLIPBOARD,
        force_chat=False,
        tmp_output_path=out_tmp,
        auto_chat=True,
    )
    assert outcome.result.hits_by_rule["chat_ui"] > 0
    assert outcome.result.route_target == RouteTarget.OUTPUT
    assert outcome.preview_rgb is not None


