"""Real-time ring and motion binary sensors, fed by MQTT push events.

These are the only entities that do not poll: the doorbell announces a press
and a detected motion over MQTT the moment it happens, which is seconds
faster than the polled last-event sensor. Everything else keeps polling, so
a dead MQTT connection degrades to the old behaviour rather than to nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from qubopy.devices import QuboCamera

from . import QuboRuntime, qubo_device_info
from .const import DOMAIN, SIGNAL_EVENT, UNIQUE_ID_PREFIX
from .events import MOTION, RING_ENDED, RING_STARTED

_LOGGER = logging.getLogger(__name__)

# How long a ring stays "on" if the call never resolves to idle (answered via
# the app, connection dropped, ...), and how long a motion pulse lasts; MQTT
# reports the start of a detection but no matching end.
RING_TIMEOUT_SECONDS = 120
MOTION_TIMEOUT_SECONDS = 60


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Qubo ring and motion binary sensors."""
    runtime: QuboRuntime = hass.data[DOMAIN][entry.entry_id]
    cameras = [d for d in runtime.devices.values() if isinstance(d, QuboCamera)]
    async_add_entities(
        [QuboRingSensor(runtime, cam) for cam in cameras]
        + [QuboMotionSensor(runtime, cam) for cam in cameras]
    )


class _PulseBinarySensor(BinarySensorEntity):
    """Base for sensors driven by MQTT events with a timed switch-off."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _timeout_seconds = MOTION_TIMEOUT_SECONDS

    def __init__(self, runtime: QuboRuntime, device: QuboCamera) -> None:
        self._runtime = runtime
        self._device = device
        self._attr_device_info = qubo_device_info(device)
        self._attr_is_on = False
        self._off_at: Callable[[], None] | None = None
        self._last_seen: datetime | None = None
        self._details: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        """Subscribe to this entry's MQTT event signal."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_EVENT.format(entry_id=self._runtime.entry_id), self._handle
            )
        )

    def _cancel_off(self) -> None:
        if self._off_at is not None:
            self._off_at()
            self._off_at = None

    def _schedule_off(self) -> None:
        self._cancel_off()

        @callback
        def _off(_now: Any) -> None:
            self._off_at = None
            if self._attr_is_on:
                self._attr_is_on = False
                self.async_write_ha_state()

        self._off_at = async_call_later(self.hass, self._timeout_seconds, _off)

    def _turn_on(self, at_ms: int, details: dict[str, Any]) -> None:
        self._attr_is_on = True
        self._last_seen = (
            datetime.fromtimestamp(at_ms / 1000, tz=UTC)
            if at_ms
            else datetime.now(tz=UTC)
        )
        self._details = details
        self.async_write_ha_state()

    def _turn_off(self) -> None:
        self._cancel_off()
        if self._attr_is_on:
            self._attr_is_on = False
            self.async_write_ha_state()

    @callback
    def _handle(self, payload: dict[str, Any]) -> None:
        raise NotImplementedError

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose when the device last reported this, and how."""
        if self._last_seen is None:
            return {}
        return {"last_seen_at": self._last_seen.isoformat(), **self._details}


class QuboRingSensor(_PulseBinarySensor):
    """On while the doorbell is ringing; off when the call goes idle."""

    _attr_translation_key = "ring"
    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY
    _attr_icon = "mdi:doorbell"
    _timeout_seconds = RING_TIMEOUT_SECONDS

    def __init__(self, runtime: QuboRuntime, device: QuboCamera) -> None:
        super().__init__(runtime, device)
        self._attr_unique_id = f"{UNIQUE_ID_PREFIX}_{device.device_id}_ring"

    @callback
    def _handle(self, payload: dict[str, Any]) -> None:
        """React to ring start/end events for this doorbell."""
        if payload.get("device_uuid") != self._device.device_id:
            return
        kind = payload.get("kind")
        if kind == RING_STARTED:
            self._turn_on(
                int(payload.get("at_ms") or 0),
                {"transaction_uuid": payload.get("transaction_uuid") or None},
            )
            self._schedule_off()
        elif kind == RING_ENDED:
            self._turn_off()


class QuboMotionSensor(_PulseBinarySensor):
    """Pulse on a motion/person recording trigger from the doorbell.

    This reports the doorbell's recording triggers, so it only fires when
    motion/person recording is enabled in the Qubo app.
    """

    _attr_translation_key = "motion"
    _attr_device_class = BinarySensorDeviceClass.MOTION
    _timeout_seconds = MOTION_TIMEOUT_SECONDS

    def __init__(self, runtime: QuboRuntime, device: QuboCamera) -> None:
        super().__init__(runtime, device)
        self._attr_unique_id = f"{UNIQUE_ID_PREFIX}_{device.device_id}_motion"

    @callback
    def _handle(self, payload: dict[str, Any]) -> None:
        """React to motion/person causes for this doorbell."""
        if payload.get("device_uuid") != self._device.device_id:
            return
        if payload.get("kind") == MOTION:
            self._turn_on(
                int(payload.get("at_ms") or 0),
                {"cause": payload.get("cause") or None},
            )
            self._schedule_off()
