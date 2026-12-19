"""Unit tests for out-of-workspace Windows DPAPI encrypted secret vault."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pii_redactor.config import PolicyConfig, ensure_runtime_dirs
from pii_redactor.core.secret_vault import (
    add_vault_words,
    dpapi_decrypt,
    dpapi_encrypt,
    load_vault,
    remove_vault_words,
    save_vault,
    vault_stats,
)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI test")
def test_dpapi_encrypt_decrypt_roundtrip_and_zero_plaintext_on_disk(tmp_path: Path) -> None:
    vault_path = tmp_path / "vault.dpapi"
    secret_name = "独孤测试姓名"
    secret_school = "测试实验小学"
    allow_term = "血常规检验"

    raw_cipher = dpapi_encrypt(secret_name.encode("utf-8"))
    assert secret_name.encode("utf-8") not in raw_cipher
    assert dpapi_decrypt(raw_cipher).decode("utf-8") == secret_name

    added, skipped = add_vault_words(
        vault_path,
        ["单", secret_name, secret_school, secret_name],
        target="custom",
    )
    assert added == 2
    assert skipped == 1

    added_a, _ = add_vault_words(vault_path, [allow_term], target="allowlist")
    assert added_a == 1

    # Ciphertext file on disk must contain ZERO plaintext bytes
    raw_disk = vault_path.read_bytes()
    assert secret_name.encode("utf-8") not in raw_disk
    assert secret_school.encode("utf-8") not in raw_disk
    assert allow_term.encode("utf-8") not in raw_disk

    # Zero .tmp leftovers
    assert list(tmp_path.glob("*.tmp")) == []

    custom_words, allowlist = load_vault(vault_path)
    assert custom_words == [secret_name, secret_school]
    assert allowlist == [allow_term]

    stats = vault_stats(vault_path)
    assert stats == {"exists": True, "custom_count": 2, "allowlist_count": 1}

    removed = remove_vault_words(vault_path, [secret_name], target="custom")
    assert removed == 1
    custom_after, _ = load_vault(vault_path)
    assert custom_after == [secret_school]

    save_vault(vault_path, [], [])
    assert vault_stats(vault_path)["custom_count"] == 0


def test_ensure_runtime_dirs_does_not_create_plaintext_wordlists(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    ensure_runtime_dirs(root)
    assert not (root / "config" / "custom_words.txt").exists()
    assert not (root / "config" / "allowlist.txt").exists()
    assert PolicyConfig().pad_px == 3


def test_vault_scrypt_password_lock_preserves_words_and_resets_cleanly(tmp_path: Path) -> None:
    from pii_redactor.core.secret_vault import (
        has_vault_password,
        reset_vault_and_password,
        set_vault_password,
        verify_vault_password,
    )

    vault_path = tmp_path / "locked_vault.dpapi"
    add_vault_words(vault_path, ["敏感词甲"], target="custom")
    assert has_vault_password(vault_path) is False

    set_vault_password(vault_path, "pass1234")
    assert has_vault_password(vault_path) is True
    assert verify_vault_password(vault_path, "pass1234") is True
    assert verify_vault_password(vault_path, "wrong") is False

    # Plaintext password must never appear in raw DPAPI file
    raw = vault_path.read_bytes()
    assert b"pass1234" not in raw

    # Adding words preserves the password lock
    add_vault_words(vault_path, ["敏感词乙"], target="custom")
    assert has_vault_password(vault_path) is True
    assert verify_vault_password(vault_path, "pass1234") is True
    custom_words, _ = load_vault(vault_path)
    assert set(custom_words) == {"敏感词甲", "敏感词乙"}

    # Reset clears both words and password lock
    reset_vault_and_password(vault_path)
    assert has_vault_password(vault_path) is False
    custom_after, allow_after = load_vault(vault_path)
    assert custom_after == [] and allow_after == []


def test_cli_words_enforces_scrypt_password_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    from pii_redactor import cli
    from pii_redactor.core.secret_vault import set_vault_password

    vault_path = tmp_path / "cli_locked_vault.dpapi"
    add_vault_words(vault_path, ["机密姓名甲", "机密单位乙"], target="custom")
    set_vault_password(vault_path, "2468")

    # 1. Wrong password blocks `words clear` with exit code 1 and keeps words intact
    monkeypatch.setattr(sys, "stdin", io.StringIO("0000\nYES\n"))
    rc_wrong = cli.main(["words", "clear", "--vault", str(vault_path)])
    assert rc_wrong == 1
    cw_after_wrong, _ = load_vault(vault_path)
    assert len(cw_after_wrong) == 2

    # 2. `words count` remains password-free and outputs ZERO plaintext
    capsys.readouterr()
    rc_count = cli.main(["words", "count", "--vault", str(vault_path)])
    assert rc_count == 0
    out_count = capsys.readouterr().out
    assert "custom_words=2" in out_count
    assert "机密姓名甲" not in out_count
    assert "机密单位乙" not in out_count

    # 3. Correct password allows `words clear`
    monkeypatch.setattr(sys, "stdin", io.StringIO("2468\nYES\n"))
    rc_ok = cli.main(["words", "clear", "--vault", str(vault_path)])
    assert rc_ok == 0
    cw_after_ok, _ = load_vault(vault_path)
    assert cw_after_ok == []

