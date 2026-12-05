"""Pure protocol tests; no HubX is required."""

import unittest

import struct

from PIL import Image

from hubx_serial import (DISPLAY_HEIGHT, DISPLAY_WIDTH, FRAME_BYTES, HEADER, PACKET_SIZE,
                         PacketReader, crc8, frame_from_image, make_packet)


class ProtocolTests(unittest.TestCase):
    def test_crc_matches_official_table_prefix(self):
        self.assertEqual(crc8(b"\x00"), 0)
        self.assertEqual(crc8(b"\x01"), 7)
        self.assertEqual(crc8(b"\x02"), 14)
        self.assertEqual(crc8(b"\x03"), 9)

    def test_packet_shape_and_checksum(self):
        packet = make_packet(17)
        self.assertEqual(len(packet), PACKET_SIZE)
        self.assertEqual(packet[0], HEADER)
        self.assertEqual(packet[2], 17)
        self.assertEqual(packet[1], crc8(packet[2:]))

    def test_reader_resynchronizes(self):
        packet = make_packet(49, b"abc")
        reader = PacketReader()
        self.assertEqual(list(reader.feed(b"junk" + packet[:40])), [])
        parsed = list(reader.feed(packet[40:]))
        self.assertEqual(parsed[0][0], 49)
        self.assertEqual(parsed[0][1][:3], b"abc")

    def test_rgb565_matches_reference_packing(self):
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (123, 45, 201), (7, 3, 7), (255, 255, 255)]
        image = Image.new("RGB", (DISPLAY_WIDTH, DISPLAY_HEIGHT))
        image.putdata([colors[i % len(colors)] for i in range(DISPLAY_WIDTH * DISPLAY_HEIGHT)])
        frame = frame_from_image(image)
        self.assertEqual(len(frame), FRAME_BYTES)
        for index in range(len(colors)):
            red, green, blue = colors[index]
            expected = ((red & 0xF8) << 8) | ((green & 0xFC) << 3) | (blue >> 3)
            self.assertEqual(struct.unpack_from("<H", frame, index * 2)[0], expected)

    def test_small_image_is_letterboxed_to_full_frame(self):
        self.assertEqual(len(frame_from_image(Image.new("RGB", (100, 50), "red"))), FRAME_BYTES)


if __name__ == "__main__":
    unittest.main()
