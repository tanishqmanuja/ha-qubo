"""Qubo integration for Home Assistant.

Built on qubopy for everything it does correctly: authentication and token
refresh, device discovery, typed device objects and shadow parsing. The few
endpoints it gets wrong live in :mod:`.api`.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from datetime import timedelta

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from qubopy import QuboAuth, QuboClient, QuboMqttListener
from qubopy.devices import QuboDevice
from qubopy.exceptions import QuboAuthError, QuboCommandError, QuboConnectionError

from .api import QuboApi
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_DEVICE_NAME,
    CONF_GO2RTC_STREAM,
    CONF_GO2RTC_URL,
    CONF_LOGIN_DEVICE_ID,
    CONF_MOBILE_DEVICE_ID,
    CONF_REFRESH_TOKEN,
    CONF_USER_UUID,
    DEFAULT_DEVICE_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    GO2RTC_PRELOAD_COOLDOWN_SECONDS,
    SIGNAL_EVENT,
)
from .events import MOTION, RING_STARTED, classify_mqtt_event
from .go2rtc import async_preload, async_release, async_resolve_stream

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.LOCK,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.CAMERA,
    Platform.IMAGE,
    Platform.SWITCH,
    Platform.BUTTON,
]

# Mobile entries are not controllable hardware; they exist only to supply the
# userAppID the cloud stream manager requires when minting a stream URL.
MOBILE_DEVICE_TYPE = "mobile"
MOBILE_NAME_PREFIX = "MobileApp_"


def qubo_device_info(device: QuboDevice) -> DeviceInfo:
    """Build Home Assistant device registry info for a Qubo device."""
    return DeviceInfo(
        identifiers={(DOMAIN, device.device_id)},
        name=device.name,
        manufacturer="Qubo (Hero Electronix)",
        model=device.model or None,
        sw_version=device.info.device_type or None,
    )


async def _async_login(auth: QuboAuth, entry: ConfigEntry) -> None:
    """Authenticate against the Qubo cloud using the configured login label."""
    await auth.login_with_email(
        entry.data[CONF_EMAIL],
        entry.data[CONF_PASSWORD],
        device_attribute=entry.options.get(CONF_DEVICE_NAME, DEFAULT_DEVICE_NAME),
    )


def _persist_tokens(hass: HomeAssistant, entry: ConfigEntry, auth: QuboAuth) -> None:
    """Write rotated tokens back to the config entry."""
    tokens = auth.tokens
    if tokens is None:
        return
    data = {
        **entry.data,
        CONF_ACCESS_TOKEN: tokens.access_token,
        CONF_REFRESH_TOKEN: tokens.refresh_token,
        CONF_USER_UUID: tokens.user_uuid,
    }
    if data != entry.data:
        hass.config_entries.async_update_entry(entry, data=data)


def _mobile_device_id(devices: list[QuboDevice], stored: str | None) -> str | None:
    """Pick the source device id to use as userAppID when minting stream URLs.

    The stream manager only accepts a source device id already registered
    against the account, so reuse the stored one when we have it and otherwise
    read it off a paired mobile app device name.
    """
    if stored:
        return stored
    for device in devices:
        name = device.name or ""
        if name.startswith(MOBILE_NAME_PREFIX):
            return name[len(MOBILE_NAME_PREFIX) :]
    return None


class QuboCoordinator(DataUpdateCoordinator[dict[str, QuboDevice]]):
    """Poll the v1 device shadow for the camera's reported attributes."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: QuboClient,
        devices: dict[str, QuboDevice],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self.client = client
        self._devices = devices

    @property
    def devices(self) -> dict[str, QuboDevice]:
        """Return the discovered devices keyed by device uuid."""
        return self._devices

    async def _async_update_data(self) -> dict[str, QuboDevice]:
        try:
            return await self._async_poll()
        except QuboAuthError as err:
            _LOGGER.warning("Qubo session rejected, re-authenticating: %s", err)
            try:
                await _async_login(self.client.auth, self.config_entry)
            except (QuboAuthError, QuboConnectionError) as login_err:
                raise UpdateFailed(f"Qubo login failed: {login_err}") from login_err
            return await self._async_poll()

    async def _async_poll(self) -> dict[str, QuboDevice]:
        for device in self._devices.values():
            try:
                await device.refresh()
            except QuboAuthError:
                raise
            except Exception as err:  # noqa: BLE001 - one dead device must not stall the rest
                _LOGGER.debug("Qubo %s refresh failed: %s", device.name, err)
        _persist_tokens(self.hass, self.config_entry, self.client.auth)
        return self._devices


class QuboRuntime:
    """Everything a platform needs, resolved once during setup."""

    def __init__(
        self,
        auth: QuboAuth,
        client: QuboClient,
        coordinator: QuboCoordinator,
        stream_user_app_id: str | None,
        configured_options: dict,
        entry_id: str = "",
    ) -> None:
        self.auth = auth
        self.client = client
        self.coordinator = coordinator
        self.api = QuboApi(client)
        self.stream_user_app_id = stream_user_app_id
        self.configured_options = dict(configured_options)
        self.entry_id = entry_id
        self.mqtt_listener: QuboMqttListener | None = None
        self.go2rtc_preload_task: asyncio.Task[bool] | None = None
        self.go2rtc_last_preload_at: float = 0.0

    @property
    def devices(self) -> dict[str, QuboDevice]:
        """Return the discovered devices keyed by device uuid."""
        return self.coordinator.devices

    async def async_close(self) -> None:
        """Stop the push listener, then release the client."""
        if self.mqtt_listener is not None:
            try:
                await self.mqtt_listener.stop()
            except Exception as err:  # noqa: BLE001 - unload must not fail on this
                _LOGGER.debug("Qubo MQTT listener stop failed: %s", err)
            self.mqtt_listener = None
        await self.client.close()


async def _async_build_runtime(
    hass: HomeAssistant, entry: ConfigEntry
) -> QuboRuntime:
    """Create an authenticated client and discover the account's devices."""
    session = async_get_clientsession(hass)

    # The login source device id and the stream userAppID are deliberately kept
    # apart. Logging in under a paired phone's id would make this integration
    # share that app session, so tapping "Logout" on it in the Qubo app would
    # break Home Assistant. Minting streams, on the other hand, only accepts a
    # userAppID the cloud already knows about.
    login_id = entry.data.get(CONF_LOGIN_DEVICE_ID)
    if not login_id:
        login_id = secrets.token_hex(8)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_LOGIN_DEVICE_ID: login_id}
        )

    auth = QuboAuth(device_id=login_id, session=session)
    if entry.data.get(CONF_ACCESS_TOKEN):
        auth.set_tokens(
            access_token=entry.data[CONF_ACCESS_TOKEN],
            refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
            user_uuid=entry.data.get(CONF_USER_UUID, ""),
        )
    if not auth.is_authenticated:
        await _async_login(auth, entry)
        _persist_tokens(hass, entry, auth)

    client = QuboClient(auth, session=session)
    discovered = await client.get_all_devices()
    hardware = {
        d.device_id: d for d in discovered if d.info.device_type != MOBILE_DEVICE_TYPE
    }

    stream_id = _mobile_device_id(discovered, entry.data.get(CONF_MOBILE_DEVICE_ID))
    if stream_id and entry.data.get(CONF_MOBILE_DEVICE_ID) != stream_id:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MOBILE_DEVICE_ID: stream_id}
        )

    coordinator = QuboCoordinator(hass, entry, client, hardware)
    return QuboRuntime(
        auth, client, coordinator, stream_id, entry.options, entry_id=entry.entry_id
    )


def _go2rtc_settings(
    runtime: QuboRuntime, base_url_override: str = "", stream_override: str = ""
) -> tuple[str, str]:
    """Resolve configured go2rtc base URL and optional stream override.

    An empty stream means "discover it from go2rtc" (see go2rtc.discover_stream).
    """
    base_url = (
        base_url_override.strip()
        or str(runtime.configured_options.get(CONF_GO2RTC_URL) or "").strip()
    )
    stream = stream_override.strip() or str(
        runtime.configured_options.get(CONF_GO2RTC_STREAM) or ""
    ).strip()
    return base_url, stream


async def _async_preload_go2rtc(
    hass: HomeAssistant,
    runtime: QuboRuntime,
    *,
    force: bool = False,
    base_url_override: str = "",
    stream_override: str = "",
    device_uuid: str = "",
) -> bool:
    """Warm this entry's local go2rtc stream, deduped and rate-limited.

    Automatic callers (ring/motion events) are held to a cooldown: every
    preload replaces go2rtc's preload consumer, which restarts the producer
    session, so a burst of events must not restart it repeatedly. The
    explicit service passes ``force`` and bypasses the cooldown.
    """
    base_url, configured_stream = _go2rtc_settings(
        runtime, base_url_override, stream_override
    )
    if not base_url:
        return False
    if runtime.go2rtc_preload_task is not None and not runtime.go2rtc_preload_task.done():
        return await runtime.go2rtc_preload_task
    now = time.monotonic()
    if not force and now - runtime.go2rtc_last_preload_at < GO2RTC_PRELOAD_COOLDOWN_SECONDS:
        return False
    runtime.go2rtc_last_preload_at = now
    session = async_get_clientsession(hass)

    async def _warm() -> bool:
        stream = stream_override.strip() or await async_resolve_stream(
            session, base_url, configured_stream, device_uuid=device_uuid
        )
        if stream is None:
            _LOGGER.warning(
                "Qubo could not find its stream in go2rtc; "
                "set the go2rtc stream name in the entry options"
            )
            return False
        return await async_preload(session, base_url, stream)

    task = hass.async_create_task(_warm(), "qubo_go2rtc_preload")
    runtime.go2rtc_preload_task = task
    try:
        return await task
    finally:
        if runtime.go2rtc_preload_task is task:
            runtime.go2rtc_preload_task = None


async def _async_release_go2rtc(
    hass: HomeAssistant,
    runtime: QuboRuntime,
    *,
    base_url_override: str = "",
    stream_override: str = "",
) -> bool:
    """Release this entry's go2rtc preload, if one is configured."""
    base_url, configured_stream = _go2rtc_settings(
        runtime, base_url_override, stream_override
    )
    if not base_url:
        return False
    runtime.go2rtc_last_preload_at = 0.0
    session = async_get_clientsession(hass)
    stream = stream_override.strip() or await async_resolve_stream(
        session, base_url, configured_stream
    )
    if stream is None:
        return False
    return await async_release(session, base_url, stream)


def _register_go2rtc_services(hass: HomeAssistant) -> None:
    """Expose warm/release as HA services any automation can call.

    This is what lets a user's own motion or presence sensor drive the
    warm-up instead of only the doorbell's ring: automations call
    ``qubo.preload_stream`` (and optionally ``qubo.release_stream``).
    """

    async def _handle_preload(call: ServiceCall) -> None:
        await _async_run_go2rtc_service(hass, call, preload=True)

    async def _handle_release(call: ServiceCall) -> None:
        await _async_run_go2rtc_service(hass, call, preload=False)

    schema = vol.Schema(
        {
            vol.Optional("stream"): str,
            vol.Optional("go2rtc_url"): str,
        }
    )
    if not hass.services.has_service(DOMAIN, "preload_stream"):
        hass.services.async_register(DOMAIN, "preload_stream", _handle_preload, schema=schema)
    if not hass.services.has_service(DOMAIN, "release_stream"):
        hass.services.async_register(DOMAIN, "release_stream", _handle_release, schema=schema)


async def _async_run_go2rtc_service(
    hass: HomeAssistant, call: ServiceCall, *, preload: bool
) -> None:
    """Warm or release the go2rtc stream for every configured entry."""
    runtimes: list[QuboRuntime] = list(hass.data.get(DOMAIN, {}).values())
    base_override = str(call.data.get("go2rtc_url") or "")
    stream_override = str(call.data.get("stream") or "")
    configured = any(
        base_override.strip()
        or str(r.configured_options.get(CONF_GO2RTC_URL) or "").strip()
        for r in runtimes
    )
    if not configured:
        _LOGGER.warning(
            "Qubo go2rtc %s requested but no go2rtc_url is configured "
            "(entry Configure dialog, or pass go2rtc_url to the service)",
            "preload" if preload else "release",
        )
        return
    for runtime in runtimes:
        if preload:
            # Not forced: automations fire this on every motion edge, and a
            # preload PUT restarts go2rtc's producer session. The helper's
            # in-flight dedupe + cooldown make repeat calls no-ops while warm.
            await _async_preload_go2rtc(
                hass,
                runtime,
                base_url_override=base_override,
                stream_override=stream_override,
            )
        else:
            await _async_release_go2rtc(
                hass, runtime, base_url_override=base_override, stream_override=stream_override
            )


async def _async_start_mqtt_listener(
    hass: HomeAssistant, entry: ConfigEntry, runtime: QuboRuntime
) -> None:
    """Subscribe to Qubo's MQTT push events, without letting it fail setup.

    Push is an enhancement over the poll backbone (ring/motion/snapshot
    timeliness), never a requirement for it: if the broker or subscription
    cannot be reached, log once and carry on polling.
    """
    units = sorted({d.unit_id for d in runtime.devices.values() if d.unit_id})
    if not units:
        _LOGGER.debug("Qubo has no unit to subscribe to for push events")
        return
    names = {d.device_id: d.name for d in runtime.devices.values()}
    signal = SIGNAL_EVENT.format(entry_id=entry.entry_id)

    def _on_event(ev: object) -> None:
        """Classify one push event and fan it out to the push entities."""
        classified = classify_mqtt_event(
            str(getattr(ev, "device_uuid", "") or ""),
            getattr(ev, "service", None),
            getattr(ev, "event_name", None),
            getattr(ev, "parameters", None),
        )
        if classified is None:
            return
        _LOGGER.info(
            "Qubo %s: %s",
            names.get(classified.device_uuid, classified.device_uuid),
            classified.kind.replace("_", " "),
        )
        payload = {
            "device_uuid": classified.device_uuid,
            "kind": classified.kind,
            "cause": classified.cause or None,
            "transaction_uuid": classified.transaction_uuid or None,
            "snapshot_url": classified.snapshot_url,
            "at_ms": classified.at_ms,
        }
        # The listener may call us off the event loop thread.
        hass.loop.call_soon_threadsafe(async_dispatcher_send, hass, signal, payload)
        if classified.kind in (RING_STARTED, MOTION):
            # Warm the local stream while somebody is actually at the door,
            # so opening a viewer does not pay the P2P handshake then.
            def _schedule_preload() -> None:
                hass.async_create_background_task(
                    _async_preload_go2rtc(
                        hass, runtime, device_uuid=classified.device_uuid
                    ),
                    "qubo_go2rtc_preload",
                )

            hass.loop.call_soon_threadsafe(_schedule_preload)

    async def _on_auth_failure() -> None:
        """Re-login when the push session is rejected; the listener retries."""
        try:
            await _async_login(runtime.auth, entry)
            _persist_tokens(hass, entry, runtime.auth)
            _LOGGER.info("Qubo push session re-authenticated")
        except Exception as err:  # noqa: BLE001 - listener keeps retrying
            _LOGGER.warning("Qubo push re-login failed: %s", err)

    listener = QuboMqttListener(
        runtime.client, unit_uuids=units, on_auth_failure=_on_auth_failure
    )
    listener.add_event_listener(_on_event)
    try:
        await listener.start()
        subscribed = await listener.wait_subscribed(timeout=10)
    except Exception as err:  # noqa: BLE001 - push must never gate the entry
        _LOGGER.warning("Qubo MQTT push unavailable, continuing with polling: %s", err)
        return
    runtime.mqtt_listener = listener
    if subscribed:
        _LOGGER.info("Qubo MQTT push subscribed for %d unit(s)", len(units))
    else:
        _LOGGER.warning("Qubo MQTT push did not confirm a subscription; polling continues")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Qubo from a config entry."""
    try:
        runtime = await _async_build_runtime(hass, entry)
    except QuboCommandError as err:
        # Qubo's cloud transiently returns HTTP 404 ERR_UNKNOWN_001 on
        # discovery during startup; retry that, but let other API errors
        # (e.g., permanent 400/405) fail setup instead of looping forever.
        if "ERR_UNKNOWN_001" not in str(err):
            raise
        _LOGGER.error("Qubo API error during setup: %s", err)
        raise ConfigEntryNotReady(f"Qubo API error during setup: {err}") from err
    except (QuboAuthError, QuboConnectionError, asyncio.TimeoutError) as err:
        _LOGGER.error("Could not connect to the Qubo cloud: %s", err)
        raise ConfigEntryNotReady(f"Could not connect to the Qubo cloud: {err}") from err

    try:
        await runtime.coordinator.async_config_entry_first_refresh()
    except UpdateFailed:
        # The lock and battery entities read the v2 shadow themselves, so carry
        # on without the camera attribute poll rather than failing the entry.
        _LOGGER.warning("Qubo camera attribute poll failed; continuing")

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime
    _register_go2rtc_services(hass)
    await _async_start_mqtt_listener(hass, entry, runtime)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when the user changes an option.

    This deliberately ignores changes to the entry's *data*. Token rotation
    writes fresh credentials back to entry.data roughly once an hour, and
    update listeners fire for that too, so reloading unconditionally bounced
    every platform and made the entities briefly unavailable.
    """
    runtime: QuboRuntime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None or dict(entry.options) == runtime.configured_options:
        return
    runtime.configured_options = dict(entry.options)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Qubo config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        runtime: QuboRuntime = hass.data[DOMAIN].pop(entry.entry_id)
        await runtime.async_close()
    return unloaded