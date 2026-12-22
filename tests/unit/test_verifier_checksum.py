"""云端校验值参与比较的门槛：语义已验证 且 算法明确为 SHA-256。"""

from __future__ import annotations

from backend.app.domain.dtos import CloudChecksum, DownloadOutcome
from backend.app.domain.enums import VerifyLevel
from backend.app.downloads.verifier import (
    TransferEvidence,
    trusted_sha256_checksum,
    verify_transfer,
)

SHA = "ab" * 32


def _checksum(algorithm, value=SHA, trusted=True):
    return CloudChecksum(algorithm=algorithm, value=value, verified_semantics=trusted)


def _evidence(sha=SHA):
    return TransferEvidence(
        sha256_hex=sha, bytes_written=10,
        outcome=DownloadOutcome(
                bytes_written=10, http_status=200, complete_transfer=True, content_type="image/jpeg",
            ),
    )


def test_only_sha256_with_verified_semantics_is_comparable():
    assert trusted_sha256_checksum(_checksum("sha256")) == SHA
    assert trusted_sha256_checksum(_checksum("SHA-256")) == SHA
    assert trusted_sha256_checksum(_checksum("sha256", trusted=False)) is None
    assert trusted_sha256_checksum(_checksum("fileChecksum(hex-of-base64)")) is None
    assert trusted_sha256_checksum(_checksum("md5")) is None
    assert trusted_sha256_checksum(_checksum("")) is None
    assert trusted_sha256_checksum(_checksum("sha256", value="not-hex")) is None
    assert trusted_sha256_checksum(None) is None


def test_other_algorithm_never_yields_corrupt():
    """算法不符的「可信」校验值：既不给 REMOTE_HASH_VERIFIED，也不判 CORRUPT。"""
    verdict = verify_transfer(_evidence(), 10, _checksum("fileChecksum(hex-of-base64)", value="cd" * 20))
    assert verdict.level == VerifyLevel.TRANSFER_VERIFIED
    verdict = verify_transfer(_evidence(), 10, _checksum("sha256"))
    assert verdict.level == VerifyLevel.REMOTE_HASH_VERIFIED
    verdict = verify_transfer(_evidence("ef" * 32), 10, _checksum("sha256"))
    assert verdict.level == VerifyLevel.CORRUPT
