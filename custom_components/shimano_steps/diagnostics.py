"""Read battery health and charge cycles in a short, read-only E-TUBE session."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from functools import partial
import logging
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
    SESSION_CONTROL,
    SESSION_END,
    SESSION_SETUP,
    STATE_OF_CHARGE,
    USAGE_COUNTERS,
    BatteryDiagnostics,
    CommandRejected,
    auth_packets,
    auth_result,
    battery_command,
    battery_reply,
    gateway_command,
    gateway_reply,
    session_started,
    usage_command,
    usage_reply,
)

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")
# Gateway controls whose first reply byte is a status where 0 means success.
_STATUS_CONTROLS = frozenset({0x03, 0x06, 0x0C})
# Time allowed for each attempt to end the service session, even after the
# read timed out. A Bluetooth error on the end request (seen as GATT error 133
# through an ESPHome proxy) can be transient, so the request is repeated.
_END_SESSION_TIMEOUT = 5
_END_SESSION_ATTEMPTS = 3
_END_SESSION_RETRY_DELAY = 1


class DiagnosticsError(Exception):
    """The display did not complete the diagnostic session."""


class PasskeyRejected(DiagnosticsError):
    """The display rejected the login proof derived from the passkey."""


class _Progress:
    """Name the step in progress so a failure says where the session stopped."""

    step = "connect"


def _describe(err: BaseException, address: str) -> str:
    """Describe a Bluetooth failure without the bike's address."""
    text = str(err) or "no reply"
    for form in {address, address.upper(), address.lower()}:
        text = text.replace(form, "<bike>")
    return f"{type(err).__name__}: {text}"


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


async def _async_authenticate(
    client: BleakClient, passkey: str, progress: _Progress
) -> None:
    progress.step = "find the E-TUBE service"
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
    progress.step = "subscribe to login results"
    await client.start_notify(AUTH_CONTROL, _collector(results))
    progress.step = "read the login challenge"
    nonce = bytes(await client.read_gatt_char(AUTH_NONCE))
    if not nonce:
        await asyncio.sleep(0.1)
        nonce = bytes(await client.read_gatt_char(AUTH_NONCE))
    for step, packet in enumerate(auth_packets(passkey, nonce), start=1):
        progress.step = f"send login proof {step}"
        await client.write_gatt_char(AUTH_CONTROL, packet, response=True)
        if not await _next(results, partial(auth_result, step)):
            raise PasskeyRejected
    progress.step = "unsubscribe from login results"
    await client.stop_notify(AUTH_CONTROL)


async def _async_read_usage(
    client: BleakClient, component: asyncio.Queue[bytes]
) -> dict[int, bytes]:
    """Read the usage counters; a missing counter never discards the battery values."""
    usage: dict[int, bytes] = {}
    for selector in USAGE_COUNTERS:
        try:
            await client.write_gatt_char(
                COMPONENT_COMMAND, usage_command(selector), response=True
            )
            usage[selector] = await _next(component, partial(usage_reply, selector), timeout=3)
        except (CommandRejected, TimeoutError):
            continue
        except (BleakError, OSError):
            break
    return usage


async def _async_end_service_session(
    client: BleakClient, gateway: asyncio.Queue[bytes]
) -> None:
    """Ask the gateway to end the drive unit's service session."""
    for control, params in SESSION_END:
        await client.write_gatt_char(
            GATEWAY_COMMAND, gateway_command(control, params), response=True
        )
        reply = await _next(gateway, partial(gateway_reply, control), timeout=3)
        if control in _STATUS_CONTROLS and reply[:1] != b"\x00":
            raise DiagnosticsError(
                f"The display refused gateway control {control:#04x} ({reply.hex(' ')})"
            )


async def _async_close_session(
    client: BleakClient, gateway: asyncio.Queue[bytes], address: str
) -> bool:
    """End the service session, if one may have started, before disconnecting.

    Return whether the display confirmed the end. A Bluetooth error is retried;
    a refusal from the display is not, since repeating it would not change the
    answer.
    """
    error: BaseException | None = None
    for attempt in range(1, _END_SESSION_ATTEMPTS + 1):
        if not client.is_connected:
            break
        if attempt > 1:
            await asyncio.sleep(_END_SESSION_RETRY_DELAY)
        try:
            async with asyncio.timeout(_END_SESSION_TIMEOUT):
                await _async_end_service_session(client, gateway)
        except DiagnosticsError as err:
            error = err
            break
        except (BleakError, TimeoutError, OSError) as err:
            error = err
            _LOGGER.debug(
                "Attempt %s to end the Shimano STEPS service session failed (%s)",
                attempt,
                _describe(err, address),
            )
        else:
            _LOGGER.debug("Ended the Shimano STEPS service session")
            return True
    if error is None:
        _LOGGER.warning(
            "The bike disconnected before its service session could be ended. Its "
            "power button may not switch it off; if it is still on after about 20 "
            "minutes, remove its battery for a few seconds"
        )
    else:
        _LOGGER.warning(
            "Could not end the Shimano STEPS service session (%s). The power "
            "button may not switch the bike off; if it is still on after about 20 "
            "minutes, remove its battery for a few seconds",
            _describe(error, address),
        )
    return False


async def async_read_battery_diagnostics(
    device: BLEDevice,
    passkey: str,
    pair: bool = False,
    on_session_left_open: Callable[[], None] | None = None,
) -> BatteryDiagnostics:
    """Log in, route commands to the drive unit and read three battery values.

    The display only accepts the E-TUBE login over an encrypted link. With
    `pair`, the Bluetooth adapter or proxy first pairs with the display.

    Once the service session may have started, it is ended before the link is
    closed, even when the read fails or runs out of time: a bike left in the
    session stays switched on until its battery is removed or runs flat. When
    the end is not confirmed, `on_session_left_open` is called, whether the
    read itself succeeded or not, and a successful result carries
    `session_ended=False`.
    """
    result: BatteryDiagnostics | None = None
    session_ended: bool | None = None
    gateway: asyncio.Queue[bytes] = asyncio.Queue()
    component: asyncio.Queue[bytes] = asyncio.Queue()
    progress = _Progress()
    deadline = asyncio.get_running_loop().time() + 45
    async with asyncio.timeout_at(deadline):
        client = await establish_connection(
            BleakClient, device, "Shimano STEPS", max_attempts=1
        )
    session_requested = False
    try:
        # The deadline covers the read only, so closing the session below
        # still gets its own time when the read runs out of it.
        async with asyncio.timeout_at(deadline):
            await asyncio.sleep(0.6)
            if pair:
                progress.step = "pair with the display"
                if await client.pair() is False:
                    raise DiagnosticsError("The display did not accept pairing")
            await _async_authenticate(client, passkey, progress)
            progress.step = "open the gateway"
            await client.write_gatt_char(FEATURE_CONTROL, b"\xff\x00", response=True)
            progress.step = "subscribe to gateway replies"
            await client.start_notify(GATEWAY_RESPONSE, _collector(gateway))
            progress.step = "subscribe to component replies"
            await client.start_notify(COMPONENT_RESPONSE, _collector(component))
            for control, params in SESSION_SETUP:
                progress.step = f"gateway control {control:#04x}"
                if control == SESSION_CONTROL:
                    # Set before the write: a lost reply may still have started it.
                    session_requested = True
                await client.write_gatt_char(
                    GATEWAY_COMMAND, gateway_command(control, params), response=True
                )
                reply = await _next(gateway, partial(gateway_reply, control))
                if control in _STATUS_CONTROLS and reply[:1] != b"\x00":
                    raise DiagnosticsError(
                        f"The display refused gateway control {control:#04x} ({reply.hex(' ')})"
                    )
            progress.step = "wait for the drive unit's service session"
            await _next(component, session_started)
            values: dict[int, int | None] = {}
            for selector in (CHARGE_CYCLES, STATE_OF_CHARGE, HEALTH):
                progress.step = f"battery read {selector:#04x}"
                await client.write_gatt_char(
                    COMPONENT_COMMAND, battery_command(selector), response=True
                )
                values[selector] = (
                    await _next(component, partial(battery_reply, selector))
                ).value
            usage = await _async_read_usage(client, component)
            result = BatteryDiagnostics(
                health_percent=values[HEALTH],
                charge_cycles=values[CHARGE_CYCLES],
                charge_percent=values[STATE_OF_CHARGE],
                usage=usage,
            )
    except (BleakError, TimeoutError, OSError, NotImplementedError) as err:
        # NotImplementedError: the proxy's ESPHome version cannot pair.
        raise DiagnosticsError(
            f"{progress.step} failed ({_describe(err, device.address)})"
        ) from err
    finally:
        if session_requested:
            session_ended = await _async_close_session(client, gateway, device.address)
            if not session_ended and on_session_left_open is not None:
                on_session_left_open()
        with suppress(BleakError, TimeoutError, OSError):
            async with asyncio.timeout(5):
                await client.disconnect()
    return replace(result, session_ended=session_ended)
