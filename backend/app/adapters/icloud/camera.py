"""Read only camera make/model from Apple's small metadata proxy, never the original."""

import base64
import plistlib

LIMIT = 2 * 1024 * 1024


def _boxes(data, start, end):
    while start + 8 <= end:
        size = int.from_bytes(data[start:start + 4], "big")
        if size < 8 or start + size > end:
            return
        yield data[start + 4:start + 8], start + 8, start + size
        start += size


def _dji_device(data, start, end):
    # DJI writes the device name into the iTunes encoder tag. Ignore ordinary
    # encoder/software names, which do not identify the capture device.
    for tag, a, b in _boxes(data, start, end):
        if tag != b"meta":
            continue
        for atom, x, y in _boxes(data, a + 4, b):
            if atom != b"ilst":
                continue
            for key, u, v in _boxes(data, x, y):
                if key != b"\xa9too":
                    continue
                for typ, left, right in _boxes(data, u, v):
                    if typ == b"data" and right - left <= 108:
                        value = data[left + 8:right].decode("utf-8", "replace").strip("\0 ")
                        if value.startswith(("DJI Osmo", "DJI Action", "DJI Pocket")):
                            return value
    return None


def _quicktime(data):
    # Apple's mdta keys are numbered from 1 in the matching ilst atom.
    values = {}
    device = None
    for kind, start, end in _boxes(data, 0, len(data)):
        if kind != b"moov":
            continue
        for tag, a, b in _boxes(data, start, end):
            if tag == b"udta":
                device = _dji_device(data, a, b)
            if tag != b"meta":
                continue
            atoms = dict((k, (x, y)) for k, x, y in _boxes(data, a, b))
            if b"keys" not in atoms or b"ilst" not in atoms:
                continue
            x, y = atoms[b"keys"]
            keys = {i: data[u:v] for i, (_, u, v) in enumerate(_boxes(data, x + 8, y), 1)}
            for index, u, v in _boxes(data, *atoms[b"ilst"]):
                key = keys.get(int.from_bytes(index, "big"))
                if key in (b"com.apple.quicktime.make", b"com.apple.quicktime.model"):
                    for typ, left, right in _boxes(data, u, v):
                        if typ == b"data":
                            values[key] = data[left + 8:right].decode("utf-8").strip("\0 ")
    if not values:
        return None, device
    return values.get(b"com.apple.quicktime.make"), values.get(b"com.apple.quicktime.model")


def camera_model(fields, session):
    encoded = fields.get("mediaMetaDataEnc", {}).get("value")
    if encoded and len(encoded) <= LIMIT * 4 // 3:
        raw = base64.b64decode(encoded, validate=True)
    else:
        resource = fields.get("resMediaMetaDataRes", {}).get("value") or {}
        url = resource.get("downloadURL", "")
        if not url.startswith("https://") or not 0 < resource.get("size", 0) <= LIMIT:
            return None
        with session.get(url, stream=True, timeout=10) as response:
            if response.status_code != 200:
                return None
            raw = response.raw.read(LIMIT + 1)
    if len(raw) > LIMIT or not raw.startswith(b"bplist00"):
        return None
    metadata = plistlib.loads(raw)
    if "moop" in metadata:
        make, model = _quicktime(metadata["moop"])
    else:
        tiff = metadata.get("{TIFF}", {})
        make, model = tiff.get("Make"), tiff.get("Model")
    return " ".join(dict.fromkeys(
        s.strip() for s in (make, model) if isinstance(s, str) and s.isprintable() and len(s) <= 100
    )) or None
