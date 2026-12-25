"""Single-range media responses for authenticated cleanup previews."""

import os
import re
from pathlib import Path

from fastapi.responses import Response, StreamingResponse

from backend.app.api.common import ApiError
from backend.app.service.cleanup import CleanupError, _open_regular

TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
}


def _bounds(value, size):
    if value is None:
        return 0, size - 1
    match = re.fullmatch(r"bytes=([0-9]{0,19})-([0-9]{0,19})", value)
    if match:
        left, right = match.groups()
        if left:
            start = int(left)
            end = min(size - 1, int(right)) if right else size - 1
            if start <= end:
                return start, end
        elif right and int(right):
            return max(0, size - int(right)), size - 1
    return None


def _local(copy, start):
    if copy:
        try:
            device, inode, size, *_ = copy.fingerprint(verify=False)
            stream = open(Path(copy.root) / copy.relative, "rb", opener=_open_regular)
            try:
                info = os.fstat(stream.fileno())
                if (info.st_dev, info.st_ino, info.st_size) != (device, inode, size):
                    raise OSError
                stream.seek(start)
                return stream
            except Exception:
                stream.close()
                raise
        except (CleanupError, OSError):
            pass
    return None


class MediaStream(StreamingResponse):
    """Release the upstream connection even if the player cancels while seeking."""

    def __init__(self, source, reader, length, **kwargs):
        self.source = source

        def chunks():
            remaining = length
            while remaining:
                data = reader.read(min(256 * 1024, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

        super().__init__(chunks(), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.source.close()


def media_response(value, adapter, resource, copy, route, asset_id, *, variant):
    mime = TYPES.get(Path(resource.original_filename or "").suffix.lower())
    size = resource.expected_size
    legacy_edit = (
        variant == "original"
        and resource.external_resource_key.endswith(":edited_image:adjusted")
        and "@" not in resource.external_resource_key.split(":", 1)[0]
    )
    if legacy_edit:
        # Old scans stored only the master and size. Bind the edit to the
        # selected asset and its recorded checksum, without changing downloads.
        try:
            mime, fetch = adapter.legacy_edit_preview(
                route, asset_id, resource.external_resource_key, size,
                resource.checksum_algorithm, resource.checksum_value,
            )
        except Exception:
            raise ApiError(502, "PREVIEW_FAILED", "Cloud preview unavailable") from None
    elif variant in ("rendition", "thumbnail"):
        try:
            version = adapter.preview_version(
                route,
                asset_id,
                resource.external_resource_key,
                resource.role in ("original_video", "edited_video", "live_motion"),
                thumbnail=variant == "thumbnail",
            )
        except Exception:
            raise ApiError(502, "PREVIEW_FAILED", "Cloud preview unavailable") from None
        if not version:
            raise ApiError(404, "NO_RENDITION", "No preview version")
        size, mime, fetch = version
    if not mime or not size or size < 0:
        raise ApiError(415, "UNSUPPORTED_MEDIA", "Preview unavailable")
    headers = {
        "Cache-Control": "private, no-store",
        "Accept-Ranges": "bytes",
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    bounds = _bounds(value, size)
    if bounds is None:
        headers["Content-Range"] = f"bytes */{size}"
        return Response(status_code=416, headers=headers)
    start, end = bounds
    span = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    headers["Content-Length"] = str(length)
    if value:
        headers["Content-Range"] = span
    if variant == "local":
        source = reader = _local(copy, start)
        if source is None:
            raise ApiError(404, "NO_LOCAL_COPY", "Local preview unavailable")
    else:
        source = None
        try:
            source = (
                fetch(start, end)
                if variant in ("rendition", "thumbnail") or legacy_edit
                else adapter.open_preview(
                    resource.external_resource_key, resource.version_key, start, end
                )
            )
            if not (
                (source.status_code == 206 and source.headers.get("Content-Range") == span)
                or (
                    source.status_code == 200
                    and not start
                    and source.headers.get("Content-Length") == str(size)
                )
            ):
                raise ValueError
            reader = source.raw
        except Exception:
            if source is not None:
                source.close()
            raise ApiError(502, "PREVIEW_FAILED", "Cloud preview unavailable") from None
    return MediaStream(
        source, reader, length, status_code=206 if value else 200, media_type=mime, headers=headers
    )
