"""Read-only HubX capability snapshots and device-filtered Windows input traces.

No HID output/feature writes, configuration changes, image uploads or firmware
commands are implemented here. Serial requests are restricted to documented reads.
"""

from __future__ import annotations

import argparse
from collections import Counter
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import asdict
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import time
import uuid

from hubx_serial import HubX, crc8, VID, PID


PROJECT = Path(__file__).resolve().parent
PAGES = {2: "power", 3: "watchface", 4: "images", 5: "spectrum",
         6: "answers", 7: "player", 8: "lights (LinkX)"}
READ_COMMANDS = {17, 18, 22, 80}


def target_path(path: str) -> bool:
    """Match only this VID/PID pair, never a general keyboard or mouse."""
    return bool(re.search(r"vid_c019&pid_b300(?=[&#\\]|$)", path, re.IGNORECASE))


def device_tag(path: str) -> str:
    # Do not persist PnP paths, device serials or per-PC instance identifiers.
    return hashlib.sha256(path.lower().encode()).hexdigest()[:12]


def stamp() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


class GUID(ct.Structure):
    _fields_ = [("data1", wt.DWORD), ("data2", wt.WORD), ("data3", wt.WORD),
                ("data4", ct.c_ubyte * 8)]

    @classmethod
    def from_text(cls, text: str):
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


class InterfaceData(ct.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("guid", GUID), ("flags", wt.DWORD),
                ("reserved", ct.c_size_t)]


class HidCaps(ct.Structure):
    _fields_ = [(name, wt.USHORT) for name in
                ("usage", "usage_page", "input_bytes", "output_bytes", "feature_bytes")]
    _fields_ += [("reserved", wt.USHORT * 17)]
    _fields_ += [(name, wt.USHORT) for name in
                ("link_nodes", "input_buttons", "input_values", "input_indices",
                 "output_buttons", "output_values", "output_indices",
                 "feature_buttons", "feature_values", "feature_indices")]


_CAP_PREFIX = [("usage_page", wt.USHORT), ("report_id", ct.c_ubyte),
               ("alias", ct.c_ubyte), ("bit_field", wt.USHORT),
               ("link_collection", wt.USHORT), ("link_usage", wt.USHORT),
               ("link_usage_page", wt.USHORT), ("is_range", ct.c_ubyte),
               ("string_range", ct.c_ubyte), ("designator_range", ct.c_ubyte),
               ("absolute", ct.c_ubyte)]


class ButtonCaps(ct.Structure):
    _fields_ = _CAP_PREFIX + [("reserved", wt.ULONG * 10), ("range", wt.USHORT * 8)]


class ValueCaps(ct.Structure):
    _fields_ = _CAP_PREFIX + [("has_null", ct.c_ubyte), ("reserved", ct.c_ubyte),
                              ("bit_size", wt.USHORT), ("report_count", wt.USHORT),
                              ("reserved2", wt.USHORT * 5), ("units_exp", wt.ULONG),
                              ("units", wt.ULONG), ("logical_min", wt.LONG),
                              ("logical_max", wt.LONG), ("physical_min", wt.LONG),
                              ("physical_max", wt.LONG), ("range", wt.USHORT * 8)]


def interface_paths(guid: GUID):
    setup = ct.WinDLL("setupapi", use_last_error=True)
    setup.SetupDiGetClassDevsW.argtypes = [ct.POINTER(GUID), wt.LPCWSTR, wt.HWND, wt.DWORD]
    setup.SetupDiGetClassDevsW.restype = wt.HANDLE
    setup.SetupDiEnumDeviceInterfaces.argtypes = [wt.HANDLE, ct.c_void_p, ct.POINTER(GUID),
                                                  wt.DWORD, ct.POINTER(InterfaceData)]
    setup.SetupDiGetDeviceInterfaceDetailW.argtypes = [wt.HANDLE, ct.POINTER(InterfaceData),
                                                       ct.c_void_p, wt.DWORD,
                                                       ct.POINTER(wt.DWORD), ct.c_void_p]
    setup.SetupDiDestroyDeviceInfoList.argtypes = [wt.HANDLE]
    handle = setup.SetupDiGetClassDevsW(ct.byref(guid), None, None, 0x12)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        index = 0
        while True:
            data = InterfaceData(cbSize=ct.sizeof(InterfaceData))
            if not setup.SetupDiEnumDeviceInterfaces(handle, None, ct.byref(guid), index, ct.byref(data)):
                if ct.get_last_error() == 259:
                    break
                raise ct.WinError(ct.get_last_error())
            index += 1
            needed = wt.DWORD()
            setup.SetupDiGetDeviceInterfaceDetailW(handle, ct.byref(data), None, 0,
                                                   ct.byref(needed), None)
            detail = ct.create_string_buffer(needed.value)
            ct.cast(detail, ct.POINTER(wt.DWORD))[0] = 8 if ct.sizeof(ct.c_void_p) == 8 else 6
            if not setup.SetupDiGetDeviceInterfaceDetailW(handle, ct.byref(data), detail,
                                                          needed, None, None):
                raise ct.WinError(ct.get_last_error())
            yield ct.wstring_at(ct.addressof(detail) + 4)
    finally:
        setup.SetupDiDestroyDeviceInfoList(handle)


def kernel_api():
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p,
                                    wt.DWORD, wt.DWORD, wt.HANDLE]
    kernel.CreateFileW.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    return kernel


def parse_usb_config(data: bytes) -> list[dict]:
    """Decode standard USB interface/endpoint descriptors, without strings."""
    interfaces = []
    current = None
    offset = 0
    while offset < len(data):
        if offset + 2 > len(data):
            raise ValueError("truncated USB descriptor")
        length, kind = data[offset:offset + 2]
        if length < 2 or offset + length > len(data):
            raise ValueError("invalid USB descriptor length")
        block = data[offset:offset + length]
        if kind == 4 and length >= 9:
            current = {"interface": block[2], "alternate": block[3], "class": block[5],
                       "subclass": block[6], "protocol": block[7], "endpoints": []}
            interfaces.append(current)
        elif kind == 5 and length >= 7 and current is not None:
            current["endpoints"].append({"address": block[2],
                                          "direction": "in" if block[2] & 128 else "out",
                                          "transfer": ("control", "isochronous", "bulk", "interrupt")[block[3] & 3],
                                          "max_packet_bytes": struct.unpack_from("<H", block, 4)[0],
                                          "interval": block[6]})
        elif kind == 0x21 and length >= 9 and current is not None:
            current["hid_report_descriptor_bytes"] = struct.unpack_from("<H", block, 7)[0]
        offset += length
    return interfaces


def usb_inventory() -> dict:
    """Use standard hub GET operations to read only the target's descriptors."""
    kernel = kernel_api()
    kernel.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ct.c_void_p, wt.DWORD,
                                        ct.c_void_p, wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p]
    kernel.DeviceIoControl.restype = wt.BOOL
    matches, unavailable = [], 0

    def ioctl(handle, code, request, size):
        buffer = ct.create_string_buffer(size)
        ct.memmove(buffer, request, len(request))
        returned = wt.DWORD()
        if not kernel.DeviceIoControl(handle, code, buffer, size, buffer, size, ct.byref(returned), None):
            return None
        return buffer.raw[:returned.value]

    def configuration(handle, port, size):
        # USB_DESCRIPTOR_REQUEST + USB GET_DESCRIPTOR(Configuration, index 0).
        request = struct.pack("<IBBHHH", port, 0x80, 6, 0x0200, 0, size)
        reply = ioctl(handle, 0x220410, request, 12 + size)
        return reply[12:] if reply is not None else None

    guid = GUID.from_text("f18a0e88-c30c-11d0-8815-00a0c906bed8")
    for path in interface_paths(guid):
        handle = kernel.CreateFileW(path, 0, 3, None, 3, 0, None)
        if handle == ct.c_void_p(-1).value:
            unavailable += 1
            continue
        try:
            # Enumerating port metadata does not read any attached input reports.
            for port in range(1, 33):
                info = ioctl(handle, 0x220448, struct.pack("<I", port), 4096)
                if info is None or len(info) < 24:
                    continue
                if struct.unpack_from("<HH", info, 12) != (VID, PID):
                    continue
                item = {"device_descriptor_hex": info[4:22].hex(),
                        "usb_version_bcd": struct.unpack_from("<H", info, 6)[0],
                        "device_version_bcd": struct.unpack_from("<H", info, 16)[0],
                        "speed": {0: "low", 1: "full", 2: "high", 3: "super"}.get(info[23], "unknown")}
                if "vid_" in path.lower():
                    identity = re.search(r"vid_([0-9a-f]{4})&pid_([0-9a-f]{4})", path, re.IGNORECASE)
                    if identity:
                        item["parent_hub_vid_pid"] = ":".join(identity.groups()).upper()
                descriptor = configuration(handle, port, 9)
                if descriptor and len(descriptor) >= 9:
                    total = struct.unpack_from("<H", descriptor, 2)[0]
                    if 9 <= total <= 65535:
                        data = configuration(handle, port, total)
                        if data and len(data) == total:
                            item["interfaces"] = parse_usb_config(data)
                matches.append(item)
        finally:
            kernel.CloseHandle(handle)
    return {"devices": matches, "unavailable_hubs": unavailable,
            "scope": "ports 1 through 32 of accessible hubs"}


def hid_inventory(*, read_features: bool = False) -> list[dict]:
    hid = ct.WinDLL("hid", use_last_error=True)
    hid.HidD_GetHidGuid.argtypes = [ct.POINTER(GUID)]
    hid.HidD_GetPreparsedData.argtypes = [wt.HANDLE, ct.POINTER(ct.c_void_p)]
    hid.HidD_FreePreparsedData.argtypes = [ct.c_void_p]
    hid.HidP_GetCaps.argtypes = [ct.c_void_p, ct.POINTER(HidCaps)]
    hid.HidP_GetCaps.restype = wt.LONG
    hid.HidD_GetFeature.argtypes = [wt.HANDLE, ct.c_void_p, wt.ULONG]
    hid.HidD_GetFeature.restype = ct.c_ubyte
    for name, cls in (("HidP_GetButtonCaps", ButtonCaps), ("HidP_GetValueCaps", ValueCaps)):
        method = getattr(hid, name)
        method.argtypes = [ct.c_int, ct.POINTER(cls), ct.POINTER(wt.USHORT), ct.c_void_p]
        method.restype = wt.LONG
    kernel = kernel_api()
    guid = GUID()
    hid.HidD_GetHidGuid(ct.byref(guid))
    devices = []
    for path in interface_paths(guid):
        if not target_path(path):
            continue
        item = {"device": device_tag(path)}
        devices.append(item)
        handle = kernel.CreateFileW(path, 0, 3, None, 3, 0, None)
        if handle == ct.c_void_p(-1).value:
            item["error"] = str(ct.WinError(ct.get_last_error()))
            continue
        preparsed = ct.c_void_p()
        try:
            if not hid.HidD_GetPreparsedData(handle, ct.byref(preparsed)):
                raise ct.WinError(ct.get_last_error())
            caps = HidCaps()
            if hid.HidP_GetCaps(preparsed, ct.byref(caps)) < 0:
                raise RuntimeError("HidP_GetCaps failed")
            item.update({name: getattr(caps, name) for name in
                         ("usage_page", "usage", "input_bytes", "output_bytes", "feature_bytes")})
            reports = {}
            for report_type, direction in enumerate(("input", "output", "feature")):
                records = []
                for suffix, cls, api in (("buttons", ButtonCaps, hid.HidP_GetButtonCaps),
                                         ("values", ValueCaps, hid.HidP_GetValueCaps)):
                    count = wt.USHORT(getattr(caps, f"{direction}_{suffix}"))
                    if not count.value:
                        continue
                    values = (cls * count.value)()
                    if api(report_type, values, ct.byref(count), preparsed) < 0:
                        continue
                    for value in values[:count.value]:
                        record = {"kind": suffix, "report_id": value.report_id,
                                  "usage_page": value.usage_page,
                                  "usage_min": value.range[0],
                                  "usage_max": value.range[1] if value.is_range else value.range[0]}
                        if suffix == "values":
                            record.update({name: getattr(value, name) for name in
                                           ("bit_size", "report_count", "logical_min", "logical_max")})
                        records.append(record)
                reports[direction] = records
            item["reports"] = reports
            if read_features and caps.usage_page >= 0xFF00 and caps.feature_bytes:
                features = []
                # Query only report IDs actually advertised by this descriptor.
                for report_id in sorted({r["report_id"] for r in reports["feature"]}):
                    buffer = ct.create_string_buffer(caps.feature_bytes)
                    buffer[0] = bytes([report_id])
                    success = bool(hid.HidD_GetFeature(handle, buffer, len(buffer)))
                    features.append({"report_id": report_id, "ok": success,
                                     "hex": buffer.raw.hex() if success else None,
                                     "error": None if success else ct.get_last_error()})
                item["feature_reads"] = features
        except (OSError, RuntimeError) as exc:
            item["error"] = str(exc)
        finally:
            if preparsed:
                hid.HidD_FreePreparsedData(preparsed)
            kernel.CloseHandle(handle)
    return devices


class ConfigChunks:
    """Reassemble and validate the official command-19 read response."""

    def __init__(self):
        self.count = 0
        self.parts: dict[int, bytes] = {}

    def feed(self, payload: bytes) -> bytes | None:
        if len(payload) < 4:
            return None
        count, index, length = struct.unpack_from("<BBH", payload)
        if not count or index >= count or not 0 < length <= 246 or len(payload) < 4 + length:
            return None
        if index < count - 1 and length != 246:
            return None
        if index == 0:
            self.count, self.parts = count, {}
        if count != self.count:
            return None
        self.parts[index] = payload[4:4 + length]
        if len(self.parts) != count:
            return None
        joined = b"".join(self.parts[i] for i in range(count))
        if len(joined) < 2 or crc8(joined[:-1]) != joined[-1]:
            raise ValueError("configuration CRC mismatch")
        return joined[:-1]


def decode_config(data: bytes) -> dict:
    if len(data) < 17:
        raise ValueError("configuration is too short")
    result = {"bytes": len(data), "layout": "official web driver 1.3.7",
              "language": data[2], "saved_page": data[3], "screen_direction": data[4],
              "brightness": data[5], "screen_follows_usb": data[6],
              "image_frames": struct.unpack_from("<H", data, 7)[0],
              "image_interval_ms": struct.unpack_from("<H", data, 9)[0],
              "cyberpunk_effect": data[15], "spectrum_style": data[16]}
    if data[1] & 0xC0 == 0x80:
        result["image_background_mask"] = data[1] & 63
    # Six 48-byte EQ presets + six 16-byte labels + eight-byte LED config.
    tail = 17 + 6 * 48 + 6 * 16 + 8
    if len(data) < tail + 4:
        result["tail_decoded"] = False
        return result
    result.update(zip(("power_mode", "branch_light_mode", "power_style", "tilt_switching"), data[tail:tail + 4]))
    tail += 4
    if len(data) >= tail + 8 and data[tail] == 166:
        mask = data[tail + 1]
        result["enabled_pages"] = [PAGES[n] for n in range(2, 8) if mask & 1 << n]
        result["page_order"] = [{"id": n, "name": PAGES.get(n, "unknown")}
                                for n in data[tail + 2:tail + 8]]
        tail += 8
    if len(data) > tail and data[tail] in (176, 177):
        result["parallax"] = data[tail] == 177
        tail += 1
    if len(data) > tail and data[tail] in (192, 193):
        result["keyboard_ice"] = data[tail] == 193
    return result


def read_request(hub: HubX, command: int, payload: bytes = b"") -> None:
    if command not in READ_COMMANDS or payload != (b"\0" if command == 22 else b""):
        raise ValueError("only documented read requests are permitted")
    if command == 22 and payload != b"\0":
        raise ValueError("page query must be zero, never a page selection")
    hub.send(command, payload)


def serial_snapshot(port: str | None) -> dict:
    result = {}
    with HubX(port) as hub:
        # probe() implements only the same command-17 identity handshake.
        info = hub.probe()
        result["identity"] = asdict(info)
        result["port"] = hub.port_name
        result["requests_sent"] = [17, 18, 22, 80]
        for command, payload in ((18, b""), (22, b"\0"), (80, b"")):
            read_request(hub, command, payload)
        config = ConfigChunks()
        counts = Counter()
        until = time.monotonic() + 5
        while time.monotonic() < until:
            try:
                command, payload = hub.receive(min(0.3, until - time.monotonic()))
            except TimeoutError:
                continue
            counts[command] += 1
            if command == 19:
                data = config.feed(payload)
                if data is not None:
                    result["config"] = decode_config(data)
                    result["config_sha256"] = hashlib.sha256(data).hexdigest()
            elif command == 22:
                page, mask = struct.unpack_from("<BH", payload)
                result["pages"] = {"current": page, "current_name": PAGES.get(page, "unknown"),
                                   "available": [PAGES[n] for n in PAGES if mask & (1 << n)]}
            elif command == 80:
                result["watchface_capability"] = {"version": payload[0], "flags": payload[1],
                                                   "capacity_bytes": struct.unpack_from("<I", payload, 2)[0]}
            elif command == 21:
                result["pc_monitor_status"] = list(payload[:4])
        result["received_packets"] = dict(counts)
    return result


class RawHeader(ct.Structure):
    _fields_ = [("type", wt.DWORD), ("size", wt.DWORD), ("device", wt.HANDLE),
                ("wparam", wt.WPARAM)]


class RawRegistration(ct.Structure):
    _fields_ = [("page", wt.USHORT), ("usage", wt.USHORT), ("flags", wt.DWORD),
                ("window", wt.HWND)]


def capture_input(seconds: float, label: str, output: Path,
                  stop_file: Path | None = None) -> dict:
    """Filter by device identity before reading any event's input payload."""
    user = ct.WinDLL("user32", use_last_error=True)
    kernel = kernel_api()
    callback = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WindowClass(ct.Structure):
        _fields_ = [("style", wt.UINT), ("procedure", callback),
                    ("class_extra", ct.c_int), ("window_extra", ct.c_int),
                    ("instance", wt.HINSTANCE), ("icon", wt.HICON), ("cursor", wt.HANDLE),
                    ("background", wt.HBRUSH), ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]

    user.RegisterClassW.argtypes = [ct.POINTER(WindowClass)]
    user.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                     ct.c_int, ct.c_int, ct.c_int, ct.c_int,
                                     wt.HWND, wt.HMENU, wt.HINSTANCE, ct.c_void_p]
    user.CreateWindowExW.restype = wt.HWND
    user.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user.DefWindowProcW.restype = ct.c_ssize_t
    user.DestroyWindow.argtypes = [wt.HWND]
    user.GetRawInputData.argtypes = [wt.HANDLE, wt.UINT, ct.c_void_p,
                                      ct.POINTER(wt.UINT), wt.UINT]
    user.GetRawInputData.restype = wt.UINT
    user.GetRawInputDeviceInfoW.argtypes = [wt.HANDLE, wt.UINT, ct.c_void_p, ct.POINTER(wt.UINT)]
    user.GetRawInputDeviceInfoW.restype = wt.UINT
    user.RegisterRawInputDevices.argtypes = [ct.POINTER(RawRegistration), wt.UINT, wt.UINT]
    user.SetTimer.argtypes = [wt.HWND, ct.c_size_t, wt.UINT, ct.c_void_p]
    user.SetTimer.restype = ct.c_size_t
    user.KillTimer.argtypes = [wt.HWND, ct.c_size_t]
    user.GetMessageW.argtypes = [ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user.GetMessageW.restype = wt.BOOL
    user.TranslateMessage.argtypes = [ct.POINTER(wt.MSG)]
    user.DispatchMessageW.argtypes = [ct.POINTER(wt.MSG)]
    user.DispatchMessageW.restype = ct.c_ssize_t
    user.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
    kernel.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel.GetModuleHandleW.restype = wt.HMODULE

    # Register only collections advertised by this HubX, then filter hDevice.
    collections = hid_inventory()
    usages = {(c["usage_page"], c["usage"]) for c in collections if "usage_page" in c}
    if not usages:
        raise RuntimeError("no HubX HID collections found")
    counts, last, devices = Counter(), {}, {}
    errors = []
    deadline = time.monotonic() + seconds
    output.parent.mkdir(parents=True, exist_ok=True)
    trace = output.open("w", encoding="utf-8")

    def record(event: dict):
        trace.write(json.dumps({"time": stamp(), "label": label, **event}) + "\n")
        trace.flush()

    def accept(handle) -> str | None:
        if handle not in devices:
            size = wt.UINT()
            user.GetRawInputDeviceInfoW(handle, 0x20000007, None, ct.byref(size))
            name = ct.create_unicode_buffer(size.value + 1)
            if user.GetRawInputDeviceInfoW(handle, 0x20000007, name, ct.byref(size)) == 0xFFFFFFFF:
                devices[handle] = None
            else:
                devices[handle] = device_tag(name.value) if target_path(name.value) else None
        return devices[handle]

    @callback
    def procedure(window, message, wparam, lparam):
        try:
            if message == 0xFF:
                header = RawHeader()
                length = wt.UINT(ct.sizeof(header))
                if user.GetRawInputData(lparam, 0x10000005, ct.byref(header),
                                          ct.byref(length), ct.sizeof(header)) != ct.sizeof(header):
                    return user.DefWindowProcW(window, message, wparam, lparam)
                tag = accept(header.device)
                if tag:
                    size = wt.UINT()
                    user.GetRawInputData(lparam, 0x10000003, None, ct.byref(size), ct.sizeof(header))
                    if not ct.sizeof(header) <= size.value <= 65536:
                        raise ValueError("unexpected input size")
                    buffer = ct.create_string_buffer(size.value)
                    received = user.GetRawInputData(lparam, 0x10000003, buffer,
                                                    ct.byref(size), ct.sizeof(header))
                    if received == 0xFFFFFFFF:
                        raise ct.WinError(ct.get_last_error())
                    data = buffer.raw[ct.sizeof(header):received]
                    if header.type == 2:
                        report_bytes, report_count = struct.unpack_from("<II", data)
                        if not report_bytes or report_bytes * report_count > len(data) - 8:
                            raise ValueError("invalid HID input length")
                        for i in range(report_count):
                            report = data[8 + i * report_bytes:8 + (i + 1) * report_bytes]
                            key = tag, report[0]
                            previous = last.get(key)
                            changes = [n for n, b in enumerate(report)
                                       if previous is not None and (n >= len(previous) or b != previous[n])]
                            last[key] = report
                            counts["hid_reports"] += 1
                            record({"device": tag, "type": "hid", "report_id": report[0],
                                    "hex": report.hex(), "changed_bytes": changes})
                    else:
                        kind = "keyboard" if header.type == 1 else "mouse"
                        counts[kind] += 1
                        # Numeric fields/raw codes only. Never translate keys to text.
                        record({"device": tag, "type": kind, "hex": data.hex()})
                    if sum(counts.values()) >= 5000:
                        user.DestroyWindow(window)
                return user.DefWindowProcW(window, message, wparam, lparam)
            if message == 0x113:
                if time.monotonic() >= deadline or (stop_file and stop_file.exists()):
                    user.DestroyWindow(window)
                return 0
            if message == 2:
                user.PostQuitMessage(0)
                return 0
        except Exception as exc:
            errors.append(str(exc))
            user.DestroyWindow(window)
        return user.DefWindowProcW(window, message, wparam, lparam)

    name = "HMHubXReadOnlyDiscovery." + str(os.getpid())
    instance = kernel.GetModuleHandleW(None)
    cls = WindowClass(procedure=procedure, instance=instance, name=name)
    window = None
    registered = False
    try:
        if not user.RegisterClassW(ct.byref(cls)):
            raise ct.WinError(ct.get_last_error())
        registered = True
        window = user.CreateWindowExW(0, name, name, 0, 0, 0, 0, 0, None, None, instance, None)
        if not window:
            raise ct.WinError(ct.get_last_error())
        registrations = (RawRegistration * len(usages))(
            *(RawRegistration(page, usage, 0x100, window) for page, usage in usages))
        if not user.RegisterRawInputDevices(registrations, len(usages), ct.sizeof(RawRegistration)):
            raise ct.WinError(ct.get_last_error())
        interval = 250 if stop_file else max(1, round(seconds * 1000))
        if not user.SetTimer(window, 1, interval, None):
            raise ct.WinError(ct.get_last_error())
        record({"type": "capture_start", "seconds": seconds, "device_filter": "C019:B300"})
        print(f"Listening to HubX only for {seconds:g}s; label={label}", flush=True)
        message = wt.MSG()
        while True:
            value = user.GetMessageW(ct.byref(message), None, 0, 0)
            if value == 0:
                break
            if value == -1:
                raise ct.WinError(ct.get_last_error())
            user.TranslateMessage(ct.byref(message))
            user.DispatchMessageW(ct.byref(message))
        result = {"counts": dict(counts), "errors": errors, "output": str(output)}
        record({"type": "capture_end", **result})
        return result
    finally:
        if window:
            removals = (RawRegistration * len(usages))(
                *(RawRegistration(page, usage, 1, None) for page, usage in usages))
            user.RegisterRawInputDevices(removals, len(usages), ct.sizeof(RawRegistration))
        if window:
            user.KillTimer(window, 1)
            user.DestroyWindow(window)
        if registered:
            user.UnregisterClassW(name, instance)
        trace.close()


def capture_serial(seconds: float, label: str, output: Path,
                   port: str | None, stop_file: Path | None = None) -> dict:
    """Listen passively between documented page queries at start and finish."""
    output.parent.mkdir(parents=True, exist_ok=True)
    counts = Counter()
    deadline = time.monotonic() + seconds
    with output.open("w", encoding="utf-8") as trace, HubX(port) as hub:
        def record(event):
            trace.write(json.dumps({"time": stamp(), "label": label, **event}) + "\n")
            trace.flush()

        hub.probe()
        record({"type": "capture_start", "seconds": seconds, "source": "serial"})
        read_request(hub, 22, b"\0")
        record({"type": "query", "command": 22, "phase": "before"})
        print(f"Listening to HubX serial for {seconds:g}s; label={label}", flush=True)
        while (time.monotonic() < deadline and sum(counts.values()) < 5000
               and not (stop_file and stop_file.exists())):
            try:
                command, payload = hub.receive(0.2)
            except TimeoutError:
                continue
            counts[command] += 1
            record({"type": "serial", "command": command, "hex": payload.hex()})
        read_request(hub, 22, b"\0")
        record({"type": "query", "command": 22, "phase": "after"})
        finish = time.monotonic() + 1
        while time.monotonic() < finish and sum(counts.values()) < 5000:
            try:
                command, payload = hub.receive(0.2)
            except TimeoutError:
                continue
            counts[command] += 1
            record({"type": "serial", "command": command, "hex": payload.hex()})
        result = {"counts": dict(counts), "errors": [], "output": str(output)}
        record({"type": "capture_end", **result})
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inventory", "snapshot", "listen", "listen-serial"))
    parser.add_argument("--port", help="HubX serial port; automatically detected by default")
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--label", default="baseline")
    parser.add_argument("--read-features", action="store_true",
                        help="also GET advertised vendor HID feature reports; never SET")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--stop-file", type=Path,
                        help="finish a capture gracefully when this file exists")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows is required for HID inventory and Raw Input")
    if not 0 < args.seconds <= 60:
        parser.error("capture duration must be between 0 and 60 seconds")
    destination = args.output or PROJECT / ".runtime" / "discovery" / (
        dt.datetime.now().strftime("%Y%m%d-%H%M%S") + (".jsonl" if args.action.startswith("listen") else ".json"))
    try:
        if args.action == "listen":
            result = capture_input(args.seconds, args.label, destination, args.stop_file)
        elif args.action == "listen-serial":
            result = capture_serial(args.seconds, args.label, destination, args.port, args.stop_file)
        else:
            result = {"time": stamp(), "device": "C019:B300",
                      "hid": hid_inventory(read_features=args.read_features), "usb": usb_inventory()}
            if args.action == "snapshot":
                result["serial"] = serial_snapshot(args.port)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps(result, indent=2))
        print("Saved:", destination)
        return 0
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        print(f"Discovery failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
