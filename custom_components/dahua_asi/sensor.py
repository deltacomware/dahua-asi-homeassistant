"""Dahua ASI access log as a sensor (state = last card/method, attributes = details)."""
from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import logging

import voluptuous as vol

from homeassistant.components.sensor import PLATFORM_SCHEMA, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import DahuaAsiClient, DahuaAuthError, DahuaConnectionError

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 37777
DEFAULT_NAME = "Dahua zadnji pristup"
RECONNECT_DELAY = 15

METHOD_NAMES = {
    0: "Lozinka/tastatura",
    1: "Kartica",
    2: "Otisak prsta",
    4: "Daljinski (API/SmartPSS)",
}

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_HOST): cv.string,
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): cv.port,
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
    }
)


async def async_setup_platform(
    hass: HomeAssistant, config, async_add_entities: AddEntitiesCallback, discovery_info=None
) -> None:
    entity = DahuaAsiAccessSensor(
        hass,
        config[CONF_HOST],
        config[CONF_PORT],
        config[CONF_USERNAME],
        config[CONF_PASSWORD],
        config[CONF_NAME],
    )
    async_add_entities([entity])


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the access-log sensor from a config entry (UI-based setup)."""
    data = entry.data
    entity = DahuaAsiAccessSensor(
        hass,
        data[CONF_HOST],
        data[CONF_PORT],
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        f"{entry.title} - zadnji pristup",
    )
    async_add_entities([entity])


class DahuaAsiAccessSensor(SensorEntity):
    """State = card number (or method name for non-card events); attributes = full record."""

    _attr_should_poll = False
    _attr_icon = "mdi:badge-account-outline"

    def __init__(self, hass, host, port, username, password, name) -> None:
        self.hass = hass
        self._host = host
        self._attr_name = name
        self._attr_unique_id = f"dahua_asi_{host}_{port}_access"
        self._client = DahuaAsiClient(host, port, username, password)
        self._attr_native_value = None
        self._attr_extra_state_attributes = {}
        self._attr_available = False
        self._history: deque = deque(maxlen=10)
        self._reconnect_task: asyncio.Task | None = None
        self._stopping = False

    async def async_added_to_hass(self) -> None:
        await self._connect()

    async def async_will_remove_from_hass(self) -> None:
        self._stopping = True
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
        await self._client.stop()

    async def _connect(self) -> None:
        try:
            await self._client.start(on_event=self._handle_event, on_disconnect=self._handle_disconnect)
            await self._client.subscribe_events(["AccessControl"])
            self._attr_available = True
            await self._load_last_record()
        except (DahuaAuthError, DahuaConnectionError) as err:
            _LOGGER.warning("Dahua ASI %s: connection failed (%s), retrying in %ss", self._host, err, RECONNECT_DELAY)
            self._attr_available = False
            self._schedule_reconnect()
        self.async_write_ha_state()

    async def _load_last_record(self) -> None:
        if self._history:
            return  # already seeded; avoid duplicating on reconnect
        try:
            records = await self._client.get_recent_access_records(window_seconds=86400, count=10)
        except DahuaConnectionError:
            return
        for record in reversed(records):
            self._apply_record(record)

    def _handle_disconnect(self) -> None:
        if self._stopping:
            return
        self._attr_available = False
        self.async_write_ha_state()
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._stopping:
            return

        async def _reconnect():
            await asyncio.sleep(RECONNECT_DELAY)
            await self._connect()

        self._reconnect_task = self.hass.loop.create_task(_reconnect())

    def _handle_event(self, data: dict) -> None:
        params = data.get("params") or {}
        for ev in params.get("eventList") or []:
            if ev.get("Code") == "AccessControl":
                self._apply_record(ev.get("Data") or {})
                self.async_write_ha_state()

    def _apply_record(self, record: dict) -> None:
        card_no = record.get("CardNo", "00000000")
        method = record.get("Method")
        method_name = METHOD_NAMES.get(method, f"Nepoznato ({method})")

        if card_no and card_no != "00000000":
            self._attr_native_value = card_no
        else:
            self._attr_native_value = method_name

        utc = record.get("UTC") or record.get("CreateTimeRealUTC") or record.get("DateTime")
        event_time = (
            datetime.fromtimestamp(utc, tz=timezone.utc).isoformat() if utc else None
        )

        entry = {
            "card_no": card_no,
            "user_id": record.get("UserID"),
            "method": method,
            "method_name": method_name,
            "door": record.get("Door"),
            "reader_id": record.get("ReaderID"),
            "status": record.get("Status"),
            "error_code": record.get("ErrorCode"),
            "type": record.get("Type"),
            "event_time": event_time,
        }
        self._history.append(entry)

        self._attr_extra_state_attributes = {
            **entry,
            "history": list(self._history),
        }
