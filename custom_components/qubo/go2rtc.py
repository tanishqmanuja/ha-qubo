"""Talk to a local go2rtc instance for warm-up and local-first streaming.

go2rtc's ``/api/preload`` blocks until the producer is publishing, which for
the Qubo P2P exec source can take well over ten seconds - hence the generous
timeout, and hence warming on a ring/motion event rather than when a viewer
finally opens the dashboard. Every function here is best-effort: a missing or
unreachable go2rtc must never break the cloud path.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

_LOGGER = logging.getLogger(__name__)

PRELOAD_TIMEOUT_SECONDS = 45
RTSP_PORT = 8554


def discover_stream(
    streams_payload: Any, device_uuid: str = "", configured: str = ""
) -> str | None:
    """Find this doorbell's stream name in a go2rtc ``/api/streams`` payload.

    Users name their go2rtc streams whatever they like, so requiring one exact
    name would make the local path useless to most of them. In order: a stream
    whose producer command mentions this device's UUID (the documented exec
    line carries ``QDEVICE=<uuid>``), a single stream running a qubo client,
    then the configured name. ``None`` when nothing matches unambiguously -
    the caller then falls back to the cloud stream.
    """
    if not isinstance(streams_payload, dict):
        return None

    def producer_sources(stream_obj: Any) -> list[str]:
        # An active producer carries "source"; an idle one only "url".
        if not isinstance(stream_obj, dict):
            return []
        sources = []
        for prod in stream_obj.get("producers") or []:
            if isinstance(prod, dict):
                sources.append(str(prod.get("source") or prod.get("url") or ""))
        return sources

    if device_uuid:
        for name, obj in streams_payload.items():
            if any(device_uuid in src for src in producer_sources(obj)):
                return str(name)

    qubo_streams = [
        str(name)
        for name, obj in streams_payload.items()
        if any("qubo" in src.lower() for src in producer_sources(obj))
    ]
    if len(qubo_streams) == 1:
        return qubo_streams[0]

    if configured and configured in streams_payload:
        return configured
    return None


def stream_is_publishing(streams_payload: Any, stream: str) -> bool:
    """True when go2rtc already has media flowing for this stream.

    An idle producer entry carries only its ``url``; a publishing one also
    carries ``medias``/``sdp``. Opening an RTSP session against a stream that
    is not publishing yet makes HA's stream worker fail with "invalid data",
    so callers warm first and check this.
    """
    if not isinstance(streams_payload, dict):
        return False
    obj = streams_payload.get(stream)
    if not isinstance(obj, dict):
        return False
    for prod in obj.get("producers") or []:
        if isinstance(prod, dict) and ("medias" in prod or "sdp" in prod):
            return True
    return False


def producer_rtsp_url(streams_payload: Any, stream: str) -> str | None:
    """Return the producer's own RTSP URL when go2rtc is pulling this stream.

    When go2rtc's source for the stream is itself an RTSP URL (for example a
    MediaMTX publishing the doorbell), streaming from that URL directly is
    more robust than via go2rtc: MediaMTX holds reader sessions across
    publisher restarts, go2rtc's exec producer does not.
    """
    if not isinstance(streams_payload, dict):
        return None
    obj = streams_payload.get(stream)
    if not isinstance(obj, dict):
        return None
    for prod in obj.get("producers") or []:
        if not isinstance(prod, dict):
            continue
        for key in ("source", "url"):
            value = prod.get(key)
            if isinstance(value, str) and value.startswith("rtsp://"):
                return value
    return None


def local_stream_url(base_url: str, stream: str, streams_payload: Any) -> str | None:
    """Return the local RTSP URL if go2rtc knows this stream, else None.

    The streams payload is go2rtc's ``GET /api/streams`` response. Knowing the
    stream is enough: go2rtc starts the exec producer on demand when the
    first consumer attaches, warm or not.
    """
    if not isinstance(streams_payload, dict) or stream not in streams_payload:
        return None
    host = urlsplit(base_url).hostname
    if not host:
        return None
    return f"rtsp://{host}:{RTSP_PORT}/{quote(stream, safe='')}"


async def async_preload(
    session: aiohttp.ClientSession, base_url: str, stream: str
) -> bool:
    """Ask go2rtc to start (and hold) this stream's producer. Blocks."""
    url = f"{base_url.rstrip('/')}/api/preload?src={quote(stream, safe='')}&video=h264"
    try:
        async with session.request(
            "PUT", url, timeout=aiohttp.ClientTimeout(total=PRELOAD_TIMEOUT_SECONDS)
        ) as resp:
            if resp.status == 200:
                return True
            _LOGGER.warning(
                "Qubo go2rtc preload for %s returned HTTP %s", stream, resp.status
            )
    except Exception as err:  # noqa: BLE001 - warm-up is best-effort
        _LOGGER.warning("Qubo go2rtc preload for %s failed: %s", stream, err)
    return False


async def async_release(
    session: aiohttp.ClientSession, base_url: str, stream: str
) -> bool:
    """Release a preload. go2rtc answers 500 when nothing is preloaded."""
    url = f"{base_url.rstrip('/')}/api/preload?src={quote(stream, safe='')}"
    try:
        async with session.request(
            "DELETE", url, timeout=aiohttp.ClientTimeout(total=10)
        ) as resp:
            return resp.status == 200
    except Exception as err:  # noqa: BLE001 - releasing is best-effort
        _LOGGER.debug("Qubo go2rtc release for %s failed: %s", stream, err)
    return False


async def async_local_stream_url(
    session: aiohttp.ClientSession, base_url: str, stream: str
) -> str | None:
    """Return the local RTSP URL when go2rtc is reachable and knows the stream."""
    resolved = await async_resolve_stream(session, base_url, stream)
    if resolved is None:
        return None
    return local_stream_url(base_url, resolved, {resolved: {}})


async def async_fetch_streams(
    session: aiohttp.ClientSession, base_url: str
) -> Any:
    """GET /api/streams, or None when go2rtc is unreachable."""
    try:
        async with session.get(
            f"{base_url.rstrip('/')}/api/streams",
            timeout=aiohttp.ClientTimeout(total=3),
        ) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except Exception:  # noqa: BLE001 - caller falls back to the cloud stream
        return None


async def async_resolve_stream(
    session: aiohttp.ClientSession,
    base_url: str,
    configured: str = "",
    device_uuid: str = "",
) -> str | None:
    """Resolve the go2rtc stream name for a doorbell (see discover_stream)."""
    payload = await async_fetch_streams(session, base_url)
    return discover_stream(payload, device_uuid=device_uuid, configured=configured)
