"""
droplink_service.py - Integration with the DropLink Server storage API.

Handles file upload (multipart/form-data), health checks, and safe HLS
playlist rewriting using the exact URLs DropLink returns for each segment.

The API key is read only from the environment (DROPLINK_API_KEY) and is
never logged, returned in responses, or embedded in frontend assets.
"""
import logging
from pathlib import Path
from typing import Optional

import httpx

from config import settings

logger = logging.getLogger("zeeflix.droplink")


class DropLinkError(Exception):
    pass


def _headers() -> dict:
    if not settings.DROPLINK_API_KEY:
        raise DropLinkError(
            "DROPLINK_API_KEY is not configured. Set it in Hugging Face Space Secrets."
        )
    return {"X-API-Key": settings.DROPLINK_API_KEY}


async def check_health() -> bool:
    url = settings.DROPLINK_BASE_URL + settings.DROPLINK_HEALTH_PATH
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            return resp.status_code == 200
    except httpx.HTTPError as exc:
        logger.warning("DropLink health check failed: %s", exc)
        return False


async def upload_file(path: Path, shorten: bool = False, timeout: float = 600.0) -> str:
    """
    Uploads a single file to DropLink Server and returns the exact `url`
    field from the successful JSON response. Raises DropLinkError on any
    failure (never fabricates a URL).
    """
    url = settings.DROPLINK_BASE_URL + settings.DROPLINK_UPLOAD_PATH
    headers = _headers()

    if not path.exists():
        raise DropLinkError(f"Local file missing before upload: {path.name}")

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            with open(path, "rb") as f:
                files = {"file": (path.name, f, "application/octet-stream")}
                data = {"shorten": "true" if shorten else "false"}
                resp = await client.post(url, headers=headers, files=files, data=data)
    except httpx.HTTPError as exc:
        raise DropLinkError(f"Network error uploading to DropLink: {exc}") from exc

    if resp.status_code == 401:
        raise DropLinkError("DropLink authentication failed (invalid API key)")
    if resp.status_code == 413:
        raise DropLinkError("DropLink rejected the file: exceeds its size limit")
    if resp.status_code == 429:
        raise DropLinkError("DropLink upload quota/rate limit reached")
    if resp.status_code >= 400:
        raise DropLinkError(f"DropLink upload failed with status {resp.status_code}: {resp.text[:300]}")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise DropLinkError(f"DropLink returned a non-JSON response: {exc}") from exc

    if not payload.get("success"):
        raise DropLinkError(f"DropLink reported failure: {payload}")

    returned_url = payload.get("url")
    if not returned_url:
        raise DropLinkError("DropLink response missing 'url' field")

    return returned_url


async def upload_hls_package(segment_paths: list[Path], playlist_path: Path) -> str:
    """
    Uploads every HLS .ts segment individually, rewrites the local playlist
    to reference the returned DropLink URLs, then uploads the rewritten
    playlist. Returns the playlist's DropLink URL.
    """
    segment_url_by_name: dict[str, str] = {}
    for seg in segment_paths:
        if seg.suffix != ".ts":
            continue
        returned_url = await upload_file(seg)
        segment_url_by_name[seg.name] = returned_url
        logger.info("Uploaded HLS segment %s -> %s", seg.name, returned_url)

    original_text = playlist_path.read_text()
    rewritten_lines = []
    for line in original_text.splitlines():
        stripped = line.strip()
        if stripped in segment_url_by_name:
            rewritten_lines.append(segment_url_by_name[stripped])
        else:
            rewritten_lines.append(line)
    rewritten_playlist_path = playlist_path.with_name("playlist_remote.m3u8")
    rewritten_playlist_path.write_text("\n".join(rewritten_lines) + "\n")

    playlist_url = await upload_file(rewritten_playlist_path)
    return playlist_url
