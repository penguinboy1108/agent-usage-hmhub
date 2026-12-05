"""Pure protocol tests; no HubX is required."""

import unittest

from hubx_serial import HEADER, PACKET_SIZE, PacketReader, crc8, make_packet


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


if __name__ == "__main__":
    unittest.main()
