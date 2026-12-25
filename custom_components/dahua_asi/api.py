"""Minimal asyncio client for the Dahua private DHIP protocol (TCP 37777).

Reverse-engineered against a Dahua ASI1201E standalone access controller.
Speaks the modern DHIP JSON-RPC-over-TCP protocol used by SmartPSS/ConfigTool.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import json
import logging
import struct
import time
from typing import Any, Callable, Optional

_LOGGER = logging.getLogger(__name__)

HEADER_LEN = 32
DEFAULT_TIMEOUT = 8


def _md5u(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest().upper()


class DahuaAuthError(Exception):
    """Raised when login fails."""


class DahuaConnectionError(Exception):
    """Raised when the socket cannot be used."""


class DahuaAsiClient:
    """A single logged-in connection to a Dahua ASI access controller."""

    def __init__(self, host: str, port: int, username: str, password: str) -> None:
        self._host = host
        self._port = port
        self._username = username
        self._password = password

        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._conn_marker = bytes(4)
        self._session = 0
        self._next_id = 100
        self._pending: dict[int, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self._keepalive_task: Optional[asyncio.Task] = None
        self._on_event: Optional[Callable[[dict], None]] = None
        self._on_disconnect: Optional[Callable[[], None]] = None
        self._closing = False

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def start(
        self,
        on_event: Optional[Callable[[dict], None]] = None,
        on_disconnect: Optional[Callable[[], None]] = None,
    ) -> None:
        """Connect, log in, and start the background read/keepalive loops."""
        self._on_event = on_event
        self._on_disconnect = on_disconnect
        self._closing = False
        try:
            self._reader, self._writer = await asyncio.open_connection(self._host, self._port)
        except OSError as err:
            raise DahuaConnectionError(str(err)) from err

        self._reader_task = asyncio.create_task(self._reader_loop())
        await self._login()
        try:
            await self.set_time()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Dahua ASI %s: could not sync device clock (%s)", self._host, err)
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    async def stop(self) -> None:
        self._closing = True
        for task in (self._reader_task, self._keepalive_task):
            if task is not None:
                task.cancel()
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        for fut in self._pending.values():
            if not fut.done():
                fut.cancel()
        self._pending.clear()

    async def _login(self) -> None:
        resp1 = await self._rpc(
            "global.login",
            {
                "clientType": "Dahua3.0-RPC",
                "ipAddr": "0.0.0.0",
                "password": "",
                "stochasticId": 0,
                "userName": self._username,
            },
            with_session=False,
        )
        params = resp1.get("params") or {}
        realm = params.get("realm")
        random_ = params.get("random")
        if not realm or not random_:
            raise DahuaAuthError(f"unexpected challenge response: {resp1}")

        h1 = _md5u(f"{self._username}:{realm}:{self._password}")
        h2 = _md5u(f"{self._username}:{random_}:{h1}")
        self._session = int(random_)

        resp2 = await self._rpc(
            "global.login",
            {
                "authorityType": "Default",
                "clientType": "Dahua3.0-RPC",
                "ipAddr": "0.0.0.0",
                "password": h2,
                "userName": self._username,
            },
        )
        if not resp2.get("result"):
            raise DahuaAuthError(f"login rejected: {resp2}")

    async def _keepalive_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(8)
                try:
                    await self.call("global.keepAlive", {"timeout": 10})
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("keepalive failed on %s: %s", self._host, err)
                    return
        except asyncio.CancelledError:
            pass

    async def _reader_loop(self) -> None:
        try:
            while True:
                head = await self._reader.readexactly(HEADER_LEN)
                self._conn_marker = head[8:12]
                length = struct.unpack_from("<I", head, 16)[0]
                payload = await self._reader.readexactly(length) if length else b""
                text = payload.decode("utf-8", errors="ignore").rstrip("\x00\n")
                if not text:
                    continue
                try:
                    data = json.loads(text)
                except ValueError:
                    _LOGGER.debug("non-JSON payload from %s: %r", self._host, text[:200])
                    continue

                if "method" in data and data["method"] == "client.notifyEventStream":
                    if self._on_event is not None:
                        try:
                            self._on_event(data)
                        except Exception:  # noqa: BLE001
                            _LOGGER.exception("error in event callback")
                    continue

                req_id = data.get("id")
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(data)
        except (asyncio.IncompleteReadError, ConnectionResetError, OSError) as err:
            _LOGGER.warning("Dahua ASI %s: connection lost (%s)", self._host, err)
        except asyncio.CancelledError:
            raise
        finally:
            if not self._closing and self._on_disconnect is not None:
                self._on_disconnect()

    async def _rpc(self, method: str, params: Any = None, with_session: bool = True) -> dict:
        req_id = self._next_id
        self._next_id += 1
        body: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        if with_session:
            body["session"] = self._session

        payload = (json.dumps(body, separators=(", ", " : ")) + "\n").encode("utf-8")
        header = (
            b" \x00\x00\x00"
            + b"DHIP"
            + self._conn_marker
            + struct.pack("<I", req_id)
            + struct.pack("<I", len(payload))
            + bytes(4)
            + struct.pack("<I", len(payload))
            + bytes(4)
        )

        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut
        self._writer.write(header + payload)
        await self._writer.drain()
        try:
            return await asyncio.wait_for(fut, timeout=DEFAULT_TIMEOUT)
        except asyncio.TimeoutError as err:
            self._pending.pop(req_id, None)
            raise DahuaConnectionError(f"timeout waiting for {method}") from err

    async def call(self, method: str, params: Any = None, object_: Optional[int] = None) -> dict:
        """Call an RPC method that needs the active session (and optional object handle)."""
        req_id = self._next_id
        self._next_id += 1
        body: dict[str, Any] = {"id": req_id, "method": method}
        if object_ is not None:
            body["object"] = object_
        if params is not None:
            body["params"] = params
        body["session"] = self._session

        payload = (json.dumps(body, separators=(", ", " : ")) + "\n").encode("utf-8")
        header = (
            b" \x00\x00\x00"
            + b"DHIP"
            + self._conn_marker
            + struct.pack("<I", req_id)
            + struct.pack("<I", len(payload))
            + bytes(4)
            + struct.pack("<I", len(payload))
            + bytes(4)
        )

        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut
        self._writer.write(header + payload)
        await self._writer.drain()
        try:
            return await asyncio.wait_for(fut, timeout=DEFAULT_TIMEOUT)
        except asyncio.TimeoutError as err:
            self._pending.pop(req_id, None)
            raise DahuaConnectionError(f"timeout waiting for {method}") from err

    async def get_door_status(self) -> Optional[str]:
        """Return 'Open' or 'Close', or None on failure."""
        r = await self.call("accessControl.factory.instance", {"channel": 0})
        obj = r.get("result")
        if obj is None:
            return None
        try:
            r2 = await self.call("accessControl.getDoorStatus", None, object_=obj)
            info = (r2.get("params") or {}).get("Info") or {}
            return info.get("status")
        finally:
            await self.call("accessControl.destroy", None, object_=obj)

    async def open_door(self) -> bool:
        r = await self.call("accessControl.factory.instance", {"channel": 0})
        obj = r.get("result")
        if obj is None:
            return False
        try:
            r2 = await self.call(
                "accessControl.openDoor",
                {
                    "DoorIndex": 0,
                    "OperatorID": "",
                    "RemoteCheckCode": 0,
                    "ShortNumber": "",
                    "Type": "",
                    "UserID": "",
                },
                object_=obj,
            )
            return bool(r2.get("result"))
        finally:
            await self.call("accessControl.destroy", None, object_=obj)

    async def set_time(self) -> bool:
        """Push Home Assistant's current local time to the device's clock.

        Access-schedule windows (card validity, time periods) are evaluated
        against the device's own RTC, which can drift or reset (e.g. after a
        power outage), silently making otherwise-valid cards look "expired".
        Called automatically on every successful login/reconnect.
        """
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        r = await self.call("global.setCurrentTime", {"time": now_str})
        ok = bool(r.get("result"))
        if ok:
            _LOGGER.debug("Dahua ASI %s: device clock synced to %s", self._host, now_str)
        return ok

    async def subscribe_events(self, codes: list[str]) -> None:
        r = await self.call("eventManager.factory.instance")
        obj = r.get("result")
        if obj is None:
            raise DahuaConnectionError("could not create eventManager instance")
        await self.call("eventManager.attach", {"codes": codes}, object_=obj)

    async def get_recent_access_records(self, window_seconds: int = 3600, count: int = 5) -> list[dict]:
        """Return up to `count` most recent AccessControlCardRec entries within the window.

        The device caps a single doFind page at 5 records (its own getCaps reports
        MaxPageSize: 5), so paginate with repeated doFind calls on the same finder.
        """
        r = await self.call("RecordFinder.factory.create", {"name": "AccessControlCardRec"})
        obj = r.get("result")
        if obj is None:
            return []
        try:
            now = int(time.time())
            await self.call(
                "RecordFinder.startFind",
                {"Condition": {"StartTime": now - window_seconds, "EndTime": now + 60}},
                object_=obj,
            )
            records: list[dict] = []
            while len(records) < count:
                page_size = min(5, count - len(records))
                r2 = await self.call("RecordFinder.doFind", {"Count": page_size}, object_=obj)
                page = (r2.get("params") or {}).get("records") or []
                records.extend(page)
                if len(page) < page_size:
                    break
            await self.call("RecordFinder.stopFind", None, object_=obj)
            return records[:count]
        finally:
            await self.call("RecordFinder.destroy", None, object_=obj)
