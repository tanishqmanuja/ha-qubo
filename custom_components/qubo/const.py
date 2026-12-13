"""Constants for the Qubo integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "qubo"

# Dispatcher signal carrying classified MQTT push events for one config entry.
SIGNAL_EVENT: Final = "qubo_event_{entry_id}"

CONF_DEVICE_NAME: Final = "device_name"
CONF_MOBILE_DEVICE_ID: Final = "mobile_device_id"
CONF_LOGIN_DEVICE_ID: Final = "login_device_id"
CONF_GO2RTC_URL: Final = "go2rtc_url"
CONF_GO2RTC_STREAM: Final = "go2rtc_stream"
CONF_ACCESS_TOKEN: Final = "access_token"
CONF_REFRESH_TOKEN: Final = "refresh_token"
CONF_USER_UUID: Final = "user_uuid"

# Label shown for this integration under Qubo app -> Account -> Logged In Devices.
DEFAULT_DEVICE_NAME: Final = "Home Assistant"

# Name of the local-video stream in go2rtc (see docs/go2rtc.md). Both go2rtc
# options are opt-in: with no go2rtc_url configured, nothing local is used.
DEFAULT_GO2RTC_STREAM: Final = "qubo_doorbell"

# Seconds between automatic warm-ups. Re-preloading replaces go2rtc's preload
# consumer, which restarts the producer session, so repeat events inside this
# window (ring + motion + snapshot) must not each fire a new preload.
GO2RTC_PRELOAD_COOLDOWN_SECONDS: Final = 60

DEFAULT_SCAN_INTERVAL: Final = 60

# Stream profiles accepted by the cloud stream manager. "high" is 1312x2304 @10fps
# on the Video Doorbell Pro, "low" is 480x640.
STREAM_QUALITY: Final = "high"

# Entity unique-id prefix, kept identical to the previous qubo_lock integration
# so existing entity ids survive the domain rename.
UNIQUE_ID_PREFIX: Final = "qubo"