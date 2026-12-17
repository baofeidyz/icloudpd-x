"""photo_size 设置域逻辑单元测试：规范化 / 校验 / settings 行解析。"""

from __future__ import annotations

from backend.app.domain.photo_size import (
    ALLOWED_PHOTO_SIZES,
    DEFAULT_PHOTO_SIZES,
    is_valid_photo_sizes,
    normalize_photo_sizes,
    photo_sizes_from_settings_row,
    resolve_photo_sizes,
)


def test_normalize_defaults_and_forced_original():
    # 缺省/空 → 默认（original+adjusted+alternative+live_photo）
    assert set(normalize_photo_sizes(None)) == set(DEFAULT_PHOTO_SIZES)
    assert set(normalize_photo_sizes([])) == set(DEFAULT_PHOTO_SIZES)
    # original 不可被排除
    assert "original" in normalize_photo_sizes(["adjusted"])
    assert "original" in normalize_photo_sizes(["bogus"])
    # 非法项丢弃，合法项保留；输出顺序与候选顺序一致
    assert normalize_photo_sizes(["alternative", "bogus", "adjusted", "thumb"]) == [
        "original",
        "adjusted",
        "alternative",
        "thumb",
    ]


def test_is_valid_photo_sizes_strict():
    # API 校验严格：非空候选值子集；空/含非法项/非数组 → False
    assert is_valid_photo_sizes(["original"]) is True
    assert is_valid_photo_sizes(["adjusted", "alternative"]) is True
    assert is_valid_photo_sizes(["medium", "thumb", "live_photo"]) is True
    assert is_valid_photo_sizes([]) is False
    assert is_valid_photo_sizes(["heic"]) is False
    assert is_valid_photo_sizes(["original", "bogus"]) is False
    assert is_valid_photo_sizes("original") is False


def test_photo_sizes_from_settings_row():
    # settings 表 JSON 字符串 → 生效集合；损坏 JSON → 默认
    assert photo_sizes_from_settings_row('["original","adjusted"]') == {"original", "adjusted"}
    assert photo_sizes_from_settings_row("not-json") == set(DEFAULT_PHOTO_SIZES)
    assert photo_sizes_from_settings_row(None) == set(DEFAULT_PHOTO_SIZES)


def test_resolve_never_raises():
    def _boom() -> object:
        raise RuntimeError("db down")

    assert set(resolve_photo_sizes(_boom)) == set(DEFAULT_PHOTO_SIZES)
    assert set(resolve_photo_sizes(lambda: ["adjusted"])) == {"original", "adjusted"}
    assert set(ALLOWED_PHOTO_SIZES) == {
        "original",
        "adjusted",
        "alternative",
        "medium",
        "thumb",
        "live_photo",
    }


def test_expand_config_maps_to_role_keys():
    from backend.app.domain.photo_size import expand_config

    # None 透传（静态基线语义）
    assert expand_config(None) is None
    # 默认配置展开：original/original_alt/adjusted/live_motion_original
    assert expand_config(frozenset(DEFAULT_PHOTO_SIZES)) == {
        "original",
        "original_alt",
        "adjusted",
        "live_motion_original",
    }
    # 预览级映射；非法项忽略；恒含 original
    assert expand_config(frozenset({"medium", "thumb"})) == {"original", "medium", "thumb"}
    assert expand_config(frozenset({"live_photo"})) == {"original", "live_motion_original"}


def test_container_photo_sizes_union_path(tmp_path):
    """URL 刷新并集口径回归：与单账号路径同一条回退链。

    - 完全无任何配置 → 默认配置展开（而非静态基线）——扫描路径无配置时按
      DEFAULT_PHOTO_SIZES 纳管（含 adjusted），并集路径若回 None（静态基线）
      会让这些版本永远刷新不到下载 URL；
    - legacy 全局键（photo_size）也参与并集（修复前只看 photo_size:<id> 行）。
    """
    from backend.app.domain.photo_size import (
        LEGACY_GLOBAL_KEY,
        PHOTO_SIZE_SETTING_PREFIX,
    )
    from backend.app.persistence.models import Setting
    from backend.app.service import ServiceContainer

    container = ServiceContainer(db_url=f"sqlite+pysqlite:///{tmp_path/'ps.db'}")
    default_expanded = {"original", "original_alt", "adjusted", "live_motion_original"}
    # 无任何配置行 → 默认配置展开
    assert container._photo_sizes_for(None) == default_expanded
    # 单账号配置行：并集 = 该账号配置
    with container.session_factory() as session, session.begin():
        session.add(Setting(key=f"{PHOTO_SIZE_SETTING_PREFIX}1", value='["original","adjusted"]'))
    assert container._photo_sizes_for(None) == {"original", "adjusted"}
    assert container._photo_sizes_for(1) == {"original", "adjusted"}
    # legacy 全局键参与并集
    with container.session_factory() as session, session.begin():
        session.add(Setting(key=LEGACY_GLOBAL_KEY, value='["thumb"]'))
    assert container._photo_sizes_for(None) == {"original", "adjusted", "thumb"}
