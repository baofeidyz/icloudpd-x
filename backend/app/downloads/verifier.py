"""传输校验器（spec §8/§9）：判定一次下载的证据链，授予校验等级。

规则：
- 响应必须是媒体而非 HTML/JSON 错误页。
- 有可信预期大小时严格验证（SIZE 不符 → 失败）。
- 可信完整传输（状态 200/206 + 完整读取）→ TRANSFER_VERIFIED。
- 云端 checksum 仅在语义已验证、且算法明确为 SHA-256 时参与比对 → REMOTE_HASH_VERIFIED；
  不符 → CORRUPT。算法不是 SHA-256（或未标明）的云端校验值绝不与本地 SHA-256 逐字符比较。
- 证据不足 → UNVERIFIED，绝不冒充已验证。
"""

from __future__ import annotations

from dataclasses import dataclass

from backend.app.domain.dtos import CloudChecksum, DownloadOutcome
from backend.app.domain.enums import ErrorCode, VerifyLevel


@dataclass(frozen=True, slots=True)
class TransferEvidence:
    """由下载执行器在流式过程中收集的证据。"""

    sha256_hex: str
    bytes_written: int
    outcome: DownloadOutcome


@dataclass(frozen=True, slots=True)
class VerifyVerdict:
    level: VerifyLevel
    error_code: ErrorCode | None
    detail: str


_SHA256_ALGORITHMS = {"sha256", "sha-256"}


def trusted_sha256_checksum(cloud_checksum: CloudChecksum | None) -> str | None:
    """云端校验值可否直接与本地 SHA-256 摘要比较；可以则返回规范化的小写十六进制值。

    必须同时满足：语义已验证（verified_semantics）、算法明确为 SHA-256、值是 64 位十六进制。
    适配器记录的 Apple fileChecksum 算法语义未确认（标为 fileChecksum(hex-of-base64)），
    若只凭 verified_semantics 就与 SHA-256 摘要比较，会把全部文件误判为 CORRUPT 并触发重下。
    """
    if cloud_checksum is None or not cloud_checksum.verified_semantics:
        return None
    if (cloud_checksum.algorithm or "").strip().lower() not in _SHA256_ALGORITHMS:
        return None
    value = (cloud_checksum.value or "").strip().lower()
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        return None
    return value


def verify_transfer(
    evidence: TransferEvidence,
    expected_size: int | None,
    cloud_checksum: CloudChecksum | None,
) -> VerifyVerdict:
    outcome = evidence.outcome

    if outcome.error_code == "NON_MEDIA_RESPONSE":
        return VerifyVerdict(
            VerifyLevel.UNVERIFIED, ErrorCode.TRANSFER_FAILED,
            f"response is not media content: {outcome.content_type}",
        )

    if outcome.http_status is not None and outcome.http_status >= 400:
        return VerifyVerdict(
            VerifyLevel.UNVERIFIED, ErrorCode.HTTP_ERROR, f"HTTP {outcome.http_status}"
        )

    if expected_size is not None and evidence.bytes_written != expected_size:
        return VerifyVerdict(
            VerifyLevel.UNVERIFIED, ErrorCode.SIZE_MISMATCH,
            f"transferred {evidence.bytes_written} != expected {expected_size}",
        )

    if not outcome.complete_transfer:
        # 缺可信完整传输证据（如截断伪装完整）→ 保持不确定
        return VerifyVerdict(
            VerifyLevel.UNVERIFIED, ErrorCode.TRANSFER_FAILED,
            "no trusted complete-transfer evidence",
        )

    # 云端 checksum：语义已验证且算法为 SHA-256 才可比（spec §9，T16）
    trusted = trusted_sha256_checksum(cloud_checksum)
    if trusted is not None:
        if evidence.sha256_hex.lower() == trusted:
            return VerifyVerdict(
                VerifyLevel.REMOTE_HASH_VERIFIED, None,
                f"cloud {cloud_checksum.algorithm} matched",
            )
        return VerifyVerdict(
            VerifyLevel.CORRUPT, ErrorCode.VERIFY_FAILED,
            f"content hash {evidence.sha256_hex[:12]} != cloud checksum",
        )

    return VerifyVerdict(
        VerifyLevel.TRANSFER_VERIFIED, None,
        f"complete transfer, {evidence.bytes_written} bytes, sha256 recorded",
    )
