"""Cloud cleanup: only temporary files, an isolated DB and simulated remote writes."""

import hashlib
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.adapters.base import AdapterError
from backend.app.api.app import create_app
from backend.app.persistence.models import (
    CloudAsset,
    CloudResource,
    Library,
    LocalFile,
    ScanAsset,
    ScanAssetResource,
    ScanRun,
    SyncTask,
)
from backend.app.service import ServiceContainer

URL = "/api/v1/cleanup"
PARAMS = {"account_id": 1, "locale": "zh-Hans"}
BODY = dict(PARAMS, asset_id=1, resource_id=1, scan_id=2, confirmation="我已备份确认删除")


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    service = ServiceContainer(
        db_url=f"sqlite+pysqlite:///{tmp_path / 'db'}", storage_root_path=str(tmp_path)
    )
    service.bootstrap_account()
    writes = []

    def move(route, external_id, resources, *, account_key, before_write):
        before_write()
        writes.append((route, external_id, resources, account_key))

    monkeypatch.setattr(service.adapter, "move_to_recently_deleted", move, raising=False)
    with service.session_factory() as db, db.begin():
        library = db.scalar(select(Library))
        asset = CloudAsset(
            library_id=library.id,
            external_asset_id="live",
            expected_roles_json='["original_image", "live_motion"]',
        )
        db.add(asset)
        db.flush()
        for run_id in (1, 2, 3):
            db.add(
                ScanRun(
                    id=run_id,
                    library_id=library.id,
                    policy_version="p",
                    state="SCANNING" if run_id == 3 else "COMPLETE",
                    coverage_state="COMPLETE_OBSERVED" if run_id < 3 else None,
                )
            )
            db.flush()
            db.add(ScanAsset(scan_id=run_id, asset_id=asset.id))
        for rid, (name, role, data) in enumerate(
            [
                ("a.heic", "original_image", b"pic"),
                ("b.mov", "live_motion", b"movie"),
            ],
            1,
        ):
            db.add(
                CloudResource(
                    id=rid,
                    library_id=library.id,
                    external_resource_key=name,
                    version_key="v1",
                    role=role,
                    expected_size=len(data),
                    original_filename=name,
                )
            )
            db.flush()
            for run_id in (1, 2, 3):
                db.add(ScanAssetResource(scan_id=run_id, asset_id=asset.id, resource_id=rid))
            (tmp_path / name).write_bytes(data)
            db.add(
                LocalFile(
                    resource_id=rid,
                    storage_root_id=1,
                    relative_path=name,
                    size_bytes=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                    verify_level="TRANSFER_VERIFIED",
                    verified_at=datetime.now(UTC),
                )
            )
    app = create_app(service, config_dir=str(tmp_path / "config"))
    with TestClient(app) as client:
        assert client.get(URL, params=PARAMS).status_code == 401
        assert client.post(URL, json=BODY).status_code == 401
        response = client.post("/api/v1/auth/setup", json={"password": "correct horse"})
        assert client.post(URL, json=BODY).status_code == 403
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        yield client, service, writes


def test_inventory_and_confirmation(setup):
    client, service, writes = setup
    result = client.get(URL, params=dict(PARAMS, page_size=1)).json()
    assert result["total"] == 2
    assert result["phrase"] == BODY["confirmation"]
    (item,) = result["items"]
    assert item["filename"] == "b.mov" and item["scan_id"] == 2 and item["can_delete"]
    assert len(item["components"]) == 2
    assert client.get(URL, params=dict(PARAMS, order="asc")).json()["items"][0]["size_bytes"] == 3
    assert client.get(URL, params=dict(PARAMS, min_bytes=4)).json()["total"] == 1
    assert client.get(URL, params=dict(PARAMS, q=".HEIC")).json()["total"] == 1
    assert client.get(URL, params=dict(PARAMS, q="%")).json()["total"] == 0
    assert client.get(URL, params=dict(PARAMS, account_id=77)).status_code == 404
    for change in [
        {"confirmation": ""},
        {"confirmation": BODY["confirmation"] + " "},
        {"scan_id": 1},
        {"scan_id": 3},
        {"account_id": 88},
        {"resource_id": 77},
        {"asset_id": 77},
        {"locale": "xx"},
        {"force": True},
        {"asset_id": True},
    ]:
        assert 400 <= client.post(URL, json={**BODY, **change}).status_code < 500
    phrases = set()
    for locale in ("zh-Hant", "ja", "ko", "en"):
        phrase = client.get(URL, params=dict(PARAMS, locale=locale)).json()["phrase"]
        phrases.add(phrase)
        assert client.post(URL, json=dict(BODY, locale=locale)).status_code == 400
    assert len(phrases) == 4 and not writes
    other = service.add_account("other")
    assert client.get(URL, params=dict(PARAMS, account_id=other)).json()["total"] == 0
    assert client.post(URL, json=dict(BODY, account_id=other)).status_code == 409
    assert not writes


@pytest.mark.parametrize("shared", [True, False])
def test_soft_delete_once_and_keep_backup(setup, tmp_path, shared):
    client, service, writes = setup
    if shared:
        with service.session_factory() as db, db.begin():
            library = db.get(Library, 1)
            library.scope = "shared_library"
            library.external_library_id = "shared-lib:zone"
        service.set_scope_config(1, {"personal_mode": "none", "shared_libraries": ["zone"]})
    phrase = client.get(URL, params=dict(PARAMS, locale="en")).json()["phrase"]
    response = client.post(URL, json=dict(BODY, locale="en", confirmation=phrase))
    assert response.json() == {"status": "moved"}
    assert client.get(URL, params=PARAMS).json()["total"] == 0
    assert client.post(URL, json=dict(BODY, resource_id=2)).status_code == 409
    assert (tmp_path / "a.heic").read_bytes() == b"pic"
    assert (tmp_path / "b.mov").read_bytes() == b"movie"
    assert writes == [
        (
            "shared-lib:zone" if shared else "library",
            "live",
            {
                "a.heic": (3, hashlib.sha256(b"pic").hexdigest()),
                "b.mov": (5, hashlib.sha256(b"movie").hexdigest()),
            },
            "local",
        )
    ]


@pytest.mark.parametrize(
    "issue", ["missing", "size", "weak", "corrupt", "task", "roles", "optional"]
)
def test_incomplete_sibling_blocks_entire_asset(setup, issue):
    client, service, writes = setup
    with service.session_factory() as db, db.begin():
        local = db.get(LocalFile, 2)
        if issue == "missing":
            local.state = "MISSING"
        elif issue == "size":
            local.size_bytes = 1
        elif issue == "weak":
            local.verify_level = "SIZE_MATCH"
        elif issue == "corrupt":
            local.verify_level = "CORRUPT"
        elif issue == "task":
            db.add(SyncTask(resource_id=2, state="FAILED"))
        elif issue == "roles":
            db.delete(db.get(ScanAssetResource, (2, 1, 2)))
        elif issue == "optional":
            db.get(ScanAssetResource, (2, 1, 2)).required = False
            db.delete(local)
    (item,) = client.get(URL, params=dict(PARAMS, q=".heic")).json()["items"]
    assert not item["backed_up"] and not item["can_delete"]
    assert client.post(URL, json=BODY).json()["error"]["code"] == "BACKUP_REQUIRED"
    assert not writes


def test_local_disk_recheck(setup, tmp_path):
    client, service, writes = setup
    file = tmp_path / "b.mov"
    file.write_bytes(b"other")
    assert client.post(URL, json=BODY).status_code == 409
    file.unlink()
    assert client.post(URL, json=BODY).status_code == 409
    (tmp_path / "target").write_bytes(b"movie")
    file.symlink_to(tmp_path / "target")
    assert client.post(URL, json=BODY).status_code == 409
    assert not writes


@pytest.mark.parametrize("issue", ["file", "scan", "timeout"])
def test_recheck_after_remote_verification(setup, tmp_path, issue):
    client, service, writes = setup

    def move(*args, before_write, **kwargs):
        if issue == "file":
            (tmp_path / "b.mov").unlink()
        elif issue == "scan":
            with service.session_factory() as db, db.begin():
                scan = db.get(ScanRun, 3)
                scan.state, scan.coverage_state = "COMPLETE", "COMPLETE_OBSERVED"
        before_write()
        writes.append(args)
        raise AdapterError("CLEANUP_UNCERTAIN", "timeout")

    service.adapter.move_to_recently_deleted = move
    code = client.post(URL, json=BODY).json()["error"]["code"]
    if issue == "timeout":
        assert code == "CLEANUP_UNCERTAIN"
        assert client.post(URL, json=BODY).status_code == 409
        assert len(writes) == 1
    else:
        assert code == ("BACKUP_REQUIRED" if issue == "file" else "STALE_SNAPSHOT")
        assert not writes
    assert not service.scan_in_progress()


def test_media_preview(setup, monkeypatch, tmp_path):
    from io import BytesIO
    from types import SimpleNamespace

    client, service, writes = setup
    path = URL + "/preview"
    params = dict(account_id=1, scan_id=2, asset_id=1, resource_id=2)

    def get(value, **changes):
        return client.get(path, params=params | changes, headers={"Range": value})

    result = get("bytes=1-3")
    assert result.status_code == 206 and result.content == b"ovi"
    assert result.headers["content-range"] == "bytes 1-3/5"
    assert result.headers["content-type"] == "video/quicktime"
    assert get("bytes=-2").content == b"ie"
    assert get("bytes=5-").status_code == 416
    assert get("bytes=0-", scan_id=1).status_code == 404
    assert get("bytes=0-", account_id=2).status_code == 404
    assert get("bytes=0-", resource_id=1).content == b"pic"
    def rendition(route, asset, key, video, *, thumbnail=False):
        assert (asset, key, video) == ("live", "b.mov", True)
        def fetch(start, end):
            assert (start, end) == (1, 2)
            data = BytesIO(b"bc")
            return SimpleNamespace(status_code=206, headers={"Content-Range": "bytes 1-2/3"},
                                   raw=data, close=data.close)
        return 3, "image/jpeg" if thumbnail else "video/mp4", fetch

    monkeypatch.setattr(service.adapter, "preview_version", rendition, raising=False)
    assert get("bytes=1-", variant="thumbnail").headers["content-type"] == "image/jpeg"
    preview = get("bytes=1-", variant="rendition")
    assert preview.content == b"bc" and preview.headers["content-type"] == "video/mp4"
    assert preview.headers["content-range"] == "bytes 1-2/3"
    (tmp_path / "b.mov").unlink()
    raw = BytesIO(b"vie")

    def remote(key, version, start, end):
        assert (key, version, start, end) == ("b.mov", "v1", 2, 4)
        return SimpleNamespace(status_code=206, headers={"Content-Range": "bytes 2-4/5"},
                               raw=raw, close=raw.close)

    monkeypatch.setattr(service.adapter, "open_preview", remote, raising=False)
    assert get("bytes=2-", variant="original").content == b"vie"
    assert raw.closed and not writes
    client.cookies.clear()
    assert get("bytes=0-").status_code == 401


def test_cloud_preview_refresh_preserves_range():
    from unittest.mock import Mock

    from backend.app.adapters.icloud.real import RealICloudAdapter

    adapter = Mock()
    adapter.build_download.return_value.download_url = "expired"
    adapter.refresh_download_url.return_value = "fresh"
    get = adapter._require_service.return_value.session.get
    gone, partial = Mock(status_code=410), Mock(status_code=206)
    get.side_effect = [gone, partial]
    assert RealICloudAdapter.open_preview(adapter, "movie", "v1", 5, 9) is partial
    gone.close.assert_called_once()
    adapter.refresh_download_url.assert_called_once_with("movie", "v1")
    assert get.call_args.args == ("fresh",)
    assert get.call_args.kwargs["headers"]["Range"] == "bytes=5-9"


async def test_interrupted_preview_releases_the_cloud_stream():
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import Mock

    from backend.app.api.preview import MediaStream

    source = SimpleNamespace(close=Mock())
    stream = MediaStream(source, BytesIO(b"vie"), 3, status_code=206, media_type="video/quicktime")

    async def receive():
        return {"type": "http.disconnect"}

    async def send(_message):
        pass

    # Starlette cancels the response task instead of raising, so only the cleanup is observable.
    await stream({"type": "http", "method": "GET", "headers": []}, receive, send)
    source.close.assert_called_once()


def test_camera_is_admin_and_snapshot_scoped(setup, monkeypatch):
    client, service, writes = setup
    path = URL + "/camera"
    params = dict(account_id=1, scan_id=2, asset_id=1, resource_id=2)
    monkeypatch.setattr(service.adapter, "cleanup_camera", lambda *args: "Camera", raising=False)
    result = client.get(path, params=params)
    assert result.json() == {"camera": "Camera"}
    assert "no-store" in result.headers["cache-control"]
    assert client.get(path, params=dict(params, scan_id=1)).status_code == 404
    client.cookies.clear()
    assert client.get(path, params=params).status_code == 401
    assert not writes


@pytest.mark.parametrize(("locale", "phrase"), [
    ("zh-Hans", "我已备份确认删除"),
    ("zh-Hant", "我已備份確認刪除"),
    ("en", "I have backed up and confirm deletion"),
    ("ja", "バックアップ済みであることを確認し、削除します"),
    ("ko", "백업을 완료했으며 삭제를 확인합니다"),
])
def test_backup_confirmation_by_locale(setup, locale, phrase):
    client, _, writes = setup
    assert client.get(URL, params=dict(PARAMS, locale=locale)).json()["phrase"] == phrase
    assert client.post(URL, json=dict(BODY, confirmation="我已完成确认删除")).status_code == 400
    assert client.post(URL, json=dict(BODY, locale=locale, confirmation=phrase)).status_code == 200
    assert len(writes) == 1


def test_batch_members_rechecked_independently(setup, tmp_path):
    client, service, writes = setup
    with service.session_factory() as db, db.begin():
        for i in (3, 4):
            name = f"picture-{i}.jpg"
            db.add(CloudAsset(id=i, library_id=1, external_asset_id=name,
                              expected_roles_json='["original_image"]'))
            db.add(CloudResource(id=i, library_id=1, external_resource_key=name,
                                 version_key="v1", role="original_image",
                                 expected_size=3, original_filename=name))
            db.flush()
            db.add(ScanAsset(scan_id=2, asset_id=i))
            db.flush()
            db.add(ScanAssetResource(scan_id=2, asset_id=i, resource_id=i))
            (tmp_path / name).write_bytes(b"pic")
            db.add(LocalFile(resource_id=i, storage_root_id=1, relative_path=name,
                             size_bytes=3, sha256=hashlib.sha256(b"pic").hexdigest(),
                             verify_level="TRANSFER_VERIFIED", verified_at=datetime.now(UTC)))
    assert all(item["can_delete"] for item in client.get(URL, params=PARAMS).json()["items"])
    assert client.post(URL, json=BODY).status_code == 200
    assert client.post(URL, json=dict(BODY, resource_id=2)).status_code == 409
    assert client.post(URL, json=dict(BODY, asset_id=3, resource_id=3)).status_code == 200
    (tmp_path / "picture-4.jpg").write_bytes(b"bad")
    assert client.post(URL, json=dict(BODY, asset_id=4, resource_id=4)).status_code == 409
    assert [write[1] for write in writes] == ["live", "picture-3.jpg"]


def test_shutdown_during_cloud_comparison_blocks_write(setup):
    from backend.app.lifecycle import stopping

    client, service, writes = setup

    def move(*args, before_write, **kwargs):
        stopping.set()
        before_write()
        writes.append(args)

    service.adapter.move_to_recently_deleted = move
    try:
        assert client.post(URL, json=BODY).status_code == 409
        assert client.post(URL, json=BODY).status_code == 503
        assert not writes
    finally:
        stopping.clear()
