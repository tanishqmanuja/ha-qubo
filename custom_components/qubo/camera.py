"""Camera entity for Qubo cameras and video doorbells (HCP/HCO/HCD series)."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from qubopy.devices import QuboCamera

from . import QuboCoordinator, QuboRuntime, _async_preload_go2rtc, qubo_device_info
from .const import (
    CONF_GO2RTC_STREAM,
    CONF_GO2RTC_URL,
    DOMAIN,
    STREAM_QUALITY,
    UNIQUE_ID_PREFIX,
)
from .go2rtc import (
    async_fetch_streams,
    discover_stream,
    local_stream_url,
    producer_rtsp_url,
    stream_is_publishing,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Qubo camera entities."""
    runtime: QuboRuntime = hass.data[DOMAIN][entry.entry_id]
    cameras = [d for d in runtime.devices.values() if isinstance(d, QuboCamera)]
    async_add_entities(QuboCameraEntity(runtime, cam) for cam in cameras)


class QuboCameraEntity(CoordinatorEntity[QuboCoordinator], Camera):
    """A Qubo camera whose live stream is relayed through the Qubo cloud.

    The cloud mints a single-consumer RTSPS URL per session, so a fresh URL is
    requested every time a viewer attaches and nothing is cached.
    """

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, runtime: QuboRuntime, device: QuboCamera) -> None:
        super().__init__(runtime.coordinator)
        # CoordinatorEntity.__init__ does not chain, but Camera.__init__ sets up
        # the state the webrtc provider bookkeeping depends on.
        Camera.__init__(self)
        # The doorbell's P2P session restarts every few minutes, resetting
        # RTP timestamps; wallclock timestamps keep HA's demuxer monotonic
        # across those restarts instead of timing out on the discontinuity.
        # The extra part wait covers the doorbell's long keyframe interval.
        self.stream_options = {
            "rtsp_transport": "tcp",
            "extra_part_wait_time": 4.0,
            "use_wallclock_as_timestamps": True,
        }
        self._runtime = runtime
        self._device = device
        self._attr_unique_id = f"{UNIQUE_ID_PREFIX}_{device.device_id}_camera"
        self._attr_device_info = qubo_device_info(device)

    async def stream_source(self) -> str | None:
        """Prefer the local go2rtc stream, falling back to a cloud URL.

        Home Assistant calls ``stream_source()``; older versions
        called ``async_stream_source()``, kept below as an alias.

        When a go2rtc URL is configured and that go2rtc knows the doorbell
        stream, serve its local RTSP URL: go2rtc starts the P2P producer on
        demand and fans it out to every viewer. Otherwise mint a fresh cloud
        single-consumer URL exactly as before.
        """
        go2rtc_url = str(self._runtime.configured_options.get(CONF_GO2RTC_URL) or "").strip()
        if go2rtc_url:
            configured_stream = str(
                self._runtime.configured_options.get(CONF_GO2RTC_STREAM) or ""
            ).strip()
            session = async_get_clientsession(self.hass)
            payload = await async_fetch_streams(session, go2rtc_url)
            stream = discover_stream(
                payload,
                device_uuid=self._device.device_id,
                configured=configured_stream,
            )
            if stream:
                if not stream_is_publishing(payload, stream):
                    # Cold: HA's worker fails to open a stream that is not
                    # publishing yet, so give the producer a bounded head
                    # start before handing over the local URL. HA allows
                    # 10s for stream_source; a typical warm-up takes ~4s.
                    # Go through the runtime helper, not a raw PUT: every
                    # preload replaces go2rtc's preload consumer and thus
                    # restarts the producer, so concurrent callers (still
                    # image grabs, retries) must share one attempt instead
                    # of restarting the handshake forever.
                    try:
                        await asyncio.wait_for(
                            _async_preload_go2rtc(
                                self.hass,
                                self._runtime,
                                device_uuid=self._device.device_id,
                            ),
                            timeout=6,
                        )
                    except TimeoutError:
                        pass
                upstream = producer_rtsp_url(payload, stream)
                if upstream:
                    return upstream
                return local_stream_url(go2rtc_url, stream, payload)

        try:
            url = await self._device.client.get_live_stream_url(
                unit_uuid=self._device.unit_id,
                device_uuid=self._device.device_id,
                device_type=self._device.info.device_type,
                quality=STREAM_QUALITY,
                user_app_id=self._runtime.stream_user_app_id,
            )
        except Exception as err:  # noqa: BLE001 - Home Assistant shows an idle frame
            _LOGGER.warning(
                "Qubo %s: could not start stream: %s", self._device.name, err
            )
            return None
        return url or None

    # Older Home Assistant versions call the coroutine form.
    async_stream_source = stream_source

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Return the reported network and storage telemetry."""
        reported = self._device.reported_state
        return {
            "ip_address": self._device.lan_ip_address or None,
            "wifi_ssid": self._device.wifi_ssid or None,
            "wifi_signal": self._device.wifi_rssi,
            "night_mode": self._device.night_mode,
            "privacy_mode": self._device.is_privacy_mode_on,
            "sd_card_status": self._device.sd_card_status or None,
            "sd_free_mb": self._device.sd_storage_free_mb,
            "sd_total_mb": self._device.sd_storage_total_mb,
            "streaming": reported.get("streamControl_streamState"),
        }
