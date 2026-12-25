"""No credentials or network. Exercise the real vendor photo parser with mock HTTP."""

import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.app.adapters.base import AdapterError
from backend.app.adapters.icloud.real import RealICloudAdapter
from backend.app.domain.enums import AuthState


def digest(data):
    return hashlib.sha256(data).hexdigest()


def media(prefix):
    return {
        prefix + "FileType": {"value": "public.heic"},
        prefix + "Res": {
            "value": {
                "size": 3,
                "downloadURL": "https://media.invalid/" + prefix,
                "fileChecksum": "YWJj",
            }
        },
    }


@pytest.fixture
def cloud(tmp_path):
    adapter = RealICloudAdapter(str(tmp_path))
    session = MagicMock()
    lib = SimpleNamespace(
        service_endpoint="https://example.invalid/private",
        session=session,
        zone_id={"zoneName": "PrimarySync"},
        params={},
        shared_libraries={},
    )
    lib.private_libraries = {"PrimarySync": lib}
    adapter._service = SimpleNamespace(
        apple_id="Apple",
        domain="cn",
        session=session,
        photos=lib,
        requires_2fa=False,
    )
    adapter._state = AuthState.AUTHENTICATED.value
    asset = {
        "recordType": "CPLAsset",
        "recordName": "a",
        "recordChangeTag": "a1",
        "fields": {"masterRef": {"value": {"recordName": "m"}}},
    }
    master = {
        "recordType": "CPLMaster",
        "recordName": "m",
        "recordChangeTag": "m1",
        "fields": {"itemType": {"value": "public.heic"}, **media("resOriginal")},
    }
    write = {"recordType": "CPLAsset", "recordName": "a", "fields": {"isDeleted": {"value": 1}}}
    writes = []

    def post(url, *, data, headers, timeout, allow_redirects):
        assert not allow_redirects and timeout > 0
        if "/records/modify?" in url:
            writes.append(json.loads(data))
            records = [write]
        else:
            assert "/records/lookup?" in url
            records = deepcopy([master, asset])
        return SimpleNamespace(status_code=200, json=lambda: {"records": records})

    session.post.side_effect = post
    response = session.get.return_value.__enter__.return_value
    response.status_code = 200
    response.iter_content.return_value = [b"a", b"bc"]
    args = dict(
        library_id="library",
        asset_id="a",
        resources={"m:original_image:original": (3, digest(b"abc"))},
        account_key=digest(b"apple:cn")[:16],
        before_write=MagicMock(),
    )
    return SimpleNamespace(
        adapter=adapter,
        run=lambda: adapter.move_to_recently_deleted(**args),
        args=args,
        writes=writes,
        asset=asset,
        master=master,
        response=response,
        write=write,
        lib=lib,
        session=session,
    )


@pytest.mark.parametrize("zone", ["primary", "private", "shared"])
def test_single_conditional_update_with_live_photo(cloud, zone):
    zone_id = cloud.lib.zone_id
    if zone != "primary":
        zone_id = {"zoneName": "SharedSync-123", "ownerRecordName": "owner"}
        libraries = getattr(cloud.lib, zone + "_libraries")
        libraries["SharedSync-123"] = SimpleNamespace(**{**vars(cloud.lib), "zone_id": zone_id})
        cloud.args["library_id"] = "shared-lib:SharedSync-123"
    cloud.master["fields"].update(media("resOriginalVidCompl"))
    cloud.args["resources"]["m:live_motion:original"] = (3, digest(b"abc"))
    cloud.run()
    cloud.args["before_write"].assert_called_once_with()
    assert cloud.session.get.call_count == 2
    assert cloud.writes == [
        {
            "zoneID": zone_id,
            "atomic": True,
            "desiredKeys": ["isDeleted"],
            "operations": [
                {
                    "operationType": "update",
                    "record": {
                        **cloud.write,
                        "recordChangeTag": "a1",
                    },
                }
            ],
        }
    ]


@pytest.mark.parametrize(
    "case",
    [
        "account",
        "zone",
        "missing_motion",
        "missing_alt",
        "missing_edit",
        "tag",
        "master",
        "deleted",
        "same_size",
        "short",
        "changed_asset",
        "changed_master",
        "local_changed",
    ],
)
def test_refuses_unsafe_cleanup(cloud, case):
    if case == "account":
        cloud.args["account_key"] = "another"
    elif case == "zone":
        cloud.args["library_id"] = "shared-lib:missing"
    elif case == "missing_motion":
        cloud.master["fields"].update(media("resOriginalVidCompl"))
    elif case == "missing_alt":
        cloud.master["fields"].update(media("resOriginalAlt"))
    elif case == "missing_edit":
        cloud.asset["fields"].update(media("resJPEGFull"))
    elif case == "tag":
        del cloud.asset["recordChangeTag"]
    elif case == "master":
        cloud.asset["fields"]["masterRef"]["value"]["recordName"] = "other"
    elif case == "deleted":
        cloud.asset["fields"]["isDeleted"] = {"value": 1}
    elif case == "same_size":
        cloud.response.iter_content.return_value = [b"xyz"]
    elif case == "short":
        cloud.response.iter_content.return_value = [b"a"]
    elif case.startswith("changed_"):

        def change(**kwargs):
            getattr(cloud, case.split("_")[1])["recordChangeTag"] = "new"
            return [b"abc"]

        cloud.response.iter_content.side_effect = change
    elif case == "local_changed":
        cloud.args["before_write"].side_effect = AdapterError("LOCAL", "changed")
    with pytest.raises(AdapterError) as exc:
        cloud.run()
    assert exc.value.code == ("LOCAL" if case == "local_changed" else "CLEANUP_REJECTED")
    assert not cloud.writes


def test_ambiguous_cloud_reply_never_retries(cloud):
    cloud.write["serverErrorCode"] = "TRY_AGAIN_LATER"
    with pytest.raises(AdapterError) as exc:
        cloud.run()
    assert exc.value.code == "CLEANUP_UNCERTAIN"
    assert len(cloud.writes) == 1


@pytest.mark.parametrize("video,prefix,mime", [
    (True, "resVidMed", "video/mp4"),
    (True, "resVidSmall", "video/mp4"),
    (False, "resJPEGMed", "image/jpeg"),
    (False, "resJPEGLarge", "image/jpeg"),
    (False, "resJPEGThumb", "image/jpeg"),
])
def test_preview_rendition(cloud, video, prefix, mime):
    cloud.master["fields"].update(media(prefix))
    if prefix.endswith("Med"):
        cloud.asset["fields"].update(media("resVidSmall" if video else "resJPEGThumb"))
    size, kind, fetch = cloud.adapter.preview_version("library", "a", "m:original_image:original", video)
    assert (size, kind) == (3, mime)
    fetch(1, 2)
    assert cloud.session.get.call_args.args == ("https://media.invalid/" + prefix,)
    assert cloud.session.get.call_args.kwargs["headers"]["Range"] == "bytes=1-2"
    assert not cloud.writes


@pytest.mark.parametrize("key,video,prefix,record", [
    ("m:original_image:original", False, "resJPEGMed", "master"),
    ("m@a:edited_image:adjusted", False, "resJPEGMed", "asset"),
    ("m:original_video:original", True, "resVidMed", "master"),
    ("m@a:edited_video:adjusted", True, "resVidMed", "asset"),
    ("m:live_motion:live_motion_original", True, "resVidMed", "master"),
])
def test_preview_rendition_shows_the_version_in_the_row(cloud, key, video, prefix, record):
    # An edited asset and its master each carry a rendition: the adjustment and the original.
    for name in ("master", "asset"):
        getattr(cloud, name)["fields"].update(media(prefix))
        getattr(cloud, name)["fields"][prefix + "Res"]["value"]["downloadURL"] = "https://media.invalid/" + name
    assert rendition_url(cloud, key, video) == "https://media.invalid/" + record
    assert not cloud.writes


def rendition_url(cloud, key, video=False):
    cloud.adapter.preview_version("library", "a", key, video)[2](0, 0)
    return cloud.session.get.call_args.args[0]


def test_preview_rendition_keeps_an_edited_thumbnail_before_the_original(cloud):
    cloud.master["fields"].update(media("resJPEGMed"))
    cloud.asset["fields"].update(media("resJPEGThumb"))
    key = "m@a:edited_image:adjusted"
    assert rendition_url(cloud, key) == "https://media.invalid/resJPEGThumb"
    cloud.asset["fields"].pop("resJPEGThumbRes")
    assert rendition_url(cloud, key) == "https://media.invalid/resJPEGMed"
    assert not cloud.writes


def test_preview_rendition_skips_unusable_fields(cloud):
    cloud.master["fields"].update(media("resJPEGMed"))
    cloud.master["fields"]["resJPEGMedRes"]["value"]["size"] = 0
    cloud.asset["fields"].update(media("resJPEGLarge"))
    assert rendition_url(cloud, "m:original_image:original") == "https://media.invalid/resJPEGLarge"


def test_legacy_edit_preview_uses_asset_and_snapshot_checksum(cloud):
    from backend.app.api.common import ApiError
    from backend.app.api.preview import media_response

    cloud.asset["fields"].update(media("resJPEGFull"))
    cloud.asset["fields"]["resJPEGFullFileType"]["value"] = "public.jpeg"
    cloud.lib.private_libraries = {"SharedSync-first": object(), "PrimarySync": cloud.lib}
    resource = SimpleNamespace(
        original_filename="old.heic",
        external_resource_key="m:edited_image:adjusted",
        expected_size=3,
        checksum_algorithm="fileChecksum(hex-of-base64)",
        checksum_value=b"abc".hex(),
    )
    remote = cloud.session.get.return_value
    remote.status_code = 206
    remote.headers = {"Content-Range": "bytes 1-2/3"}

    def preview():
        return media_response(
            "bytes=1-2", cloud.adapter, resource, None, "primary-library", "a", variant="original"
        )

    response = preview()
    assert response.status_code == 206
    assert response.headers["content-type"] == "image/jpeg"
    assert cloud.session.get.call_args.args[0] == "https://media.invalid/resJPEGFull"
    assert cloud.session.get.call_args.kwargs["headers"]["Range"] == "bytes=1-2"
    for field, value in (("size", 4), ("fileChecksum", "ZGVm"), ("downloadURL", "http://bad")):
        data = cloud.asset["fields"]["resJPEGFullRes"]["value"]
        old = data[field]
        data[field] = value
        with pytest.raises(ApiError):
            preview()
        data[field] = old
    cloud.asset["fields"]["masterRef"]["value"]["recordName"] = "other"
    with pytest.raises(ApiError):
        preview()
    cloud.session.get.assert_called_once()
    assert not cloud.writes


def test_video_grid_uses_only_still_previews(cloud):
    fields = cloud.master["fields"]
    fields.update(media("resVidMed"))
    def poster():
        return cloud.adapter.preview_version("library", "a", "m:original_video:original", True, thumbnail=True)

    assert poster() is None
    fields.update(media("resJPEGMed"))
    fields.update(media("resJPEGThumb"))
    size, mime, fetch = poster()
    assert (size, mime) == (3, "image/jpeg")
    fetch(0, 2)
    assert cloud.session.get.call_args.args[0].endswith("/resJPEGThumb")


def test_camera_reads_only_device_from_inline_metadata(cloud):
    import base64
    import plistlib

    data = {"{TIFF}": {"Make": "Apple", "Model": "iPhone"}, "{GPS}": {"Latitude": 1}}
    raw = plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
    cloud.master["fields"]["mediaMetaDataEnc"] = {"value": base64.b64encode(raw).decode()}
    assert cloud.adapter.cleanup_camera("library", "a", "m@a:edited_image:adjusted") == "Apple iPhone"
    cloud.session.get.assert_not_called()
    cloud.asset["fields"]["masterRef"]["value"]["recordName"] = "other"
    with pytest.raises(AdapterError):
        cloud.adapter.cleanup_camera("library", "a", "m:original_image:original")


@pytest.mark.parametrize("encoder,expected", [(b"DJI Osmo Nano", "DJI Osmo Nano"), (b"DJI OsmoPocket3", "DJI OsmoPocket3"), (b"FFmpeg", None)])
def test_quicktime_dji_device_in_nested_encoder(encoder, expected):
    from backend.app.adapters.icloud.camera import _quicktime

    def atom(key, body):
        return (len(body) + 8).to_bytes(4, "big") + key + body

    field = atom(b"\xa9too", atom(b"data", bytes(8) + encoder))
    meta = atom(b"meta", bytes(4) + atom(b"ilst", field))
    assert _quicktime(atom(b"moov", atom(b"udta", meta))) == (None, expected)
