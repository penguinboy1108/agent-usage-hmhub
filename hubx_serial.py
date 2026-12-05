"""Offline HM HubX serial probe and image uploader for firmware 1.3.7."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass
from pathlib import Path
import struct
import time
from typing import Iterator


VID = 0xC019
PID = 0xB300
BAUD_RATE = 115200
PACKET_SIZE = 253
PAYLOAD_SIZE = 250
HEADER = 0xAA

CMD_HANDSHAKE = 17
CMD_SCREEN_PAGE = 22
CMD_IMAGE_START = 49
CMD_IMAGE_DATA = 50
CMD_IMAGE_CLEAR = 51
CMD_IMAGE_COMMIT = 52
CMD_IMAGE_CANCEL = 53
CMD_IMAGE_STATUS = 54

DISPLAY_WIDTH = 320
DISPLAY_HEIGHT = 170
FRAME_BYTES = DISPLAY_WIDTH * DISPLAY_HEIGHT * 2


def crc8(data: bytes | bytearray | memoryview) -> int:
    """CRC-8/SMBUS-style table equivalent used by the official web driver."""
    crc = 0
    for value in data:
        crc ^= value
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def make_packet(command: int, payload: bytes = b"") -> bytes:
    if not 0 <= command <= 0xFF:
        raise ValueError("command must fit in one byte")
    if len(payload) > PAYLOAD_SIZE:
        raise ValueError(f"payload is too large: {len(payload)} > {PAYLOAD_SIZE}")
    packet = bytearray(PACKET_SIZE)
    packet[0] = HEADER
    packet[2] = command
    packet[3:3 + len(payload)] = payload
    packet[1] = crc8(packet[2:])
    return bytes(packet)


class PacketReader:
    def __init__(self) -> None:
        self.buffer = bytearray()

    def feed(self, data: bytes) -> Iterator[tuple[int, bytes]]:
        self.buffer.extend(data)
        while True:
            try:
                start = self.buffer.index(HEADER)
            except ValueError:
                self.buffer.clear()
                return
            if start:
                del self.buffer[:start]
            if len(self.buffer) < PACKET_SIZE:
                return
            candidate = self.buffer[:PACKET_SIZE]
            if crc8(candidate[2:]) != candidate[1]:
                del self.buffer[0]
                continue
            del self.buffer[:PACKET_SIZE]
            yield candidate[2], bytes(candidate[3:])


@dataclass(frozen=True)
class DeviceInfo:
    hardware_id: int
    firmware_version: int
    flash_size: int
    state_type: int
    max_frames: int

    @property
    def product(self) -> str:
        return "HM HubX" if self.hardware_id & 0xFF00 == 0xB300 else "unknown HM device"


def find_port(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        raise RuntimeError("pyserial is required: python -m pip install pyserial") from exc
    matches = [p.device for p in list_ports.comports() if p.vid == VID and p.pid == PID]
    if not matches:
        raise RuntimeError("HM HubX serial port not found (VID C019 / PID B300)")
    if len(matches) > 1:
        raise RuntimeError("multiple HubX ports found; pass --port explicitly: " + ", ".join(matches))
    return matches[0]


class HubX:
    def __init__(self, port: str | None = None) -> None:
        self.port_name = find_port(port)
        self.serial = None
        self.reader = PacketReader()
        self.pending: deque[tuple[int, bytes]] = deque()

    def __enter__(self) -> "HubX":
        try:
            import serial
        except ImportError as exc:
            raise RuntimeError("pyserial is required: python -m pip install pyserial") from exc
        self.serial = serial.Serial(
            self.port_name, BAUD_RATE, bytesize=8, parity="N", stopbits=1,
            timeout=0.2, write_timeout=3
        )
        try:
            self.serial.set_buffer_size(rx_size=32768, tx_size=32768)
        except (AttributeError, OSError):
            pass
        self.serial.reset_input_buffer()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self.serial is not None:
            self.serial.close()
            self.serial = None

    def send(self, command: int, payload: bytes = b"") -> None:
        if self.serial is None:
            raise RuntimeError("serial port is not open")
        packet = make_packet(command, payload)
        written = self.serial.write(packet)
        if written != len(packet):
            raise RuntimeError(f"short serial write: {written}/{len(packet)}")

    def receive(self, timeout: float) -> tuple[int, bytes]:
        if self.serial is None:
            raise RuntimeError("serial port is not open")
        if self.pending:
            return self.pending.popleft()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self.serial.read(max(1, self.serial.in_waiting))
            if not chunk:
                continue
            packets = list(self.reader.feed(chunk))
            if packets:
                self.pending.extend(packets[1:])
                return packets[0]
        raise TimeoutError("timed out waiting for HubX response")

    def probe(self, timeout: float = 5.0) -> DeviceInfo:
        self.send(CMD_HANDSHAKE)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            command, payload = self.receive(max(0.1, deadline - time.monotonic()))
            if command != CMD_HANDSHAKE:
                continue
            info = DeviceInfo(
                hardware_id=struct.unpack_from("<I", payload, 0)[0],
                firmware_version=struct.unpack_from("<I", payload, 4)[0],
                flash_size=struct.unpack_from("<I", payload, 8)[0],
                state_type=payload[12],
                max_frames=struct.unpack_from("<H", payload, 13)[0],
            )
            if info.hardware_id & 0xFF00 != 0xB300:
                raise RuntimeError(f"connected device is not HubX: hardware 0x{info.hardware_id:08x}")
            return info
        raise TimeoutError("HubX did not answer the handshake")

    def upload_frame(self, frame: bytes, interval_ms: int = 100,
                     timeout: float = 150.0) -> None:
        if len(frame) != FRAME_BYTES:
            raise ValueError(f"expected one {FRAME_BYTES}-byte RGB565 frame")
        token = int(time.time_ns() // 1_000_000) & 0xFFFFFFFF or 1
        start = struct.pack("<HHII", 1, interval_ms, len(frame), token)
        self.send(CMD_IMAGE_START, start)
        deadline = time.monotonic() + timeout
        next_status = time.monotonic() + 5
        furthest = 0
        last_percent = -1
        try:
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_status:
                    self.send(CMD_IMAGE_STATUS, struct.pack("<I", token))
                    next_status = now + 5
                try:
                    command, payload = self.receive(min(1.0, max(0.1, deadline - now)))
                except TimeoutError:
                    continue
                if command == CMD_IMAGE_DATA:
                    offset, length = struct.unpack_from("<IH", payload, 0)
                    if not 0 < length <= PAYLOAD_SIZE - 6 or offset + length > len(frame):
                        raise RuntimeError(f"invalid device data request: offset={offset}, length={length}")
                    response = bytearray(PAYLOAD_SIZE)
                    struct.pack_into("<IH", response, 0, offset, length)
                    response[6:6 + length] = frame[offset:offset + length]
                    self.send(CMD_IMAGE_DATA, response)
                    furthest = max(furthest, offset + length)
                    percent = int(100 * furthest / len(frame))
                    if percent != last_percent:
                        print(f"\rUploading to HubX: {percent:3d}%", end="", flush=True)
                        last_percent = percent
                elif command == CMD_IMAGE_STATUS:
                    state = payload[0]
                    committed, total, reply_token = struct.unpack_from("<III", payload, 1)
                    if reply_token != token or total != len(frame):
                        continue
                    if state == 2 and committed == len(frame):
                        self.send(CMD_IMAGE_COMMIT)
                        if last_percent < 100:
                            print("\rUploading to HubX: 100%", flush=True)
                        else:
                            print()
                        return
                    if state != 1:
                        raise RuntimeError(f"HubX rejected image upload (state {state})")
            raise TimeoutError("image upload did not finish before timeout")
        except BaseException:
            try:
                self.send(CMD_IMAGE_CANCEL, struct.pack("<I", token))
            except Exception:
                pass
            raise


# RGB565 little-endian: low byte = GGGBBBBB, high byte = RRRRRGGG.
_R_HIGH = bytes(v & 0xF8 for v in range(256))
_G_HIGH = bytes(v >> 5 for v in range(256))
_G_LOW = bytes((v & 0x1C) << 3 for v in range(256))
_B_LOW = bytes(v >> 3 for v in range(256))


def _or_bytes(first: bytes, second: bytes) -> bytes:
    return (int.from_bytes(first, "little") | int.from_bytes(second, "little")).to_bytes(
        len(first), "little")


def frame_from_image(source) -> bytes:
    """Letterbox a PIL image to the display and pack it as RGB565 little-endian.

    Uses per-channel lookup tables instead of a per-pixel Python loop.
    """
    from PIL import Image, ImageOps

    image = source.convert("RGB")
    if image.size != (DISPLAY_WIDTH, DISPLAY_HEIGHT):
        image = ImageOps.contain(image, (DISPLAY_WIDTH, DISPLAY_HEIGHT))
        canvas = Image.new("RGB", (DISPLAY_WIDTH, DISPLAY_HEIGHT), "black")
        canvas.paste(image, ((DISPLAY_WIDTH - image.width) // 2,
                             (DISPLAY_HEIGHT - image.height) // 2))
        image = canvas
    red, green, blue = (channel.tobytes() for channel in image.split())
    result = bytearray(FRAME_BYTES)
    result[0::2] = _or_bytes(green.translate(_G_LOW), blue.translate(_B_LOW))
    result[1::2] = _or_bytes(red.translate(_R_HIGH), green.translate(_G_HIGH))
    return bytes(result)


def image_to_rgb565(path: Path) -> bytes:
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Pillow is required: python -m pip install Pillow") from exc
    with Image.open(path) as source:
        return frame_from_image(source)


def _firmware_string(value: int) -> str:
    return f"{value >> 16}.{(value >> 8) & 0xFF}.{value & 0xFF}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="serial port, for example COM3; auto-detected by default")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("probe", help="perform a read-only identity handshake")
    upload = sub.add_parser("upload", help="upload one image to HubX flash")
    upload.add_argument("image", type=Path)
    args = parser.parse_args()

    with HubX(args.port) as hub:
        info = hub.probe()
        print(
            f"{info.product} on {hub.port_name}: hardware=0x{info.hardware_id:08x}, "
            f"firmware={_firmware_string(info.firmware_version)}, "
            f"flash={info.flash_size // (1024 * 1024)} MiB, max_frames={info.max_frames}"
        )
        if args.command == "upload":
            hub.upload_frame(image_to_rgb565(args.image))


if __name__ == "__main__":
    main()
