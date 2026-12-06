"""Prompt to start the monitor when the known HubX USB interface arrives."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes as wt
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from typing import Callable


PROJECT = Path(__file__).resolve().parent
RUNTIME = PROJECT / ".runtime"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "AgentUsageHMHubXPrompt"
WINDOW_CLASS = "HMHubXUsagePrompt." + hashlib.sha256(os.path.normcase(str(PROJECT)).encode()).hexdigest()[:12]
LOG = logging.getLogger("hmhub.usb")


def is_hubx_interface(name: str) -> bool:
    name = name.upper()
    return "VID_C019&PID_B300" in name or "VID_C019#PID_B300" in name


def connected_ports() -> list[str]:
    from serial.tools import list_ports
    return [port.device for port in list_ports.comports()
            if port.vid == 0xC019 and port.pid == 0xB300]


def monitor_running() -> bool:
    import msvcrt
    path = RUNTIME / "monitor.lock"
    if not path.exists():
        return False
    try:
        with path.open("r+b") as stream:
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        return False
    except OSError:
        return False


class PlugPrompt:
    """One decision per connection; existing monitors never prompt again."""

    def __init__(self, running: Callable[[], bool], ask: Callable[[str], bool],
                 start: Callable[[str], None]) -> None:
        self.running, self.ask, self.start = running, ask, start
        self.present = False

    def removed(self) -> None:
        self.present = False

    def arrived(self, ports: list[str]) -> str:
        if self.present or not ports:
            return "ignored"
        self.present = True
        if self.running():
            return "already running"
        if len(ports) != 1:
            return "multiple HubX devices; start manually with --port"
        if not self.ask(ports[0]):
            return "declined"
        self.start(ports[0])
        return "started"


def start_monitor(port: str) -> None:
    python = Path(sys.executable).with_name("python.exe")
    result = subprocess.run([str(python), str(PROJECT / "background.py"), "start", "--port", port],
                            cwd=PROJECT, capture_output=True, text=True, errors="replace",
                            creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
    LOG.info("Monitor start: %s", result.stdout.strip())
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "monitor could not start")


def _user32():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    user.FindWindowW.restype = wt.HWND
    user.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user.PostMessageW.restype = wt.BOOL
    return user


def listener_window():
    return _user32().FindWindowW(WINDOW_CLASS, None)


def listen(*, check_only: bool = False) -> dict:
    user = _user32()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    kernel.CreateMutexW.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    kernel.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    kernel.GetModuleHandleW.restype = wt.HMODULE
    mutex = kernel.CreateMutexW(None, False, "Local\\" + WINDOW_CLASS)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == 183:
        kernel.CloseHandle(mutex)
        return {"already_running": True, "ports": connected_ports()}

    procedure_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WindowClass(ctypes.Structure):
        _fields_ = [("style", wt.UINT), ("procedure", procedure_type),
                    ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int),
                    ("instance", wt.HINSTANCE), ("icon", wt.HICON),
                    ("cursor", wt.HANDLE), ("background", wt.HBRUSH),
                    ("menu_name", wt.LPCWSTR), ("class_name", wt.LPCWSTR)]

    class DeviceInterface(ctypes.Structure):
        _fields_ = [("size", wt.DWORD), ("device_type", wt.DWORD), ("reserved", wt.DWORD),
                    ("guid", ctypes.c_ubyte * 16), ("name", wt.WCHAR * 1)]

    user.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user.DefWindowProcW.restype = ctypes.c_ssize_t
    user.RegisterClassW.argtypes = [ctypes.POINTER(WindowClass)]
    user.RegisterClassW.restype = wt.ATOM
    user.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                     wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p]
    user.CreateWindowExW.restype = wt.HWND
    user.RegisterDeviceNotificationW.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD]
    user.RegisterDeviceNotificationW.restype = wt.HANDLE
    user.UnregisterDeviceNotification.argtypes = [wt.HANDLE]
    user.UnregisterDeviceNotification.restype = wt.BOOL
    user.DestroyWindow.argtypes = [wt.HWND]
    user.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
    user.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    user.GetMessageW.restype = wt.BOOL
    user.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    user.DispatchMessageW.restype = ctypes.c_ssize_t
    user.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    user.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
    user.MessageBoxW.restype = ctypes.c_int
    user.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]
    user.SetTimer.restype = ctypes.c_size_t
    user.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]

    hwnd = None
    notice = None
    retries = 0

    def ask(port: str) -> bool:
        # Local change: English-only prompt text (was bilingual Chinese/English).
        message = (f"HM HubX detected on {port}.\n\n"
                   "Start the local usage monitor?")
        return user.MessageBoxW(hwnd, message, "HM HubX Usage Monitor", 4 | 0x20 | 0x10000 | 0x40000) == 6

    prompt = PlugPrompt(monitor_running, ask, start_monitor)

    def check_connection(window) -> None:
        nonlocal retries
        ports = connected_ports()
        if not ports and retries < 6:
            retries += 1
            user.SetTimer(window, 1, 500, None)
            return
        user.KillTimer(window, 1)
        LOG.info("HubX connection: %s", prompt.arrived(ports))

    @procedure_type
    def procedure(window, message, wparam, lparam):
        nonlocal retries
        try:
            if message == 0x219 and lparam and wparam in (0x8000, 0x8004):
                interface = ctypes.cast(lparam, ctypes.POINTER(DeviceInterface)).contents
                if interface.device_type == 5 and interface.size >= DeviceInterface.name.offset + 2:
                    count = (interface.size - DeviceInterface.name.offset) // 2
                    name = ctypes.wstring_at(lparam + DeviceInterface.name.offset, count).rstrip("\0")
                    if is_hubx_interface(name):
                        if wparam == 0x8004:
                            prompt.removed()
                            LOG.info("HubX removed")
                        else:
                            retries = 0
                            user.PostMessageW(window, 0x8001, 0, 0)
                return 0
            if message in (0x8001, 0x113):
                check_connection(window)
                return 0
            if message == 0x10:
                user.DestroyWindow(window)
                return 0
            if message == 2:
                user.PostQuitMessage(0)
                return 0
        except Exception:
            LOG.exception("USB prompt handler failed")
        return user.DefWindowProcW(window, message, wparam, lparam)

    instance = kernel.GetModuleHandleW(None)
    window_class = WindowClass(procedure=procedure, instance=instance, class_name=WINDOW_CLASS)
    registered = False
    try:
        if not user.RegisterClassW(ctypes.byref(window_class)):
            raise ctypes.WinError(ctypes.get_last_error())
        registered = True
        hwnd = user.CreateWindowExW(0, WINDOW_CLASS, "HM HubX USB Listener", 0,
                                    0, 0, 0, 0, None, None, instance, None)
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        interface = DeviceInterface()
        interface.size = ctypes.sizeof(interface)
        interface.device_type = 5
        interface.guid[:] = uuid.UUID("86e0d1e0-8089-11d0-9ce4-08003e301f73").bytes_le
        notice = user.RegisterDeviceNotificationW(hwnd, ctypes.byref(interface), 0)
        if not notice:
            raise ctypes.WinError(ctypes.get_last_error())
        result = {"device_notifications_registered": True, "ports": connected_ports(),
                  "mode": "prompt before starting", "usb_id": "C019:B300"}
        if check_only:
            return result
        LOG.info("USB notification listener ready: %s", result)
        user.PostMessageW(hwnd, 0x8001, 0, 0)
        message = wt.MSG()
        while True:
            received = user.GetMessageW(ctypes.byref(message), None, 0, 0)
            if received == 0:
                break
            if received == -1:
                raise ctypes.WinError(ctypes.get_last_error())
            user.TranslateMessage(ctypes.byref(message))
            user.DispatchMessageW(ctypes.byref(message))
        return result
    finally:
        if notice:
            user.UnregisterDeviceNotification(notice)
        if hwnd:
            user.DestroyWindow(hwnd)
        if registered:
            user.UnregisterClassW(WINDOW_CLASS, instance)
        kernel.CloseHandle(mutex)


def startup_command() -> str:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise RuntimeError("pythonw.exe is required for the background USB listener")
    return subprocess.list2cmdline([str(pythonw), str(PROJECT / "usb_prompt.py"), "listen"])


def installed_command() -> str | None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0]
    except FileNotFoundError:
        return None


def launch_listener() -> None:
    if listener_window():
        return
    subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")),
                      str(PROJECT / "usb_prompt.py"), "listen"], cwd=PROJECT,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    until = time.monotonic() + 5
    while time.monotonic() < until:
        if listener_window():
            return
        time.sleep(0.1)
    raise RuntimeError("USB listener did not start; check .runtime/usb-prompt.log")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "uninstall", "start", "stop", "status", "check", "listen"),
                        nargs="?", default="status")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("USB arrival prompts require Windows")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[RotatingFileHandler(RUNTIME / "usb-prompt.log", maxBytes=500_000,
                                                      backupCount=1, encoding="utf-8")])
    try:
        if args.action == "listen":
            listen()
        elif args.action == "check":
            print(json.dumps(listen(check_only=True), indent=2))
        elif args.action == "start":
            launch_listener()
        elif args.action in ("stop", "uninstall"):
            if args.action == "uninstall":
                import winreg
                old = installed_command()
                if old is not None and old != startup_command():
                    raise RuntimeError("startup entry belongs to another installation; leaving it unchanged")
                if old is not None:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                        winreg.DeleteValue(key, RUN_NAME)
            window = listener_window()
            if window:
                _user32().PostMessageW(window, 0x10, 0, 0)
                until = time.monotonic() + 3
                while listener_window() and time.monotonic() < until:
                    time.sleep(0.1)
        elif args.action == "install":
            import winreg
            listen(check_only=True)
            command = startup_command()
            old = installed_command()
            if old is not None and old != command:
                raise RuntimeError("startup entry belongs to another installation; leaving it unchanged")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
            try:
                launch_listener()
            except Exception:
                if old is None:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                        winreg.DeleteValue(key, RUN_NAME)
                raise
        if args.action not in ("check", "listen"):
            print(json.dumps({"listener_running": bool(listener_window()),
                              "starts_at_sign_in": installed_command() == startup_command(),
                              "mode": "prompt before starting", "startup_entry": RUN_NAME}, indent=2))
        return 0
    except Exception as exc:
        LOG.exception("USB listener action failed")
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
