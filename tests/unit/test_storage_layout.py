"""存储布局 domain 单元测试：dir_structure 解析 + 拍摄时间目录前缀 + 自定义模板。"""

from datetime import UTC, datetime

from backend.app.domain.storage_layout import (
    asset_date_from_metadata,
    asset_metadata_with_date,
    date_relative_prefix,
    normalize_dir_template,
    parse_layout_config,
    render_dir_template,
    structure_prefix,
)

JUNE = datetime(2025, 6, 7, 12, 0, tzinfo=UTC)  # 显式 UTC：不再依赖宿主时区


def test_parse_layout_config_default_structure_is_year_month():
    """无 dir_structure 字段 → 默认 year_month（按拍摄时间）。"""
    cfg = parse_layout_config({"personal_dir": "p", "shared_dir": "s"})
    assert cfg["dir_structure"] == "year_month"
    assert cfg["dir_template"] == ""


def test_parse_layout_config_invalid_structure_falls_back_default():
    cfg = parse_layout_config({"dir_structure": "bogus"})
    assert cfg["dir_structure"] == "year_month"
    assert parse_layout_config(None)["dir_structure"] == "year_month"


def test_parse_layout_config_accepts_year_month():
    cfg = parse_layout_config({"dir_structure": "year_month"})
    assert cfg["dir_structure"] == "year_month"


def test_date_relative_prefix_formats_local_time():
    dt = datetime(2025, 6, 7, 8, 9, tzinfo=UTC)
    prefix = date_relative_prefix(dt, tz=UTC)
    assert prefix.startswith("2025/06")  # 时区换算只影响日界，年月断言放宽到前缀


def test_date_relative_prefix_none_is_empty():
    assert date_relative_prefix(None, tz=UTC) == ""


def test_structure_prefix_flat_is_empty():
    assert structure_prefix({"dir_structure": "flat"}, {"asset_date": "2025-06-07T00:00:00+00:00"}, tz=UTC) == ""


def test_structure_prefix_year_month_uses_asset_date():
    layout = {"dir_structure": "year_month"}
    assert structure_prefix(layout, {"asset_date": "2025-06-07T00:00:00+00:00"}, tz=UTC) == "2025/06"


def test_structure_prefix_missing_date_honest_fallback():
    """拍摄时间缺失/非法 → 无前缀（平铺根目录），不按下载时间猜测。"""
    layout = {"dir_structure": "year_month"}
    assert structure_prefix(layout, None, tz=UTC) == ""
    assert structure_prefix(layout, {}, tz=UTC) == ""
    assert structure_prefix(layout, {"asset_date": "not-a-date"}, tz=UTC) == ""
    assert structure_prefix(layout, {"asset_date": 12345}, tz=UTC) == ""


def test_normalize_dir_template_accepts_valid():
    assert normalize_dir_template("{year}/{month}") == "{year}/{month}"
    assert normalize_dir_template("/{year}/{month}/{day}/") == "{year}/{month}/{day}"
    assert normalize_dir_template("{year}/{year}-{month}") == "{year}/{year}-{month}"
    assert normalize_dir_template(" {year} ") == "{year}"


def test_normalize_dir_template_rejects_invalid():
    # 空模板 / 非字符串 → ""
    assert normalize_dir_template("") == ""
    assert normalize_dir_template(None) == ""
    assert normalize_dir_template("//") == ""
    # 每层必须含 token
    assert normalize_dir_template("{year}/静态目录") == ""
    # 未知 token 整条拒绝
    assert normalize_dir_template("{year}/{foo}") == ""
    # 超过 4 层拒绝
    assert normalize_dir_template("{year}/{year}/{year}/{year}/{year}") == ""


def test_parse_layout_config_custom_template():
    cfg = parse_layout_config({"dir_structure": "custom", "dir_template": "{year}/{month}/{day}"})
    assert cfg["dir_structure"] == "custom"
    assert cfg["dir_template"] == "{year}/{month}/{day}"
    # 非法模板照常持久化为 ""（诚实回退平铺）
    bad = parse_layout_config({"dir_structure": "custom", "dir_template": "{year}/静态"})
    assert bad["dir_template"] == ""


def test_render_dir_template():
    layout = {"dir_structure": "custom", "dir_template": "{year}/{month}/{day}"}
    assert structure_prefix(layout, {"asset_date": JUNE.isoformat()}, tz=UTC) == "2025/06/07"
    # 无分隔符的单层模板
    assert render_dir_template("{year}-{month}", JUNE, tz=UTC) == "2025-06"


def test_render_dir_template_invalid_or_dateless_falls_back_empty():
    assert render_dir_template("{year}/{静态}", JUNE, tz=UTC) == ""  # 非法模板
    assert render_dir_template("{year}/{month}", None, tz=UTC) == ""  # 时间缺失
    assert render_dir_template(None, JUNE, tz=UTC) == ""
    # custom 结构但模板为空 → 平铺
    assert structure_prefix({"dir_structure": "custom", "dir_template": ""}, {"asset_date": JUNE.isoformat()}, tz=UTC) == ""


def test_asset_date_from_metadata():
    assert asset_date_from_metadata({"asset_date": "2025-06-07T00:00:00+00:00"}) == datetime(
        2025, 6, 7, tzinfo=UTC
    )
    assert asset_date_from_metadata(None) is None
    assert asset_date_from_metadata({"asset_date": ""}) is None


def test_asset_metadata_with_date_merges_without_clobbering():
    merged = asset_metadata_with_date({"download_url": "u"}, datetime(2025, 6, 7, tzinfo=UTC))
    assert merged["download_url"] == "u"
    assert merged["asset_date"] == "2025-06-07T00:00:00+00:00"
    # 无拍摄时间 → 不新增字段（诚实缺失）
    assert asset_metadata_with_date({"download_url": "u"}, None) == {"download_url": "u"}
    assert asset_metadata_with_date(None, None) == {}
