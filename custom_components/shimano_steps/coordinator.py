"""Perform one short Bluetooth telemetry session after the bike advertises."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
from time import monotonic

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from habluetooth import BluetoothServiceInfoBleak

from homeassistant.components import bluetooth, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    BATTERY_LEVEL,
    CONF_AUTO_DIAGNOSTICS,
    CONF_PASSKEY,
    DEFAULT_PASSKEY,
    DFLY_TELEMETRY,
    DOMAIN,
)
from .diagnostics import DiagnosticsError, PasskeyRejected, async_read_battery_diagnostics
from .etube import BatteryDiagnostics, CommandRejected
from .protocol import DistanceFrame, assist_mode, battery_percent, distance_frame
from .ride_log import RideLog

_LOGGER = logging.getLogger(__name__)
_WAKE_GAP = 30
_RETRY_DELAY = 8
_DIAGNOSTICS_INTERVAL = timedelta(hours=20)
_DIAGNOSTICS_RETRY = timedelta(hours=1)
# Fired when a battery read could not end the drive unit's service session.
EVENT_SESSION_LEFT_OPEN = f"{DOMAIN}_service_session_left_open"


@dataclass(frozen=True, slots=True)
class Telemetry:
    """One short session's readings."""

    battery: int
    distance: DistanceFrame
    assist_mode: str | None
    synced_at: datetime
    since_previous_sync_km: float | None = None
    since_previous_sync_battery_pp: int | None = None


async def async_read_telemetry(device: BLEDevice) -> Telemetry:
    """Read battery and capture distance, range, and the available assist mode."""
    loop = asyncio.get_running_loop()
    distance_result: asyncio.Future[DistanceFrame | None] = loop.create_future()
    mode_result: asyncio.Future[str | None] = loop.create_future()

    def handle_telemetry(_characteristic, data: bytearray) -> None:
        if data[:1] == b"":
            _LOGGER.debug("Shimano distance frame %s", data.hex(" "))
        if not distance_result.done() and (distance := distance_frame(data)) is not None:
            distance_result.set_result(distance)
        if not mode_result.done() and (mode := assist_mode(data)) is not None:
            mode_result.set_result(mode)

    def handle_disconnect(_client: BleakClient) -> None:
        if not distance_result.done():
            distance_result.set_result(None)
        if not mode_result.done():
            mode_result.set_result(None)

    async with asyncio.timeout(38):
        client = await establish_connection(
            BleakClient, device, "Shimano STEPS",
            disconnected_callback=handle_disconnect, max_attempts=1,
        )
        try:
            await asyncio.sleep(0.6)
            charge = battery_percent(await client.read_gatt_char(BATTERY_LEVEL))
            await client.start_notify(DFLY_TELEMETRY, handle_telemetry)
            async with asyncio.timeout(12):
                distance = await distance_result
            if distance is None:
                raise BleakError("Bike disconnected before reporting the odometer")
            mode = None
            with suppress(TimeoutError):
                async with asyncio.timeout(2):
                    mode = await mode_result
            return Telemetry(charge, distance, mode, datetime.now(timezone.utc))
        finally:
            distance_result.cancel()
            mode_result.cancel()
            with suppress(BleakError, TimeoutError, OSError):
                async with asyncio.timeout(5):
                    await client.disconnect()


class ShimanoCoordinator:
    """Resume reading on a new advertisement burst without idle polling."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, address: str) -> None:
        self.hass = hass
        self.entry = entry
        self.address = address
        self.signal = f"{DOMAIN}_{entry.entry_id}"
        self.ride_log = RideLog(hass, entry.entry_id)
        self.latest: Telemetry | None = None
        self.diagnostics_signal = f"{self.signal}_diagnostics"
        self.diagnostics: BatteryDiagnostics | None = None
        self.diagnostics_at: datetime | None = None
        self._next_diagnostics = datetime.min.replace(tzinfo=timezone.utc)
        self._ble_lock = asyncio.Lock()
        # Set after a button-triggered read pairs successfully with the display.
        self._paired = False
        self._job: asyncio.Task[None] | None = None
        self._last_seen = float("-inf")
        self._last_attempt = float("-inf")
        self._attempts = 0
        self._sampled = False
        self._stopped = False

    @callback
    def start(self) -> Callable[[], None]:
        """Receive live advertisements for this bike through Home Assistant."""
        return bluetooth.async_register_advertisement_callback(
            self.hass, self._async_advertisement, self.address
        )

    @callback
    def _async_advertisement(self, info: BluetoothServiceInfoBleak) -> None:
        if self._stopped or not info.connectable:
            return
        now = monotonic()
        if now - self._last_seen >= _WAKE_GAP and self._job is None:
            self._attempts = 0
            self._sampled = False
        self._last_seen = now
        if self._sampled or self._job is not None or self._attempts >= 2:
            return
        if now - self._last_attempt < _RETRY_DELAY:
            return
        device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if device is None:
            return
        self._last_attempt = now
        self._attempts += 1
        self._job = self.entry.async_create_background_task(
            self.hass, self._async_sample(device), f"{DOMAIN} read telemetry"
        )

    async def _async_sample(self, device: BLEDevice) -> None:
        try:
            async with self._ble_lock:
                sample = await async_read_telemetry(device)
        except (BleakError, TimeoutError, OSError, ValueError) as err:
            # BLE exception strings can contain the address of the bike.
            _LOGGER.debug("Shimano telemetry read failed (%s)", type(err).__name__)
        else:
            try:
                changes = await self.ride_log.async_record(sample)
            except OSError:
                _LOGGER.warning("Could not save the Shimano STEPS ride log")
            else:
                sample = replace(
                    sample,
                    since_previous_sync_km=changes.distance_km,
                    since_previous_sync_battery_pp=changes.battery_pp,
                )
            self.latest = sample
            self._sampled = True
            async_dispatcher_send(self.hass, self.signal)
            await self._async_scheduled_diagnostics()
        finally:
            self._job = None

    async def _async_scheduled_diagnostics(self) -> None:
        """Read battery diagnostics after a sync when the daily read is due."""
        options = self.entry.options
        if not options.get(CONF_AUTO_DIAGNOSTICS, False) or not self._paired:
            # The display needs a paired link; pairing only starts from the button.
            return
        if datetime.now(timezone.utc) < self._next_diagnostics:
            return
        await asyncio.sleep(1)
        try:
            await self.async_read_diagnostics(pair=True)
        except HomeAssistantError as err:
            _LOGGER.warning("%s", err)

    async def async_read_diagnostics(self, pair: bool = False) -> BatteryDiagnostics:
        """Read battery health and charge cycles from the bike now."""
        device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if device is None:
            raise HomeAssistantError(
                "The bike is not in Bluetooth range. Wake it and try again."
            )
        passkey = self.entry.options.get(CONF_PASSKEY, DEFAULT_PASSKEY)
        now = datetime.now(timezone.utc)
        try:
            async with self._ble_lock:
                result = await async_read_battery_diagnostics(
                    device, passkey, pair, self._async_session_left_open
                )
        except PasskeyRejected as err:
            self._next_diagnostics = now + _DIAGNOSTICS_INTERVAL
            raise HomeAssistantError(
                "The bike's display rejected the passkey. Check it in the "
                "Shimano STEPS integration options."
            ) from err
        except (CommandRejected, DiagnosticsError) as err:
            self._next_diagnostics = now + _DIAGNOSTICS_RETRY
            raise HomeAssistantError(
                f"Could not read Shimano STEPS battery diagnostics: {err}"
            ) from err
        except (BleakError, TimeoutError, OSError) as err:
            # BLE exception strings can contain the address of the bike.
            self._next_diagnostics = now + _DIAGNOSTICS_RETRY
            raise HomeAssistantError(
                "Could not read Shimano STEPS battery diagnostics "
                f"({type(err).__name__})"
            ) from err
        _LOGGER.debug("Shimano battery diagnostics %s", result)
        if result.session_ended:
            persistent_notification.async_dismiss(self.hass, self._session_notification_id)
        self._paired = self._paired or pair
        self.diagnostics = result
        self.diagnostics_at = now
        self._next_diagnostics = now + _DIAGNOSTICS_INTERVAL
        async_dispatcher_send(self.hass, self.diagnostics_signal)
        return result

    @property
    def _session_notification_id(self) -> str:
        return f"{DOMAIN}_{self.entry.entry_id}_service_session"

    @callback
    def _async_session_left_open(self) -> None:
        """Tell the user the bike may stay on until its battery is removed."""
        self.hass.bus.async_fire(
            EVENT_SESSION_LEFT_OPEN,
            {"entry_id": self.entry.entry_id, "name": self.entry.title},
        )
        persistent_notification.async_create(
            self.hass,
            f"The service session on {self.entry.title} could not be ended after "
            "the battery diagnostics read, so its power button may not switch it "
            "off. It should switch itself off within about 20 minutes. If it is "
            "still on after that, remove its battery for a few seconds.",
            title="Shimano STEPS bike may not switch off straight away",
            notification_id=self._session_notification_id,
        )

    async def async_stop(self) -> None:
        """Stop reading and release the connection on unload."""
        self._stopped = True
        if job := self._job:
            job.cancel()
            with suppress(asyncio.CancelledError):
                await job
