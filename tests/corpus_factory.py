"""Deterministic synthetic acceptance corpus factory covering all 7 target scenarios."""

from __future__ import annotations

import io
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import fitz
import numpy as np
import pillow_heif
import zxingcpp
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Synthetic non-real PII constants (valid checksums for deterministic testing)
SYNTH_ID_1 = "11010519491231002X"
SYNTH_ID_2 = "44010119900307888x"  # wait: we'll compute valid checksum dynamically below
SYNTH_CARD_1 = "6222 0202 0000 1234 562"
SYNTH_MOBILE_1 = "+86 138-0013-8000"
SYNTH_MOBILE_2 = "13912345678"
SYNTH_EMAIL_1 = "patient.demo@example.invalid"
SYNTH_CUSTOM_ORG = "示例科技股份有限公司"
SYNTH_CUSTOM_SCHOOL = "示例附属小学"
SYNTH_CUSTOM_NAME = "欧阳测试"


def make_valid_cn_id(prefix17: str, lowercase_x: bool = False) -> str:
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check_chars = "10X98765432"
    total = sum(int(c) * w for c, w in zip(prefix17, weights, strict=True))
    chk = check_chars[total % 11]
    if lowercase_x and chk == "X":
        chk = "x"
    return prefix17 + chk


def make_valid_uscc() -> str:
    chars = "0123456789ABCDEFGHJKLMNPQRTUWXY"
    weights = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)
    body = "91110108MA01ABCD1"
    total = sum(chars.index(c) * w for c, w in zip(body, weights, strict=True))
    rem = 31 - (total % 31)
    chk = chars[0 if rem == 31 else rem]
    return body + chk


VALID_ID_LOWER_X = make_valid_cn_id("11010519491231002", lowercase_x=True)
VALID_ID_2 = make_valid_cn_id("44010119900307123")
VALID_USCC = make_valid_uscc()


@dataclass
class AnnotatedBox:
    category: str  # strong_format | barcode | form_field | wordlist | chat_ui | protected
    bbox: tuple[float, float, float, float]  # x0, y0, x1, y1 in pixel_px (or pdf_pt for pdf)
    page: int = 0
    label: str = ""


@dataclass
class CorpusSample:
    sample_id: str
    scenario: str
    filename: str
    path: str
    channel: str  # inbox | inbox_chat | desktop_drop
    expected_route: str  # output | review_needed | failed
    expected_review_reason: str | None = None
    expected_error_code: str | None = None
    secrets: list[str] = field(default_factory=list)
    pii_boxes: list[AnnotatedBox] = field(default_factory=list)
    protected_non_pii_boxes: list[AnnotatedBox] = field(default_factory=list)


def _get_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in (
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
        "C:/Windows/Fonts/simsun.ttc",
        "C:/Windows/Fonts/arial.ttf",
    ):
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size=size)
    return ImageFont.load_default()


def _draw_text_and_bbox(
    draw: ImageDraw.ImageDraw,
    xy: tuple[int, int],
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int] = (20, 20, 20),
) -> tuple[float, float, float, float]:
    draw.text(xy, text, font=font, fill=fill)
    bbox = draw.textbbox(xy, text, font=font)
    return (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))


def _make_barcode_pil(
    fmt: zxingcpp.BarcodeFormat,
    payload: str,
    width: int,
    height: int,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Generate barcode PIL image and its tight non-white ink bbox (excluding quiet zone)."""
    bc = zxingcpp.write_barcode(fmt, payload, width=width, height=height)
    arr = np.asarray(bc, dtype=np.uint8)
    if arr.ndim == 2:
        rgb = np.stack([arr, arr, arr], axis=-1)
        dark = arr < 128
    else:
        rgb = arr[:, :, :3]
        dark = rgb.mean(axis=2) < 128
    ys, xs = np.where(dark)
    if len(xs) > 0 and len(ys) > 0:
        tight = (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)
    else:
        tight = (0, 0, width, height)
    return Image.fromarray(rgb), tight


def _rotate_bbox(
    bbox: tuple[float, float, float, float],
    img_w: int,
    img_h: int,
    angle_deg: float,
) -> tuple[float, float, float, float]:
    """Rotate a bbox around image center matching PIL Image.rotate(angle_deg, expand=False)."""
    import math

    cx, cy = img_w / 2.0, img_h / 2.0
    rad = math.radians(-angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    corners = [
        (bbox[0], bbox[1]),
        (bbox[2], bbox[1]),
        (bbox[2], bbox[3]),
        (bbox[0], bbox[3]),
    ]
    r_xs: list[float] = []
    r_ys: list[float] = []
    for x, y in corners:
        dx, dy = x - cx, y - cy
        r_xs.append(cx + dx * cos_a - dy * sin_a)
        r_ys.append(cy + dx * sin_a + dy * cos_a)
    # Use inner 70% core around rotated center to avoid corner background inflation on AABB check
    rx0, rx1 = min(r_xs), max(r_xs)
    ry0, ry1 = min(r_ys), max(r_ys)
    mx = 0.15 * (rx1 - rx0)
    my = 0.15 * (ry1 - ry0)
    return (rx0 + mx, ry0 + my, rx1 - mx, ry1 - my)


def _apply_degradation(
    img: Image.Image,
    *,
    angle_deg: float = 0.0,
    noise_sigma: float = 0.0,
    gradient: bool = False,
) -> Image.Image:
    arr = np.asarray(img, dtype=np.float32)
    h, w = arr.shape[:2]
    if gradient:
        grad = np.linspace(-14.0, 14.0, w, dtype=np.float32)[None, :, None]
        arr = np.clip(arr + grad, 0, 255)
    if noise_sigma > 0.0:
        rng = np.random.default_rng(12345)
        arr = np.clip(arr + rng.normal(0.0, noise_sigma, size=arr.shape), 0, 255)
    out = Image.fromarray(arr.astype(np.uint8))
    if abs(angle_deg) > 0.1:
        out = out.rotate(
            angle_deg, resample=Image.Resampling.BICUBIC, expand=False, fillcolor=(245, 245, 245)
        )
    return out


def _draw_handwritten_scribble(draw: ImageDraw.ImageDraw, x0: int, y0: int, w: int, h: int) -> None:
    """Draw realistic ink strokes simulating a handwritten name inside a fill slot."""
    pts = [
        (x0 + 8, y0 + h // 2),
        (x0 + w // 4, y0 + 6),
        (x0 + w // 2, y0 + h - 6),
        (x0 + 3 * w // 4, y0 + 8),
        (x0 + w - 10, y0 + h // 2),
    ]
    draw.line(pts, fill=(30, 50, 120), width=3)


def generate_acceptance_corpus(base_dir: Path) -> tuple[list[CorpusSample], Path]:
    """Generate >=20 deterministic synthetic samples across all 7 scenarios + ground-truth JSON."""
    corpus_dir = base_dir / "synthetic_corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    samples: list[CorpusSample] = []

    font_title = _get_font(34)
    font_body = _get_font(28)
    font_small = _get_font(22)

    # --- Scenario 1: Exam Reports (4 samples) ---
    # 01: 10-page native electronic PDF with repeated header logo
    p01 = corpus_dir / f"{SYNTH_CUSTOM_NAME}_2026体检报告_10页.pdf"
    doc = fitz.open()
    logo_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (30, 100, 190)).save(logo_buf, format="PNG")
    logo_bytes = logo_buf.getvalue()
    p01_pii: list[AnnotatedBox] = []
    p01_prot: list[AnnotatedBox] = []
    for p_i in range(10):
        page = doc.new_page(width=595, height=842)
        page.insert_image(fitz.Rect(480, 20, 560, 70), stream=logo_bytes)
        page.insert_text(
            (50, 60), f"Physical Examination Report Page {p_i + 1} Summary", fontsize=14
        )
        if p_i == 0:
            page.insert_text((50, 110), f"ID: {SYNTH_ID_1}", fontsize=12)
            page.insert_text((50, 140), f"Mobile: {SYNTH_MOBILE_1}", fontsize=12)
            page.insert_text((50, 170), f"Email: {SYNTH_EMAIL_1}", fontsize=12)
            for secret_val in (SYNTH_ID_1, SYNTH_MOBILE_1, SYNTH_EMAIL_1):
                r = page.search_for(secret_val)[0]
                p01_pii.append(
                    AnnotatedBox(
                        "strong_format", (r.x0, r.y0, r.x1, r.y1), page=0, label=secret_val
                    )
                )
        page.insert_text((50, 230), "Hemoglobin: 135 g/L   Ref: 115-150 g/L", fontsize=12)
        page.insert_text((50, 260), "Glucose: 5.2 mmol/L   Ref: 3.9-6.1 mmol/L", fontsize=12)
        p01_prot.append(AnnotatedBox("protected", (50, 218, 320, 235), page=p_i, label="135 g/L"))
    doc.save(str(p01))
    doc.close()
    samples.append(
        CorpusSample(
            "01_exam_native_10p",
            "体检单",
            p01.name,
            str(p01),
            "inbox",
            "output",
            secrets=[SYNTH_ID_1, SYNTH_MOBILE_1, SYNTH_EMAIL_1, SYNTH_CUSTOM_NAME],
            pii_boxes=p01_pii,
            protected_non_pii_boxes=p01_prot,
        )
    )

    # 02: Exam JPEG Q70 photo with printed name, ID, mobile, QR, and protected lab values
    p02 = corpus_dir / f"{SYNTH_CUSTOM_NAME}_体检单照片.jpg"
    im02 = Image.new("RGB", (1100, 1400), (250, 250, 248))
    d02 = ImageDraw.Draw(im02)
    _draw_text_and_bbox(d02, (360, 40), "年度健康体检报告单", font_title)
    _draw_text_and_bbox(d02, (60, 130), "姓名：", font_body)
    b_name = _draw_text_and_bbox(d02, (150, 130), "欧阳测试", font_body)
    b_sex = _draw_text_and_bbox(d02, (420, 130), "性别：男", font_body)
    _draw_text_and_bbox(d02, (60, 200), "身份证号：", font_body)
    b_id = _draw_text_and_bbox(d02, (205, 200), SYNTH_ID_1, font_body)
    _draw_text_and_bbox(d02, (60, 270), "联系电话：", font_body)
    b_mob = _draw_text_and_bbox(d02, (205, 270), SYNTH_MOBILE_2, font_body)
    b_lab1 = _draw_text_and_bbox(
        d02, (60, 400), "空腹血糖    5.4 mmol/L    参考值 3.9-6.1", font_body
    )
    b_lab2 = _draw_text_and_bbox(
        d02, (60, 470), "血红蛋白    142 g/L       参考值 120-160", font_body
    )
    qr02, qr02_t = _make_barcode_pil(zxingcpp.BarcodeFormat.QRCode, "EXAM-2026-8899", 200, 200)
    im02.paste(qr02, (820, 120))
    im02 = _apply_degradation(im02, noise_sigma=3.0, gradient=True)
    im02.save(str(p02), format="JPEG", quality=70)
    samples.append(
        CorpusSample(
            "02_exam_photo_jpg",
            "体检单",
            p02.name,
            str(p02),
            "inbox",
            "output",
            secrets=[SYNTH_CUSTOM_NAME, SYNTH_ID_1, SYNTH_MOBILE_2],
            pii_boxes=[
                AnnotatedBox("form_field", b_name),
                AnnotatedBox("strong_format", b_id),
                AnnotatedBox("strong_format", b_mob),
                AnnotatedBox(
                    "barcode",
                    (820 + qr02_t[0], 120 + qr02_t[1], 820 + qr02_t[2], 120 + qr02_t[3]),
                ),
            ],
            protected_non_pii_boxes=[
                AnnotatedBox("protected", b_sex),
                AnnotatedBox("protected", b_lab1),
                AnnotatedBox("protected", b_lab2),
            ],
        )
    )

    # 03: Adversarial PDF with StructTreeRoot, Link URI, FreeText annot, TOC, metadata
    p03 = corpus_dir / "王二麻子_体检报告_对抗.pdf"
    doc = fitz.open()
    pg = doc.new_page(width=595, height=842)
    pg.insert_text((50, 80), "Adversarial Medical Examination Document Body Text", fontsize=12)
    pg.insert_text((50, 120), f"Patient ID: {VALID_ID_2}", fontsize=12)
    r03 = pg.search_for(VALID_ID_2)[0]
    pg.insert_link(
        {
            "kind": fitz.LINK_URI,
            "from": fitz.Rect(50, 150, 220, 170),
            "uri": "https://example.invalid/SECRET_URI_03",
        }
    )
    pg.add_freetext_annot(fitz.Rect(50, 190, 260, 220), "SECRET_ANNOT_03")
    doc.set_toc([[1, "SECRET_TOC_03", 1]])
    doc.set_metadata({"author": "SECRET_META_03"})
    sx = doc.get_new_xref()
    doc.update_object(
        sx, "<< /Type /StructTreeRoot /K << /S /P /ActualText (SECRET_STRUCT_03) >> >>"
    )
    doc.xref_set_key(doc.pdf_catalog(), "StructTreeRoot", f"{sx} 0 R")
    doc.save(str(p03))
    doc.close()
    samples.append(
        CorpusSample(
            "03_exam_adversarial",
            "体检单",
            p03.name,
            str(p03),
            "inbox",
            "output",
            secrets=[
                VALID_ID_2,
                "SECRET_URI_03",
                "SECRET_ANNOT_03",
                "SECRET_TOC_03",
                "SECRET_META_03",
                "SECRET_STRUCT_03",
                "王二麻子",
            ],
            pii_boxes=[AnnotatedBox("strong_format", (r03.x0, r03.y0, r03.x1, r03.y1))],
        )
    )

    # 04: Vertical long exam report (1080x2600) in standard mode -> 0% chat UI trigger
    p04 = corpus_dir / "长条体检单.png"
    im04 = Image.new("RGB", (1080, 2600), (248, 248, 245))
    d04 = ImageDraw.Draw(im04)
    _draw_text_and_bbox(d04, (320, 50), "生化全套检验长条报告", font_title)
    _draw_text_and_bbox(d04, (60, 140), "手机号：", font_body)
    b04_mob = _draw_text_and_bbox(d04, (190, 140), SYNTH_MOBILE_2, font_body)
    b04_prot = _draw_text_and_bbox(d04, (60, 320), "总胆固醇  4.6 mmol/L  正常", font_body)
    im04 = _apply_degradation(im04, noise_sigma=4.0)
    im04.save(str(p04), format="PNG")
    samples.append(
        CorpusSample(
            "04_exam_vertical_long",
            "体检单",
            p04.name,
            str(p04),
            "inbox",
            "output",
            secrets=[SYNTH_MOBILE_2],
            pii_boxes=[AnnotatedBox("strong_format", b04_mob)],
            protected_non_pii_boxes=[AnnotatedBox("protected", b04_prot)],
        )
    )

    # --- Scenario 2: Hospital Outpatient (3 samples) ---
    # 05: Outpatient slip with Code128 + QR + 病案号 + 患者姓名
    p05 = corpus_dir / "司马测试_门诊单.png"
    im05 = Image.new("RGB", (1100, 1200), (252, 252, 252))
    d05 = ImageDraw.Draw(im05)
    _draw_text_and_bbox(d05, (380, 40), "医院门诊处方笺", font_title)
    _draw_text_and_bbox(d05, (60, 120), "患者姓名：", font_body)
    b05_name = _draw_text_and_bbox(d05, (205, 120), "司马测试", font_body)
    b05_dept = _draw_text_and_bbox(d05, (480, 120), "科室：内科", font_body)
    _draw_text_and_bbox(d05, (60, 190), "病案号：", font_body)
    b05_mr = _draw_text_and_bbox(d05, (180, 190), "MR202600881", font_body)
    b05_med = _draw_text_and_bbox(d05, (60, 340), "诊断：上呼吸道感染  用法：每日三次", font_body)
    c128, c128_t = _make_barcode_pil(zxingcpp.BarcodeFormat.Code128, "OUTP202600881", 360, 90)
    im05.paste(c128, (60, 500))
    qr05, qr05_t = _make_barcode_pil(zxingcpp.BarcodeFormat.QRCode, "OUTP-QR-05", 180, 180)
    im05.paste(qr05, (840, 110))
    im05.save(str(p05), format="PNG")
    samples.append(
        CorpusSample(
            "05_outpatient_code128",
            "医院门诊单",
            p05.name,
            str(p05),
            "inbox",
            "output",
            secrets=["司马测试", "MR202600881"],
            pii_boxes=[
                AnnotatedBox("form_field", b05_name),
                AnnotatedBox("strong_format", b05_mr),
                AnnotatedBox(
                    "barcode",
                    (60 + c128_t[0], 500 + c128_t[1], 60 + c128_t[2], 500 + c128_t[3]),
                ),
                AnnotatedBox(
                    "barcode",
                    (840 + qr05_t[0], 110 + qr05_t[1], 840 + qr05_t[2], 110 + qr05_t[3]),
                ),
            ],
            protected_non_pii_boxes=[
                AnnotatedBox("protected", b05_dept),
                AnnotatedBox("protected", b05_med),
            ],
        )
    )

    # 06: 6-deg tilted outpatient photo with handwritten fill slot
    p06 = corpus_dir / "门诊单_斜拍手写.jpg"
    im06 = Image.new("RGB", (1100, 1200), (246, 245, 242))
    d06 = ImageDraw.Draw(im06)
    _draw_text_and_bbox(d06, (360, 50), "门诊登记表", font_title)
    _draw_text_and_bbox(d06, (80, 150), "姓名：", font_body)
    _draw_handwritten_scribble(d06, 180, 148, 130, 36)
    b06_sex = _draw_text_and_bbox(d06, (440, 150), "性别：女", font_body)
    _draw_text_and_bbox(d06, (80, 230), "手机号：", font_body)
    b06_mob = _draw_text_and_bbox(d06, (205, 230), SYNTH_MOBILE_2, font_body)
    im06 = _apply_degradation(im06, angle_deg=6.0, noise_sigma=3.0, gradient=True)
    im06.save(str(p06), format="JPEG", quality=75)
    samples.append(
        CorpusSample(
            "06_outpatient_rotated_6deg",
            "医院门诊单",
            p06.name,
            str(p06),
            "inbox",
            "output",
            secrets=[SYNTH_MOBILE_2],
            pii_boxes=[
                AnnotatedBox("form_field", _rotate_bbox((180, 145, 310, 190), 1100, 1200, 6.0)),
                AnnotatedBox("strong_format", _rotate_bbox(b06_mob, 1100, 1200, 6.0)),
            ],
            protected_non_pii_boxes=[
                AnnotatedBox("protected", _rotate_bbox(b06_sex, 1100, 1200, 6.0)),
            ],
        )
    )

    # 07: Partially blurred/glared top header + clear lower body -> HEADER_OR_PAGE_LOW_OCR_CONF
    p07 = corpus_dir / "门诊单_模糊反光.jpg"
    im07 = Image.new("RGB", (900, 1200), (248, 248, 248))
    d07 = ImageDraw.Draw(im07)
    # Crisp lower body so document is NOT DOC_ZERO_CONTENT
    _draw_text_and_bbox(
        d07, (60, 520), "临床诊断：常规复查随访记录单", font_body, fill=(20, 20, 20)
    )
    _draw_text_and_bbox(
        d07, (60, 600), "检验项目：血常规及生化基础检查", font_body, fill=(20, 20, 20)
    )
    # Severely degraded top header strip (glare + blur + low contrast)
    hdr = Image.new("RGB", (900, 260), (242, 242, 242))
    dh = ImageDraw.Draw(hdr)
    _draw_text_and_bbox(
        dh, (60, 60), "姓名：模糊反光  门诊号：998877", font_body, fill=(135, 135, 135)
    )
    _draw_text_and_bbox(
        dh, (60, 130), "科室：心内科  日期：2026-12-12", font_body, fill=(145, 145, 145)
    )
    hdr = hdr.filter(ImageFilter.GaussianBlur(radius=2.2))
    hdr = _apply_degradation(hdr, noise_sigma=22.0)
    im07.paste(hdr, (0, 0))
    im07.save(str(p07), format="JPEG", quality=45)
    samples.append(
        CorpusSample(
            "07_outpatient_low_conf_blur",
            "医院门诊单",
            p07.name,
            str(p07),
            "inbox",
            "review_needed",
            expected_review_reason="HEADER_OR_PAGE_LOW_OCR_CONF",
        )
    )

    # --- Scenario 3: Hospital Inspection Reports (3 samples) ---
    # 08: Dual-layer 4-strip Tr 3 searchable scan PDF
    p08 = corpus_dir / "双层扫描_检查报告.pdf"
    doc = fitz.open()
    pg = doc.new_page(width=600, height=800)
    for i in range(4):
        strip = Image.new("RGB", (600, 170), (248, 248, 248))
        if i == 0:
            ds = ImageDraw.Draw(strip)
            _draw_text_and_bbox(ds, (40, 40), f"检查报告 ID: {SYNTH_ID_1}", font_body)
        buf = io.BytesIO()
        strip.save(buf, format="PNG")
        pg.insert_image(fitz.Rect(20, 20 + i * 180, 580, 190 + i * 180), stream=buf.getvalue())
    pg.insert_text(
        (40, 60), f"Invisible Tr3 OCR Layer Text {SYNTH_ID_1}", fontsize=12, render_mode=3
    )
    doc.save(str(p08))
    doc.close()
    samples.append(
        CorpusSample(
            "08_lab_dual_layer_tr3",
            "医院检查报告",
            p08.name,
            str(p08),
            "inbox",
            "output",
            secrets=[SYNTH_ID_1],
        )
    )

    # 09: 5-page 200 DPI scanned PDF (tests AC-5 <=25s)
    p09 = corpus_dir / "五页扫描_检查报告.pdf"
    doc = fitz.open()
    for p_i in range(5):
        img_p = Image.new("RGB", (1100, 1500), (252, 252, 252))
        dp = ImageDraw.Draw(img_p)
        _draw_text_and_bbox(dp, (60, 60), f"检查报告 第{p_i + 1}页", font_title)
        _draw_text_and_bbox(dp, (60, 150), f"手机号：{SYNTH_MOBILE_2}", font_body)
        _draw_text_and_bbox(dp, (60, 230), "白细胞计数  6.5  正常参考范围", font_body)
        buf = io.BytesIO()
        img_p.save(buf, format="PNG")
        pg = doc.new_page(width=595, height=842)
        pg.insert_image(pg.rect, stream=buf.getvalue())
    doc.save(str(p09))
    doc.close()
    samples.append(
        CorpusSample(
            "09_lab_scan_5p",
            "医院检查报告",
            p09.name,
            str(p09),
            "inbox",
            "output",
            secrets=[SYNTH_MOBILE_2],
        )
    )

    # 10: Multi-frame TIFF -> outputs clean multi-page .pdf
    p10 = corpus_dir / "多页扫描_化验单.tif"
    t_pages: list[Image.Image] = []
    for i in range(2):
        ti = Image.new("RGB", (900, 1100), (252, 252, 252))
        dt = ImageDraw.Draw(ti)
        _draw_text_and_bbox(dt, (60, 60), f"化验单 第{i + 1}页", font_title)
        _draw_text_and_bbox(dt, (60, 150), f"身份证：{VALID_ID_2}", font_body)
        t_pages.append(ti)
    t_pages[0].save(
        str(p10), format="TIFF", save_all=True, append_images=t_pages[1:], dpi=(200, 200)
    )
    samples.append(
        CorpusSample(
            "10_lab_multiframe_tif",
            "医院检查报告",
            p10.name,
            str(p10),
            "inbox",
            "output",
            secrets=[VALID_ID_2],
        )
    )

    # --- Scenario 4: Contracts (3 samples) ---
    # 11: Multi-page contract with ZERO PII -> output/ (must NOT trigger DOC_ZERO_CONTENT!)
    p11 = corpus_dir / "标准服务合同_无敏感.pdf"
    doc = fitz.open()
    for p_i in range(3):
        pg = doc.new_page(width=595, height=842)
        pg.insert_text((50, 80), f"Standard Service Agreement Page {p_i + 1}", fontsize=14)
        pg.insert_text(
            (50, 130), "Article 1: Both parties agree to standard delivery terms.", fontsize=12
        )
    doc.save(str(p11))
    doc.close()
    samples.append(
        CorpusSample(
            "11_contract_clean_nopii",
            "合同扫描件",
            p11.name,
            str(p11),
            "inbox",
            "output",
        )
    )

    # 12: Scanned contract with USCC, ID, email, custom org
    p12 = corpus_dir / "合同扫描件.png"
    im12 = Image.new("RGB", (1100, 1300), (252, 252, 252))
    d12 = ImageDraw.Draw(im12)
    _draw_text_and_bbox(d12, (360, 50), "房屋租赁合同", font_title)
    b12_org = _draw_text_and_bbox(d12, (60, 150), f"甲方：{SYNTH_CUSTOM_ORG}", font_body)
    b12_uscc = _draw_text_and_bbox(d12, (60, 220), f"信用代码：{VALID_USCC}", font_body)
    b12_id = _draw_text_and_bbox(d12, (60, 290), f"身份证：{VALID_ID_LOWER_X}", font_body)
    b12_email = _draw_text_and_bbox(d12, (60, 360), f"邮箱：{SYNTH_EMAIL_1}", font_body)
    im12.save(str(p12), format="PNG")
    samples.append(
        CorpusSample(
            "12_contract_pii_uscc",
            "合同扫描件",
            p12.name,
            str(p12),
            "inbox",
            "output",
            secrets=[SYNTH_CUSTOM_ORG, VALID_USCC, VALID_ID_LOWER_X, SYNTH_EMAIL_1],
            pii_boxes=[
                AnnotatedBox("wordlist", (144, b12_org[1], b12_org[2], b12_org[3])),
                AnnotatedBox("strong_format", (200, b12_uscc[1], b12_uscc[2], b12_uscc[3])),
                AnnotatedBox("strong_format", (172, b12_id[1], b12_id[2], b12_id[3])),
                AnnotatedBox("strong_format", (144, b12_email[1], b12_email[2], b12_email[3])),
            ],
        )
    )

    # 13: Encrypted PDF -> Fail-Closed
    p13 = corpus_dir / "加密敏感_银行合同.pdf"
    doc = fitz.open()
    doc.new_page().insert_text((50, 50), "Encrypted Secret Content")
    doc.save(str(p13), encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="1234", owner_pw="5678")
    doc.close()
    samples.append(
        CorpusSample(
            "13_contract_encrypted",
            "合同扫描件",
            p13.name,
            str(p13),
            "inbox",
            "failed",
            expected_error_code="ERR_PDF_ENCRYPTED",
            secrets=["加密敏感"],
        )
    )

    # --- Scenario 5: Bank & Payment Vouchers (3 samples) ---
    # 14: Bank voucher with space-grouped Luhn card, +86 mobile, QR, protected amount
    p14 = corpus_dir / "银行回单_缴费凭证.png"
    im14 = Image.new("RGB", (1100, 1000), (252, 252, 252))
    d14 = ImageDraw.Draw(im14)
    _draw_text_and_bbox(d14, (360, 40), "电子银行转账回单", font_title)
    _draw_text_and_bbox(d14, (60, 140), "户名：", font_body)
    b14_name = _draw_text_and_bbox(d14, (150, 140), "测试用户甲", font_body)
    _draw_text_and_bbox(d14, (60, 210), "账号：", font_body)
    b14_card = _draw_text_and_bbox(d14, (150, 210), SYNTH_CARD_1, font_body)
    _draw_text_and_bbox(d14, (60, 280), "手机：", font_body)
    b14_mob = _draw_text_and_bbox(d14, (150, 280), SYNTH_MOBILE_1, font_body)
    b14_amt = _draw_text_and_bbox(d14, (60, 380), "转账金额：1280.00 元", font_body)
    qr14, qr14_t = _make_barcode_pil(zxingcpp.BarcodeFormat.QRCode, "BANK-RECEIPT-2026", 180, 180)
    im14.paste(qr14, (840, 130))
    im14.save(str(p14), format="PNG")
    samples.append(
        CorpusSample(
            "14_bank_voucher_card",
            "银行/缴费凭证",
            p14.name,
            str(p14),
            "inbox",
            "output",
            secrets=["测试用户甲", SYNTH_CARD_1.replace(" ", ""), SYNTH_MOBILE_1],
            pii_boxes=[
                AnnotatedBox("form_field", b14_name),
                AnnotatedBox("strong_format", b14_card),
                AnnotatedBox("strong_format", b14_mob),
                AnnotatedBox(
                    "barcode",
                    (840 + qr14_t[0], 130 + qr14_t[1], 840 + qr14_t[2], 130 + qr14_t[3]),
                ),
            ],
            protected_non_pii_boxes=[AnnotatedBox("protected", b14_amt)],
        )
    )

    # 15: HEIC photo with EXIF artist tag -> clean .png
    p15 = corpus_dir / "IMG_2048_银行回单.heic"
    im15 = Image.new("RGB", (900, 900), (250, 250, 250))
    d15 = ImageDraw.Draw(im15)
    _draw_text_and_bbox(d15, (60, 80), "缴费凭证", font_title)
    b15_card = _draw_text_and_bbox(d15, (60, 180), SYNTH_CARD_1, font_body)
    exif = Image.Exif()
    exif[0x013B] = "SECRET_HEIC_OWNER_15"
    heif_f = pillow_heif.from_pillow(im15)
    heif_f.save(str(p15), format="HEIF", exif=exif.tobytes())
    samples.append(
        CorpusSample(
            "15_bank_heic_exif",
            "银行/缴费凭证",
            p15.name,
            str(p15),
            "inbox",
            "output",
            secrets=["SECRET_HEIC_OWNER_15", SYNTH_CARD_1.replace(" ", "")],
            pii_boxes=[AnnotatedBox("strong_format", b15_card)],
        )
    )

    # 16: Corrupt JPEG -> Fail-Closed
    p16 = corpus_dir / "损坏敏感_凭证.jpg"
    p16.write_bytes(b"\xff\xd8\xff\xe0CORRUPT_TRUNCATED_DATA")
    samples.append(
        CorpusSample(
            "16_bank_corrupt",
            "银行/缴费凭证",
            p16.name,
            str(p16),
            "inbox",
            "failed",
            expected_error_code="ERR_IMAGE_CORRUPT",
            secrets=["损坏敏感"],
        )
    )

    # --- Scenario 6: Mobile Chat Screenshots (3 samples) ---
    def _build_chat_image(
        height: int, dark: bool
    ) -> tuple[Image.Image, list[AnnotatedBox], list[AnnotatedBox]]:
        bg = (25, 25, 25) if dark else (237, 237, 237)
        top_c = (32, 32, 32) if dark else (225, 225, 225)
        l_bub = (44, 44, 44) if dark else (255, 255, 255)
        r_bub = (46, 160, 67) if dark else (149, 236, 105)
        txt_c = (235, 235, 235) if dark else (20, 20, 20)

        im = Image.new("RGB", (1080, height), bg)
        dr = ImageDraw.Draw(im)
        dr.rectangle([0, 0, 1080, 136], fill=top_c)
        b_top_title = _draw_text_and_bbox(dr, (360, 72), "家校交流群(38)", font_title, fill=txt_c)
        pii_b: list[AnnotatedBox] = [AnnotatedBox("chat_ui", b_top_title, label="top_bar_title")]
        prot_b: list[AnnotatedBox] = []

        y = 170
        msg_idx = 0
        while y < height - 300:
            _draw_text_and_bbox(
                dr, (490, y), f"14:{10 + (msg_idx % 40):02d}", font_small, fill=(140, 140, 140)
            )
            y += 55
            # Left message with cartoon avatar + group nick + bubble
            dr.rectangle([28, y, 128, y + 100], fill=(70, 140, 220))
            pii_b.append(AnnotatedBox("chat_ui", (28, y, 128, y + 100), label="left_avatar"))
            _draw_text_and_bbox(
                dr, (152, y + 2), f"家长{msg_idx}", font_small, fill=(150, 150, 150)
            )
            dr.rectangle([152, y + 36, 780, y + 130], fill=l_bub)
            if msg_idx == 0:
                _draw_text_and_bbox(
                    dr, (172, y + 58), "请 @小明 核对明天作业", font_body, fill=txt_c
                )
            else:
                bt = _draw_text_and_bbox(
                    dr, (172, y + 58), "明天上午八点半准时集合", font_body, fill=txt_c
                )
                prot_b.append(AnnotatedBox("protected", bt, label="left_body"))
            y += 170

            # Right message with avatar + bubble
            if y < height - 260:
                dr.rectangle([952, y, 1052, y + 100], fill=(200, 90, 90))
                pii_b.append(AnnotatedBox("chat_ui", (952, y, 1052, y + 100), label="right_avatar"))
                dr.rectangle([320, y, 928, y + 100], fill=r_bub)
                bt2 = _draw_text_and_bbox(
                    dr, (350, y + 32), "好的收到，谢谢老师通知", font_body, fill=(20, 20, 20)
                )
                prot_b.append(AnnotatedBox("protected", bt2, label="right_body"))
                y += 160
            msg_idx += 1
        return im, pii_b, prot_b

    # 17: 10-screen (1080x10000) dark-mode rolling chat screenshot (inbox/chat/)
    p17 = corpus_dir / "长图_聊天截图.png"
    im17, pii17, prot17 = _build_chat_image(10000, dark=True)
    im17.save(str(p17), format="PNG")
    samples.append(
        CorpusSample(
            "17_chat_long_10screen",
            "手机聊天截图",
            p17.name,
            str(p17),
            "inbox_chat",
            "output",
            secrets=["@小明"],
            pii_boxes=pii17[:12],
            protected_non_pii_boxes=prot17[:10],
        )
    )

    # 18: Light-mode explicit chat screenshot (inbox/chat/)
    p18 = corpus_dir / "微信_聊天记录.png"
    im18, pii18, prot18 = _build_chat_image(2000, dark=False)
    im18.save(str(p18), format="PNG")
    samples.append(
        CorpusSample(
            "18_chat_explicit_light",
            "手机聊天截图",
            p18.name,
            str(p18),
            "inbox_chat",
            "output",
            secrets=["@小明"],
            pii_boxes=pii18,
            protected_non_pii_boxes=prot18,
        )
    )

    # 19: Unrouted chat screenshot in standard inbox -> review_needed (CHAT_UI_SUSPECTED_UNROUTED)
    p19 = corpus_dir / "误投_聊天截图.png"
    im19, _, _ = _build_chat_image(2000, dark=False)
    im19.save(str(p19), format="PNG")
    samples.append(
        CorpusSample(
            "19_chat_unrouted_std",
            "手机聊天截图",
            p19.name,
            str(p19),
            "inbox",
            "review_needed",
            expected_review_reason="CHAT_UI_SUSPECTED_UNROUTED",
        )
    )

    # --- Scenario 7: Child Homework & IDs (3 samples) ---
    # 20: Vertical homework photo (1080x1920) in standard mode
    p20 = corpus_dir / "一年级_口算作业.jpg"
    im20 = Image.new("RGB", (1080, 1920), (248, 246, 240))
    d20 = ImageDraw.Draw(im20)
    _draw_text_and_bbox(d20, (320, 60), "小学一年级数学口算", font_title)
    _draw_text_and_bbox(d20, (60, 150), "姓名：", font_body)
    _draw_handwritten_scribble(d20, 155, 148, 120, 34)
    _draw_text_and_bbox(d20, (420, 150), "班级：", font_body)
    _draw_handwritten_scribble(d20, 515, 148, 120, 34)
    b20_q1 = _draw_text_and_bbox(
        d20, (80, 340), "1.  12 + 35 = (    )        2.  48 - 19 = (    )", font_body
    )
    b20_q2 = _draw_text_and_bbox(
        d20, (80, 440), "3.  26 + 17 = (    )        4.  64 - 28 = (    )", font_body
    )
    im20 = _apply_degradation(im20, noise_sigma=4.0, gradient=True)
    im20.save(str(p20), format="JPEG", quality=75)
    samples.append(
        CorpusSample(
            "20_homework_vertical_std",
            "孩子作业与证件",
            p20.name,
            str(p20),
            "inbox",
            "output",
            pii_boxes=[
                AnnotatedBox("form_field", (155, 145, 275, 188)),
                AnnotatedBox("form_field", (515, 145, 635, 188)),
            ],
            protected_non_pii_boxes=[
                AnnotatedBox("protected", b20_q1),
                AnnotatedBox("protected", b20_q2),
            ],
        )
    )

    # 21: Desktop-drop tilted homework sheet with custom school word
    p21 = corpus_dir / "桌面拖拽_数学试卷.png"
    im21 = Image.new("RGB", (1080, 1400), (250, 250, 248))
    d21 = ImageDraw.Draw(im21)
    _draw_text_and_bbox(d21, (260, 50), f"{SYNTH_CUSTOM_SCHOOL}单元测试卷", font_title)
    _draw_text_and_bbox(d21, (60, 140), "姓名：", font_body)
    b21_n = _draw_text_and_bbox(d21, (150, 140), "宇文测试", font_body)
    b21_q = _draw_text_and_bbox(d21, (60, 300), "一、计算题：35 + 47 = 82", font_body)
    im21.save(str(p21), format="PNG")
    samples.append(
        CorpusSample(
            "21_homework_desktop_drop",
            "孩子作业与证件",
            p21.name,
            str(p21),
            "desktop_drop",
            "output",
            secrets=[SYNTH_CUSTOM_SCHOOL, "宇文测试"],
            pii_boxes=[
                AnnotatedBox("wordlist", (260, 50, 470, 90)),
                AnnotatedBox("form_field", b21_n),
            ],
            protected_non_pii_boxes=[AnnotatedBox("protected", b21_q)],
        )
    )

    # 22: Blank zero-content image -> review_needed (DOC_ZERO_CONTENT)
    p22 = corpus_dir / "空白页.png"
    Image.new("RGB", (800, 1000), (255, 255, 255)).save(str(p22), format="PNG")
    samples.append(
        CorpusSample(
            "22_blank_zero_content",
            "孩子作业与证件",
            p22.name,
            str(p22),
            "inbox",
            "review_needed",
            expected_review_reason="DOC_ZERO_CONTENT",
        )
    )

    # Negative control sample for AC-2 auditor self-check (intentionally unredacted)
    neg_pdf = corpus_dir / "negative_control_leak.pdf"
    ndoc = fitz.open()
    ndoc.new_page().insert_text(
        (50, 80), f"Intentional Unredacted Secret: {SYNTH_ID_1}", fontsize=12
    )
    ndoc.save(str(neg_pdf))
    ndoc.close()

    gt_path = corpus_dir / "ground_truth.json"
    gt_path.write_text(
        json.dumps([asdict(s) for s in samples], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return samples, neg_pdf
