"""Interpret Qubo MQTT push events.

Kept free of Home Assistant imports so it can be unit tested, in the same
spirit as :mod:`.shadow`. The shapes below were captured live from a Video
Doorbell Pro (Oct 2026): a physical press produces, in order,
``call/incomingCall``, ``call/stateChanged(ringing)``,
``doorbell/doorbellPressed``, ``recordingControl/stateChanged``
(``cause=DOORBELL_PRESSED``), ``call/snapshotAvailable`` and finally
``call/missedCall`` + ``call/stateChanged(idle)`` when nobody answers.

Only the handful of events this integration acts on are classified; everything
else (heartbeats, live-view starts, lock telemetry) returns ``None``.
"""

from __future__ import annotations

from typing import NamedTuple

__all__ = ["ClassifiedEvent", "classify_mqtt_event"]

# recordingControl causes that mean somebody (or something) was detected, as
# opposed to DOORBELL_PRESSED. These only fire when the corresponding
# recording trigger is enabled in the Qubo app.
MOTION_CAUSES = {"MOTION_DETECTED", "PERSON_DETECTED"}

RING_STARTED = "ring_started"
RING_ENDED = "ring_ended"
MOTION = "motion"
SNAPSHOT = "snapshot"


class ClassifiedEvent(NamedTuple):
    """One MQTT event reduced to what an entity can act on."""

    kind: str
    device_uuid: str
    transaction_uuid: str = ""
    cause: str = ""
    snapshot_url: str | None = None
    at_ms: int = 0


def _params(parameters: object) -> dict:
    return parameters if isinstance(parameters, dict) else {}


def _ms(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _http_url(value: object) -> str | None:
    """Return a snapshot URL only for http(s) strings; never log it."""
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    return None


def classify_mqtt_event(
    device_uuid: str,
    service: str | None,
    event_name: str | None,
    parameters: object,
) -> ClassifiedEvent | None:
    """Reduce one raw MQTT event to a ring/motion/snapshot signal, or None."""
    params = _params(parameters)
    base = {
        "device_uuid": device_uuid or "",
        "transaction_uuid": str(params.get("vmsTransactionId") or ""),
        "at_ms": _ms(params.get("timestamp")),
    }

    if service == "doorbell" and event_name == "doorbellPressed":
        return ClassifiedEvent(kind=RING_STARTED, **base)
    if service == "call" and event_name == "incomingCall":
        return ClassifiedEvent(kind=RING_STARTED, **base)
    if service == "call" and event_name == "stateChanged":
        state = str(params.get("state") or "")
        if state == "ringing":
            return ClassifiedEvent(kind=RING_STARTED, **base)
        if state == "idle":
            return ClassifiedEvent(kind=RING_ENDED, **base)
        return None
    if service == "call" and event_name == "missedCall":
        return ClassifiedEvent(kind=RING_ENDED, **base)
    if service == "call" and event_name == "snapshotAvailable":
        url = _http_url(params.get("snapshotUrl"))
        if url is None:
            return None
        return ClassifiedEvent(kind=SNAPSHOT, snapshot_url=url, **base)
    if (
        service == "recordingControl"
        and event_name == "stateChanged"
        and str(params.get("record") or "") == "start"
        and str(params.get("cause") or "") in MOTION_CAUSES
    ):
        return ClassifiedEvent(
            kind=MOTION, cause=str(params.get("cause")), **base
        )
    return None
