"""SecretStore：config_dir 内静态机密的加密存储（2026-12）。

背景：Apple ID 密码此前以明文落盘（config_dir/apple-id-password），
目录被 iCloud 备份/同步/索引时明文裸露。本模块将其与其它机密统一为
AES-256-GCM 密文落盘（secrets.json），明文文件读到时自动迁移并删除。

威胁模型（诚实边界）：
- master.key 与密文同目录时，保护目标是「目录被备份/同步/扫描时不出
  现明文机密」，不是「整个目录被攻击者拖走」——后者请经环境变量
  ICLOUDPD_MASTER_KEY 注入主密钥（Docker 部署推荐，密钥不落盘）。
- GCM 认证标签保证密文完整性：篡改/损坏在读取时抛 SecretStoreError，
  绝不静默返回错数据。

文件布局（每个 config_dir 独立一套）：
  master.key    0600，32 字节随机主密钥（首次使用自动生成）
  secrets.json  0600，{"v":1, "alg":"A256GCM", "entries":{name:{n,c}}}

多账号：每个账号有独立 config_dir（service.py 按账号派生子目录），
各自持有独立 master.key 与 secrets.json；单人目录泄露不波及其它账号。
"""

from __future__ import annotations

import json
import logging
import os
import secrets as _secrets
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

STORE_VERSION = 1
ALGORITHM = "A256GCM"
MASTER_KEY_ENV = "ICLOUDPD_MASTER_KEY"
_MASTER_KEY_FILE = "master.key"
_STORE_FILE = "secrets.json"
_KEY_SIZE = 32  # AES-256


class SecretStoreError(RuntimeError):
    """密文读取/解密失败（损坏或被篡改）。绝不静默返回错数据。"""


class SecretStore:
    """单 config_dir 的加密机密存储。所有方法同步、进程内加锁由调用方保证。"""

    def __init__(self, config_dir: str | Path) -> None:
        self._dir = Path(config_dir)
        self._store_path = self._dir / _STORE_FILE
        self._entries: dict[str, dict[str, str]] = {}
        self._master_key_cache: bytes | None = None
        self._load()

    # ---------- 公开 API ----------

    def get(self, name: str) -> str | None:
        entry = self._entries.get(name)
        if entry is None:
            return None
        key = self._master_key()
        try:
            plain = AESGCM(key).decrypt(
                bytes.fromhex(entry["n"]), bytes.fromhex(entry["c"]), None
            )
            return plain.decode("utf-8")
        except Exception as exc:  # noqa: BLE001 —— InvalidTag/UnicodeDecodeError/KeyError 统一视为损坏
            raise SecretStoreError(
                f"secret {name!r} unreadable (wrong master key or tampered ciphertext): "
                f"{type(exc).__name__}"
            ) from exc

    def set(self, name: str, value: str) -> None:
        nonce = _secrets.token_bytes(12)
        ct = AESGCM(self._master_key()).encrypt(nonce, value.encode("utf-8"), None)
        self._entries[name] = {"n": nonce.hex(), "c": ct.hex()}
        self._flush()

    def delete(self, name: str) -> None:
        if name in self._entries:
            del self._entries[name]
            self._flush()

    def has(self, name: str) -> bool:
        return name in self._entries

    def names(self) -> list[str]:
        """Entry names only. Values stay inside the store."""
        return list(self._entries)

    def import_legacy(self, name: str, legacy_path: Path) -> str | None:
        """旧明文文件迁移：读入 → 加密入库 → 删除明文文件。

        入库失败（磁盘满等）时保留明文文件不删——绝不出现「明文删了、
        密文没有」的机密丢失。返回读到的值（无文件返回 None）。
        """
        if not legacy_path.exists():
            return None
        try:
            value = legacy_path.read_text().strip()
        except OSError as exc:
            logger.warning("legacy secret unreadable (%s): %s", legacy_path.name, type(exc).__name__)
            return None
        if not value:
            return None
        self.set(name, value)
        try:
            legacy_path.unlink()
            logger.info("legacy secret migrated into encrypted store: %s", legacy_path.name)
        except OSError:
            logger.warning("migrated but failed to remove legacy file %s", legacy_path.name)
        return value

    # ---------- 内部 ----------

    def _master_key(self) -> bytes:
        """主密钥解析：环境变量优先（部署注入，不落盘），否则 config_dir/master.key。

        进程内一次性缓存（security-contract-fixes #10）：每次加解密重读文件/
        重解析 env 是纯浪费；首解析后密钥生命周期 = store 实例生命周期
        （此后 env 变化或文件重写不影响本实例，与同目录威胁模型一致）。
        """
        if self._master_key_cache is not None:
            return self._master_key_cache
        key = self._resolve_master_key()
        self._master_key_cache = key
        return key

    def _resolve_master_key(self) -> bytes:
        env_key = os.environ.get(MASTER_KEY_ENV, "").strip()
        if env_key:
            try:
                key = bytes.fromhex(env_key)
                if len(key) == _KEY_SIZE:
                    return key
                logger.error(
                    "%s must be %d-byte hex; ignoring (got %d bytes)", MASTER_KEY_ENV, _KEY_SIZE, len(key)
                )
            except ValueError:
                logger.error("%s is not valid hex; ignoring", MASTER_KEY_ENV)
        key_file = self._dir / _MASTER_KEY_FILE
        if key_file.exists():
            try:
                key = bytes.fromhex(key_file.read_text().strip())
                if len(key) == _KEY_SIZE:
                    return key
                logger.error("master.key has wrong length; regenerating")
            except (OSError, ValueError):
                logger.error("master.key unreadable/invalid; regenerating")
        key = _secrets.token_bytes(_KEY_SIZE)
        self._dir.mkdir(parents=True, exist_ok=True)
        _write_private(key_file, key.hex())
        logger.info("generated new master key at %s", key_file)
        return key

    def _load(self) -> None:
        if not self._store_path.exists():
            return
        try:
            raw = json.loads(self._store_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise SecretStoreError(
                f"secrets.json unreadable/corrupt: {type(exc).__name__}; "
                "restore from backup or re-enter secrets"
            ) from exc
        if raw.get("v") != STORE_VERSION or raw.get("alg") != ALGORITHM:
            raise SecretStoreError(f"unsupported secret store format: v={raw.get('v')} alg={raw.get('alg')}")
        self._entries = raw.get("entries", {})

    def _flush(self) -> None:
        envelope = {"v": STORE_VERSION, "alg": ALGORITHM, "entries": self._entries}
        payload = json.dumps(envelope, indent=2)
        tmp = self._store_path.with_suffix(".json.tmp")
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            _write_private(tmp, payload)
            os.replace(tmp, self._store_path)
            _fsync_dir(self._dir)
        except OSError as exc:
            logger.error("failed to persist secrets.json: %s", type(exc).__name__)
            raise SecretStoreError(f"failed to persist secrets: {type(exc).__name__}") from exc


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass  # 平台差异（如部分网络卷）容忍：持久化以文件 fsync 为准
