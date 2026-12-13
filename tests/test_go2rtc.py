"""Run with `python tests/test_go2rtc.py` or `pytest tests/`.

Pins the local go2rtc helper: which URL a stream request becomes, and that
preload/release hit the endpoints go2rtc actually exposes. The session is a
fake that records calls and replies with a canned status/payload.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components" / "qubo")
)

import go2rtc  # noqa: E402


class FakeResponse:
    def __init__(self, status: int = 200, payload=None) -> None:
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload


class FakeSession:
    def __init__(self, status: int = 200, payload=None) -> None:
        self.status = status
        self.payload = payload
        self.calls: list[tuple[str, str]] = []

    def request(self, method, url, timeout=None):
        self.calls.append((method, url))
        return FakeResponse(self.status)

    def get(self, url, timeout=None):
        self.calls.append(("GET", url))
        return FakeResponse(self.status, self.payload)


def test_discover_stream_by_device_uuid() -> None:
    # The documented exec line carries QDEVICE=<uuid>, so the producer source
    # in go2rtc's API names the right stream whatever the user called it.
    payload = {
        "front_door": {
            "producers": [
                {"source": "exec:sh -c \"QDEVICE=dev-123 python3 /config/qubo_p2p_client.py\""}
            ]
        },
        "garden": {"producers": [{"source": "rtsp://cam/1"}]},
    }
    assert go2rtc.discover_stream(payload, device_uuid="dev-123") == "front_door"


def test_discover_stream_by_unique_qubo_exec() -> None:
    payload = {
        "whatever_i_called_it": {
            "producers": [{"source": "exec:python3 /config/qubo_client.py - 49700"}]
        },
        "garden": {"producers": [{"source": "rtsp://cam/1"}]},
    }
    assert go2rtc.discover_stream(payload) == "whatever_i_called_it"


def test_discover_stream_matches_idle_producer_url() -> None:
    # An idle stream's producer carries the command under "url", not "source".
    payload = {
        "front_door": {
            "producers": [
                {"url": "exec:sh -c \"QDEVICE=dev-123 python3 /config/qubo_p2p_client.py\""}
            ]
        },
        "garden": {"producers": [{"url": "rtsp://cam/1"}]},
    }
    assert go2rtc.discover_stream(payload, device_uuid="dev-123") == "front_door"
    assert go2rtc.discover_stream(payload) == "front_door"


def test_discover_stream_falls_back_to_configured_name() -> None:
    payload = {
        "qubo_doorbell": {"producers": [{"source": "exec:python3 /qubo_x.py"}]},
        "other_qubo": {"producers": [{"source": "exec:python3 /qubo_y.py"}]},
    }
    # Two qubo-ish streams: ambiguous by discovery, configured name wins.
    assert (
        go2rtc.discover_stream(payload, configured="qubo_doorbell") == "qubo_doorbell"
    )
    assert go2rtc.discover_stream(payload) is None
    assert go2rtc.discover_stream([], configured="qubo_doorbell") is None
    assert go2rtc.discover_stream(None) is None


def test_stream_is_publishing_distinguishes_idle_producers() -> None:
    idle = {"s": {"producers": [{"url": "exec:python3 /qubo_client.py"}]}}
    live = {"s": {"producers": [{"url": "exec:python3 /qubo_client.py", "medias": []}]}}
    assert go2rtc.stream_is_publishing(idle, "s") is False
    assert go2rtc.stream_is_publishing(live, "s") is True
    assert go2rtc.stream_is_publishing({}, "s") is False
    assert go2rtc.stream_is_publishing(None, "s") is False


def test_producer_rtsp_url_passthrough() -> None:
    # go2rtc pulling from MediaMTX: the producer source is the RTSP URL to use.
    payload = {
        "qubo_doorbell": {
            "producers": [{"source": "rtsp://172.16.0.1:8556/qubo_doorbell"}]
        }
    }
    assert (
        go2rtc.producer_rtsp_url(payload, "qubo_doorbell")
        == "rtsp://172.16.0.1:8556/qubo_doorbell"
    )
    # An exec producer has no RTSP URL to pass through.
    exec_payload = {
        "qubo_doorbell": {"producers": [{"url": "exec:python3 /config/qubo_client.py"}]}
    }
    assert go2rtc.producer_rtsp_url(exec_payload, "qubo_doorbell") is None
    assert go2rtc.producer_rtsp_url({}, "qubo_doorbell") is None


def test_local_stream_url_requires_a_known_stream() -> None:
    payload = {"qubo_doorbell": {"producers": [{}]}}
    assert (
        go2rtc.local_stream_url("http://127.0.0.1:1984", "qubo_doorbell", payload)
        == "rtsp://127.0.0.1:8554/qubo_doorbell"
    )
    # Unknown stream, garbage payload, or unparsable base URL: no local URL,
    # so the caller falls back to minting a cloud stream.
    assert go2rtc.local_stream_url("http://127.0.0.1:1984", "nope", payload) is None
    assert go2rtc.local_stream_url("http://127.0.0.1:1984", "qubo_doorbell", []) is None
    assert go2rtc.local_stream_url("not a url", "qubo_doorbell", payload) is None


def test_preload_puts_the_preload_endpoint() -> None:
    session = FakeSession(status=200)
    ok = asyncio.run(go2rtc.async_preload(session, "http://127.0.0.1:1984/", "qubo_doorbell"))
    assert ok is True
    assert session.calls == [
        ("PUT", "http://127.0.0.1:1984/api/preload?src=qubo_doorbell&video=h264")
    ]


def test_preload_reports_failure_instead_of_raising() -> None:
    session = FakeSession(status=500)
    assert asyncio.run(go2rtc.async_preload(session, "http://h:1984", "s")) is False


def test_release_deletes_the_preload() -> None:
    session = FakeSession(status=200)
    assert asyncio.run(go2rtc.async_release(session, "http://h:1984", "s")) is True
    assert session.calls == [("DELETE", "http://h:1984/api/preload?src=s")]


def test_local_stream_url_checks_the_streams_api() -> None:
    session = FakeSession(payload={"qubo_doorbell": {"producers": []}})
    got = asyncio.run(
        go2rtc.async_local_stream_url(session, "http://host.lan:1984", "qubo_doorbell")
    )
    # Known stream with no producer yet still resolves: go2rtc starts the
    # exec producer on demand when the viewer attaches.
    assert got == "rtsp://host.lan:8554/qubo_doorbell"
    assert session.calls == [("GET", "http://host.lan:1984/api/streams")]

    down = FakeSession(status=503)
    assert (
        asyncio.run(go2rtc.async_local_stream_url(down, "http://host.lan:1984", "s"))
        is None
    )


if __name__ == "__main__":
    for _name, _func in sorted(globals().items()):
        if _name.startswith("test_"):
            _func()
            print(f"ok  {_name}")
    print("all passed")
