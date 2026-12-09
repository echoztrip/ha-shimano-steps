"""E-TUBE login proofs and battery replies checked against a real capture.

The challenge, proofs and replies below were recorded from an EP800 drive
unit with an SC-EM800 display using the factory passkey. A third-party app
reported 90% battery health and 79 charge cycles during the same session.
"""

from pathlib import Path
import runpy
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aes_reference import encrypt_block  # noqa: E402

etube = runpy.run_path(
    Path(__file__).resolve().parents[1] / "custom_components/shimano_steps/etube.py"
)


class ReferenceAesTests(unittest.TestCase):
    def test_fips_197_vector(self):
        self.assertEqual(
            encrypt_block(bytes(range(16)), bytes.fromhex("00112233445566778899aabbccddeeff")),
            bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a"),
        )


class LoginTests(unittest.TestCase):
    NONCE = bytes.fromhex("800ce5785c01f4ae447829853f1d21fe")

    def test_proofs_match_capture(self):
        user, app = etube["auth_packets"]("000000", self.NONCE, encrypt_block)
        self.assertEqual(user.hex(), "01" + "1f88684fcd167e39d918b933fddd01fc")
        self.assertEqual(app.hex(), "02" + "5a83e73b0782678bbc05520bd45d7dc3")

    def test_wrong_passkey_changes_only_the_user_proof(self):
        user, app = etube["auth_packets"]("123456", self.NONCE, encrypt_block)
        self.assertNotEqual(user.hex(), "01" + "1f88684fcd167e39d918b933fddd01fc")
        self.assertEqual(app.hex(), "02" + "5a83e73b0782678bbc05520bd45d7dc3")

    def test_passkey_validation(self):
        for invalid in ("", "12345", "1234567", "12a456", "１２３４５６"):
            with self.assertRaises(ValueError):
                etube["auth_packets"](invalid, self.NONCE, encrypt_block)

    def test_auth_results(self):
        result = etube["auth_result"]
        self.assertTrue(result(1, bytes.fromhex("100101")))
        self.assertTrue(result(2, bytes.fromhex("100201")))
        self.assertFalse(result(1, bytes.fromhex("100102")))
        self.assertIsNone(result(2, bytes.fromhex("100101")))
        self.assertIsNone(result(1, b"\x10"))


class GatewayTests(unittest.TestCase):
    def test_setup_commands_and_replies(self):
        command, reply = etube["gateway_command"], etube["gateway_reply"]
        self.assertEqual(
            [command(control, params).hex(" ") for control, params in etube["SESSION_SETUP"]],
            ["00 05", "00 03 00", "00 04", "00 06 00", "00 0d 00", "00 0c 01"],
        )
        self.assertEqual(reply(0x06, bytes.fromhex("2600230100")), bytes.fromhex("00230100"))
        self.assertEqual(reply(0x0C, bytes.fromhex("2c00230100")), bytes.fromhex("00230100"))
        self.assertIsNone(reply(0x06, bytes.fromhex("2300")))

    def test_end_command_mirrors_the_start_request(self):
        command = etube["gateway_command"]
        self.assertEqual(
            [command(control, params).hex(" ") for control, params in etube["SESSION_END"]],
            ["00 0c 00"],
        )
        self.assertIn((etube["SESSION_CONTROL"], b"\x01"), etube["SESSION_SETUP"])

    def test_service_session_receipt(self):
        started = etube["session_started"]
        self.assertTrue(started(bytes.fromhex("0032120113ffff0808ff")))
        for unrelated in ("0032be00004f001515ff", "00058850507266", "0d040e1013"):
            self.assertIsNone(started(bytes.fromhex(unrelated)))

    def test_rejection_without_service_session(self):
        # The drive unit's answer to a battery read before the session started.
        with self.assertRaises(etube["CommandRejected"]):
            etube["battery_reply"](etube["CHARGE_CYCLES"], bytes.fromhex("0032bf3a00ffff67ffff"))


class BatteryReplyTests(unittest.TestCase):
    def decode(self, selector, hex_reply):
        reading = etube["battery_reply"](selector, bytes.fromhex(hex_reply))
        return None if reading is None else reading.value

    def test_commands(self):
        command = etube["battery_command"]
        self.assertEqual(command(etube["CHARGE_CYCLES"]).hex(" "), "00 32 bc 01 00")
        self.assertEqual(command(etube["HEALTH"]).hex(" "), "00 32 bc 01 02")

    def test_captured_values(self):
        self.assertEqual(self.decode(etube["CHARGE_CYCLES"], "0032be00004f001515ff"), 79)
        self.assertEqual(self.decode(etube["STATE_OF_CHARGE"], "0032be000156010101ff"), 86)
        self.assertEqual(self.decode(etube["HEALTH"], "0032be00025a020000ff"), 90)

    def test_unrelated_traffic_is_ignored(self):
        for unrelated in ("0032120113ffff0808ff", "0032c60cf4984000ffff", "0016fe00035509", ""):
            self.assertIsNone(self.decode(etube["HEALTH"], unrelated))
        self.assertIsNone(self.decode(etube["HEALTH"], "0032be00004f001515ff"))

    def test_missing_values(self):
        reading = etube["battery_reply"]
        self.assertIsNone(reading(etube["CHARGE_CYCLES"], bytes.fromhex("0032be0000ffff")).value)
        self.assertIsNone(reading(etube["HEALTH"], bytes.fromhex("0032be0002ff")).value)

    def test_rejection(self):
        with self.assertRaises(etube["CommandRejected"]):
            etube["battery_reply"](etube["HEALTH"], bytes.fromhex("0032bf02"))


class UsageCounterTests(unittest.TestCase):
    # Replies to `00 32 c4 SS` captured from the same EP800.
    CAPTURED = {
        0x0C: "0032c60cf4984000ffff",
        0x0B: "0032c60b21050000ffff",
        0x3F: "0032c63fd0370000ffff",
        0x0A: "0032c60a05000000ffff",
        0x40: "0032c640fd0078026900",
        0x41: "0032c641090180023700",
        0x42: "0032c642820000ffffff",
        0x43: "0032c6431a0b1d0100ff",
        0x44: "0032c644940004032d00",
        0x45: "0032c6459e00fd022800",
        0x46: "0032c646c04206ffffff",
        0x47: "0032c64717011fc600ff",
    }

    def raw(self, selector):
        return etube["usage_reply"](selector, bytes.fromhex(self.CAPTURED[selector]))

    def test_command(self):
        self.assertEqual(etube["usage_command"](0x3F).hex(" "), "00 32 c4 3f")

    def test_counters(self):
        counter = etube["counter"]
        self.assertEqual(counter(self.raw(0x0C), 4), 4_233_460)
        self.assertEqual(counter(self.raw(0x0B), 4), 1_313)
        self.assertEqual(counter(self.raw(0x3F), 4), 14_288)
        self.assertEqual(counter(self.raw(0x0A), 4), 5)
        self.assertEqual(counter(self.raw(0x46), 3), 410_304)
        self.assertEqual(counter(self.raw(0x42), 3), 130)
        self.assertIsNone(counter(b"\xff\xff\xff", 3))
        self.assertIsNone(counter(None, 4))

    def test_mode_shares(self):
        shares = etube["mode_shares"]
        self.assertEqual(shares(self.raw(0x44)), (14.8, 77.2, 4.5))
        self.assertEqual(shares(self.raw(0x45)), (15.8, 76.5, 4.0))
        self.assertEqual(shares(self.raw(0x40)), (25.3, 63.2, 10.5))
        self.assertEqual(shares(bytes.fromhex("ffff0100ffff")), (None, 0.1, None))
        self.assertIsNone(shares(b"\x01"))

    def test_dated_counts(self):
        from datetime import date
        dated = etube["dated_count"]
        self.assertEqual(dated(self.raw(0x47)), (date(2023, 1, 31), 198))
        self.assertEqual(dated(self.raw(0x43)), (date(2026, 11, 29), 1))
        self.assertEqual(dated(bytes.fromhex("ff0000ffff")), (None, None))

    def test_unrelated_and_other_selectors(self):
        reply = etube["usage_reply"]
        self.assertIsNone(reply(0x3F, bytes.fromhex(self.CAPTURED[0x0C])))
        self.assertIsNone(reply(0x3F, bytes.fromhex("0032be00004f001515ff")))
        with self.assertRaises(etube["CommandRejected"]):
            reply(0x3F, bytes.fromhex("0032c73f"))
