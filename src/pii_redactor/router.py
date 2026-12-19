"""File routing state machine, OS mutex lock, Win32 exclusive lock probe, and atomic writes."""

from __future__ import annotations

import ctypes
import hashlib
import io
import multiprocessing
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from pii_redactor.config import SUPPORTED_EXTENSIONS, PolicyConfig, ensure_runtime_dirs
from pii_redactor.core.audit_logger import AuditLogger
from pii_redactor.core.filename_sanitizer import (
    _SAFE_BUSINESS_TERMS,
    _extract_safe_terms,
    _normalize_ext,
    _scrub_stem_pii,
    build_archive_name,
    build_safe_filename,
)
from pii_redactor.core.secret_vault import load_vault
from pii_redactor.core.worker import (
    _generate_post_redaction_thumbnail,
    execute_worker_task,
    init_worker_process,
)
from pii_redactor.detectors.wordlist_detector import load_wordlist
from pii_redactor.types import (
    ChatUiMode,
    ClipboardProcessOutcome,
    CommitEnvelope,
    DocumentProcessor,
    EntryMode,
    ErrorCode,
    JobResult,
    ModelPaths,
    RedactionError,
    RouteTarget,
    SkipReason,
    WorkerTask,
)

if TYPE_CHECKING:
    from pii_redactor.core.pool import ElasticWorkerPool

_PRUNED_DIR_NAMES: frozenset[str] = frozenset({"output", "archive", "failed", ".venv", "samples"})
_COLLISION_SUFFIX_RE = re.compile(r"_\d{2,}$")

if sys.platform == "win32":
    import msvcrt

    _GENERIC_READ = 0x80000000
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    _kernel32.CreateFileW.restype = ctypes.c_void_p
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype = ctypes.c_int


class SweepLockBusyError(RuntimeError):
    """Raised when another sweep instance currently holds logs/.sweep.lock."""


@contextmanager
def acquire_sweep_lock(logs_dir: Path) -> Iterator[None]:
    """Acquire non-blocking OS-level file handle lock on logs/.sweep.lock."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    lock_path = logs_dir / ".sweep.lock"
    fh = lock_path.open("a+b")
    try:
        fh.seek(0)
        if fh.tell() == 0:
            fh.write(b"\x00")
            fh.flush()
            fh.seek(0)
        if sys.platform == "win32":
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise SweepLockBusyError("Another sweep process holds logs/.sweep.lock") from exc
        yield
    finally:
        if sys.platform == "win32":
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        fh.close()


def probe_exclusive_read_lock(path: Path) -> bool:
    """Return True if the file can be opened with zero sharing (no external writer/lock)."""
    if sys.platform != "win32":
        return path.is_file()
    handle = _kernel32.CreateFileW(
        str(path),
        _GENERIC_READ,
        0,  # dwShareMode = 0 (exclusive)
        None,
        _OPEN_EXISTING,
        _FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == _INVALID_HANDLE_VALUE or handle is None:
        return False
    _kernel32.CloseHandle(handle)
    return True


def _unique_path(target: Path) -> Path:
    """Return a non-colliding path by appending deterministic _01, _02... suffixes if needed."""
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    parent = target.parent
    for idx in range(1, 1000):
        candidate = parent / f"{stem}_{idx:02d}{suffix}"
        if not candidate.exists():
            return candidate
    raise OSError(f"Unable to allocate unique filename for {target.name}")


def _move_with_retry(src: Path, dst: Path, delays_s: tuple[float, ...] = (0.1, 0.2, 0.4)) -> Path:
    """Move src to a unique dst path with bounded backoff retries for transient Windows locks."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    last_exc: OSError | None = None
    for attempt in range(len(delays_s) + 1):
        final_dst = _unique_path(dst)
        try:
            shutil.move(str(src), str(final_dst))
            return final_dst
        except OSError as exc:
            last_exc = exc
            if attempt < len(delays_s):
                time.sleep(delays_s[attempt])
    assert last_exc is not None
    raise last_exc


def _make_run_tag(sha256_hex: str) -> str:
    now = datetime.now()
    ms = now.microsecond // 1000
    return f"{now.strftime('%Y%m%d_%H%M%S')}_{ms:03d}_{sha256_hex[:4]}"


def _open_anonymous_stream_and_hash(
    path: Path, in_memory_max_bytes: int
) -> tuple[BinaryIO, str, int]:
    """Read file into BytesIO (<= 50MB) or open binary fd stream (> 50MB) and compute SHA-256."""
    size = path.stat().st_size
    digest = hashlib.sha256()
    if size <= in_memory_max_bytes:
        raw = path.read_bytes()
        digest.update(raw)
        return io.BytesIO(raw), digest.hexdigest().lower(), size

    fh = path.open("rb")
    try:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        fh.seek(0)
        return fh, digest.hexdigest().lower(), size
    except Exception:
        fh.close()
        raise


def _basename_forbidden_tokens(orig_basename: str) -> set[str]:
    """Build forbidden tokens from the original filename without blocking allowlisted terms."""
    tokens: set[str] = set()
    stem = Path(orig_basename).stem
    safe_stem = _extract_safe_terms(orig_basename)
    if orig_basename and orig_basename not in _SAFE_BUSINESS_TERMS:
        tokens.add(orig_basename)
    if len(stem) >= 2 and stem not in _SAFE_BUSINESS_TERMS and stem != safe_stem:
        tokens.add(stem)
    return tokens


def _unique_dir(target: Path) -> Path:
    """Allocate a fresh non-existing directory path with deterministic _01, _02... suffix."""
    if not target.exists():
        return target
    parent = target.parent
    name = target.name
    for idx in range(1, 1000):
        candidate = parent / f"{name}_{idx:02d}"
        if not candidate.exists():
            return candidate
    raise OSError(f"Unable to allocate unique directory for {name}")


def load_active_redact_terms(
    vault_path: Path | None, config_dir: Path | None
) -> set[str]:
    """Load merged active custom redaction terms from encrypted vault and optional config txt."""
    terms: set[str] = set()
    if vault_path is not None and vault_path.is_file():
        try:
            vault_custom, _ = load_vault(vault_path)
            terms.update(vault_custom)
        except Exception:
            pass
    if config_dir is not None:
        txt_custom, _ = load_wordlist(config_dir / "custom_words.txt", min_len=2)
        terms.update(txt_custom)
    return terms


def allocate_batch_output_dir(
    root: Path,
    *,
    source_paths: list[Path] | None = None,
    output_dir: Path | None = None,
    redact_terms: Iterable[str] | None = None,
) -> Path:
    """Create a dedicated output subdirectory for a drop or sweep batch."""
    base_output = output_dir if output_dir is not None else (root / "output")
    base_output.mkdir(parents=True, exist_ok=True)
    if source_paths and len(source_paths) == 1 and source_paths[0].is_dir():
        clean_folder = _scrub_stem_pii(source_paths[0].name, redact_terms=redact_terms)
        folder_name = clean_folder if clean_folder.upper().endswith("_TM") else f"{clean_folder}_TM"
    else:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        folder_name = f"脱敏_{ts}"
    batch_dir = _unique_dir(base_output / folder_name)
    batch_dir.mkdir(parents=True, exist_ok=True)
    return batch_dir


def _build_bounded_output_path(
    base_dir: Path,
    rel_subdir_safe: Sequence[str],
    safe_stem: str,
    out_ext: str,
    short_hash: str,
    *,
    max_path_len: int = 240,
) -> Path:
    """Construct target output path strictly <= max_path_len (reserving room for _99 suffix)."""
    ext = _normalize_ext(out_ext)
    stem = (safe_stem or "doc").strip(" _-.") or "doc"
    tm_name = f"{stem}{ext}" if stem.upper().endswith("_TM") else f"{stem}_TM{ext}"

    dest_dir = base_dir.joinpath(*rel_subdir_safe) if rel_subdir_safe else base_dir
    reserve_collision = 4  # "_99" safety margin
    candidate = dest_dir / tm_name
    if len(str(candidate)) + reserve_collision <= max_path_len:
        return candidate

    hash_tag = (short_hash or "0000")[:4]
    suffix_part = f"_{hash_tag}_TM{ext}"
    min_filename_len = 1 + len(suffix_part) + reserve_collision

    # If nested subdir itself pushes past budget, shrink subdir segments or fall back to base_dir.
    if len(str(dest_dir)) + 1 + min_filename_len > max_path_len and rel_subdir_safe:
        trimmed_parts: list[str] = []
        current_dir = base_dir
        for part in rel_subdir_safe:
            short_part = part[:16].rstrip(" _-.") or "sub"
            probe_dir = current_dir / short_part
            if len(str(probe_dir)) + 1 + min_filename_len + 12 <= max_path_len:
                trimmed_parts.append(short_part)
                current_dir = probe_dir
            else:
                break
        dest_dir = base_dir.joinpath(*trimmed_parts) if trimmed_parts else base_dir

    # Compute allowed stem budget inside dest_dir
    overhead = len(str(dest_dir)) + 1 + len(suffix_part) + reserve_collision
    allowed_stem = max(1, max_path_len - overhead)
    base_clean = stem[:-3] if stem.upper().endswith("_TM") and len(stem) > 3 else stem
    truncated_stem = base_clean[:allowed_stem].rstrip(" _-.") or "d"
    final_name = f"{truncated_stem}{suffix_part}"
    result_path = dest_dir / final_name

    # Last-resort guard if base_dir itself is extremely deep
    if len(str(result_path)) > max_path_len:
        fallback_name = f"d_{hash_tag}_TM{ext}"
        result_path = base_dir / fallback_name
    return result_path


def expand_dropped_paths(
    paths: Sequence[Path],
    *,
    root: Path | None = None,
    protected_dirs: Sequence[Path] = (),
) -> list[tuple[Path, Path | None]]:
    """Expand dropped files/folders deterministically while pruning protected directories."""
    protected_resolved: set[str] = set()
    if root is not None:
        for name in _PRUNED_DIR_NAMES:
            try:
                protected_resolved.add(os.path.normcase(str((root / name).resolve())))
            except OSError:
                pass
    for pdir in protected_dirs:
        try:
            protected_resolved.add(os.path.normcase(str(pdir.resolve())))
        except OSError:
            pass

    def _is_protected(candidate: Path) -> bool:
        if not protected_resolved:
            return False
        try:
            norm = os.path.normcase(str(candidate.resolve()))
        except OSError:
            return True
        if norm in protected_resolved:
            return True
        for p_norm in protected_resolved:
            prefix = p_norm if p_norm.endswith(os.sep) else p_norm + os.sep
            if norm.startswith(prefix):
                return True
        return False

    expanded: list[tuple[Path, Path | None]] = []
    for item in paths:
        if item.is_dir():
            if _is_protected(item):
                continue
            for dirpath_str, dirnames, filenames in os.walk(item):
                dirpath = Path(dirpath_str)
                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    if dname.startswith(".") or dname.lower() in _PRUNED_DIR_NAMES:
                        continue
                    candidate_dir = dirpath / dname
                    if _is_protected(candidate_dir):
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    if fname.startswith(".") or fname.startswith("~"):
                        continue
                    child = dirpath / fname
                    if child.is_file():
                        rel_parent = dirpath.relative_to(item)
                        expanded.append((child, rel_parent if str(rel_parent) != "." else None))
        elif item.is_file():
            if not _is_protected(item.parent):
                expanded.append((item, None))
    return expanded


def fast_path_skip_check(
    file_path: Path,
    *,
    entry_mode: EntryMode,
    force_chat: bool,
    logger: AuditLogger,
) -> JobResult | None:
    """Parent-process fast-path check for unsupported extensions and Win32 exclusive locks."""
    orig_basename = file_path.name
    input_ext = file_path.suffix.lower() or ".unknown"
    forbidden = _basename_forbidden_tokens(orig_basename)

    if input_ext not in SUPPORTED_EXTENSIONS:
        res = JobResult(
            run_tag=_make_run_tag("0000"),
            input_sha256_prefix="00000000",
            input_ext=input_ext,
            output_filename=None,
            entry_mode=entry_mode,
            route_target=RouteTarget.SKIPPED,
            skip_reason=SkipReason.SKIP_UNSUPPORTED_EXT,
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
        )
        logger.record(res, forbidden)
        return res

    if not probe_exclusive_read_lock(file_path):
        res = JobResult(
            run_tag=_make_run_tag("0000"),
            input_sha256_prefix="00000000",
            input_ext=input_ext,
            output_filename=None,
            entry_mode=entry_mode,
            route_target=RouteTarget.SKIPPED,
            skip_reason=SkipReason.SKIP_FILE_LOCKED,
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
        )
        logger.record(res, forbidden)
        return res

    return None


def commit_envelope(
    envelope: CommitEnvelope,
    root: Path,
    logger: AuditLogger,
    cfg: PolicyConfig,
    output_base_dir: Path | None,
    *,
    source_path: Path | None = None,
    drop_index: int | None = None,
    file_size: int = 0,
    on_failure_message: Callable[[str], None] | None = None,
    on_archive_warning: Callable[[str], None] | None = None,
) -> JobResult:
    """Main-process single-writer commit: MAX_PATH guard, _unique_path, os.replace, audit."""
    output_dir = output_base_dir or (root / "output")
    review_dir = output_dir / "_review_needed"
    archive_dir = root / "archive"
    failed_dir = root / "failed"
    result = envelope.result

    if result.route_target in (RouteTarget.OUTPUT, RouteTarget.REVIEW_NEEDED):
        tmp_path = envelope.tmp_path
        if tmp_path is None or not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            result.route_target = RouteTarget.FAILED
            result.error_code = ErrorCode.ERR_RUNTIME
            result.output_filename = None
            result.output_path = None
        else:
            base_dest = (
                review_dir if result.route_target == RouteTarget.REVIEW_NEEDED else output_dir
            )
            bounded_target = _build_bounded_output_path(
                base_dest,
                envelope.rel_subdir_safe,
                envelope.safe_stem,
                envelope.out_ext,
                result.input_sha256_prefix[:4],
                max_path_len=cfg.archive_max_path_len,
            )
            bounded_target.parent.mkdir(parents=True, exist_ok=True)
            final_dest = _unique_path(bounded_target)
            if final_dest != bounded_target:
                assert _COLLISION_SUFFIX_RE.search(final_dest.stem) is not None, (
                    f"Unexpected collision suffix in {final_dest.name}"
                )
            os.replace(tmp_path, final_dest)
            result.output_filename = final_dest.name
            result.output_path = final_dest

            if (
                result.entry_mode == EntryMode.INBOX_SWEEP
                and source_path is not None
                and source_path.exists()
            ):
                archive_target = build_archive_name(
                    archive_dir,
                    result.run_tag,
                    source_path.name,
                    max_path_len=cfg.archive_max_path_len,
                )
                try:
                    _move_with_retry(source_path, archive_target)
                except OSError:
                    if on_archive_warning is not None:
                        on_archive_warning(
                            f"[警告] 原件归档失败，脱敏副本已保留: run_tag={result.run_tag}"
                        )

            logger.record(result)
            return result

    # FAILED or SKIPPED path
    if envelope.tmp_path is not None and envelope.tmp_path.exists():
        envelope.tmp_path.unlink(missing_ok=True)

    if result.route_target == RouteTarget.FAILED:
        if (
            result.entry_mode == EntryMode.INBOX_SWEEP
            and source_path is not None
            and source_path.exists()
        ):
            failed_target = build_archive_name(
                failed_dir,
                result.run_tag,
                source_path.name,
                max_path_len=cfg.archive_max_path_len,
            )
            try:
                _move_with_retry(source_path, failed_target)
            except OSError:
                pass
        elif (
            result.entry_mode == EntryMode.DESKTOP_DROP
            and drop_index is not None
            and on_failure_message is not None
        ):
            err_code = (result.error_code or ErrorCode.ERR_RUNTIME).value
            on_failure_message(
                f"[失败] #{drop_index} 格式={result.input_ext} 大小={file_size}B "
                f"哈希={result.input_sha256_prefix} 错误={err_code}"
            )

    logger.record(result)
    return result


def _process_single_file(
    *,
    file_path: Path,
    root: Path,
    processor: DocumentProcessor,
    logger: AuditLogger,
    cfg: PolicyConfig,
    entry_mode: EntryMode,
    force_chat: bool,
    auto_chat: bool | None = None,
    drop_index: int | None = None,
    output_base_dir: Path | None = None,
    rel_subdir: Path | None = None,
    on_failure_message: Callable[[str], None] | None = None,
    on_archive_warning: Callable[[str], None] | None = None,
) -> JobResult:
    output_dir = output_base_dir or (root / "output")
    review_dir = output_dir / "_review_needed"
    archive_dir = root / "archive"
    failed_dir = root / "failed"

    orig_basename = file_path.name
    input_ext = file_path.suffix.lower() or ".unknown"
    forbidden = _basename_forbidden_tokens(orig_basename)

    skipped = fast_path_skip_check(
        file_path, entry_mode=entry_mode, force_chat=force_chat, logger=logger
    )
    if skipped is not None:
        return skipped

    stream: BinaryIO | None = None
    file_size = 0
    sha256_hex = "00000000"
    run_tag = _make_run_tag("0000")
    tmp_path: Path | None = None

    try:
        stream, sha256_hex, file_size = _open_anonymous_stream_and_hash(
            file_path, cfg.in_memory_max_bytes
        )
        run_tag = _make_run_tag(sha256_hex)
        output_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = output_dir / f".{run_tag}_{uuid.uuid4().hex[:6]}.tmp"

        outcome = processor.process_stream(
            stream=stream,
            input_ext=input_ext,
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            entry_mode=entry_mode,
            force_chat=force_chat,
            tmp_output_path=tmp_path,
            auto_chat=auto_chat,
        )
        stream.close()
        stream = None

        result = outcome.result
        pii_forbidden = set(outcome.forbidden_tokens)

        if result.route_target in (RouteTarget.OUTPUT, RouteTarget.REVIEW_NEEDED):
            if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
                raise RedactionError(ErrorCode.ERR_RUNTIME, "Processor produced no output file")

            base_dest = (
                review_dir if result.route_target == RouteTarget.REVIEW_NEEDED else output_dir
            )
            rel_safe: tuple[str, ...] = ()
            if rel_subdir is not None and str(rel_subdir) not in ("", "."):
                rel_safe = tuple(
                    _scrub_stem_pii(part, redact_terms=pii_forbidden) for part in rel_subdir.parts
                )
            safe_name = build_safe_filename(
                orig_basename,
                run_tag,
                outcome.out_ext,
                redact_terms=pii_forbidden,
            )
            bounded_target = _build_bounded_output_path(
                base_dest,
                rel_safe,
                Path(safe_name).stem,
                outcome.out_ext,
                sha256_hex[:4],
                max_path_len=cfg.archive_max_path_len,
            )
            bounded_target.parent.mkdir(parents=True, exist_ok=True)
            final_dest = _unique_path(bounded_target)
            os.replace(tmp_path, final_dest)
            tmp_path = None
            result.output_filename = final_dest.name
            result.output_path = final_dest

            if entry_mode == EntryMode.INBOX_SWEEP:
                archive_target = build_archive_name(
                    archive_dir,
                    run_tag,
                    orig_basename,
                    max_path_len=cfg.archive_max_path_len,
                )
                try:
                    _move_with_retry(file_path, archive_target)
                except OSError:
                    if on_archive_warning is not None:
                        on_archive_warning(
                            f"[警告] 原件归档失败，脱敏副本已保留: run_tag={run_tag}"
                        )

            audit_forbidden = set(pii_forbidden)
            orig_stem = Path(orig_basename).stem
            if len(orig_stem) >= 2 and orig_stem not in final_dest.stem:
                audit_forbidden.add(orig_stem)
            logger.record(result, audit_forbidden)
            return result

        # Processor explicitly requested FAILED route
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
            tmp_path = None
        if entry_mode == EntryMode.INBOX_SWEEP and file_path.exists():
            failed_target = build_archive_name(
                failed_dir,
                run_tag,
                orig_basename,
                max_path_len=cfg.archive_max_path_len,
            )
            _move_with_retry(file_path, failed_target)
        elif (
            entry_mode == EntryMode.DESKTOP_DROP
            and drop_index is not None
            and on_failure_message is not None
        ):
            on_failure_message(
                f"[失败] #{drop_index} 格式={input_ext} 大小={file_size}B "
                f"哈希={sha256_hex[:8]} 错误={(result.error_code or ErrorCode.ERR_RUNTIME).value}"
            )
        logger.record(result, forbidden)
        return result

    except RedactionError as exc:
        if stream is not None:
            stream.close()
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        res = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            input_ext=input_ext,
            output_filename=None,
            entry_mode=entry_mode,
            route_target=RouteTarget.FAILED,
            error_code=exc.error_code,
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
        )
        if entry_mode == EntryMode.INBOX_SWEEP and file_path.exists():
            failed_target = build_archive_name(
                failed_dir,
                run_tag,
                orig_basename,
                max_path_len=cfg.archive_max_path_len,
            )
            _move_with_retry(file_path, failed_target)
        elif (
            entry_mode == EntryMode.DESKTOP_DROP
            and drop_index is not None
            and on_failure_message is not None
        ):
            on_failure_message(
                f"[失败] #{drop_index} 格式={input_ext} 大小={file_size}B "
                f"哈希={sha256_hex[:8]} 错误={exc.error_code.value}"
            )
        logger.record(res, forbidden)
        return res

    except Exception:
        if stream is not None:
            stream.close()
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        res = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            input_ext=input_ext,
            output_filename=None,
            entry_mode=entry_mode,
            route_target=RouteTarget.FAILED,
            error_code=ErrorCode.ERR_RUNTIME,
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
        )
        if entry_mode == EntryMode.INBOX_SWEEP and file_path.exists():
            failed_target = build_archive_name(
                failed_dir,
                run_tag,
                orig_basename,
                max_path_len=cfg.archive_max_path_len,
            )
            _move_with_retry(file_path, failed_target)
        elif (
            entry_mode == EntryMode.DESKTOP_DROP
            and drop_index is not None
            and on_failure_message is not None
        ):
            on_failure_message(
                f"[失败] #{drop_index} 格式={input_ext} 大小={file_size}B "
                f"哈希={sha256_hex[:8]} 错误={ErrorCode.ERR_RUNTIME.value}"
            )
        logger.record(res, forbidden)
        return res


def _iter_inbox_candidates(root: Path) -> list[tuple[Path, bool]]:
    """List one-level files in inbox/ (force_chat=False) and inbox/chat/ (force_chat=True)."""
    candidates: list[tuple[Path, bool]] = []
    for folder, force_chat in ((root / "inbox", False), (root / "inbox" / "chat", True)):
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir(), key=lambda p: p.name):
            if not entry.is_file():
                continue
            name = entry.name
            if name.startswith(".") or name.startswith("~") or name.lower().endswith(".tmp"):
                continue
            candidates.append((entry, force_chat))
    return candidates


def sweep_inbox(
    root: Path,
    processor: DocumentProcessor,
    logger: AuditLogger,
    cfg: PolicyConfig,
    *,
    output_dir: Path | None = None,
    on_file_start: Callable[[int, int, str], None] | None = None,
    on_file_done: Callable[[int, int, JobResult, float], None] | None = None,
    on_archive_warning: Callable[[str], None] | None = None,
) -> list[JobResult]:
    """One-shot Sweep-and-Exit over inbox/ and inbox/chat/ with OS mutex and O(1) debounce."""
    target_output_dir = output_dir or (root / "output")
    ensure_runtime_dirs(root, data_dir=root, output_dir=target_output_dir, include_cli_dirs=True)
    results: list[JobResult] = []

    with acquire_sweep_lock(root / "logs"):
        candidates = _iter_inbox_candidates(root)
        if not candidates:
            return results

        # O(1) active-file snapshot and shared debounce wait
        now = time.time()
        active_snapshots: dict[Path, tuple[int, int]] = {}
        for path, _ in candidates:
            if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if (now - st.st_mtime) < cfg.active_mtime_window_s:
                active_snapshots[path] = (st.st_size, st.st_mtime_ns)

        unstable_files: set[Path] = set()
        if active_snapshots and cfg.debounce_ms > 0:
            time.sleep(cfg.debounce_ms / 1000.0)
            for path, old_sig in active_snapshots.items():
                try:
                    st = path.stat()
                    if (st.st_size, st.st_mtime_ns) != old_sig:
                        unstable_files.add(path)
                except OSError:
                    unstable_files.add(path)

        total = len(candidates)
        for idx, (path, force_chat) in enumerate(candidates, start=1):
            ext = path.suffix.lower() or ".unknown"
            if on_file_start is not None:
                on_file_start(idx, total, ext)
            t0 = time.perf_counter()

            if path in unstable_files:
                res = JobResult(
                    run_tag=_make_run_tag("0000"),
                    input_sha256_prefix="00000000",
                    input_ext=ext,
                    output_filename=None,
                    entry_mode=EntryMode.INBOX_SWEEP,
                    route_target=RouteTarget.SKIPPED,
                    skip_reason=SkipReason.SKIP_FILE_LOCKED,
                    chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
                )
                logger.record(res, _basename_forbidden_tokens(path.name))
                results.append(res)
                if on_file_done is not None:
                    on_file_done(idx, total, res, time.perf_counter() - t0)
                continue

            res = _process_single_file(
                file_path=path,
                root=root,
                processor=processor,
                logger=logger,
                cfg=cfg,
                entry_mode=EntryMode.INBOX_SWEEP,
                force_chat=force_chat,
                output_base_dir=output_dir,
                on_archive_warning=on_archive_warning,
            )
            results.append(res)
            if on_file_done is not None:
                on_file_done(idx, total, res, time.perf_counter() - t0)

    return results


def process_dropped_paths(
    paths: list[Path],
    root: Path,
    processor: DocumentProcessor | None,
    logger: AuditLogger,
    cfg: PolicyConfig,
    *,
    entry_mode: EntryMode = EntryMode.DESKTOP_DROP,
    force_chat: bool = False,
    auto_chat: bool | None = None,
    output_dir: Path | None = None,
    protected_dirs: Sequence[Path] = (),
    max_workers: int = 1,
    model_paths: ModelPaths | None = None,
    vault_path: Path | None = None,
    on_file_start: Callable[[int, int, str], None] | None = None,
    on_file_done: Callable[[int, int, JobResult, float], None] | None = None,
    on_failure_message: Callable[[str], None] | None = None,
) -> list[JobResult]:
    """Read-only processing of desktop/GUI-dropped files/folders (never moves originals)."""
    target_output_dir = output_dir or (root / "output")
    ensure_runtime_dirs(root, data_dir=root, output_dir=target_output_dir, include_cli_dirs=False)
    effective_protected = (*protected_dirs, target_output_dir)
    expanded = expand_dropped_paths(paths, root=root, protected_dirs=effective_protected)
    total = len(expanded)
    if total == 0:
        return []

    use_mp = (
        processor is None
        and model_paths is not None
        and total >= 2
        and max_workers >= 2
    )
    if not use_mp:
        assert processor is not None, "processor is required for in-process execution"
        results: list[JobResult] = []
        for idx, (file_path, rel_subdir) in enumerate(expanded, start=1):
            ext = file_path.suffix.lower() or ".unknown"
            if on_file_start is not None:
                on_file_start(idx, total, ext)
            t0 = time.perf_counter()
            res = _process_single_file(
                file_path=file_path,
                root=root,
                processor=processor,
                logger=logger,
                cfg=cfg,
                entry_mode=entry_mode,
                force_chat=force_chat,
                auto_chat=auto_chat,
                drop_index=idx,
                output_base_dir=output_dir,
                rel_subdir=rel_subdir,
                on_failure_message=on_failure_message,
            )
            results.append(res)
            if on_file_done is not None:
                on_file_done(idx, total, res, time.perf_counter() - t0)
        return results

    assert model_paths is not None
    target_output_dir = output_dir or (root / "output")
    target_output_dir.mkdir(parents=True, exist_ok=True)
    logical_cpus = os.cpu_count() or 4
    workers = max(1, min(4, max_workers, total, max(1, logical_cpus // 2)))
    intra_threads = max(1, logical_cpus // max(2, workers * 2))
    mp_ctx = multiprocessing.get_context("spawn")

    results_by_idx: dict[int, JobResult] = {}
    pending_tasks: list[tuple[int, Path, int, WorkerTask, float]] = []

    for idx, (file_path, rel_subdir) in enumerate(expanded, start=1):
        ext = file_path.suffix.lower() or ".unknown"
        if on_file_start is not None:
            on_file_start(idx, total, ext)
        t0 = time.perf_counter()
        skipped = fast_path_skip_check(
            file_path, entry_mode=entry_mode, force_chat=force_chat, logger=logger
        )
        if skipped is not None:
            results_by_idx[idx] = skipped
            if on_file_done is not None:
                on_file_done(idx, total, skipped, time.perf_counter() - t0)
            continue
        try:
            fsize = file_path.stat().st_size
        except OSError:
            fsize = 0
        task = WorkerTask(
            task_id=f"{idx}_{uuid.uuid4().hex[:6]}",
            file_path=file_path,
            raw_png_bytes=None,
            orig_basename=file_path.name,
            entry_mode=entry_mode,
            force_chat=force_chat,
            auto_chat=bool(auto_chat) if auto_chat is not None else False,
            output_dir=target_output_dir,
            rel_subdir=rel_subdir,
            generate_thumbnail=False,
        )
        pending_tasks.append((idx, file_path, fsize, task, t0))

    if pending_tasks:
        with ProcessPoolExecutor(
            max_workers=workers,
            mp_context=mp_ctx,
            initializer=init_worker_process,
            initargs=(model_paths, root / "config", cfg, vault_path, intra_threads),
        ) as executor:
            submitted = [
                (idx, fpath, fsize, t0, executor.submit(execute_worker_task, task))
                for idx, fpath, fsize, task, t0 in pending_tasks
            ]
            for idx, fpath, fsize, t0, fut in submitted:
                try:
                    env = fut.result()
                except Exception:
                    fail_res = JobResult(
                        run_tag=_make_run_tag("0000"),
                        input_sha256_prefix="00000000",
                        input_ext=fpath.suffix.lower() or ".unknown",
                        output_filename=None,
                        entry_mode=entry_mode,
                        route_target=RouteTarget.FAILED,
                        error_code=ErrorCode.ERR_RUNTIME,
                        chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
                    )
                    env = CommitEnvelope(
                        result=fail_res,
                        safe_stem="doc",
                        out_ext="",
                        tmp_path=None,
                    )
                res = commit_envelope(
                    env,
                    root,
                    logger,
                    cfg,
                    target_output_dir,
                    source_path=fpath,
                    drop_index=idx,
                    file_size=fsize,
                    on_failure_message=on_failure_message,
                )
                results_by_idx[idx] = res
                if on_file_done is not None:
                    on_file_done(idx, total, res, time.perf_counter() - t0)

    return [results_by_idx[i] for i in range(1, total + 1)]


def process_clipboard_png_bytes(
    png_bytes: bytes,
    *,
    root: Path,
    processor: DocumentProcessor | None = None,
    pool: ElasticWorkerPool | None = None,
    logger: AuditLogger,
    cfg: PolicyConfig,
    output_base_dir: Path,
    force_chat: bool = False,
    auto_chat: bool = True,
    generate_thumbnail: bool = True,
) -> ClipboardProcessOutcome:
    """Redact in-memory clipboard PNG bytes without ever writing the original image to disk."""
    ensure_runtime_dirs(root, data_dir=root, output_dir=output_base_dir, include_cli_dirs=False)
    output_base_dir.mkdir(parents=True, exist_ok=True)
    orig_basename = "剪贴板截图.png"

    if pool is not None:
        task = WorkerTask(
            task_id=f"clip_{uuid.uuid4().hex[:8]}",
            file_path=None,
            raw_png_bytes=png_bytes,
            orig_basename=orig_basename,
            entry_mode=EntryMode.CLIPBOARD,
            force_chat=force_chat,
            auto_chat=auto_chat,
            output_dir=output_base_dir,
            rel_subdir=None,
            generate_thumbnail=generate_thumbnail,
        )
        envelope = pool.submit_single(task).result()
        result = commit_envelope(envelope, root, logger, cfg, output_base_dir)
        redacted_bytes: bytes | None = None
        if (
            result.route_target in (RouteTarget.OUTPUT, RouteTarget.REVIEW_NEEDED)
            and result.output_path is not None
            and result.output_path.is_file()
        ):
            redacted_bytes = result.output_path.read_bytes()
        return ClipboardProcessOutcome(
            result=result,
            redacted_png_bytes=redacted_bytes,
            thumb_png_bytes=envelope.thumb_png_bytes,
        )

    assert processor is not None, "Either pool or processor must be provided"
    sha256_hex = hashlib.sha256(png_bytes).hexdigest().lower()
    run_tag = _make_run_tag(sha256_hex)
    tmp_path = output_base_dir / f".{run_tag}_{uuid.uuid4().hex[:6]}.tmp"

    try:
        outcome = processor.process_stream(
            stream=io.BytesIO(png_bytes),
            input_ext=".png",
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            entry_mode=EntryMode.CLIPBOARD,
            force_chat=force_chat,
            tmp_output_path=tmp_path,
            auto_chat=auto_chat,
        )
        thumb_bytes: bytes | None = None
        if (
            generate_thumbnail
            and outcome.result.route_target in (RouteTarget.OUTPUT, RouteTarget.REVIEW_NEEDED)
            and tmp_path.is_file()
        ):
            try:
                thumb_bytes = _generate_post_redaction_thumbnail(tmp_path, outcome.out_ext, cfg)
            except Exception:
                thumb_bytes = None
        envelope = CommitEnvelope(
            result=outcome.result,
            safe_stem="剪贴板截图",
            out_ext=outcome.out_ext,
            tmp_path=tmp_path,
            rel_subdir_safe=(),
            thumb_png_bytes=thumb_bytes,
        )
        result = commit_envelope(envelope, root, logger, cfg, output_base_dir)
        redacted_bytes = None
        if (
            result.route_target in (RouteTarget.OUTPUT, RouteTarget.REVIEW_NEEDED)
            and result.output_path is not None
            and result.output_path.is_file()
        ):
            redacted_bytes = result.output_path.read_bytes()
        return ClipboardProcessOutcome(
            result=result,
            redacted_png_bytes=redacted_bytes,
            thumb_png_bytes=thumb_bytes,
        )
    except RedactionError as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        res = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            input_ext=".png",
            output_filename=None,
            entry_mode=EntryMode.CLIPBOARD,
            route_target=RouteTarget.FAILED,
            error_code=exc.error_code,
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
        )
        logger.record(res)
        return ClipboardProcessOutcome(result=res)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        res = JobResult(
            run_tag=run_tag,
            input_sha256_prefix=sha256_hex[:8],
            input_ext=".png",
            output_filename=None,
            entry_mode=EntryMode.CLIPBOARD,
            route_target=RouteTarget.FAILED,
            error_code=ErrorCode.ERR_RUNTIME,
            chat_ui_mode=ChatUiMode.EXPLICIT if force_chat else ChatUiMode.NONE,
        )
        logger.record(res)
        return ClipboardProcessOutcome(result=res)
