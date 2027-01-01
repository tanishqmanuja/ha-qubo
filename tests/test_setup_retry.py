"""Tests for config entry setup retries on transient discovery errors."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "qubo"


class _FakeConfigEntryNotReady(Exception):
    pass


class _FakeUpdateFailed(Exception):
    pass


class _FakeQuboError(Exception):
    pass


class _FakeQuboAuthError(_FakeQuboError):
    pass


class _FakeQuboConnectionError(_FakeQuboError):
    pass


class _FakeQuboCommandError(_FakeQuboError):
    pass


class _FakeCoordinator:
    def __init__(self, *args, **kwargs):
        pass

    def __class_getitem__(cls, item):
        return cls


class _FakeConfigFlow:
    def __init_subclass__(cls, **kwargs):
        pass

    def async_show_form(self, **kwargs):
        return kwargs


def _make_stubs() -> dict[str, types.ModuleType]:
    stubs: dict[str, types.ModuleType] = {}

    def _mod(name: str, is_pkg: bool = False, **attrs) -> None:
        m = types.ModuleType(name)
        if is_pkg:
            m.__path__ = []
        m.__dict__.update(attrs)
        stubs[name] = m

    _mod("voluptuous", Schema=lambda x: x, Optional=lambda x, **kw: x, Required=lambda x, **kw: x)
    _mod("homeassistant", is_pkg=True)
    _mod(
        "homeassistant.config_entries",
        ConfigEntry=object,
        ConfigFlow=_FakeConfigFlow,
        ConfigFlowResult=dict,
        OptionsFlow=object,
    )
    _mod(
        "homeassistant.const",
        CONF_EMAIL="email",
        CONF_PASSWORD="password",
        Platform=types.SimpleNamespace(
            CAMERA="camera",
            BINARY_SENSOR="binary_sensor",
            IMAGE="image",
            LOCK="lock",
            SENSOR="sensor",
            SWITCH="switch",
            BUTTON="button",
        ),
    )
    _mod("homeassistant.core", HomeAssistant=object, ServiceCall=object, callback=lambda fn: fn)
    _mod("homeassistant.exceptions", ConfigEntryNotReady=_FakeConfigEntryNotReady)
    _mod("homeassistant.helpers", is_pkg=True)
    _mod("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: MagicMock())
    _mod("homeassistant.helpers.device_registry", DeviceInfo=dict)
    _mod("homeassistant.helpers.dispatcher", async_dispatcher_send=lambda *a, **kw: None)
    _mod(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=_FakeCoordinator,
        UpdateFailed=_FakeUpdateFailed,
    )
    _mod("qubopy", is_pkg=True, QuboAuth=object, QuboClient=object, QuboMqttListener=object)
    _mod("qubopy.devices", QuboDevice=object)
    _mod(
        "qubopy.exceptions",
        QuboAuthError=_FakeQuboAuthError,
        QuboCommandError=_FakeQuboCommandError,
        QuboConnectionError=_FakeQuboConnectionError,
    )
    _mod("qubo_pkg.api", QuboApi=object)
    _mod(
        "qubo_pkg.go2rtc",
        async_preload=AsyncMock(return_value=False),
        async_release=AsyncMock(return_value=False),
        async_resolve_stream=AsyncMock(return_value=None),
    )
    return stubs


@contextmanager
def _load_init():
    with patch.dict(sys.modules, _make_stubs()):
        spec = importlib.util.spec_from_file_location("qubo_pkg", ROOT / "__init__.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        mod.__package__ = "qubo_pkg"
        sys.modules["qubo_pkg"] = mod
        spec.loader.exec_module(mod)
        yield mod


def test_setup_entry_retries_only_transient_command_errors() -> None:
    with _load_init() as mod:
        transient = _FakeQuboCommandError("HTTP 404: ERR_UNKNOWN_001")
        with patch.object(mod, "_async_build_runtime", new=AsyncMock(side_effect=transient)):
            try:
                asyncio.run(mod.async_setup_entry(MagicMock(), MagicMock(entry_id="e1")))
            except _FakeConfigEntryNotReady as raised:
                assert raised.__cause__ is transient
                assert "ERR_UNKNOWN_001" in str(raised)
            else:
                raise AssertionError("Expected ConfigEntryNotReady on ERR_UNKNOWN_001")

        permanent = _FakeQuboCommandError("HTTP 400: Bad request")
        with patch.object(mod, "_async_build_runtime", new=AsyncMock(side_effect=permanent)):
            try:
                asyncio.run(mod.async_setup_entry(MagicMock(), MagicMock(entry_id="e1")))
            except _FakeQuboCommandError as raised:
                assert raised is permanent
            else:
                raise AssertionError("Expected permanent QuboCommandError to propagate")


def test_setup_entry_retries_on_connection_auth_and_timeout_errors() -> None:
    cases = (
        _FakeQuboConnectionError("network down"),
        _FakeQuboAuthError("expired"),
        asyncio.TimeoutError("timed out"),
    )
    with _load_init() as mod:
        for err in cases:
            with patch.object(mod, "_async_build_runtime", new=AsyncMock(side_effect=err)):
                try:
                    asyncio.run(mod.async_setup_entry(MagicMock(), MagicMock(entry_id="e1")))
                except _FakeConfigEntryNotReady as raised:
                    assert raised.__cause__ is err
                else:
                    raise AssertionError(f"Expected ConfigEntryNotReady for {err!r}")


def test_config_flow_maps_api_error_to_cannot_connect_and_empty_to_no_devices() -> None:
    class _FakeAuth:
        def __init__(self, session=None) -> None:
            self.tokens = types.SimpleNamespace(
                access_token="at", refresh_token="rt", user_uuid="u-1"
            )

        async def login_with_email(self, email, password, device_attribute=None) -> None:
            pass

    mobile = types.SimpleNamespace(info=types.SimpleNamespace(device_type="mobile"))
    cases = (
        (_FakeQuboCommandError("HTTP 503: Unavailable"), "cannot_connect"),
        (asyncio.TimeoutError("timed out"), "cannot_connect"),
        ([mobile], "no_devices"),
    )
    with _load_init():
        spec = importlib.util.spec_from_file_location("qubo_pkg.config_flow", ROOT / "config_flow.py")
        assert spec and spec.loader
        cf = importlib.util.module_from_spec(spec)
        cf.__package__ = "qubo_pkg"
        sys.modules["qubo_pkg.config_flow"] = cf
        spec.loader.exec_module(cf)

        for outcome, expected in cases:
            class _FakeClient:
                def __init__(self, auth) -> None:
                    self._outcome = outcome

                async def get_all_devices(self):
                    if isinstance(self._outcome, Exception):
                        raise self._outcome
                    return self._outcome

                async def close(self) -> None:
                    pass

            flow = cf.QuboConfigFlow()
            flow.hass = MagicMock()
            with (
                patch.object(cf, "QuboAuth", _FakeAuth),
                patch.object(cf, "QuboClient", _FakeClient),
            ):
                res = asyncio.run(flow.async_step_user({"email": "a@b.c", "password": "pw"}))
            assert res["errors"]["base"] == expected


if __name__ == "__main__":
    test_setup_entry_retries_only_transient_command_errors()
    test_setup_entry_retries_on_connection_auth_and_timeout_errors()
    test_config_flow_maps_api_error_to_cannot_connect_and_empty_to_no_devices()
    print("OK: 3/3 passed")
