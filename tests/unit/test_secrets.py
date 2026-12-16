"""SecretStore 单测：加解密往返、篡改检测、主密钥优先级、旧明文迁移、权限位。"""

from __future__ import annotations

import json
import os

import pytest

from backend.app.secrets.store import (
    MASTER_KEY_ENV,
    SecretStore,
    SecretStoreError,
)

KEY_HEX = os.urandom(32).hex()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(MASTER_KEY_ENV, raising=False)


def test_roundtrip(tmp_path):
    store = SecretStore(tmp_path)
    assert store.get("missing") is None
    store.set("apple_id_password", "s3cret pw")
    assert store.get("apple_id_password") == "s3cret pw"
    # 新实例（重启语义）可读回
    assert SecretStore(tmp_path).get("apple_id_password") == "s3cret pw"


def test_ciphertext_not_plaintext_and_mode_0600(tmp_path):
    store = SecretStore(tmp_path)
    store.set("apple_id_password", "s3cret pw")
    raw = (tmp_path / "secrets.json").read_text()
    assert "s3cret pw" not in raw
    assert json.loads(raw)["alg"] == "A256GCM"
    assert (os.stat(tmp_path / "secrets.json").st_mode & 0o777) == 0o600
    assert (os.stat(tmp_path / "master.key").st_mode & 0o777) == 0o600


def test_tamper_detection(tmp_path):
    store = SecretStore(tmp_path)
    store.set("k", "value")
    raw = json.loads((tmp_path / "secrets.json").read_text())
    raw["entries"]["k"]["c"] = "00" * 10  # 篡改密文
    (tmp_path / "secrets.json").write_text(json.dumps(raw))
    with pytest.raises(SecretStoreError):
        SecretStore(tmp_path).get("k")


def test_wrong_master_key_rejected(tmp_path, monkeypatch):
    store = SecretStore(tmp_path)
    store.set("k", "value")
    monkeypatch.setenv(MASTER_KEY_ENV, os.urandom(32).hex())
    with pytest.raises(SecretStoreError):
        SecretStore(tmp_path).get("k")


def test_env_master_key_preferred_and_no_keyfile(tmp_path):
    os.environ[MASTER_KEY_ENV] = KEY_HEX
    try:
        store = SecretStore(tmp_path)
        store.set("k", "value")
        assert not (tmp_path / "master.key").exists()  # 环境变量注入时不落盘
        assert SecretStore(tmp_path).get("k") == "value"
    finally:
        del os.environ[MASTER_KEY_ENV]


def test_invalid_env_key_falls_back_to_keyfile(tmp_path):
    store = SecretStore(tmp_path)
    store.set("k", "value")
    os.environ[MASTER_KEY_ENV] = "not-hex!!"
    try:
        assert SecretStore(tmp_path).get("k") == "value"
    finally:
        del os.environ[MASTER_KEY_ENV]


def test_import_legacy_migrates_and_deletes_plaintext(tmp_path):
    legacy = tmp_path / "apple-id-password"
    legacy.write_text("plain-pw\n")
    legacy.chmod(0o600)
    store = SecretStore(tmp_path)
    assert store.import_legacy("apple_id_password", legacy) == "plain-pw"
    assert not legacy.exists()
    assert store.get("apple_id_password") == "plain-pw"
    assert SecretStore(tmp_path).get("apple_id_password") == "plain-pw"


def test_import_legacy_missing_and_empty(tmp_path):
    store = SecretStore(tmp_path)
    assert store.import_legacy("k", tmp_path / "nope") is None
    empty = tmp_path / "empty"
    empty.write_text("")
    assert store.import_legacy("k", empty) is None


def test_corrupt_store_raises_not_silent(tmp_path):
    (tmp_path / "secrets.json").write_text("{not json")
    with pytest.raises(SecretStoreError):
        SecretStore(tmp_path)


def test_delete(tmp_path):
    store = SecretStore(tmp_path)
    store.set("k", "v")
    store.delete("k")
    assert store.get("k") is None
    assert not store.has("k")


def test_master_key_resolved_once(tmp_path, monkeypatch):
    """master key 进程内单次解析：重复加解密不重复读文件/env（security-contract-fixes #10）。"""
    monkeypatch.delenv("ICLOUDPD_MASTER_KEY", raising=False)
    store = SecretStore(tmp_path)
    first = store._master_key()
    assert store._master_key() is first  # 同一 bytes 对象（缓存命中）
    # env / 文件此后变化不影响本实例（密钥生命周期 = store 实例生命周期）
    monkeypatch.setenv("ICLOUDPD_MASTER_KEY", "ab" * 32)
    (tmp_path / "master.key").write_text("cd" * 32)
    assert store._master_key() is first
    # 加解密全流程照常工作
    store.set("k", "v")
    assert store.get("k") == "v"


def test_resolve_master_key_prefers_env_each_fresh_store(tmp_path, monkeypatch):
    """缓存不影响新实例：新 store 仍按优先级解析 env。"""
    monkeypatch.setenv("ICLOUDPD_MASTER_KEY", "12" * 32)
    store = SecretStore(tmp_path)
    store.set("a", "1")
    assert store._master_key() == bytes.fromhex("12" * 32)
