"""vendor_gateway 收口测试：存在性断言（结构漂移显式报错）、映射单一来源、lookup 收口。"""

from __future__ import annotations

import pytest

from backend.app.adapters.base import AdapterError
from backend.app.adapters.icloud import vendor_gateway as vg
from backend.app.adapters.icloud.real import ensure_vendor_on_path


class _BarePhotoAsset:
    """缺私有结构的对象：模拟 vendor 升级后移除 _asset_record 的形状漂移。"""


def test_missing_private_record_raises_loudly():
    """vendor 移除 _asset_record/_master_record → VENDOR_INCOMPATIBLE，绝不静默产空。"""
    with pytest.raises(AdapterError) as ei:
        vg.asset_record_of(_BarePhotoAsset())
    assert ei.value.code == "VENDOR_INCOMPATIBLE"
    assert "_asset_record" in ei.value.message

    with pytest.raises(AdapterError) as ei2:
        vg.master_record_of(_BarePhotoAsset())
    assert ei2.value.code == "VENDOR_INCOMPATIBLE"
    assert "_master_record" in ei2.value.message


def test_versions_property_contract_assertions(tmp_path):
    """versions 缺失 / 非 dict（@property 契约漂移）→ 显式报错。"""
    ensure_vendor_on_path()

    class NoVersions:
        pass

    with pytest.raises(AdapterError) as ei:
        vg.backup_versions(NoVersions(), is_video=False)
    assert ei.value.code == "VENDOR_INCOMPATIBLE"
    assert "versions" in ei.value.message

    class VersionsAsMethod:
        # 曾出现的真 bug 形态：versions 被误当方法/返回非 dict
        @property
        def versions(self):  # noqa: RUF012
            return lambda: {}

    with pytest.raises(AdapterError) as ei2:
        vg.backup_versions(VersionsAsMethod(), is_video=False)
    assert ei2.value.code == "VENDOR_INCOMPATIBLE"


def test_role_for_size_single_mapping(tmp_path):
    """size→role 单一映射：original/edited/live_motion 各归其位，medium/thumb 不纳管。"""
    ensure_vendor_on_path()
    from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize

    from backend.app.domain.enums import ResourceRole

    assert vg.role_for_size(AssetVersionSize.ORIGINAL, is_video=False) is ResourceRole.ORIGINAL_IMAGE
    assert vg.role_for_size(AssetVersionSize.ORIGINAL, is_video=True) is ResourceRole.ORIGINAL_VIDEO
    assert vg.role_for_size(AssetVersionSize.ALTERNATIVE, is_video=False) is ResourceRole.EDITED_IMAGE
    assert vg.role_for_size(AssetVersionSize.ALTERNATIVE, is_video=True) is ResourceRole.EDITED_VIDEO
    assert vg.role_for_size(LivePhotoVersionSize.ORIGINAL, is_video=False) is ResourceRole.LIVE_MOTION
    assert vg.role_for_size(AssetVersionSize.MEDIUM, is_video=False) is None
    assert vg.role_for_size(AssetVersionSize.THUMB, is_video=False) is None
    # 兼容再导出与单一事实来源一致
    from backend.app.adapters.icloud.real import DOWNLOADABLE_ROLES, VERSION_FIELDS

    assert VERSION_FIELDS == vg.master_field_version_table()
    assert DOWNLOADABLE_ROLES == vg.DOWNLOADABLE_ROLE_KEYS


def test_role_for_size_adjusted_gated_by_photo_size(tmp_path):
    """photo_size 配置权威门控：集合成员资格决定纳管；None → 静态基线。"""
    ensure_vendor_on_path()
    from pyicloud_ipd.version_size import AssetVersionSize

    from backend.app.domain.enums import ResourceRole

    # None → 静态基线：adjusted/medium/thumb 不纳管（历史行为）
    assert vg.role_for_size(AssetVersionSize.ADJUSTED, is_video=False) is None
    assert vg.role_for_size(AssetVersionSize.MEDIUM, is_video=False) is None
    assert vg.role_for_size(AssetVersionSize.THUMB, is_video=False) is None
    # 配置权威：启用后按各自角色纳管
    full = frozenset({"original", "original_alt", "live_motion_original", "adjusted", "medium", "thumb"})
    assert vg.role_for_size(AssetVersionSize.ADJUSTED, is_video=False, config_sizes=full) is ResourceRole.EDITED_IMAGE
    assert vg.role_for_size(AssetVersionSize.MEDIUM, is_video=False, config_sizes=full) is ResourceRole.MEDIUM_IMAGE
    assert vg.role_for_size(AssetVersionSize.THUMB, is_video=False, config_sizes=full) is ResourceRole.THUMB_IMAGE
    # 预览级版本对视频不存在（video_role UNKNOWN → None，绝不产出 UNKNOWN 资源）
    assert vg.role_for_size(AssetVersionSize.MEDIUM, is_video=True, config_sizes=full) is None
    assert vg.role_for_size(AssetVersionSize.THUMB, is_video=True, config_sizes=full) is None
    # adjusted 对视频同样不纳管（video_role=UNKNOWN 防御）：上游 VIDEO_VERSION_LOOKUP
    # 无 ADJUSTED 条目，adjusted 内容是 JPEG 预览字节，绝不注册成视频文件
    assert vg.role_for_size(AssetVersionSize.ADJUSTED, is_video=True, config_sizes=full) is None
    # 防御依据与上游一致：视频 versions 走的 lookup 确实不含 ADJUSTED（vendor
    # 结构漂移时本断言先红，提醒重新评估 adjusted 的 video_role）
    from pyicloud_ipd.services.photos import PhotoAsset

    assert AssetVersionSize.ADJUSTED not in PhotoAsset.VIDEO_VERSION_LOOKUP
    # 集合外的基线版本也不纳管（配置权威，含基线版本同样需在集合内）
    assert vg.role_for_size(AssetVersionSize.ORIGINAL, is_video=False, config_sizes=frozenset({"adjusted"})) is None


def test_role_for_size_live_motion_gated_by_photo_size(tmp_path):
    """live_photo 关闭 → live_motion 不纳管；开启/None 基线 → 纳管。"""
    ensure_vendor_on_path()
    from pyicloud_ipd.version_size import LivePhotoVersionSize

    from backend.app.domain.enums import ResourceRole

    assert vg.role_for_size(LivePhotoVersionSize.ORIGINAL, is_video=False) is ResourceRole.LIVE_MOTION
    with_live = frozenset({"original", "original_alt", "live_motion_original"})
    assert (
        vg.role_for_size(LivePhotoVersionSize.ORIGINAL, is_video=False, config_sizes=with_live)
        is ResourceRole.LIVE_MOTION
    )
    without_live = frozenset({"original", "original_alt"})
    assert vg.role_for_size(LivePhotoVersionSize.ORIGINAL, is_video=False, config_sizes=without_live) is None


def test_expected_roles_include_live_flag():
    """expected_roles include_live=False：Live Photo 期望收窄为仅照片。"""
    master = {"fields": {"resOriginalVidComplRes": {"value": {}}}}
    assert vg.expected_roles(master, is_video=False) == ("original_image", "live_motion")
    assert vg.expected_roles(master, is_video=False, include_live=False) == ("original_image",)
    assert vg.expected_roles(master, is_video=True) == ("original_video",)


def test_backup_versions_normalization(tmp_path):
    """归一化投影：VendorVersion 携带 role/url/size/checksum，vendor 对象不外渗。"""
    ensure_vendor_on_path()
    from pyicloud_ipd.version_size import AssetVersionSize, LivePhotoVersionSize

    class V:
        def __init__(self, size, url, checksum=None):
            self.size = size
            self.url = url
            self.checksum = checksum

    class PA:
        _master_record = {"recordName": "M", "fields": {}}
        _asset_record = {"recordName": "A", "fields": {}}

        @property
        def versions(self):
            return {
                AssetVersionSize.ORIGINAL: V(100, "https://apple/o", "Q0hFQ0tTVU0="),
                AssetVersionSize.MEDIUM: V(50, "https://apple/m"),
                LivePhotoVersionSize.ORIGINAL: V(200, "https://apple/lm"),
            }

    versions = vg.backup_versions(PA(), is_video=False)
    roles = [(v.role.value, v.size_key, v.url, v.size) for v in versions]
    assert roles == [
        ("original_image", "original", "https://apple/o", 100),
        ("live_motion", "original", "https://apple/lm", 200),
    ]
    assert versions[0].checksum_b64 == "Q0hFQ0tTVU0="
    # 期望组件：含伴随视频字段 → 照片 + live_motion
    PA._master_record = {
        "recordName": "M",
        "fields": {"resOriginalVidComplRes": {"value": {"size": 200}}},
    }
    assert vg.expected_roles(vg.master_record_of(PA()), is_video=False) == (
        "original_image",
        "live_motion",
    )


def test_expected_roles_parity_between_paths():
    """expected_roles 单一实现：master None → ()；视频 → original_video；普通 → original_image。"""
    assert vg.expected_roles(None, is_video=False) == ()
    assert vg.expected_roles({"recordName": "M", "fields": {}}, is_video=True) == ("original_video",)
    assert vg.expected_roles({"recordName": "M", "fields": {}}, is_video=False) == ("original_image",)


def test_new_photo_asset_keyword_construction(tmp_path):
    """PhotoAsset 经 gateway 关键字构造；记录可被 versions 正常消费。"""
    ensure_vendor_on_path()
    master = {
        "recordName": "MASTER-1",
        "fields": {
            "itemType": {"value": "public.heic"},
            "resOriginalRes": {
                "value": {"size": 100, "downloadURL": "https://apple/o", "fileChecksum": "Q0hFQ0tTVU0="}
            },
            "resOriginalFileType": {"value": "public.jpeg"},
        },
    }
    pa = vg.new_photo_asset(master, {"recordName": "ASSET-1", "fields": {}})
    assert vg.asset_record_of(pa)["recordName"] == "ASSET-1"
    versions = vg.backup_versions(pa, is_video=False)
    assert [v.url for v in versions] == ["https://apple/o"]


def test_build_service_signature_drift_detected(monkeypatch, tmp_path):
    """PyiCloudService 签名漂移（参数被移除）→ VENDOR_INCOMPATIBLE，不再位置参数静默错位。"""
    import pyicloud_ipd.base as vendor_base

    real_init = vendor_base.PyiCloudService.__init__

    def drifted_init(self, domain, apple_id, password_provider, cookie_directory=None):
        raise AssertionError("drifted vendor should never be constructed")

    monkeypatch.setattr(vendor_base.PyiCloudService, "__init__", drifted_init)
    with pytest.raises(AdapterError) as ei:
        vg.build_service("u@example.com", lambda: None, str(tmp_path), "com")
    assert ei.value.code == "VENDOR_INCOMPATIBLE"
    assert "response_observer" in ei.value.message
    monkeypatch.setattr(vendor_base.PyiCloudService, "__init__", real_init)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.posts: list[dict] = []

    def post(self, url, data=None, headers=None):
        import json as _json

        self.posts.append({"url": url, "body": _json.loads(data)})
        return _FakeResponse(self.payload)


class _FakeLib:
    """vendor photos 库对象的形状（service_endpoint/params/zone_id/session）。"""

    def __init__(self, session, zone_id=None, include_all=True):
        if include_all:
            self.service_endpoint = "https://p118-icloud.appspot.com"
            self.params = {"dsid": "123", "zoneid": "z"}
            self.zone_id = zone_id if zone_id is not None else {"zoneID": "z"}
        self.session = session


_MASTER_RECORD = {
    "recordName": "MASTER-1",
    "fields": {
        "itemType": {"value": "public.heic"},
        "resOriginalRes": {
            "value": {"size": 100, "downloadURL": "https://apple/fresh", "fileChecksum": "Q0hFQ0tTVU0="}
        },
        "resOriginalFileType": {"value": "public.jpeg"},
    },
}


def test_lookup_master_versions_zone_dedup_and_roles(tmp_path):
    """zone 去重：同一 zone_id 只发一次请求；返回与扫描同口径的备份版本。"""
    ensure_vendor_on_path()
    session = _FakeSession({"records": [_MASTER_RECORD]})
    photos = _FakeLib(session)
    photos.private_libraries = {"lib": _FakeLib(_FakeSession({}), zone_id={"zoneID": "z"})}
    photos.shared_libraries = {}
    versions = vg.lookup_master_versions(photos, "MASTER-1")
    assert [v.url for v in versions] == ["https://apple/fresh"]
    assert [v.role.value for v in versions] == ["original_image"]
    # photos 本体与 private lib 同 zone → 仅一次请求
    assert len(session.posts) == 1
    assert session.posts[0]["body"]["records"][0]["recordName"] == "MASTER-1"


def test_lookup_master_versions_missing_zone_structure_raises(tmp_path):
    """候选缺 zone 结构属性（vendor 漂移）→ 显式报错，绝不静默跳过所有 zone。"""
    ensure_vendor_on_path()
    photos = _FakeLib(_FakeSession({}), include_all=False)  # 缺 endpoint/params/zone_id
    with pytest.raises(AdapterError) as ei:
        vg.lookup_master_versions(photos, "MASTER-1")
    assert ei.value.code == "VENDOR_INCOMPATIBLE"
    assert "service_endpoint" in ei.value.message


def test_lookup_master_versions_empty_result(tmp_path):
    """全部 zone 查无记录 → []（调用方返回 None 走既有重试路径）。"""
    ensure_vendor_on_path()
    session = _FakeSession({"records": []})
    photos = _FakeLib(session)
    assert vg.lookup_master_versions(photos, "GONE-MASTER") == []
