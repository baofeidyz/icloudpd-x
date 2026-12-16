"""适配器选择语义：ADAPTER=real|fake（env 优先，其次 CONFIG_DIR/adapter 文件）。

未显式选择时自动探测：真实适配器栈可导入 → real；不可用 → UnavailableAdapter
（绝不静默回退 fake）。显式 ADAPTER=fake 才使用模拟演示库。
"""

from __future__ import annotations

import pytest

from backend.app.adapters.base import AdapterError
from backend.app.adapters.fake.adapter import FakeAdapter
from backend.app.adapters.icloud import real as real_mod
from backend.app.adapters.icloud.real import RealICloudAdapter
from backend.app.service import ServiceContainer, UnavailableAdapter, build_default_adapter


def test_default_auto_selects_real_when_available(monkeypatch, tmp_path):
    """依赖栈可用（vendored pyicloud_ipd 在仓库内）→ 默认即真实适配器。"""
    monkeypatch.delenv("ADAPTER", raising=False)
    adapter = build_default_adapter(str(tmp_path))
    assert isinstance(adapter, RealICloudAdapter)
    assert adapter.config_dir == tmp_path


def test_default_unavailable_never_falls_back_to_fake(monkeypatch, tmp_path):
    """依赖缺失 → UnavailableAdapter（显式报错），绝不静默给假登录。"""
    monkeypatch.delenv("ADAPTER", raising=False)
    monkeypatch.setattr(real_mod, "real_adapter_available", lambda: (False, "import boom"))
    adapter = build_default_adapter(str(tmp_path))
    assert isinstance(adapter, UnavailableAdapter)
    assert not isinstance(adapter, FakeAdapter)
    assert adapter.unavailable_reason == "import boom"
    assert adapter.auth_state() == "UNAVAILABLE"
    with pytest.raises(AdapterError) as exc_info:
        adapter.begin_login("u@example.com")
    assert exc_info.value.code == "ADAPTER_UNAVAILABLE"


def test_env_real_builds_real_adapter(monkeypatch, tmp_path):
    monkeypatch.setenv("ADAPTER", "real")
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "cfg"))
    adapter = build_default_adapter(str(tmp_path / "cfg"))
    assert isinstance(adapter, RealICloudAdapter)
    assert adapter.config_dir == tmp_path / "cfg"
    # 真实适配器目录自动创建（cookie/session 存放点）
    assert (tmp_path / "cfg").is_dir()


def test_explicit_real_but_unavailable_rejects_loudly(monkeypatch, tmp_path):
    """显式 ADAPTER=real 且依赖缺失 → UnavailableAdapter，不回退 fake。"""
    monkeypatch.setenv("ADAPTER", "real")
    monkeypatch.setattr(real_mod, "real_adapter_available", lambda: (False, "no srp"))
    adapter = build_default_adapter(str(tmp_path))
    assert isinstance(adapter, UnavailableAdapter)
    with pytest.raises(AdapterError) as exc_info:
        adapter.submit_mfa("123456")
    assert exc_info.value.code == "ADAPTER_UNAVAILABLE"


def test_config_file_selects_real(monkeypatch, tmp_path):
    monkeypatch.delenv("ADAPTER", raising=False)
    (tmp_path / "adapter").write_text("real\n")
    assert isinstance(build_default_adapter(str(tmp_path)), RealICloudAdapter)


def test_env_overrides_config_file(monkeypatch, tmp_path):
    monkeypatch.setenv("ADAPTER", "fake")
    (tmp_path / "adapter").write_text("real")
    assert build_default_adapter(str(tmp_path)) is None
    monkeypatch.setenv("ADAPTER", "real")
    (tmp_path / "adapter").write_text("fake")
    assert isinstance(build_default_adapter(str(tmp_path)), RealICloudAdapter)


def test_unknown_value_warns_and_auto_detects(monkeypatch, tmp_path):
    """未知 ADAPTER 值：告警后按自动探测处理（可用 → real）。"""
    monkeypatch.setenv("ADAPTER", "nonsense")
    assert isinstance(build_default_adapter(str(tmp_path)), RealICloudAdapter)
    # 探测不可用 → UnavailableAdapter（不回退 fake）
    monkeypatch.setattr(real_mod, "real_adapter_available", lambda: (False, "x"))
    assert isinstance(build_default_adapter(str(tmp_path)), UnavailableAdapter)


def test_fake_selection_returns_none_not_instance(monkeypatch, tmp_path):
    """fake 选择返回 None（由 ServiceContainer 兜底构造默认 Fake 库）。"""
    monkeypatch.setenv("ADAPTER", "fake")
    assert build_default_adapter(str(tmp_path)) is None
    from backend.app.service import _default_fake_adapter

    assert isinstance(_default_fake_adapter(), FakeAdapter)


def test_real_adapter_available_probe_positive():
    """开发环境（仓库内 vendor + 已装依赖）应探测为可用。"""
    available, detail = real_mod.real_adapter_available()
    assert available is True, detail


def test_password_provider_zero_arg(tmp_path):
    """vendored pyicloud_ipd 约定 password_provider() 零参回调（base.py:313）。"""
    adapter = RealICloudAdapter(config_dir=str(tmp_path / "config"))
    assert adapter._password_provider() is None
    adapter.store_password("apple-id-password-value")
    assert adapter._password_provider() == "apple-id-password-value"

def test_container_reports_adapter_kind(tmp_path):
    """容器向 API 披露适配器种类：real/fake/unavailable。"""
    unavailable = UnavailableAdapter("dep missing")
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'c.db'}",
        adapter=unavailable,
        storage_root_path=str(tmp_path / "photos"),
    )
    assert container.adapter_kind == "unavailable"

    fake_container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'c2.db'}",
        storage_root_path=str(tmp_path / "photos"),
    )
    assert fake_container.adapter_kind == "fake"

    real_container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path/'c3.db'}",
        adapter=RealICloudAdapter(config_dir=str(tmp_path / "config")),
        storage_root_path=str(tmp_path / "photos"),
    )
    assert real_container.adapter_kind == "real"


def test_unavailable_adapter_rejects_all_ops(tmp_path):
    adapter = UnavailableAdapter("stack broken")
    for call in (
        lambda: adapter.ensure_authenticated(),
        lambda: adapter.fetch_page("lib", None, 10),
        lambda: adapter.build_download("k", "v"),
        lambda: adapter.list_library_scopes(),
        lambda: adapter.stream_download(object(), lambda chunk: None),
    ):
        with pytest.raises(AdapterError) as exc_info:
            call()
        assert exc_info.value.code == "ADAPTER_UNAVAILABLE"
        assert "stack broken" in exc_info.value.message
