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
