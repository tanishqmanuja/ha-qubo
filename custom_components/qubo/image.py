"""Visitor snapshot image, from the MQTT snapshot event or the VMS history.

A press makes the cloud publish a snapshot a few seconds later. Downloading
that still does not open a live stream, so dashboard previews stay cheap and
do not contend with a viewer.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import aiohttp
from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from qubopy.devices import QuboCamera

from . import QuboRuntime, qubo_device_info
from .const import DOMAIN, SIGNAL_EVENT, UNIQUE_ID_PREFIX
from .events import SNAPSHOT

_LOGGER = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 10 * 1024 * 1024
JPEG_MAGIC = b"\xff\xd8\xff"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Qubo visitor snapshot images."""
    runtime: QuboRuntime = hass.data[DOMAIN][entry.entry_id]
    cameras = [d for d in runtime.devices.values() if isinstance(d, QuboCamera)]
    async_add_entities(QuboVisitorImageEntity(hass, runtime, cam) for cam in cameras)


class QuboVisitorImageEntity(ImageEntity):
    """Latest visitor snapshot reported by a doorbell."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_visitor"
    _attr_content_type = "image/jpeg"

    def __init__(
        self, hass: HomeAssistant, runtime: QuboRuntime, device: QuboCamera
    ) -> None:
        # ImageEntity.__init__ sets up its client and the access-token
        # bookkeeping its properties rely on; skipping it raises
        # AttributeError when HA adds the entity.
        ImageEntity.__init__(self, hass)
        self._runtime = runtime
        self._device = device
        self._attr_unique_id = f"{UNIQUE_ID_PREFIX}_{device.device_id}_last_visitor"
        self._attr_device_info = qubo_device_info(device)
        self._cached_image: bytes | None = None
        self._attr_image_last_updated: datetime | None = None

    async def async_added_to_hass(self) -> None:
        """Subscribe to snapshot events for this entry."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_EVENT.format(entry_id=self._runtime.entry_id), self._handle
            )
        )

    @callback
    def _handle(self, payload: dict[str, Any]) -> None:
        """Schedule a download when this doorbell publishes a snapshot."""
        if payload.get("device_uuid") != self._device.device_id:
            return
        if payload.get("kind") != SNAPSHOT:
            return
        url = payload.get("snapshot_url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return
        self.hass.async_create_background_task(
            self._async_download(url), "qubo_visitor_snapshot"
        )

    async def _async_download(self, url: str) -> bool:
        """Download and validate one snapshot; the URL is never logged."""
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug(
                        "Qubo %s: snapshot download HTTP %s", self._device.name, resp.status
                    )
                    return False
                content = await resp.read()
        except Exception as err:  # noqa: BLE001 - preview is best-effort
            _LOGGER.debug("Qubo %s: snapshot download failed: %s", self._device.name, err)
            return False
        if (
            not content
            or len(content) > MAX_IMAGE_BYTES
            or content[:3] != JPEG_MAGIC
        ):
            _LOGGER.debug("Qubo %s: snapshot was not a JPEG", self._device.name)
            return False
        self._cached_image = content
        self._attr_image_last_updated = datetime.now(tz=UTC)
        self.async_write_ha_state()
        return True

    async def async_image(self) -> bytes | None:
        """Return the newest snapshot, falling back to the cloud history."""
        if self._cached_image is not None:
            return self._cached_image
        events = await self._runtime.api.fetch_doorbell_events(
            self._device.unit_id, self._device.device_id
        )
        for event in events:
            if event.snapshot_url and await self._async_download(event.snapshot_url):
                return self._cached_image
        return None
