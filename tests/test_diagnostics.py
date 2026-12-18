"""The battery diagnostic session ends the drive unit's service session.

A simulated display answers with replies captured from an EP800 drive unit
with an SC-EM800 display. Bleak is replaced by stand-ins, so these tests run
without Home Assistant or a Bluetooth adapter.
"""

import asyncio
import importlib
from pathlib import Path
import sys
import types
import unittest

_PACKAGE = Path(__file__).resolve().parents[1] / "custom_components/shimano_steps"


class _BleakError(Exception):
    pass


def _stub(name, **attributes):
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    sys.modules.setdefault(name, module)


_stub("bleak", BleakClient=object)
_stub("bleak.backends")
_stub("bleak.backends.device", BLEDevice=object)
_stub("bleak.exc", BleakError=_BleakError)
_stub("bleak_retry_connector", establish_connection=None)
# Load the modules without the package __init__, which needs Home Assistant.
_package = types.ModuleType("shimano_steps")
_package.__path__ = [str(_PACKAGE)]
sys.modules.setdefault("shimano_steps", _package)
diagnostics = importlib.import_module("shimano_steps.diagnostics")
const = importlib.import_module("shimano_steps.const")
etube = importlib.import_module("shimano_steps.etube")

END_COMMAND = bytes.fromhex("000c00")
CAPTURED_BATTERY = {
    etube.CHARGE_CYCLES: "0032be00004f001515ff",
    etube.STATE_OF_CHARGE: "0032be000156010101ff",
    etube.HEALTH: "0032be00025a020000ff",
}
SESSION_RECEIPT = "0032120113ffff0808ff"


class _NoLoginService:
    """An E-TUBE service without login characteristics."""

    def get_characteristic(self, _uuid):
        return None


class _Services:
    def get_service(self, uuid):
        return _NoLoginService() if uuid == const.ETUBE_SERVICE else None


class FakeDisplay:
    """Answer gateway and drive unit commands the way the captured bike did."""

    def __init__(self, **behaviour):
        self.refuse_control = behaviour.get("refuse_control")
        self.refuse_end = behaviour.get("refuse_end", False)
        self.send_receipt = behaviour.get("send_receipt", True)
        self.reject_selector = behaviour.get("reject_selector")
        self.drop_before_end = behaviour.get("drop_before_end", False)
        # Bluetooth errors raised by the first N end requests (GATT error 133).
        self.end_errors = behaviour.get("end_errors", 0)
        self.services = _Services()
        self.is_connected = True
        self.in_session = False
        self.events: list[str] = []
        self._callbacks = {}

    async def pair(self):
        return True

    async def start_notify(self, uuid, callback):
        self._callbacks[uuid] = callback

    async def disconnect(self):
        self.is_connected = False
        self.events.append("disconnect")

    def _notify(self, uuid, hex_data):
        self._callbacks[uuid](None, bytearray.fromhex(hex_data))

    async def write_gatt_char(self, uuid, data, response=True):
        data = bytes(data)
        self.events.append(data.hex())
        if data == END_COMMAND and self.end_errors:
            self.end_errors -= 1
            raise _BleakError("Bluetooth GATT Error address=AA:BB:CC:DD:EE:FF error=133")
        if uuid == const.GATEWAY_COMMAND:
            self._gateway(data)
        elif uuid == const.COMPONENT_COMMAND:
            self._component(data)

    def _gateway(self, data):
        control, params = data[1], data[2:]
        status = "01" if control == self.refuse_control else "00"
        if data == END_COMMAND:
            status = "01" if self.refuse_end else "00"
            self.in_session = self.refuse_end
        reply = f"{control + 0x20:02x}{status}230100"
        self._notify(const.GATEWAY_RESPONSE, reply)
        if control == etube.SESSION_CONTROL and params == b"\x01" and status == "00":
            self.in_session = True
            if self.send_receipt:
                self._notify(const.COMPONENT_RESPONSE, SESSION_RECEIPT)
            if self.drop_before_end:
                self.is_connected = False

    def _component(self, data):
        opcode, selector = data[2], data[-1]
        if opcode == etube.BATTERY_READ:
            if selector == self.reject_selector:
                self._notify(const.COMPONENT_RESPONSE, "0032bf3a00ffff67ffff")
            else:
                self._notify(const.COMPONENT_RESPONSE, CAPTURED_BATTERY[selector])
        elif opcode == etube.USAGE_READ:
            # The usage counters are optional; reject them to keep the test short.
            self._notify(const.COMPONENT_RESPONSE, f"0032c7{selector:02x}")


class _Device:
    address = "AA:BB:CC:DD:EE:FF"


class SessionTests(unittest.TestCase):
    def setUp(self):
        diagnostics._END_SESSION_RETRY_DELAY = 0
        self.left_open = 0

    def _left_open(self):
        self.left_open += 1

    def read(self, display):
        async def connect(*_args, **_kwargs):
            return display

        diagnostics.establish_connection = connect
        return asyncio.run(
            diagnostics.async_read_battery_diagnostics(
                _Device(), "000000", on_session_left_open=self._left_open
            )
        )

    def assertEndedBeforeDisconnect(self, display):
        self.assertIn(END_COMMAND.hex(), display.events)
        self.assertLess(
            display.events.index(END_COMMAND.hex()), display.events.index("disconnect")
        )
        self.assertFalse(display.in_session)

    def test_successful_read_ends_the_session(self):
        display = FakeDisplay()
        result = self.read(display)
        self.assertEqual(
            (result.charge_cycles, result.charge_percent, result.health_percent), (79, 86, 90)
        )
        self.assertEndedBeforeDisconnect(display)
        self.assertEqual(display.events[-2:], [END_COMMAND.hex(), "disconnect"])
        self.assertIs(result.session_ended, True)
        self.assertEqual(self.left_open, 0)

    def test_rejected_battery_read_still_ends_the_session(self):
        display = FakeDisplay(reject_selector=etube.HEALTH)
        with self.assertRaises(etube.CommandRejected):
            self.read(display)
        self.assertEndedBeforeDisconnect(display)

    def test_missing_session_receipt_still_ends_the_session(self):
        display = FakeDisplay(send_receipt=False)
        with self.assertRaises(diagnostics.DiagnosticsError):
            self.read(display)
        self.assertEndedBeforeDisconnect(display)

    def test_no_end_command_before_the_session_was_requested(self):
        display = FakeDisplay(refuse_control=0x06)
        with self.assertRaises(diagnostics.DiagnosticsError):
            self.read(display)
        self.assertNotIn(END_COMMAND.hex(), display.events)
        self.assertEqual(display.events[-1], "disconnect")

    def test_refused_end_is_logged_without_losing_the_values(self):
        display = FakeDisplay(refuse_end=True)
        with self.assertLogs(diagnostics._LOGGER, "WARNING") as logs:
            result = self.read(display)
        self.assertEqual(result.health_percent, 90)
        self.assertIn("remove its battery", logs.output[0])
        self.assertNotIn(_Device.address, logs.output[0])
        self.assertEqual(display.events[-1], "disconnect")
        # A refusal is an answer, so it is not repeated.
        self.assertEqual(display.events.count(END_COMMAND.hex()), 1)
        self.assertIs(result.session_ended, False)
        self.assertEqual(self.left_open, 1)

    def test_lost_link_before_the_end_is_logged(self):
        display = FakeDisplay(drop_before_end=True)
        with self.assertLogs(diagnostics._LOGGER, "WARNING") as logs:
            self.read(display)
        self.assertNotIn(END_COMMAND.hex(), display.events)
        self.assertIn("disconnected before its service session", logs.output[0])
        self.assertEqual(self.left_open, 1)

    def test_bluetooth_error_on_the_end_is_retried(self):
        display = FakeDisplay(end_errors=1)
        result = self.read(display)
        self.assertEqual(display.events.count(END_COMMAND.hex()), 2)
        self.assertEndedBeforeDisconnect(display)
        self.assertIs(result.session_ended, True)
        self.assertEqual(self.left_open, 0)

    def test_repeated_bluetooth_errors_report_the_open_session(self):
        display = FakeDisplay(end_errors=10)
        with self.assertLogs(diagnostics._LOGGER, "WARNING") as logs:
            result = self.read(display)
        self.assertEqual(
            display.events.count(END_COMMAND.hex()), diagnostics._END_SESSION_ATTEMPTS
        )
        self.assertEqual(result.health_percent, 90)
        self.assertIs(result.session_ended, False)
        self.assertEqual(self.left_open, 1)
        self.assertIn("remove its battery", logs.output[-1])
        self.assertNotIn(_Device.address, logs.output[-1])
        self.assertEqual(display.events[-1], "disconnect")

    def test_failed_read_still_reports_the_open_session(self):
        display = FakeDisplay(reject_selector=etube.HEALTH, end_errors=10)
        with self.assertLogs(diagnostics._LOGGER, "WARNING"):
            with self.assertRaises(etube.CommandRejected):
                self.read(display)
        self.assertEqual(self.left_open, 1)

    def test_no_report_without_a_session(self):
        display = FakeDisplay(refuse_control=0x06)
        with self.assertRaises(diagnostics.DiagnosticsError):
            self.read(display)
        self.assertEqual(self.left_open, 0)


if __name__ == "__main__":
    unittest.main()
