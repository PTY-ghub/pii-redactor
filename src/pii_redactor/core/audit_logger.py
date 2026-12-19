"""Zero-plaintext JSONL audit logger and console summary formatter."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from pii_redactor.types import (
    AuditPlaintextLeakError,
    ChatUiMode,
    ErrorCode,
    JobResult,
    ReviewReason,
    RouteTarget,
    SkipReason,
)

_ROUTE_LABELS: dict[RouteTarget, str] = {
    RouteTarget.OUTPUT: "已输出(output)",
    RouteTarget.REVIEW_NEEDED: "建议人工复核(_review_needed)",
    RouteTarget.FAILED: "失败隔离(failed)",
    RouteTarget.SKIPPED: "已跳过(skipped)",
}

_CHAT_MODE_LABELS: dict[ChatUiMode, str] = {
    ChatUiMode.NONE: "关闭",
    ChatUiMode.EXPLICIT: "显式开启",
}

_REVIEW_LABELS: dict[ReviewReason, str] = {
    ReviewReason.DOC_ZERO_CONTENT: "全文零内容(DOC_ZERO_CONTENT)",
    ReviewReason.HEADER_OR_PAGE_LOW_OCR_CONF: "表头/页面OCR置信度偏低(HEADER_OR_PAGE_LOW_OCR_CONF)",
    ReviewReason.ANCHOR_WITHOUT_REDACTION: "强锚点邻域未覆盖(ANCHOR_WITHOUT_REDACTION)",
    ReviewReason.CHAT_UI_SUSPECTED_UNROUTED: "疑似聊天截图未走聊天通道(CHAT_UI_SUSPECTED_UNROUTED)",
}

_ERROR_LABELS: dict[ErrorCode, str] = {
    ErrorCode.ERR_PDF_ENCRYPTED: "PDF已加密(ERR_PDF_ENCRYPTED)",
    ErrorCode.ERR_IMAGE_CORRUPT: "文件损坏或无法解码(ERR_IMAGE_CORRUPT)",
    ErrorCode.ERR_IMAGE_TOO_LARGE: "图像超过64MP上限(ERR_IMAGE_TOO_LARGE)",
    ErrorCode.ERR_ANIMATED_UNSUPPORTED: "暂不支持动态图(ERR_ANIMATED_UNSUPPORTED)",
    ErrorCode.ERR_MODEL_MISSING: "离线模型缺失或校验失败(ERR_MODEL_MISSING)",
    ErrorCode.ERR_RUNTIME: "运行时异常(ERR_RUNTIME)",
}

_SKIP_LABELS: dict[SkipReason, str] = {
    SkipReason.SKIP_FILE_LOCKED: "文件被其他程序占用(SKIP_FILE_LOCKED)",
    SkipReason.SKIP_UNSUPPORTED_EXT: "不支持的文件格式(SKIP_UNSUPPORTED_EXT)",
    SkipReason.SKIP_CLIPBOARD_NO_IMAGE: "剪贴板无截图或文件(SKIP_CLIPBOARD_NO_IMAGE)",
    SkipReason.SKIP_CLIPBOARD_TEXT_UNSUPPORTED: "不支持纯文本脱敏(SKIP_CLIPBOARD_TEXT_UNSUPPORTED)",
    SkipReason.SKIP_CLIPBOARD_DUPLICATE: "当前剪贴板已是脱敏截图(SKIP_CLIPBOARD_DUPLICATE)",
}


class AuditLogger:
    """Writes zero-plaintext JSONL audit records to logs/audit_YYYYMMDD.jsonl."""

    def __init__(self, logs_dir: Path) -> None:
        self._logs_dir = logs_dir

    def _log_file_path(self) -> Path:
        date_str = datetime.now().strftime("%Y%m%d")
        return self._logs_dir / f"audit_{date_str}.jsonl"

    @staticmethod
    def _assert_no_plaintext(payload_json: str, forbidden_tokens: set[str]) -> None:
        lowered_payload = payload_json.lower()
        for token in forbidden_tokens:
            cleaned = token.strip()
            if len(cleaned) < 2:
                continue
            if cleaned in payload_json or cleaned.lower() in lowered_payload:
                raise AuditPlaintextLeakError(
                    "Blocked audit write: serialized payload matched a forbidden plaintext token"
                )

    def record(self, result: JobResult, forbidden_tokens: set[str] | None = None) -> Path:
        """Validate zero plaintext and append one JSONL audit line."""
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(result.to_audit_dict(), ensure_ascii=False, separators=(",", ":"))
        if forbidden_tokens:
            self._assert_no_plaintext(payload, forbidden_tokens)

        log_path = self._log_file_path()
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()
        return log_path


def format_realtime_item(idx: int, total: int, res: JobResult, elapsed_s: float) -> str:
    """Format a single completed file's zero-plaintext Chinese progress line."""
    total_hits = sum(res.hits_by_rule.values())
    route_text = _ROUTE_LABELS.get(res.route_target, res.route_target.value)
    parts = [
        f"[{idx}/{total}] 完成",
        f"去向={route_text}",
        f"页数={res.page_count}",
        f"命中={total_hits}处",
        f"耗时={elapsed_s:.2f}s",
    ]
    if res.output_filename:
        parts.append(f"输出={res.output_filename}")
    if res.review_reasons:
        reason_parts: list[str] = []
        for r in res.review_reasons:
            label = _REVIEW_LABELS.get(r, r.value)
            pages = res.review_pages.get(r.value, [])
            if pages:
                pages_txt = "、".join(str(p) for p in pages)
                reason_parts.append(f"{label}@第{pages_txt}页")
            else:
                reason_parts.append(label)
        parts.append(f"复核=[{'；'.join(reason_parts)}]")
    if res.error_code:
        parts.append(f"错误={_ERROR_LABELS.get(res.error_code, res.error_code.value)}")
    if res.skip_reason:
        parts.append(f"跳过={_SKIP_LABELS.get(res.skip_reason, res.skip_reason.value)}")
    return "  " + " | ".join(parts)


def format_console_summary(results: list[JobResult], *, output_dir: Path | None = None) -> str:
    """Render a concise zero-plaintext Chinese console summary for a completed batch."""
    if not results:
        return "[pii-redactor] 未发现可处理的文件。"

    counts = {target: 0 for target in RouteTarget}
    for res in results:
        counts[res.route_target] += 1

    lines: list[str] = [
        "=== pii-redactor 脱敏完成摘要（零明文审计）===",
        (
            f"总计: {len(results)} | "
            f"已输出(output): {counts[RouteTarget.OUTPUT]} | "
            f"建议复核(_review_needed): {counts[RouteTarget.REVIEW_NEEDED]} | "
            f"失败(failed): {counts[RouteTarget.FAILED]} | "
            f"跳过(skipped): {counts[RouteTarget.SKIPPED]}"
        ),
    ]
    if output_dir is not None:
        lines.append(f"输出目录: {output_dir}")

    for idx, res in enumerate(results, start=1):
        total_hits = sum(res.hits_by_rule.values())
        route_text = _ROUTE_LABELS.get(res.route_target, res.route_target.value)
        chat_text = _CHAT_MODE_LABELS.get(res.chat_ui_mode, res.chat_ui_mode.value)
        parts = [
            f"#{idx}",
            f"批次号={res.run_tag}",
            f"哈希={res.input_sha256_prefix}",
            f"格式={res.input_ext}",
            f"去向={route_text}",
            f"页数={res.page_count}",
            f"命中={total_hits}处",
            f"聊天模式={chat_text}",
        ]
        if res.output_filename:
            parts.append(f"输出文件={res.output_filename}")
        if res.review_reasons:
            reason_parts: list[str] = []
            for r in res.review_reasons:
                label = _REVIEW_LABELS.get(r, r.value)
                pages = res.review_pages.get(r.value, [])
                if pages:
                    pages_txt = "、".join(str(p) for p in pages)
                    reason_parts.append(f"{label}@第{pages_txt}页")
                else:
                    reason_parts.append(label)
            parts.append(f"复核原因=[{'；'.join(reason_parts)}]")
        if res.error_code:
            err_text = _ERROR_LABELS.get(res.error_code, res.error_code.value)
            parts.append(f"错误={err_text}")
        if res.skip_reason:
            skip_text = _SKIP_LABELS.get(res.skip_reason, res.skip_reason.value)
            parts.append(f"跳过原因={skip_text}")
        lines.append("  " + " | ".join(parts))

    return "\n".join(lines)
