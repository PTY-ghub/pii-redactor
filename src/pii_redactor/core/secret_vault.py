"""Out-of-workspace Windows DPAPI encrypted wordlist vault (%LOCALAPPDATA%/pii-redactor)."""

from __future__ import annotations

import ctypes
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from pii_redactor.paths import default_data_dir

_VAULT_ENTROPY = b"pii-redactor-v1-dpapi-vault-entropy"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_VAULT_RETRY_COUNT = 3
_VAULT_RETRY_DELAY_S = 0.03

if sys.platform == "win32":

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", ctypes.c_uint32),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptProtectData.restype = ctypes.c_int

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    _crypt32.CryptUnprotectData.restype = ctypes.c_int

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def default_vault_path() -> Path:
    """Return the user-scoped out-of-workspace vault path under %LOCALAPPDATA%."""
    return default_data_dir() / "vault.dpapi"


def dpapi_encrypt(plaintext: bytes) -> bytes:
    """Encrypt raw bytes using Windows DPAPI bound to the current Windows user account."""
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI encryption is only supported on win32")

    in_buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = _DataBlob(len(plaintext), in_buf)
    ent_buf = ctypes.create_string_buffer(_VAULT_ENTROPY, len(_VAULT_ENTROPY))
    ent_blob = _DataBlob(len(_VAULT_ENTROPY), ent_buf)
    out_blob = _DataBlob()

    ok = _crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "pii-redactor-vault",
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(f"CryptProtectData failed with WinError {err}")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(out_blob.pbData)


def dpapi_decrypt(ciphertext: bytes) -> bytes:
    """Decrypt DPAPI ciphertext bound to the current Windows user account."""
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI decryption is only supported on win32")
    if not ciphertext:
        return b""

    in_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = _DataBlob(len(ciphertext), in_buf)
    ent_buf = ctypes.create_string_buffer(_VAULT_ENTROPY, len(_VAULT_ENTROPY))
    ent_blob = _DataBlob(len(_VAULT_ENTROPY), ent_buf)
    out_blob = _DataBlob()

    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(f"CryptUnprotectData failed with WinError {err}")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(out_blob.pbData)


def _clean_word_list(words: list[str], *, min_len: int) -> tuple[list[str], int]:
    seen: set[str] = set()
    cleaned: list[str] = []
    skipped = 0
    for item in words:
        w = item.strip()
        if not w or w.startswith("#"):
            continue
        if len(w) < min_len:
            skipped += 1
            continue
        if w not in seen:
            seen.add(w)
            cleaned.append(w)
    cleaned.sort(key=len, reverse=True)
    return cleaned, skipped


def vault_file_signature(vault_path: Path) -> tuple[int, int]:
    """Return (st_mtime_ns, st_size) for change detection without decrypting; (0, 0) if absent."""
    try:
        st = vault_path.stat()
    except OSError:
        return (0, 0)
    return (st.st_mtime_ns, st.st_size)


def _read_vault_dict(vault_path: Path) -> dict[str, Any]:
    """Read and decrypt raw vault JSON dictionary; returns empty dict if absent."""
    if not vault_path.is_file():
        return {}
    raw_enc: bytes = b""
    last_perm_err: PermissionError | None = None
    for attempt in range(_VAULT_RETRY_COUNT + 1):
        try:
            raw_enc = vault_path.read_bytes()
            last_perm_err = None
            break
        except PermissionError as exc:
            last_perm_err = exc
            if attempt < _VAULT_RETRY_COUNT:
                time.sleep(_VAULT_RETRY_DELAY_S)
    if last_perm_err is not None:
        raise last_perm_err
    if not raw_enc:
        return {}
    raw_json = dpapi_decrypt(raw_enc).decode("utf-8")
    data = json.loads(raw_json)
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported or corrupted vault schema")
    return data


def _write_vault_dict(vault_path: Path, data: dict[str, Any]) -> None:
    """Atomically DPAPI-encrypt and persist raw vault JSON dictionary."""
    payload = json.dumps(
        data,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    encrypted = dpapi_encrypt(payload)
    vault_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = vault_path.parent / f".{vault_path.name}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with tmp_path.open("wb") as fh:
            fh.write(encrypted)
            fh.flush()
            os.fsync(fh.fileno())
        last_perm_err: PermissionError | None = None
        for attempt in range(_VAULT_RETRY_COUNT + 1):
            try:
                os.replace(tmp_path, vault_path)
                last_perm_err = None
                break
            except PermissionError as exc:
                last_perm_err = exc
                if attempt < _VAULT_RETRY_COUNT:
                    time.sleep(_VAULT_RETRY_DELAY_S)
        if last_perm_err is not None:
            raise last_perm_err
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _derive_lock_hash(password: str, salt: bytes) -> str:
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        dklen=32,
    )
    return digest.hex()


def has_vault_password(vault_path: Path) -> bool:
    """Return True if a local scrypt password lock is configured on the DPAPI vault."""
    try:
        data = _read_vault_dict(vault_path)
    except Exception:
        return False
    return bool(data.get("lock_salt_hex") and data.get("lock_hash_hex"))


def verify_vault_password(vault_path: Path, password: str) -> bool:
    """Verify user password against scrypt hash in DPAPI vault in constant time."""
    if not password:
        return False
    try:
        data = _read_vault_dict(vault_path)
    except Exception:
        return False
    salt_hex = data.get("lock_salt_hex")
    hash_hex = data.get("lock_hash_hex")
    if not isinstance(salt_hex, str) or not isinstance(hash_hex, str):
        return False
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    candidate = _derive_lock_hash(password, salt)
    return hmac.compare_digest(candidate, hash_hex)


def set_vault_password(vault_path: Path, new_password: str) -> None:
    """Set or update the local scrypt password lock while preserving existing words."""
    if len(new_password) < 4:
        raise ValueError("密码长度至少 4 位")
    custom_words, allowlist = load_vault(vault_path)
    salt = secrets.token_bytes(16)
    lock_hash = _derive_lock_hash(new_password, salt)
    _write_vault_dict(
        vault_path,
        {
            "schema_version": 1,
            "custom_words": custom_words,
            "allowlist": allowlist,
            "lock_salt_hex": salt.hex(),
            "lock_hash_hex": lock_hash,
        },
    )


def reset_vault_and_password(vault_path: Path) -> None:
    """Clear all stored words and remove password lock (offline forgotten-password recovery)."""
    _write_vault_dict(
        vault_path,
        {
            "schema_version": 1,
            "custom_words": [],
            "allowlist": [],
        },
    )


def load_vault(vault_path: Path) -> tuple[list[str], list[str]]:
    """Decrypt and load (custom_words, allowlist) from DPAPI vault; returns ([], []) if absent."""
    data = _read_vault_dict(vault_path)
    if not data:
        return [], []
    raw_custom = data.get("custom_words", [])
    raw_allow = data.get("allowlist", [])
    custom_words, _ = _clean_word_list(
        [str(x) for x in raw_custom] if isinstance(raw_custom, list) else [],
        min_len=2,
    )
    allowlist, _ = _clean_word_list(
        [str(x) for x in raw_allow] if isinstance(raw_allow, list) else [],
        min_len=1,
    )
    return custom_words, allowlist


def save_vault(vault_path: Path, custom_words: list[str], allowlist: list[str]) -> None:
    """Atomically encrypt and persist (custom_words, allowlist), preserving any password lock."""
    clean_custom, _ = _clean_word_list(custom_words, min_len=2)
    clean_allow, _ = _clean_word_list(allowlist, min_len=1)
    existing_lock: dict[str, str] = {}
    try:
        prev = _read_vault_dict(vault_path)
        if isinstance(prev.get("lock_salt_hex"), str) and isinstance(
            prev.get("lock_hash_hex"), str
        ):
            existing_lock = {
                "lock_salt_hex": prev["lock_salt_hex"],
                "lock_hash_hex": prev["lock_hash_hex"],
            }
    except Exception:
        existing_lock = {}

    data: dict[str, Any] = {
        "schema_version": 1,
        "custom_words": clean_custom,
        "allowlist": clean_allow,
    }
    data.update(existing_lock)
    _write_vault_dict(vault_path, data)


def add_vault_words(
    vault_path: Path,
    new_words: list[str],
    *,
    target: Literal["custom", "allowlist"] = "custom",
) -> tuple[int, int]:
    """Add words to the encrypted vault. Returns (added_count, skipped_short_count)."""
    custom_words, allowlist = load_vault(vault_path)
    min_len = 2 if target == "custom" else 1
    valid_new, skipped_short = _clean_word_list(new_words, min_len=min_len)

    existing = set(custom_words if target == "custom" else allowlist)
    actually_added = [w for w in valid_new if w not in existing]
    if actually_added:
        if target == "custom":
            custom_words.extend(actually_added)
        else:
            allowlist.extend(actually_added)
        save_vault(vault_path, custom_words, allowlist)

    return len(actually_added), skipped_short


def remove_vault_words(
    vault_path: Path,
    words_to_remove: list[str],
    *,
    target: Literal["custom", "allowlist"] = "custom",
) -> int:
    """Remove words from the encrypted vault. Returns removed_count."""
    if not vault_path.is_file():
        return 0
    custom_words, allowlist = load_vault(vault_path)
    drop_set = {w.strip() for w in words_to_remove if w.strip()}
    if target == "custom":
        before = len(custom_words)
        custom_words = [w for w in custom_words if w not in drop_set]
        removed = before - len(custom_words)
    else:
        before = len(allowlist)
        allowlist = [w for w in allowlist if w not in drop_set]
        removed = before - len(allowlist)

    if removed > 0:
        save_vault(vault_path, custom_words, allowlist)
    return removed


def vault_stats(vault_path: Path) -> dict[str, int | bool]:
    """Return zero-plaintext statistics for the encrypted vault."""
    if not vault_path.is_file():
        return {"exists": False, "custom_count": 0, "allowlist_count": 0}
    custom_words, allowlist = load_vault(vault_path)
    return {
        "exists": True,
        "custom_count": len(custom_words),
        "allowlist_count": len(allowlist),
    }
