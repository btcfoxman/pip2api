"""Download caller media and upload it through an authenticated Pippit browser."""

from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import mimetypes
import struct
import tempfile
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from PIL import Image, ImageOps, UnidentifiedImageError

from .browser import BrowserError, BrowserRejected, CDPBrowser
from .preparation import remaining, report


MAX_MEDIA_BYTES = 200 * 1024 * 1024
# Files above this size have stalled in the browser composer before the first
# upload RPC. Leave smaller caller images untouched; normalize only large ones.
MAX_BROWSER_IMAGE_BYTES = 14 * 1024 * 1024
MIME_EXTENSIONS = {"audio/mpeg": ".mp3", "audio/wav": ".wav", "image/jpeg": ".jpg",
                   "image/png": ".png", "video/mp4": ".mp4", "video/quicktime": ".mov"}
_MEDIA_ROUTE_LOCK = threading.RLock()
_DIRECT_MEDIA_UNTIL: dict[str, float] = {}
# This caller-owned public media host consistently fails TLS through the
# account proxy on pre, while its direct route succeeds. Pippit hosts never
# enter this list and always use the account proxy.
_DIRECT_FIRST_MEDIA_HOSTS = frozenset({"media.juxingdonghua.com"})


class MediaError(Exception):
    pass


def _prepare_browser_image(data: bytes, mime: str) -> tuple[bytes, str, str]:
    """Bound large reference images before giving them to Pippit's file input."""
    if len(data) <= MAX_BROWSER_IMAGE_BYTES:
        return data, mime, MIME_EXTENSIONS.get(mime, ".img")
    try:
        with Image.open(io.BytesIO(data)) as opened:
            image = ImageOps.exif_transpose(opened)
            image.load()
    except (OSError, ValueError, UnidentifiedImageError) as exc:
        raise MediaError("large reference image cannot be decoded for upload") from exc

    has_alpha = "A" in image.getbands() or "transparency" in image.info
    image = image.convert("RGBA" if has_alpha else "RGB")
    for _ in range(10):
        output = io.BytesIO()
        if has_alpha:
            image.save(output, format="PNG", optimize=True, compress_level=9)
            result_mime, suffix = "image/png", ".png"
        else:
            image.save(output, format="JPEG", quality=88, subsampling=0)
            result_mime, suffix = "image/jpeg", ".jpg"
        if output.tell() <= MAX_BROWSER_IMAGE_BYTES:
            return output.getvalue(), result_mime, suffix
        width, height = image.size
        if min(width, height) <= 320:
            break
        image = image.resize((max(1, int(width * .8)), max(1, int(height * .8))),
                             Image.Resampling.LANCZOS)
    raise MediaError("reference image cannot be reduced below the browser upload size limit")


def _unique_image_copy(data: bytes, mime: str) -> bytes | None:
    """Make a visually identical upload copy when a prior asset lacks a cache ID."""
    marker = b"pip2api-upload\x00" + uuid.uuid4().hex.encode("ascii")
    if mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        position = 8
        while position + 12 <= len(data):
            length = struct.unpack_from(">I", data, position)[0]
            end = position + 12 + length
            if end > len(data):
                return None
            if data[position + 4:position + 8] == b"IEND":
                if position + 12 != len(data) or length:
                    return None
                chunk = (struct.pack(">I", len(marker)) + b"tEXt" + marker
                         + struct.pack(">I", zlib.crc32(b"tEXt" + marker) & 0xffffffff))
                return data[:position] + chunk + data[position:]
            position = end
    if mime == "image/jpeg" and data.startswith(b"\xff\xd8"):
        comment = b"pip2api-upload:" + uuid.uuid4().hex.encode("ascii")
        return data[:2] + b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment + data[2:]
    return None


def _unique_mp4_copy(data: bytes, mime: str) -> bytes | None:
    """Change the file identity without changing MP4 video or audio samples."""
    if mime not in {"video/mp4", "video/quicktime"}:
        return None
    position = 0
    found_ftyp = False
    found_mdat = False
    while position + 8 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, position)
        header_size = 8
        if size == 1:
            if position + 16 > len(data):
                return None
            size = struct.unpack_from(">Q", data, position + 8)[0]
            header_size = 16
        if size < header_size or position + size > len(data):
            return None
        found_ftyp |= kind == b"ftyp"
        found_mdat |= kind == b"mdat"
        position += size
    if position != len(data) or not found_ftyp or not found_mdat:
        return None
    marker = b"pip2api-upload-" + uuid.uuid4().hex.encode("ascii")
    return data + struct.pack(">I4s", 8 + len(marker), b"free") + marker


def _allow_direct_media_fallback(host: str | None) -> bool:
    """Keep browser/upstream and local URLs on the account proxy."""
    if not host or host == "pippit.ai" or host.endswith(".pippit.ai"):
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host


def _download(source: str, kind: str, proxy_url: str = "") -> tuple[bytes, str, str]:
    if source.startswith("data:"):
        header, separator, payload = source.partition(",")
        if not separator or ";base64" not in header:
            raise MediaError("media data URL must be base64 encoded")
        mime = header[5:].split(";", 1)[0].lower()
        try:
            data = base64.b64decode(payload, validate=True)
        except ValueError as exc:
            raise MediaError("media data URL contains invalid base64") from exc
        filename = kind + MIME_EXTENSIONS.get(mime, mimetypes.guess_extension(mime) or ".bin")
    elif source.startswith(("https://", "http://")):
        parsed = urlsplit(source)
        if not parsed.hostname or parsed.username or parsed.password:
            raise MediaError("media URL is invalid")
        if not proxy_url:
            raise MediaError("account proxy is required for media download")
        # Requests' socks5h form resolves the destination through the same
        # account proxy that Chromium uses for Pippit traffic.
        proxy = proxy_url.replace("socks5://", "socks5h://", 1)
        account_route = {"http": proxy, "https": proxy}
        routes = [("account proxy", account_route), ("account proxy", account_route)]
        # Caller-owned public media can use a direct route if the account proxy
        # repeatedly fails; Pippit and local hosts never use that route.
        direct_allowed = _allow_direct_media_fallback(parsed.hostname)
        direct_first = False
        if direct_allowed:
            with _MEDIA_ROUTE_LOCK:
                direct_first = (parsed.hostname in _DIRECT_FIRST_MEDIA_HOSTS or
                                _DIRECT_MEDIA_UNTIL.get(parsed.hostname, 0) > time.monotonic())
            direct_route = ("direct media fallback", {})
            # A short direct-route interruption must not leave a caller-owned
            # media host at the mercy of a consistently timing-out proxy.
            routes = ([direct_route] + routes + [direct_route]) if direct_first else (routes + [direct_route])
        for index, (route_name, route_proxy) in enumerate(routes):
            report("download_proxy" if route_proxy else "download_direct")
            session = requests.Session()
            session.trust_env = False
            try:
                with session.get(source, timeout=(remaining(10), remaining(45 if route_proxy else 60)), stream=True,
                                 proxies=route_proxy,
                                 allow_redirects=bool(route_proxy),
                                 headers={"User-Agent": "Mozilla/5.0"}) as response:
                    if not route_proxy and 300 <= response.status_code < 400:
                        raise MediaError("direct media fallback redirected; account proxy is required")
                    response.raise_for_status()
                    chunks = []
                    total = 0
                    for chunk in response.iter_content(64 * 1024):
                        remaining()
                        total += len(chunk)
                        if total > MAX_MEDIA_BYTES:
                            raise MediaError("reference media exceeds 200 MB")
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    mime = response.headers.get("Content-Type", "application/octet-stream").split(";", 1)[0].lower()
                    filename = Path(parsed.path).name or kind + MIME_EXTENSIONS.get(mime, ".bin")
                    if direct_allowed:
                        with _MEDIA_ROUTE_LOCK:
                            if route_proxy:
                                _DIRECT_MEDIA_UNTIL.pop(parsed.hostname, None)
                            else:
                                _DIRECT_MEDIA_UNTIL[parsed.hostname] = time.monotonic() + 120
                    break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                    requests.exceptions.ChunkedEncodingError) as exc:
                if direct_allowed and not route_proxy:
                    with _MEDIA_ROUTE_LOCK:
                        _DIRECT_MEDIA_UNTIL.pop(parsed.hostname, None)
                if index == len(routes) - 1:
                    raise MediaError(f"media download failed via {route_name}: {type(exc).__name__}") from exc
                time.sleep(0.5 * (index + 1))
            except requests.exceptions.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if direct_allowed and not route_proxy and index < len(routes) - 1:
                    with _MEDIA_ROUTE_LOCK:
                        _DIRECT_MEDIA_UNTIL.pop(parsed.hostname, None)
                    continue
                if status not in {429, 500, 502, 503, 504} or index == len(routes) - 1:
                    raise MediaError(f"media download failed via {route_name}: HTTP {status}") from exc
                time.sleep(0.5 * (index + 1))
            except requests.RequestException as exc:
                if direct_allowed and not route_proxy and index < len(routes) - 1:
                    with _MEDIA_ROUTE_LOCK:
                        _DIRECT_MEDIA_UNTIL.pop(parsed.hostname, None)
                    continue
                raise MediaError(f"media download failed via {route_name}: {type(exc).__name__}") from exc
            except MediaError as exc:
                if direct_first and index < len(routes) - 1 and "direct media fallback redirected" in str(exc):
                    with _MEDIA_ROUTE_LOCK:
                        _DIRECT_MEDIA_UNTIL.pop(parsed.hostname, None)
                    continue
                raise
            finally:
                session.close()
    else:
        raise MediaError("media must be an HTTPS URL, HTTP URL, data URL, or Pippit asset ID")
    if not data:
        raise MediaError("reference media is empty")
    if len(data) > MAX_MEDIA_BYTES:
        raise MediaError("reference media exceeds 200 MB")
    if not mime.startswith({"images": "image/", "videos": "video/", "audios": "audio/"}[kind]):
        guessed = mimetypes.guess_type(filename)[0] or ""
        if not guessed.startswith({"images": "image/", "videos": "video/", "audios": "audio/"}[kind]):
            raise MediaError(f"{kind} reference has the wrong content type")
        mime = guessed
    return data, mime, filename


def upload_media(source: str, kind: str, *, browser: CDPBrowser,
                 proxy_url: str = "") -> dict[str, Any]:
    if source.startswith("pippit:"):
        asset_id = source.removeprefix("pippit:").strip("/")
        if not asset_id:
            raise MediaError("Pippit asset ID is empty")
        return {"pippit_asset_id": asset_id}
    data, mime, filename = _download(source, kind, proxy_url)
    return upload_media_bytes(data, mime, filename, kind, browser=browser)


def upload_media_bytes(data: bytes, mime: str, filename: str, kind: str, *,
                       browser: CDPBrowser) -> dict[str, Any]:
    suffix = Path(filename).suffix.lower() or MIME_EXTENSIONS.get(mime, ".bin")
    if kind == "images" and len(data) > MAX_BROWSER_IMAGE_BYTES:
        data, mime, suffix = _prepare_browser_image(data, mime)
    try:
        with tempfile.TemporaryDirectory(prefix="pip2api-media-") as root:
            path = Path(root) / (kind + suffix)
            path.write_bytes(data)
            incomplete_retries = 0
            unique_retry = False
            while True:
                remaining()
                try:
                    result = browser.upload_file(path)
                    break
                except BrowserRejected as exc:
                    if not str(exc).startswith("Pippit ret=1:") or unique_retry:
                        raise
                    variant = (_unique_image_copy(data, mime) if kind == "images"
                               else _unique_mp4_copy(data, mime) if kind == "videos" else None)
                    if variant is None:
                        raise
                    data = variant
                    unique_retry = True
                    path = Path(root) / (kind + "-unique" + suffix)
                    path.write_bytes(data)
                except BrowserError as exc:
                    # The browser sometimes completes cloud chunks without ever
                    # calling asset/create_v2. No generation has been submitted;
                    # retrying this media registration once cannot duplicate a video.
                    if "asset creation did not complete" not in str(exc) or incomplete_retries:
                        raise
                    incomplete_retries += 1
                    path = Path(root) / (kind + "-retry" + suffix)
                    path.write_bytes(data)
    except BrowserError as exc:
        raise MediaError(f"Pippit web upload failed: {exc}") from exc
    asset_id = result.get("PippitAssetID") or result.get("pippit_asset_id")
    if not asset_id:
        raise MediaError("Pippit web upload returned no PippitAssetID")
    return {"pippit_asset_id": asset_id,
            "asset_id": result.get("SourceID") or result.get("asset_id") or "",
            "mime": mime, "bytes": len(data), "md5": hashlib.md5(data).hexdigest()}
