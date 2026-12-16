"""骨架冒烟测试：验证测试框架、依赖与包结构可用。"""


def test_dependencies_importable():
    import fastapi
    import sqlalchemy

    assert sqlalchemy.__version__.startswith("2.")
    assert fastapi.__version__


def test_app_package_importable():
    from backend.app import domain  # noqa: F401

    assert domain is not None
