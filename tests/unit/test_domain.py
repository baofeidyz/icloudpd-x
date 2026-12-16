"""领域层单元测试：版本键、账户摘要、状态机、DTO 不变量。"""

from __future__ import annotations

import pytest

from backend.app.domain.dtos import AssetDTO, CloudChecksum, DownloadInstruction, ResourceDTO
from backend.app.domain.enums import MediaType, ResourceRole, ScanState, SyncTaskState
from backend.app.domain.identity import (
    INFERENCE_PREFIX,
    inferred_version_key,
    normalize_external_asset_id,
    opaque_account_key,
    stable_version_key,
)
from backend.app.domain.state_machines import (
    InvalidTransition,
    can_transition_scan,
    can_transition_task,
    transition_scan,
    transition_task,
)

# ---------- 版本键 ----------

def test_stable_version_key_is_certain():
    vk = stable_version_key("rev-123")
    assert not vk.inferred
    assert vk.version_detection_certain


def test_stable_version_key_rejects_inference_prefix():
    with pytest.raises(ValueError):
        stable_version_key(INFERENCE_PREFIX + "abc")
    with pytest.raises(ValueError):
        stable_version_key("")


def test_inferred_version_key_is_deterministic_and_uncertain():
    a = inferred_version_key(size=100, role="original_image", filename="a.jpg")
    b = inferred_version_key(size=100, role="original_image", filename="a.jpg")
    c = inferred_version_key(size=101, role="original_image", filename="a.jpg")
    assert a == b
    assert a != c
    assert a.inferred
    assert not a.version_detection_certain
    assert a.value.startswith(INFERENCE_PREFIX)


def test_opaque_account_key_is_salt_dependent():
    k1 = opaque_account_key("user@icloud.com", "s1")
    k2 = opaque_account_key("user@icloud.com", "s2")
    assert k1 != k2
    assert "user@icloud.com" not in k1


def test_normalize_external_asset_id():
    assert normalize_external_asset_id(" x ") == "x"
    with pytest.raises(ValueError):
        normalize_external_asset_id("   ")


# ---------- 状态机 ----------

def test_scan_happy_path():
    state = ScanState.CREATED
    state = transition_scan(state, ScanState.SCANNING)
    state = transition_scan(state, ScanState.VALIDATING)
    state = transition_scan(state, ScanState.COMPLETE)
    assert state is ScanState.COMPLETE


def test_complete_scan_is_terminal():
    assert not can_transition_scan(ScanState.COMPLETE, ScanState.FAILED)
    with pytest.raises(InvalidTransition):
        transition_scan(ScanState.COMPLETE, ScanState.FAILED)


def test_task_state_graph_matches_spec_8():
    ok = [
        (SyncTaskState.PENDING, SyncTaskState.DOWNLOADING),
        (SyncTaskState.DOWNLOADING, SyncTaskState.VERIFYING),
        (SyncTaskState.VERIFYING, SyncTaskState.VERIFIED),
        (SyncTaskState.DOWNLOADING, SyncTaskState.RETRY_WAIT),
        (SyncTaskState.VERIFYING, SyncTaskState.RETRY_WAIT),
        (SyncTaskState.RETRY_WAIT, SyncTaskState.PENDING),
        (SyncTaskState.DOWNLOADING, SyncTaskState.AUTH_REQUIRED),
        (SyncTaskState.AUTH_REQUIRED, SyncTaskState.PENDING),
        (SyncTaskState.RETRY_WAIT, SyncTaskState.FAILED),
        (SyncTaskState.FAILED, SyncTaskState.PENDING),
        (SyncTaskState.VERIFIED, SyncTaskState.PENDING),
    ]
    for source, target in ok:
        assert can_transition_task(source, target), f"{source}->{target}"
    with pytest.raises(InvalidTransition):
        transition_task(SyncTaskState.FAILED, SyncTaskState.VERIFIED)


# ---------- DTO 不变量 ----------

def test_resource_dto_distinguishes_unknown_from_zero():
    known = ResourceDTO(
        external_resource_key="k",
        version_key="v",
        version_inferred=False,
        role=ResourceRole.ORIGINAL_IMAGE,
        original_filename="a.jpg",
        expected_size=0,
        checksum=None,
        media_type=MediaType.IMAGE,
    )
    unknown = ResourceDTO(
        external_resource_key="k",
        version_key="v",
        version_inferred=True,
        role=ResourceRole.UNKNOWN,
        original_filename=None,
        expected_size=None,
        checksum=CloudChecksum(algorithm="sha256", value="ab", verified_semantics=False),
        media_type=MediaType.UNKNOWN,
    )
    assert known.expected_size == 0 and known.expected_size is not None
    assert unknown.expected_size is None  # 未知 != 0
    assert unknown.checksum.verified_semantics is False


def test_download_instruction_carries_url_not_identity_persistence():
    """临时 URL 只存在于执行指令中；DTO 不含可持久化 URL 字段以外的身份混淆。"""
    dto = AssetDTO(external_asset_id="A", media_type=MediaType.IMAGE, resources=())
    instr = DownloadInstruction(
        resource=None,  # type: ignore[arg-type]  # 最小构造，仅验证字段契约
        download_url="https://temporary.example/signed-url",
        range_resume_supported=False,
    )
    assert dto.resources == ()
    assert instr.range_resume_supported is False
    # DownloadInstruction 不是 AssetDTO：URL 无法替代资源身份
    assert not hasattr(dto, "download_url")
