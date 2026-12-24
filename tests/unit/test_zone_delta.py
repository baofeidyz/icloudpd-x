"""Synthetic change-stream fixtures for the zone delta path (no network, no real media).

Shapes follow the sanitised December 2026 shared-library observation: a crop that
arrived as HEIC through ``resJPEGFullRes``, a second edit that kept the pixel
dimensions, a restore that dropped the edit fields, and a trimmed movie delivered
through ``resVidFullRes`` beside an unchanged poster JPEG. Record names, owners,
tokens and URLs are invented. Nothing here is copied from a real account.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import logging
from types import SimpleNamespace

import pytest

from backend.app.adapters.base import AdapterError, AuthRequiredError, RateLimitedError
from backend.app.adapters.icloud import vendor_gateway as gateway
from backend.app.adapters.icloud.real import RealICloudAdapter

OWNER = "9b1d0c47-5e2a-4f6b-8a30-1c2d3e4f5a6b"
PRIVATE = {"zoneName": "PrimarySync", "ownerRecordName": OWNER, "zoneType": "REGULAR_CUSTOM_ZONE"}
# A shared library syncs through its own zone; the name alone is not a route.
SHARED_NAME = "SharedSync-7a1f2e4b-1c2d-4e3f-9a8b-5c6d7e8f9a0b"
SHARED = {
    "zoneName": SHARED_NAME,
    "ownerRecordName": OWNER,
    "zoneType": "REGULAR_CUSTOM_ZONE",
}

ORIGINAL_HEIC = 1284707
CROP_HEIC = 1182447
FILTER_HEIC = 1042797
ORIGINAL_MOV = 53839372
TRIM_MOV = 40943355
SIZES = frozenset({"original", "adjusted", "live_motion_original"})
MOVIE = "com.apple.quicktime-movie"


def _checksum(label):
    # fileChecksum is base64 text (20 decoded bytes in the observation).
    return base64.b64encode(hashlib.sha1(label.encode()).digest()).decode()


def _blob(size, label):
    return {
        "value": {
            "downloadURL": f"https://cdn.example.invalid/{_checksum(label)}",
            "size": size,
            "fileChecksum": _checksum(label),
        }
    }


def master(mid, *, uti="public.heic", name="IMG_0001.HEIC", size=ORIGINAL_HEIC, live=None):
    fields = {
        "itemType": {"value": uti, "type": "STRING"},
        "filenameEnc": {
            "value": base64.b64encode(name.encode()).decode(),
            "type": "ENCRYPTED_BYTES",
        },
        "resOriginalRes": _blob(size, "original/" + mid),
        "resOriginalFileType": {"value": uti, "type": "STRING"},
        "resOriginalWidth": {"value": 2675, "type": "INT64"},
        "resOriginalHeight": {"value": 3566, "type": "INT64"},
    }
    if live:
        fields["resOriginalVidComplRes"] = _blob(live, "live/" + mid)
        fields["resOriginalVidComplFileType"] = {"value": MOVIE}
    return {
        "recordName": mid,
        "recordType": "CPLMaster",
        "recordChangeTag": "4h1m",
        "fields": fields,
    }


def asset(
    aid,
    mid,
    *,
    tag="4w1n",
    edit=None,
    video=None,
    poster=None,
    live_renditions=False,
    favorite=None,
    render_type=0,
    **fields,
):
    """``edit`` is (size, uti[, label]) for resJPEGFullRes; ``video`` for resVidFullRes."""
    out = {"assetDate": {"value": 1766000000000, "type": "INT64"}}
    if mid is not None:
        out["masterRef"] = {"value": {"recordName": mid}, "type": "REFERENCE"}
    if render_type is not None:
        out["adjustmentRenderType"] = {"value": render_type, "type": "INT64"}
    if favorite is not None:
        out["favorite"] = {"value": 1 if favorite else 0, "type": "INT64"}
    for prefix, spec in (("resJPEGFull", edit), ("resVidFull", video)):
        if spec:
            size, uti, *label = spec
            out[prefix + "Res"] = _blob(size, label[0] if label else f"{prefix}/{aid}/{uti}")
            out[prefix + "FileType"] = {"value": uti, "type": "STRING"}
            out["adjustmentRenderType"] = {"value": 16384, "type": "INT64"}
    if poster:
        out["resJPEGFullRes"] = _blob(poster, "poster/" + aid)
        out["resJPEGFullFileType"] = {"value": "public.jpeg", "type": "STRING"}
    if live_renditions:
        for prefix in ("resVidMed", "resVidSmall"):
            out[prefix + "Res"] = _blob(90000, prefix + aid)
            out[prefix + "FileType"] = {"value": MOVIE, "type": "STRING"}
    out.update(fields)
    return {
        "recordName": aid,
        "recordType": "CPLAsset",
        "recordChangeTag": tag,
        "fields": out,
    }


def tombstone(name, kind="CPLAsset", **extra):
    return dict({"recordName": name, "recordType": kind, "deleted": True}, **extra)


def change_page(records, token, zone_id, more=False, **extra):
    return {
        "zones": [dict(zoneID=zone_id, syncToken=token, moreComing=more, records=records, **extra)]
    }


def reply(status=200, body=None, exc=None, headers=None):
    return SimpleNamespace(
        status_code=status, body=body, exc=exc, headers=headers or {}, json=lambda: body
    )


class VendorError(Exception):
    """Shape of PyiCloudAPIResponseException as the gateway sees it."""

    def __init__(self, code, reason="upstream text"):
        super().__init__(reason)
        self.code = code
        self.reason = reason


class Library:
    def __init__(self, zone_id, endpoint="https://zone.example.invalid"):
        self.zone_id = zone_id
        self.service_endpoint = endpoint
        self.params = {"lang": "en-us", "remapEnums": "True"}
        self.queue = []
        self.requests = []

    @property
    def session(self):
        return self

    def post(self, url, **kwargs):
        path = url.split("?")[0].rsplit("/", 1)[1]
        self.requests.append((path, json.loads(kwargs["data"])))
        if not self.queue:
            raise AssertionError(f"unexpected request {path}")
        scripted = self.queue.pop(0)
        if scripted.exc:
            raise scripted.exc
        return scripted

    @property
    def last(self):
        return self.requests[-1][1]


class Photos(Library):
    def __init__(self):
        super().__init__(PRIVATE)
        self.shared = Library(SHARED)
        self.private_libraries = {PRIVATE["zoneName"]: self}
        self.shared_libraries = {SHARED_NAME: self.shared}


_tokens = itertools.count(1)


def zone(env, route="library"):
    """The checkpoint shape: a zone ID bound to the endpoint that serves it."""
    library = env[1] if route == "library" else env[1].shared
    return {"endpoint": library.service_endpoint, "id": library.zone_id}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Real adapter and real vendor parsing over scripted zone responses."""
    photos = Photos()

    class Service:
        requires_2fa = False

    adapter = RealICloudAdapter(
        config_dir=str(tmp_path / "config"), service_factory=lambda *a: Service()
    )
    adapter._service = Service()
    adapter._service.photos = photos
    adapter._state = "AUTHENTICATED"
    monkeypatch.setattr(adapter, "_config_sizes", lambda: SIZES)
    return adapter, photos


def script(env, records, route="library", token=None, **page):
    """Queue one changes/zone page for ``route``. Returns (library, end token).

    Each page ends at a fresh token unless one is given: an end token equal to the
    start token is a loop and is rejected.
    """
    library = env[1] if route == "library" else env[1].shared
    token = token or f"TOKEN-{next(_tokens)}"
    library.queue.append(reply(body=change_page(records, token, library.zone_id, **page)))
    return library, token


def roles(dto):
    return {r.role.value: r for r in dto.resources}


def read(env):
    return gateway.read_changes(env[1], zone(env), "TOKEN-START")


# ---------- observed edit sequence ----------


def test_favourite_crop_filter_restore_sequence(env):
    """A favourite changes nothing to download; each edit is a version; a restore is explicit."""
    adapter, _ = env
    m = master("M-HEIC")

    _, end = script(env, [m, asset("A-HEIC", "M-HEIC", favorite=True, tag="4zud")])
    (dto, *_), removed, token, pages = adapter.zone_changes("library", zone(env), "TOKEN-0")
    assert (removed, token, pages) == (set(), end, 1)
    assert set(roles(dto)) == {"original_image"}
    assert dto.confirmed_unedited
    baseline = roles(dto)["original_image"].version_key

    keys = {}
    for label, size in (("crop", CROP_HEIC), ("filter", FILTER_HEIC)):
        _, end = script(env, [m, asset("A-HEIC", "M-HEIC", edit=(size, "public.heic", label))])
        (dto, *_), removed, token, _ = adapter.zone_changes("library", zone(env), token)
        assert removed == set() and token == end
        found = roles(dto)
        assert set(found) == {"original_image", "edited_image"}
        edit = found["edited_image"]
        assert edit.external_resource_key == "M-HEIC@A-HEIC:edited_image:adjusted"
        # resJPEGFullRes delivered HEIC: the name follows the declared type.
        assert edit.original_filename == "IMG_0001-adjusted.HEIC"
        assert edit.expected_size == size
        assert edit.checksum.value  # recorded only
        assert found["original_image"].version_key == baseline
        assert dto.confirmed_unedited is False
        keys[label] = edit.version_key
    assert keys["crop"] != keys["filter"]

    _, end = script(env, [m, asset("A-HEIC", "M-HEIC", favorite=True)])
    (dto, *_), *_ = adapter.zone_changes("library", zone(env), token)
    assert set(roles(dto)) == {"original_image"}
    assert dto.confirmed_unedited


def test_same_length_edit_changes_version_and_same_content_does_not(env):
    adapter, _ = env
    m = master("M-SAME")

    def convert(label):
        script(env, [m, asset("A-SAME", "M-SAME", edit=(CROP_HEIC, "public.heic", label))])
        (dto, *_), *_ = adapter.zone_changes("library", zone(env), "TOKEN-0")
        return roles(dto)["edited_image"]

    first, again, second = convert("one"), convert("one"), convert("two")
    assert (first.expected_size, second.expected_size) == (CROP_HEIC, CROP_HEIC)
    assert first.version_key == again.version_key
    assert first.version_key != second.version_key
    assert first.external_resource_key == second.external_resource_key


def test_shared_master_gives_each_asset_its_own_edit_slot(env):
    adapter, _ = env
    script(
        env,
        [
            master("M-SHARED", name="IMG_0002.JPG", uti="public.jpeg", size=879589),
            asset("A-ONE", "M-SHARED", edit=(400, "public.jpeg", "one")),
            asset("A-TWO", "M-SHARED", edit=(400, "public.jpeg", "two")),
            asset("A-THREE", "M-SHARED"),
        ],
    )
    photos, *_ = adapter.zone_changes("library", zone(env), "TOKEN-0")
    assert [p.external_asset_id for p in photos] == ["A-ONE", "A-TWO", "A-THREE"]
    first, second, plain = (roles(p) for p in photos)
    assert {
        first["original_image"].external_resource_key,
        second["original_image"].external_resource_key,
    } == {"M-SHARED:original_image:original"}
    assert first["edited_image"].external_resource_key == "M-SHARED@A-ONE:edited_image:adjusted"
    assert second["edited_image"].external_resource_key == "M-SHARED@A-TWO:edited_image:adjusted"
    assert first["edited_image"].version_key != second["edited_image"].version_key
    assert set(plain) == {"original_image"}


def test_live_photo_edit_keeps_motion_and_takes_neither_preview_nor_video(env, monkeypatch):
    adapter, _ = env
    monkeypatch.setattr(adapter, "_config_sizes", lambda: SIZES | {"medium", "thumb"})
    script(
        env,
        [
            master("M-LIVE", live=2_400_000),
            asset("A-LIVE", "M-LIVE", edit=(CROP_HEIC, "public.heic"), live_renditions=True),
        ],
    )
    (dto, *_), *_ = adapter.zone_changes("library", zone(env), "TOKEN-0")
    found = roles(dto)
    assert set(found) == {"original_image", "live_motion", "edited_image"}
    assert sorted(dto.expected_resource_roles) == ["live_motion", "original_image"]
    assert found["live_motion"].original_filename == "IMG_0001.MOV"
    assert found["edited_image"].expected_size == CROP_HEIC


def test_video_trim_takes_full_video_not_poster_and_restore_is_explicit(env):
    adapter, _ = env
    m = master("M-MOV", uti=MOVIE, name="IMG_0052.MOV", size=ORIGINAL_MOV)
    _, token = script(env, [m, asset("A-MOV", "M-MOV", video=(TRIM_MOV, MOVIE), poster=77)])
    (dto, *_), *_ = adapter.zone_changes("library", zone(env), "TOKEN-0")
    found = roles(dto)
    assert set(found) == {"original_video", "edited_video"}
    assert found["original_video"].expected_size == ORIGINAL_MOV
    edit = found["edited_video"]
    assert (edit.expected_size, edit.original_filename) == (TRIM_MOV, "IMG_0052-adjusted.MOV")
    assert edit.external_resource_key == "M-MOV@A-MOV:edited_video:adjusted"
    assert edit.metadata["download_url"].endswith(_checksum(f"resVidFull/A-MOV/{MOVIE}"))
    assert dto.confirmed_unedited is False

    script(env, [m, asset("A-MOV", "M-MOV")])
    (dto, *_), *_ = adapter.zone_changes("library", zone(env), token)
    assert set(roles(dto)) == {"original_video"}
    assert dto.confirmed_unedited


@pytest.mark.parametrize("kwargs", [{"render_type": None}, {"render_type": 16384}])
def test_incomplete_restore_evidence_is_not_a_restore(env, kwargs):
    """A delta without edit fields is a restore only when the render state says so."""
    adapter, _ = env
    script(env, [master("M-UNSURE"), asset("A-UNSURE", "M-UNSURE", **kwargs)])
    (dto, *_), *_ = adapter.zone_changes("library", zone(env), "TOKEN-0")
    assert set(roles(dto)) == {"original_image"}
    assert dto.confirmed_unedited is False


# ---------- deletions and unrelated records ----------


def test_deletion_storm_marks_targets_across_pages(env):
    adapter, _ = env
    records = [
        {"recordType": "CPLSharedLibraryQuota", "recordName": "QUOTA"},
        tombstone("A-TYPED"),
        asset("A-FLAG", "M-X", isDeleted={"value": 1}),
        asset("A-HIDDEN", "M-X", isHidden={"value": 1}),
        asset("A-EXPUNGED", "M-X", isExpunged={"value": 1}),
        *(tombstone(f"A-GONE-{n:03d}") for n in range(300)),
        master("M-KEPT"),
        asset("A-KEPT", "M-KEPT"),
    ]
    script(env, records[:305], token="TOKEN-MID", more=True)
    _, end = script(env, records[305:])
    photos, removed, token, pages = adapter.zone_changes("library", zone(env), "TOKEN-0")
    assert (token, pages) == (end, 2)
    assert [p.external_asset_id for p in photos] == ["A-KEPT"]
    assert {"A-TYPED", "A-FLAG", "A-HIDDEN", "A-EXPUNGED"} <= removed
    assert len(removed) == 304


def test_tombstone_without_type_is_never_attributed(env):
    adapter, _ = env
    script(env, [dict(recordName="A-UNKNOWN", deleted=True)])
    with pytest.raises(gateway.RebuildRequired):
        adapter.zone_changes("library", zone(env), "TOKEN-0")


def test_person_and_memory_records_are_ignored_not_dropped(env):
    adapter, _ = env
    script(
        env,
        [
            {"recordType": "CPLPerson", "recordName": "P-1"},
            {"recordType": "CPLMemory", "recordName": "MEM-1"},
            {"recordType": "CPLAlbum", "recordName": "ALB-1"},
            # Seen in a real shared library: its settings record, with fields of its own.
            {"recordType": "CPLLibraryInfo", "recordName": "LibraryInfo", "fields": {"name": {}}},
            {"recordType": "CPLSharedLibraryQuota", "recordName": "QUOTA"},
            master("M-KEPT"),
            asset("A-KEPT", "M-KEPT"),
        ],
    )
    photos, removed, *_ = adapter.zone_changes("library", zone(env), "TOKEN-0")
    assert [p.external_asset_id for p in photos] == ["A-KEPT"]
    assert removed == set()


UNRESOLVED = [
    pytest.param([asset("A-NOREF", None)], id="no-master-ref"),
    pytest.param([asset("A-NULLREF", None, masterRef={"value": None})], id="null-master-ref"),
    pytest.param([asset("A-NOTAG", "M-NOTAG", tag="")], id="no-change-tag"),
    pytest.param([asset("A-NODATE", "M-NODATE", assetDate=None)], id="no-asset-date"),
    pytest.param(
        [asset("A-NULLDATE", "M-NULLDATE", assetDate={"value": None})], id="null-asset-date"
    ),
    pytest.param([master("M-THIN"), asset("A-THIN", "M-THIN")], id="master-without-original"),
    pytest.param([master("M-ONLY")], id="master-only"),
    pytest.param([tombstone("M-DEL", "CPLMaster")], id="master-tombstone"),
    pytest.param([{"recordType": "CPLUnknown", "recordName": "U-1"}], id="unknown-type"),
]


@pytest.mark.parametrize("records", UNRESOLVED)
def test_unresolved_records_rebuild_instead_of_dropping_changes(env, records):
    adapter, _ = env
    if records[0]["recordName"] == "M-THIN":
        records[0]["fields"].pop("resOriginalRes")
    script(env, records)
    with pytest.raises((gateway.RebuildRequired, AdapterError)):
        adapter.zone_changes("library", zone(env), "TOKEN-0")


def test_absent_master_is_looked_up_and_only_complete_answers_count(env):
    adapter, photos = env
    missing = asset("A-LOOKUP", "M-LOOKUP")

    script(env, [missing])
    photos.queue.append(reply(body={"records": [master("M-LOOKUP")]}))
    found, *_ = adapter.zone_changes("library", zone(env), "TOKEN-0")
    assert [p.external_asset_id for p in found] == ["A-LOOKUP"]
    assert photos.last["records"] == [{"recordName": "M-LOOKUP", "recordType": "CPLMaster"}]

    rejected = [
        {"recordType": "CPLAsset", "recordName": "M-LOOKUP"},
        {"recordType": "CPLMaster", "recordName": "M-OTHER"},
        dict(master("M-LOOKUP"), deleted=True),
        dict(master("M-LOOKUP"), serverErrorCode="BAD_REQUEST"),
        {"recordType": "CPLMaster", "recordName": "M-LOOKUP", "fields": {}},
        {"recordType": "CPLMaster", "recordName": "M-LOOKUP", "fields": {"itemType": None}},
    ]
    for answer in rejected:
        script(env, [missing])
        photos.queue.append(reply(body={"records": [answer]}))
        with pytest.raises((gateway.RebuildRequired, AdapterError)):
            adapter.zone_changes("library", zone(env), "TOKEN-0")

    for lookup in (
        reply(body={"records": []}),
        reply(status=404),
        reply(body={"records": [master("M-LOOKUP")], "hasError": True}),
    ):
        script(env, [missing])
        photos.queue.append(lookup)
        with pytest.raises((gateway.RebuildRequired, AdapterError)):
            adapter.zone_changes("library", zone(env), "TOKEN-0")


# ---------- routes and checkpoints ----------


def test_shared_library_reads_its_own_zone_and_unknown_routes_are_rejected(env):
    adapter, photos = env
    route = "shared-lib:" + SHARED_NAME
    _, end = script(env, [], route=route)
    assert adapter.zone_changes(route, zone(env, route), "TOKEN-0")[1:] == (set(), end, 1)
    assert photos.shared.last["zones"][0]["zoneID"] == SHARED
    assert photos.requests == []

    for bad in (
        ("shared-lib:SharedSync-missing", zone(env, route)),
        (route, dict(zone(env, route), endpoint="https://other.example.invalid")),
        ("album:Vacation", zone(env)),
    ):
        with pytest.raises((AdapterError, gateway.RebuildRequired)):
            adapter.zone_changes(*bad, "TOKEN-0")


def test_zone_checkpoint_requires_one_live_zone_with_token(env):
    _, photos = env

    def zones(*rows):
        photos.queue.append(reply(body={"zones": list(rows)}))

    zones(
        dict(zoneID=SHARED, syncToken="T-OLD", deleted=True),
        dict(zoneID=PRIVATE, syncToken="TOKEN-LIST"),
        dict(zoneID=SHARED, syncToken="T-QUOTA", serverErrorCode="BAD_REQUEST"),
    )
    assert gateway.zone_checkpoint(photos, "library") == (zone(env), "TOKEN-LIST")
    for rows in (
        (dict(zoneID=PRIVATE, syncToken="A"), dict(zoneID=PRIVATE, syncToken="B")),
        (dict(zoneID=PRIVATE),),
        (),
    ):
        zones(*rows)
        with pytest.raises(gateway.RebuildRequired):
            gateway.zone_checkpoint(photos, "library")
    photos.queue.append(reply(status=429))
    with pytest.raises(RateLimitedError):
        gateway.zone_checkpoint(photos, "library")


# ---------- upstream failures: keep the checkpoint unless the token is dead ----------


def test_rate_limit_keeps_the_checkpoint_and_honours_retry_after(env):
    for headers, expected in (({"Retry-After": "30"}, 30), ({}, None)):
        script(env, [])
        env[1].queue[-1] = reply(status=429, headers=headers)
        with pytest.raises(RateLimitedError) as limited:
            read(env)
        assert limited.value.retry_after_seconds == expected


@pytest.mark.parametrize("status", [401, 403, 421, 450])
def test_rejected_session_is_an_auth_error_without_echoing_the_body(env, status, caplog):
    caplog.set_level(logging.DEBUG)
    script(env, [])
    env[1].queue[-1] = reply(status=status, body={"reason": "SECRET-ACCOUNT-DIRECTORY-VALUE"})
    with pytest.raises(AuthRequiredError) as rejected:
        read(env)
    assert rejected.value.code == "AUTH_REQUIRED"
    assert "SECRET-ACCOUNT" not in str(rejected.value) + caplog.text


@pytest.mark.parametrize(
    "exc, expected",
    [
        (VendorError("421"), AuthRequiredError),
        (VendorError("ACCESS_DENIED"), AuthRequiredError),
        (VendorError("CHANGE_TOKEN_EXPIRED"), gateway.RebuildRequired),
        (VendorError("ZONE_NOT_FOUND"), gateway.RebuildRequired),
        (VendorError("LIMIT_EXCEEDED"), RateLimitedError),
        (VendorError(None), AdapterError),
        (TimeoutError("TOKEN-START"), AdapterError),
    ],
)
def test_vendor_exceptions_are_classified_by_code(env, exc, expected):
    script(env, [])
    env[1].queue[-1] = reply(exc=exc)
    with pytest.raises(expected) as caught:
        read(env)
    assert type(caught.value) is expected
    assert "TOKEN-START" not in str(caught.value)


@pytest.mark.parametrize(
    "code, expected",
    [
        ("CHANGE_TOKEN_EXPIRED", gateway.RebuildRequired),
        ("ZONE_NOT_FOUND", gateway.RebuildRequired),
        ("BAD_REQUEST", AdapterError),
    ],
)
def test_per_zone_errors_rebuild_only_for_dead_tokens(env, code, expected):
    script(env, [], serverErrorCode=code)
    with pytest.raises(expected) as caught:
        read(env)
    assert type(caught.value) is expected


@pytest.mark.parametrize("status", [404, 500, 503])
def test_server_failures_are_temporary_not_a_rebuild(env, status):
    script(env, [])
    env[1].queue[-1] = reply(status=status)
    with pytest.raises(AdapterError) as caught:
        read(env)
    assert caught.value.code == "ZONE_UNAVAILABLE"


def test_malformed_zone_responses_rebuild(env):
    _, photos = env
    base = dict(zoneID=PRIVATE, syncToken="T-NEW", moreComing=False, records=[])
    for body in (
        {"zones": []},
        {"zones": [base, base]},
        {"zones": [dict(base, zoneID=SHARED)]},
        {"zones": [{k: v for k, v in base.items() if k != "syncToken"}]},
        {"zones": [dict(base, moreComing="false")]},
        {"zones": [dict(base, records=[{"fields": {}}])]},
    ):
        photos.queue.append(reply(body=body))
        with pytest.raises(gateway.RebuildRequired):
            read(env)


def test_tokens_and_signed_urls_never_reach_logs(env, caplog):
    caplog.set_level(logging.DEBUG)
    adapter, photos = env
    script(
        env,
        [master("M-LOG"), asset("A-LOG", "M-LOG", edit=(CROP_HEIC, "public.heic"))],
        token="TOKEN-SECRET-NEXT",
    )
    photos.queue.append(
        reply(body={"zones": [dict(zoneID=PRIVATE, syncToken="TOKEN-SECRET-LIST")]})
    )
    adapter.zone_changes("library", zone(env), "TOKEN-SECRET-START")
    assert gateway.zone_checkpoint(photos, "library") == (zone(env), "TOKEN-SECRET-LIST")
    for secret in (
        "TOKEN-SECRET-START",
        "TOKEN-SECRET-NEXT",
        "TOKEN-SECRET-LIST",
        "cdn.example.invalid",
    ):
        assert secret not in caplog.text


@pytest.mark.parametrize("over", [0, 1])
def test_change_window_is_bounded_by_record_count(env, over):
    """A window beyond the bound is a full scan, not an unbounded replay."""
    _, photos = env
    limit = gateway.MAX_DELTA_RECORDS
    names = iter(f"A-{n}" for n in itertools.count())
    per_page, pages = 2000, limit // 2000
    for page in range(pages):
        width = per_page + (over if page == pages - 1 else 0)
        records = [asset(next(names), "M") for _ in range(width)]
        photos.queue.append(
            reply(body=change_page(records, f"TOKEN-PAGE-{page}", PRIVATE, more=page < pages - 1))
        )
    if over:
        with pytest.raises(gateway.RebuildRequired, match=f"more than {limit} changed records"):
            gateway.read_changes(photos, zone(env), "TOKEN-START")
    else:
        records, token, read = gateway.read_changes(photos, zone(env), "TOKEN-START")
        assert (len(records), read) == (limit, pages)
