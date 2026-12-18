"""Build and parse the E-TUBE messages used for a read-only battery diagnostic.

The display's E-TUBE service (0x18FF) relays commands to components on the
bike's bus. The gateway login proof follows the open implementation in
cranklink (https://github.com/plainoss/cranklink, MIT). The battery reads were
identified from a Bluetooth capture of an EP800 with an SC-EM800 display.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

_USER_KEY_PREFIX = bytes([0, 1, 17, 71, 165, 63, 162, 121, 82, 72])
_APP_KEY = bytes([0, 2, 211, 156, 164, 38, 198, 148, 227, 11, 201, 34, 232, 123, 181, 141])

DRIVE_UNIT_SLOT = 0x00
BATTERY_GROUP = 0x32
BATTERY_READ = 0xBC
CHARGE_CYCLES = 0x00
STATE_OF_CHARGE = 0x01
HEALTH = 0x02

# Gateway controls sent before addressing the drive unit:
# 0x05 reads the gateway revision, 0x03 0x00 selects normal mode,
# 0x04 reads back the mode, 0x06 0x00 routes commands to slot 0,
# 0x0D 0x00 queries the gateway, and 0x0C 0x01 asks it to start a service
# session with the drive unit. Without that session the drive unit rejects
# the battery read (error 0x3A).
SESSION_SETUP = (
    (0x05, b""),
    (0x03, b"\x00"),
    (0x04, b""),
    (0x06, bytes([DRIVE_UNIT_SLOT])),
    (0x0D, b"\x00"),
    (0x0C, b"\x01"),
)
SESSION_START = 0x10  # The drive unit's receipt uses opcode 0x12.
SESSION_CONTROL = 0x0C
# Sent before disconnecting: 0x0C 0x00 asks the gateway to end the service
# session. Disconnecting alone leaves the drive unit in the session, and the
# bike then neither powers off by itself nor from its power button. The value
# mirrors the start request; it was not taken from a capture.
SESSION_END = ((SESSION_CONTROL, b"\x00"),)

EncryptBlock = Callable[[bytes, bytes], bytes]


class CommandRejected(Exception):
    """A component answered a command with its error opcode."""


@dataclass(frozen=True, slots=True)
class BatteryDiagnostics:
    """Battery values and raw usage counters reported by the drive unit.

    `session_ended` says whether the display confirmed the end of the service
    session after the read; None when no session was requested.
    """

    health_percent: int | None
    charge_cycles: int | None
    charge_percent: int | None
    usage: dict[int, bytes] = field(default_factory=dict)
    session_ended: bool | None = None


# Usage counters read with `00 32 c4 SS`. Meanings marked "?" are inferred
# from one capture and are tracked over time to confirm them:
#   0x0C odometer (m), 0x0B trip (m), 0x3F lifetime ride time (min?),
#   0x0A trip ride time (min?), 0x44/0x45 lifetime share per assist mode
#   (per mille, two measures?), 0x40/0x41 the same since the trip reset?,
#   0x46/0x42 lifetime/trip assist energy (0.1 Wh?), 0x47/0x43 a date
#   (YY MM DD) followed by a 16-bit count (rides?).
USAGE_READ = 0xC4
USAGE_COUNTERS = (0x0A, 0x0B, 0x0C, 0x3F, 0x40, 0x41, 0x42, 0x43, 0x44, 0x45, 0x46, 0x47)


def _aes_encrypt_block(key: bytes, block: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()  # noqa: S305
    return encryptor.update(block) + encryptor.finalize()


def _proof(key: bytes, nonce: bytes, encrypt: EncryptBlock) -> bytes:
    if not 1 <= len(nonce) <= 16:
        raise ValueError("Unsupported E-TUBE challenge length")
    normalized = (key + bytes(16))[:16]
    block = nonce + bytes([16 - len(nonce)]) * (16 - len(nonce))
    return encrypt(normalized, block)[: len(nonce)]


def auth_packets(
    passkey: str, nonce: bytes, encrypt: EncryptBlock = _aes_encrypt_block
) -> tuple[bytes, bytes]:
    """Return the user and app proofs for a gateway challenge."""
    if len(passkey) != 6 or not passkey.isascii() or not passkey.isdigit():
        raise ValueError("The passkey must be six digits")
    user = b"\x01" + _proof(_USER_KEY_PREFIX + passkey.encode(), nonce, encrypt)
    app = b"\x02" + _proof(_APP_KEY, nonce, encrypt)
    return user, app


def auth_result(step: int, data: bytes) -> bool | None:
    """Return whether an authentication step was accepted, or None if unrelated."""
    if len(data) < 3 or data[0] != 0x10 or data[1] != step:
        return None
    return data[2] == 0x01


def gateway_command(control: int, params: bytes = b"") -> bytes:
    """Build a gateway control record."""
    return bytes([0x00, control]) + params


def gateway_reply(control: int, data: bytes) -> bytes | None:
    """Return the parameters of a gateway reply, or None if unrelated."""
    if not data or data[0] != control + 0x20:
        return None
    return data[1:]


def component_command(slot: int, group: int, opcode: int, params: bytes) -> bytes:
    """Build a command routed to a component on the bike's bus."""
    return bytes([slot, group, opcode]) + params


def component_reply(slot: int, group: int, opcode: int, data: bytes) -> bytes | None:
    """Return a component's reply parameters, or None for unrelated traffic."""
    if len(data) < 3 or data[0] != slot or data[1] != group:
        return None
    if data[2] == opcode + 3:
        raise CommandRejected(data.hex(" "))
    if data[2] != opcode + 2:
        return None
    return data[3:]


def usage_command(selector: int) -> bytes:
    """Build the drive unit's read for one usage counter."""
    return component_command(DRIVE_UNIT_SLOT, BATTERY_GROUP, USAGE_READ, bytes([selector]))


def usage_reply(selector: int, data: bytes) -> bytes | None:
    """Return a usage counter's raw bytes, or None for unrelated traffic."""
    params = component_reply(DRIVE_UNIT_SLOT, BATTERY_GROUP, USAGE_READ, data)
    if params is None or not params or params[0] != selector:
        return None
    return params[1:]


def counter(raw: bytes | None, width: int) -> int | None:
    """Decode a little-endian counter; all bits set means no value."""
    if raw is None or len(raw) < width:
        return None
    value = int.from_bytes(raw[:width], "little")
    return None if value == (1 << (8 * width)) - 1 else value


def mode_shares(raw: bytes | None) -> tuple[float | None, float | None, float | None] | None:
    """Decode three per-mille shares as percentages."""
    if raw is None or len(raw) < 6:
        return None
    values = [int.from_bytes(raw[i:i + 2], "little") for i in (0, 2, 4)]
    a, b, c = (None if v == 0xFFFF else v / 10 for v in values)
    return a, b, c


def dated_count(raw: bytes | None) -> tuple[date | None, int | None]:
    """Decode a YY MM DD date followed by a 16-bit count."""
    if raw is None or len(raw) < 3:
        return None, None
    try:
        day = date(2000 + raw[0], raw[1], raw[2])
    except ValueError:
        day = None
    return day, counter(raw[3:], 2)


def session_started(data: bytes) -> bool | None:
    """Return True for the drive unit's service-session receipt."""
    if component_reply(DRIVE_UNIT_SLOT, BATTERY_GROUP, SESSION_START, data) is None:
        return None
    return True


def battery_command(selector: int) -> bytes:
    """Build the drive unit's battery read for one value."""
    return component_command(DRIVE_UNIT_SLOT, BATTERY_GROUP, BATTERY_READ, bytes([0x01, selector]))


@dataclass(frozen=True, slots=True)
class Reading:
    """One decoded battery value; None when the bike reports no value."""

    value: int | None


def battery_reply(selector: int, data: bytes) -> Reading | None:
    """Decode a battery read reply, or return None for unrelated traffic."""
    params = component_reply(DRIVE_UNIT_SLOT, BATTERY_GROUP, BATTERY_READ, data)
    if params is None or len(params) < 3 or params[1] != selector:
        return None
    if selector == CHARGE_CYCLES:
        if len(params) < 4:
            return None
        value = int.from_bytes(params[2:4], "little")
        return Reading(None if value == 0xFFFF else value)
    value = params[2]
    return Reading(value if value <= 100 else None)
