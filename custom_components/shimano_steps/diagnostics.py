"""Read battery health and charge cycles in a short, read-only E-TUBE session."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from typing import TypeVar

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

from .const import (
    AUTH_CONTROL,
    AUTH_NONCE,
    COMPONENT_COMMAND,
    COMPONENT_RESPONSE,
    ETUBE_SERVICE,
    FEATURE_CONTROL,
    GATEWAY_COMMAND,
    GATEWAY_RESPONSE,
)
from .etube import (
    CHARGE_CYCLES,
    HEALTH,
    SESSION_SETUP,
    STATE_OF_CHARGE,
    BatteryDiagnostics,
    auth_packets,
    auth_result,
    battery_command,
    battery_reply,
    gateway_command,
    gateway_reply,
)

_T = TypeVar("_T")
# Gateway controls whose first reply byte is a status where 0 means success.
_STATUS_CONTROLS = frozenset({0x03, 0x06})


class DiagnosticsError(Exception):
    """The display did not complete the diagnostic session."""


class PasskeyRejected(DiagnosticsError):
    """The display rejected the login proof derived from the passkey."""


async def _next(
    queue: asyncio.Queue[bytes], accept: Callable[[bytes], _T | None], timeout: float = 5
) -> _T:
    """Wait for the first message that `accept` recognizes, skipping bus traffic."""
    async with asyncio.timeout(timeout):
        while True:
            if (result := accept(await queue.get())) is not None:
                return result


def _collector(queue: asyncio.Queue[bytes]) -> Callable[[object, bytearray], None]:
    return lambda _characteristic, data: queue.put_nowait(bytes(data))


async def _async_authenticate(client: BleakClient, passkey: str) -> None:
    service = client.services.get_service(ETUBE_SERVICE)
    if service is None:
        raise DiagnosticsError("The display does not offer the E-TUBE service")
    has_control = service.get_characteristic(AUTH_CONTROL) is not None
    has_nonce = service.get_characteristic(AUTH_NONCE) is not None
    if not has_control and not has_nonce:
        return  # Gateways without these characteristics need no login.
    if not (has_control and has_nonce):
        raise DiagnosticsError("The display offers an incomplete login service")
    results: asyncio.Queue[bytes] = asyncio.Queue()
    await client.start_notify(AUTH_CONTROL, _collector(results))
    nonce = bytes(await client.read_gatt_char(AUTH_NONCE))
    if not nonce:
        await asyncio.sleep(0.1)
        nonce = bytes(await client.read_gatt_char(AUTH_NONCE))
    for step, packet in enumerate(auth_packets(passkey, nonce), start=1):
        await client.write_gatt_char(AUTH_CONTROL, packet, response=True)
        if not await _next(results, partial(auth_result, step)):
            raise PasskeyRejected
    await client.stop_notify(AUTH_CONTROL)


async def async_read_battery_diagnostics(device: BLEDevice, passkey: str) -> BatteryDiagnostics:
    """Log in, route commands to the drive unit and read three battery values."""
    gateway: asyncio.Queue[bytes] = asyncio.Queue()
    component: asyncio.Queue[bytes] = asyncio.Queue()
    async with asyncio.timeout(45):
        client = await establish_connection(
            BleakClient, device, "Shimano STEPS", max_attempts=1
        )
        try:
            await asyncio.sleep(0.6)
            await _async_authenticate(client, passkey)
            await client.write_gatt_char(FEATURE_CONTROL, b"\xff\x00", response=True)
            await client.start_notify(GATEWAY_RESPONSE, _collector(gateway))
            await client.start_notify(COMPONENT_RESPONSE, _collector(component))
            for control, params in SESSION_SETUP:
                await client.write_gatt_char(
                    GATEWAY_COMMAND, gateway_command(control, params), response=True
                )
                reply = await _next(gateway, partial(gateway_reply, control))
                if control in _STATUS_CONTROLS and reply[:1] != b"\x00":
                    raise DiagnosticsError(
                        f"The display refused gateway control {control:#04x} ({reply.hex(' ')})"
                    )
            values: dict[int, int | None] = {}
            for selector in (CHARGE_CYCLES, STATE_OF_CHARGE, HEALTH):
                await client.write_gatt_char(
                    COMPONENT_COMMAND, battery_command(selector), response=True
                )
                values[selector] = (
                    await _next(component, partial(battery_reply, selector))
                ).value
            return BatteryDiagnostics(
                health_percent=values[HEALTH],
                charge_cycles=values[CHARGE_CYCLES],
                charge_percent=values[STATE_OF_CHARGE],
            )
        finally:
            # A plain disconnect returns the display to normal operation.
            with suppress(BleakError, TimeoutError, OSError):
                async with asyncio.timeout(5):
                    await client.disconnect()
