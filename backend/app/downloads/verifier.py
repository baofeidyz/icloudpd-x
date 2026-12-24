"""传输校验器（spec §8/§9）：判定一次下载的证据链，授予校验等级。

规则：
- 响应必须是媒体而非 HTML/JSON 错误页。
- 有可信预期大小时严格验证（SIZE 不符 → 失败）。
- 可信完整传输（状态 200/206 + 完整读取）→ TRANSFER_VERIFIED。
- iCloud 的 fileChecksum 不是所交付字节的哈希，任何云端校验值都不参与比对；
  因此最高等级是 TRANSFER_VERIFIED（本地字节与下载时记录的摘要一致）。
- 证据不足 → UNVERIFIED，绝不冒充已验证。
"""

from __future__ import annotations

from dataclasses import dataclass

from backend.app.domain.dtos import DownloadOutcome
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


def verify_transfer(
    evidence: TransferEvidence,
    expected_size: int | None,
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

    return VerifyVerdict(
        VerifyLevel.TRANSFER_VERIFIED, None,
        f"complete transfer, {evidence.bytes_written} bytes, sha256 recorded",
    )
