"""Dahua ASI access-control door as a lock entity."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging

import voluptuous as vol

from homeassistant.components.lock import PLATFORM_SCHEMA, LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .api import DahuaAsiClient, DahuaAuthError, DahuaConnectionError

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 37777
DEFAULT_NAME = "Dahua vrata"
RECONNECT_DELAY = 15
POLL_INTERVAL = 60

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
    entity = DahuaAsiLock(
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
    """Set up the lock from a config entry (UI-based setup)."""
    data = entry.data
    entity = DahuaAsiLock(
        hass,
        data[CONF_HOST],
        data[CONF_PORT],
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        entry.title,
    )
    async_add_entities([entity])


class DahuaAsiLock(LockEntity):
    """Represents the door controlled by a Dahua ASI access controller.

    Closed/secure door -> locked. Door opened (by card, keypad or remote) -> unlocked.
    The strike relocks itself in hardware, so `lock()` has nothing to actively do.
    """

    _attr_should_poll = False
    _attr_assumed_state = False

    def __init__(self, hass, host, port, username, password, name) -> None:
        self.hass = hass
        self._host = host
        self._attr_name = name
        self._attr_unique_id = f"dahua_asi_{host}_{port}_lock"
        self._client = DahuaAsiClient(host, port, username, password)
        self._attr_is_locked = None
        self._attr_available = False
        self._unsub_poll = None
        self._reconnect_task: asyncio.Task | None = None
        self._stopping = False

    async def async_added_to_hass(self) -> None:
        await self._connect()
        self._unsub_poll = async_track_time_interval(
            self.hass, self._poll_status, timedelta(seconds=POLL_INTERVAL)
        )

    async def async_will_remove_from_hass(self) -> None:
        self._stopping = True
        if self._unsub_poll is not None:
            self._unsub_poll()
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
        await self._client.stop()

    async def _connect(self) -> None:
        try:
            await self._client.start(on_event=self._handle_event, on_disconnect=self._handle_disconnect)
            await self._client.subscribe_events(["DoorStatus", "LockStatus"])
            self._attr_available = True
            await self._refresh_status()
        except (DahuaAuthError, DahuaConnectionError) as err:
            _LOGGER.warning("Dahua ASI %s: connection failed (%s), retrying in %ss", self._host, err, RECONNECT_DELAY)
            self._attr_available = False
            self._schedule_reconnect()
        self.async_write_ha_state()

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
            code = ev.get("Code")
            if code in ("DoorStatus", "LockStatus"):
                status = (ev.get("Data") or {}).get("Status")
                if status:
                    self._attr_is_locked = status == "Close"
                    self.async_write_ha_state()

    async def _poll_status(self, _now=None) -> None:
        await self._refresh_status()

    async def _refresh_status(self) -> None:
        if not self._client.connected:
            return
        try:
            status = await self._client.get_door_status()
            if status:
                self._attr_is_locked = status == "Close"
                self._attr_available = True
                self.async_write_ha_state()
        except DahuaConnectionError as err:
            _LOGGER.debug("Dahua ASI %s: status poll failed (%s)", self._host, err)

    async def async_lock(self, **kwargs) -> None:
        _LOGGER.info(
            "Dahua ASI %s: lock() called, but the strike relocks itself in hardware - nothing to do",
            self._host,
        )

    async def async_unlock(self, **kwargs) -> None:
        try:
            await self._client.open_door()
            self._attr_is_locked = False
            self.async_write_ha_state()
        except DahuaConnectionError as err:
            _LOGGER.error("Dahua ASI %s: failed to open door (%s)", self._host, err)
