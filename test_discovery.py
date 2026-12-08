"""Bounds and read-only guarantees for the separate discovery tool."""

import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from hubx_discovery import ConfigChunks, capture_serial, decode_config, parse_usb_config, read_request, target_path
from hubx_serial import crc8


def chunk(count, index, data):
    return struct.pack("<BBH", count, index, len(data)) + data


class DiscoveryTests(unittest.TestCase):
    def test_only_exact_target_vid_pid_is_accepted(self):
        self.assertTrue(target_path(r"\\?\hid#vid_c019&pid_b300&mi_02&col01#instance"))
        self.assertFalse(target_path("vid_c019&pid_b3000&mi_02"))
        self.assertFalse(target_path("vid_1234&pid_b300&mi_02"))

    def test_unknown_commands_and_page_changes_never_reach_device(self):
        hub = Mock()
        for command, payload in ((19, b""), (20, b""), (49, b""), (22, b"\x04"),
                                 (22, b""), (80, b"\x01")):
            with self.assertRaises(ValueError):
                read_request(hub, command, payload)
        hub.send.assert_not_called()
        read_request(hub, 22, b"\0")
        hub.send.assert_called_once_with(22, b"\0")

    def test_config_requires_complete_transfer_and_valid_crc(self):
        data = bytes(range(256)) + b"abc"
        encoded = data + bytes([crc8(data)])
        parser = ConfigChunks()
        self.assertIsNone(parser.feed(chunk(2, 1, encoded[246:])))
        self.assertIsNone(parser.feed(chunk(2, 0, encoded[:246])))
        self.assertEqual(parser.feed(chunk(2, 1, encoded[246:])), data)
        damaged = encoded[:-1] + bytes([encoded[-1] ^ 1])
        parser = ConfigChunks()
        parser.feed(chunk(2, 0, damaged[:246]))
        with self.assertRaisesRegex(ValueError, "CRC"):
            parser.feed(chunk(2, 1, damaged[246:]))

    def test_rejects_oversized_and_nonfinal_short_config_chunks(self):
        parser = ConfigChunks()
        self.assertIsNone(parser.feed(chunk(2, 0, b"a" * 245)))
        self.assertIsNone(parser.feed(chunk(1, 0, b"a" * 247)))
        self.assertFalse(parser.parts)

    def test_decodes_versioned_optional_config_tail_without_writing(self):
        data = bytearray(17 + 6 * 48 + 6 * 16 + 8)
        data[1], data[5] = 128 | 8, 50
        data.extend([0, 0, 1, 1, 166, 252, 2, 4, 7, 5, 3, 6, 177, 192])
        result = decode_config(data)
        self.assertEqual(result["image_background_mask"], 8)
        self.assertEqual(result["tilt_switching"], 1)
        self.assertEqual(result["enabled_pages"], ["power", "watchface", "images", "spectrum", "answers", "player"])
        self.assertTrue(result["parallax"])
        self.assertFalse(result["keyboard_ice"])
        self.assertFalse(decode_config(bytes(17))["tail_decoded"])

    def test_usb_interfaces_and_endpoints_are_decoded_with_bounds(self):
        data = bytes([9, 2, 34, 0, 1, 1, 0, 128, 50,
                      9, 4, 2, 0, 1, 3, 0, 0, 0,
                      9, 33, 17, 1, 0, 1, 34, 120, 0,
                      7, 5, 129, 3, 64, 0, 1])
        interface = parse_usb_config(data)[0]
        self.assertEqual(interface["interface"], 2)
        self.assertEqual(interface["hid_report_descriptor_bytes"], 120)
        self.assertEqual(interface["endpoints"][0]["transfer"], "interrupt")
        self.assertEqual(interface["endpoints"][0]["direction"], "in")
        with self.assertRaises(ValueError):
            parse_usb_config(b"\0\x04")
        with self.assertRaises(ValueError):
            parse_usb_config(data[:-1])


    def test_serial_capture_sends_only_identity_and_boundary_page_queries(self):
        hub = Mock()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "trace.jsonl"
            with patch("hubx_discovery.HubX") as factory, patch(
                    "hubx_discovery.time.monotonic", side_effect=[0, 2, 2, 4]):
                factory.return_value.__enter__.return_value = hub
                result = capture_serial(1, "test", output, "COM3")
            hub.probe.assert_called_once_with()
            self.assertEqual(hub.send.call_args_list, [call(22, b"\0"), call(22, b"\0")])
            records = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual([r["phase"] for r in records if r["type"] == "query"], ["before", "after"])
            self.assertEqual(records[-1]["type"], "capture_end")
            self.assertEqual(result["errors"], [])


if __name__ == "__main__":
    unittest.main()
