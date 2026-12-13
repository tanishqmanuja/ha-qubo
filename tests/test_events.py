"""Run with `python tests/test_events.py` or `pytest tests/`.

Pins the interpretation of Qubo MQTT push events. The fixtures are the exact
service/event/parameter shapes a Video Doorbell Pro published when a visitor
rang it (captured live, identifiers anonymised, snapshot URL stubbed): a ring
is a sequence of events, and the sensor must turn on at the first of them
and off when the call goes idle - not on any single keyword.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components" / "qubo")
)

from events import MOTION, RING_ENDED, RING_STARTED, SNAPSHOT, classify_mqtt_event  # noqa: E402
from shadow import parse_vms_events  # noqa: E402

DEV = "808dacab-0000-4000-8000-000000000001"
TXN = "d6dfc6a7-0000-4000-8000-000000000001_1797148159496"
SNAP_URL = "https://example.invalid/snapshot.jpg?sig=x"


def _classify(service, event, params):
    return classify_mqtt_event(DEV, service, event, params)


def test_a_ring_sequence_starts_and_ends() -> None:
    started = [
        ("call", "incomingCall", {"timestamp": "1797148160489", "vmsTransactionId": TXN}),
        ("call", "stateChanged", {"state": "ringing"}),
        ("doorbell", "doorbellPressed", {"timestamp": "1797148163272", "vmsTransactionId": TXN}),
    ]
    for service, event, params in started:
        got = _classify(service, event, params)
        assert got is not None and got.kind == RING_STARTED, (service, event, got)
        assert got.device_uuid == DEV

    ended = [
        ("call", "missedCall", {"timestamp": "1797148183346", "vmsTransactionId": TXN}),
        ("call", "stateChanged", {"state": "idle"}),
    ]
    for service, event, params in ended:
        got = _classify(service, event, params)
        assert got is not None and got.kind == RING_ENDED, (service, event, got)


def test_transaction_and_timestamp_are_carried() -> None:
    got = _classify(
        "doorbell",
        "doorbellPressed",
        {"timestamp": "1797148163272", "vmsTransactionId": TXN},
    )
    assert got is not None
    assert got.transaction_uuid == TXN
    assert got.at_ms == 1797148163272


def test_only_motion_causes_are_motion() -> None:
    for cause in ("MOTION_DETECTED", "PERSON_DETECTED"):
        got = _classify(
            "recordingControl",
            "stateChanged",
            {"cause": cause, "record": "start"},
        )
        assert got is not None and got.kind == MOTION and got.cause == cause

    # The press itself also starts a recording; that is a ring, not motion.
    assert _classify(
        "recordingControl",
        "stateChanged",
        {"cause": "DOORBELL_PRESSED", "record": "start"},
    ) is None
    # A stop, or an unknown cause, is not a detection.
    assert _classify(
        "recordingControl",
        "stateChanged",
        {"cause": "MOTION_DETECTED", "record": "stop"},
    ) is None


def test_snapshot_url_is_extracted_and_validated() -> None:
    got = _classify("call", "snapshotAvailable", {"snapshotUrl": SNAP_URL})
    assert got is not None and got.kind == SNAPSHOT
    assert got.snapshot_url == SNAP_URL

    assert _classify("call", "snapshotAvailable", {"snapshotUrl": "ftp://x/y.jpg"}) is None
    assert _classify("call", "snapshotAvailable", {}) is None
    assert _classify("call", "snapshotAvailable", None) is None


def test_unrelated_events_are_ignored() -> None:
    assert _classify("heartbeat", None, {}) is None
    assert _classify("p2pStreaming", "p2pCallStarted", {"sessionId": "x"}) is None
    assert _classify("doorbell", "visitorAtDoor", {"timestamp": "1797148163242"}) is None
    assert _classify("call", "stateChanged", {"state": "answered"}) is None
    assert _classify(None, None, None) is None


def test_vms_snapshot_url_is_captured_when_present() -> None:
    payload = [
        {
            "transactionUUID": TXN,
            "createdTimestamp": 1797148160489,
            "closedTimestamp": 1797148183346,
            "callStatus": "MISSED",
            "isRecorded": True,
            "snapshot": {"downloadURL": SNAP_URL},
        },
        {
            "transactionUUID": "older-event",
            "createdTimestamp": 1797148000000,
            "closedTimestamp": 1797148001000,
            "callStatus": "ANSWERED",
            "isRecorded": False,
            "snapshot": {"contentUUID": "69badc31-0000-4000-8000-000000000001"},
        },
    ]
    events = parse_vms_events(payload)
    assert len(events) == 2
    assert events[0].snapshot_url == SNAP_URL
    assert events[0].has_snapshot is True
    # A snapshot object without a download URL still counts as having one.
    assert events[1].snapshot_url is None
    assert events[1].has_snapshot is True


if __name__ == "__main__":
    for _name, _func in sorted(globals().items()):
        if _name.startswith("test_"):
            _func()
            print(f"ok  {_name}")
    print("all passed")
