"""Shadow comparison against a scripted library: no network, no real media."""

from __future__ import annotations

import json

import pytest

from backend.app.adapters.fake.adapter import FakeAdapter, FakeAssetSpec, FakeResourceSpec
from backend.app.domain.dtos import AssetDTO
from backend.app.domain.enums import MediaType, ResourceRole
from backend.app.inventory import shadow
from backend.app.service import ServiceContainer


class MemoryStore:
    def __init__(self):
        self.data = {}

    def get(self, name):
        return self.data.get(name)

    def set(self, name, value):
        self.data[name] = value

    def delete(self, name):
        self.data.pop(name, None)


class Zone(FakeAdapter):
    """A library whose change stream is whatever the test queues."""

    def __init__(self, count):
        super().__init__(self.library(count), page_size=7)
        self._auth = "AUTHENTICATED"
        self.cursor_store = MemoryStore()
        self.set_scan_account = lambda account_id: None
        self._config_sizes = lambda: {"original", "adjusted"}
        self.token = "t0"
        self.pending, self.removed = [], set()

    @staticmethod
    def library(count):
        return [
            FakeAssetSpec(f"a{n}", resources=[FakeResourceSpec(f"m{n}:original_image:original", "v1")])
            for n in range(count)
        ]

    def zone_checkpoint(self, route):
        return {"zoneName": "PrimarySync"}, self.token

    def zone_changes(self, route, zone, token):
        assert token == self.token
        assets, removed, self.pending, self.removed = self.pending, self.removed, [], set()
        if assets or removed:
            self.token = f"t{len(self.token) + 1}{self.token}"
        return assets, removed, self.token, 1

    def queue(self, index, version):
        spec = self.assets[index]
        spec.resources.append(
            FakeResourceSpec(
                f"m{index}@a{index}:edited_image:adjusted",
                version,
                role=ResourceRole.EDITED_IMAGE,
                size=4,
            )
        )
        # The real adapter derives expected components the same way on both paths.
        expected = tuple(dict.fromkeys(r.role.value for r in spec.resources))
        self.pending.append(
            AssetDTO(
                spec.asset_id, MediaType.IMAGE, tuple(r.to_dto() for r in spec.resources),
                expected_resource_roles=expected,
            )
        )

    def delete(self, index):
        spec = self.assets.pop(index)
        self.removed.add(spec.asset_id)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUDPD_AUTO_DELTA", "*")
    photos = tmp_path / "photos"
    photos.mkdir()
    adapter = Zone(30)
    container = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path / 'shadow.db'}",
        adapter=adapter,
        storage_root_path=str(photos),
    )
    container.bootstrap_account()
    with container.session_factory() as s, s.begin():
        from backend.app.persistence.models import Setting

        s.add(Setting(key=f"edited_policy:{container.account_id}", value="update"))
    target = container.selected_scopes(container.account_id)[0]
    # Guard: a comparison must never schedule a download.
    monkeypatch.setattr(
        container.queue, "enqueue", lambda *a, **k: pytest.fail("the comparison started a backup")
    )
    return container, adapter, container.account_id, target


def test_quiet_library_with_edits_and_deletions_is_consistent(env):
    container, adapter, account_id, target = env

    def between(round_index):
        if round_index == 1:
            adapter.queue(3, "crop")
            adapter.queue(4, "crop")
            adapter.delete(5)

    report = shadow.compare_library(
        container, adapter, account_id, target, rounds=3, between_rounds=between
    )
    first, second, third = report["rounds"]
    assert (first["via_delta"], first["total"]) == (False, 0)  # the baseline is a full scan
    assert (second["via_delta"], second["moved"], second["total"]) == (True, True, 0)
    assert (third["via_delta"], third["moved"], third["total"]) == (True, False, 0)
    assert (second["assets_reference"], second["assets_projection"]) == (29, 29)
    assert report["verdict"] == shadow.CONSISTENT
    assert "a3" not in json.dumps(report) and "m3" not in json.dumps(report)


def test_a_change_the_stream_never_reported_is_a_difference(env):
    container, adapter, account_id, target = env

    def between(round_index):
        if round_index == 1:
            # The library moved, but the change stream said nothing (the failure this guards).
            adapter.assets[3].resources.append(
                FakeResourceSpec("m3@:edited_image:adjusted", "crop", role=ResourceRole.EDITED_IMAGE)
            )
            adapter.assets.pop(9)

    report = shadow.compare_library(
        container, adapter, account_id, target, rounds=2, between_rounds=between
    )
    second = report["rounds"][1]
    assert second["via_delta"] and second["conclusive"]
    assert second["differences"]["missing_resource"] == 1
    assert second["differences"]["extra_asset"] == 1
    assert second["differences"]["expected_components_mismatch"] == 1
    assert second["total"] == 3
    assert report["verdict"] == shadow.DIFFERENCES


def busy_library(adapter, monkeypatch):
    """Make an edit land after the reference has read the asset, on demand."""
    real = adapter.fetch_page
    state = {"on": False, "asset": 6}

    def fetch(route, cursor, page_size):
        page = real(route, cursor, page_size)
        if page.terminal and state["on"]:
            state["on"] = False
            adapter.queue(state["asset"], f"late-{state['asset']}")
        return page

    monkeypatch.setattr(adapter, "fetch_page", fetch)
    return state


def test_a_library_that_keeps_moving_is_not_judged_on_a_stale_reference(env, monkeypatch):
    container, adapter, account_id, target = env
    state = busy_library(adapter, monkeypatch)
    def between(index):  # the baseline round comes first
        state["asset"] = 5 + index  # a different asset each round
        if index < 3:
            state["on"] = True  # lands after the reference has read the asset
        else:
            adapter.queue(5 + index, "crop")  # lands first: both sides see it

    report = shadow.compare_library(
        container, adapter, account_id, target, rounds=4, between_rounds=between
    )
    busy_round, next_round, quiet_round = report["rounds"][1:]
    for row in (busy_round, next_round):
        # Newer than its reference: the difference is not evidence either way.
        assert row["moved"] and row["total"] and not row["conclusive"]
    assert quiet_round["moved"] and quiet_round["total"] == 0 and quiet_round["conclusive"]
    assert report["verdict"] == shadow.CONSISTENT


def test_a_library_that_never_stands_stays_inconclusive(env, monkeypatch):
    container, adapter, account_id, target = env
    state = busy_library(adapter, monkeypatch)

    def between(index):
        state["asset"] = 5 + index
        state["on"] = True

    report = shadow.compare_library(
        container, adapter, account_id, target, rounds=2, between_rounds=between
    )
    assert all(r["total"] and not r["conclusive"] for r in report["rounds"][1:])
    assert report["verdict"] == shadow.KEPT_CHANGING


def test_rebuilds_and_failed_scans_do_not_count_as_evidence(env, monkeypatch):
    container, adapter, account_id, target = env

    def broken(route, cursor, page_size):
        raise TimeoutError("zone unavailable")

    monkeypatch.setattr(adapter, "fetch_page", broken)
    report = shadow.compare_library(container, adapter, account_id, target, rounds=2)
    # The scanner records its own failure instead of raising, so each round is reported.
    assert all("error" in r for r in report["rounds"])
    assert report["verdict"] == shadow.NOTHING_RAN


def test_verdicts_distinguish_untested_from_consistent(env):
    container, adapter, account_id, target = env
    one = shadow.compare_library(container, adapter, account_id, target, rounds=1)
    assert one["verdict"] == shadow.NOT_TESTED  # only the baseline ran
    two = shadow.compare_library(container, adapter, account_id, target, rounds=2)
    assert two["verdict"] == shadow.NO_CHANGE  # deltas ran, but nothing happened


def test_compare_classifies_each_kind_of_difference():
    def view(*resources, expected=("original_image",)):
        return {"resources": frozenset(resources), "expected": expected}

    reference = {
        "kept": view(("m1:original_image:original", "v1", "original_image")),
        "gone": view(("m2:original_image:original", "v1", "original_image")),
        "stale": view(("m3@:edited_image:adjusted", "v2", "edited_image")),
        "other-master": view(("m4:original_image:original", "v1", "original_image")),
        "component": view(("m5:original_image:original", "v1", "original_image"), ("m5:live_motion:original", "v1", "live_motion")),
        "extra": view(("m6:original_image:original", "v1", "original_image")),
    }
    projection = {
        "kept": view(("m1:original_image:original", "v1", "original_image")),
        "stale": view(("m3@:edited_image:adjusted", "v1", "edited_image")),
        "other-master": view(("m9:original_image:original", "v1", "original_image")),
        "component": view(("m5:original_image:original", "v1", "original_image")),
        "extra": view(("m6:original_image:original", "v1", "original_image"), ("m6:thumb:thumb", "t", "thumb_image")),
        "new": view(("m7:original_image:original", "v1", "original_image")),
    }
    report = shadow.compare(reference, projection)
    assert report["differences"] == {
        "missing_asset": 1,
        "extra_asset": 1,
        "missing_resource": 1,
        "extra_resource": 1,
        "version_mismatch": 1,
        "master_mismatch": 1,
        "expected_components_mismatch": 0,
    }
    assert report["samples"]["missing_asset"] and "gone" not in json.dumps(report)


def test_session_copy_leaves_the_password_behind(tmp_path):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "shadow_compare", Path(__file__).resolve().parents[2] / "scripts" / "shadow_compare.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source, target = tmp_path / "dev", tmp_path / "copy"
    source.mkdir()
    target.mkdir()
    for name in ("someone@example.session", "someone@example", "icloud-account", "secrets.json",
                 "master.key", "apple-id-password", "backend.log"):
        (source / name).write_text("x")
    (source / "scan-cursors").mkdir()
    (source / "scan-cursors" / "secrets.json").write_text("x")

    assert module.isolated_config(source, target) == 3
    assert sorted(p.name for p in target.iterdir()) == [
        "icloud-account",
        "someone@example",
        "someone@example.session",
    ]
