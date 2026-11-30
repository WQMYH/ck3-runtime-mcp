"""Bound CK3 window inspection and reversible window operations on Windows.

This module does not start CK3 or touch the T1 transport. Run ``self-check``
for an entirely synthetic check before using any live command.
"""

import argparse
import ctypes
import json
import ntpath
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class LifecycleError(RuntimeError):
    pass


def _ck3_path(path: str) -> str:
    if not isinstance(path, str) or not ntpath.isabs(path):
        raise LifecycleError("expected CK3 executable must be an absolute Windows path")
    normalized = ntpath.normcase(ntpath.normpath(path))
    if ntpath.basename(normalized) != "ck3.exe":
        raise LifecycleError("expected executable must end in ck3.exe")
    return normalized


@dataclass(frozen=True)
class Binding:
    pid: int
    exe: str
    created_filetime: int
    hwnd: int

    def __post_init__(self):
        if type(self.pid) is not int or not 0 < self.pid < 2**32:
            raise LifecycleError("invalid PID")
        if type(self.hwnd) is not int or not 0 < self.hwnd < 2 ** (ctypes.sizeof(ctypes.c_void_p) * 8):
            raise LifecycleError("invalid window handle")
        if type(self.created_filetime) is not int or not 0 < self.created_filetime < 2**64:
            raise LifecycleError("invalid process creation FILETIME")
        object.__setattr__(self, "exe", _ck3_path(self.exe))


class FILETIME(ctypes.Structure):
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


class Win32:
    """Small ctypes binding; instantiated only for an explicit live command."""

    def __init__(self):
        if os.name != "nt":
            raise LifecycleError("live window commands require Windows")
        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.u32 = ctypes.WinDLL("user32", use_last_error=True)
        p = ctypes.c_void_p
        d = ctypes.c_uint32
        self.k32.OpenProcess.argtypes = (d, ctypes.c_int, d)
        self.k32.OpenProcess.restype = p
        self.k32.CloseHandle.argtypes = (p,)
        self.k32.CloseHandle.restype = ctypes.c_int
        self.k32.QueryFullProcessImageNameW.argtypes = (p, d, ctypes.c_wchar_p, ctypes.POINTER(d))
        self.k32.QueryFullProcessImageNameW.restype = ctypes.c_int
        self.k32.GetProcessTimes.argtypes = (p,) + (ctypes.POINTER(FILETIME),) * 4
        self.k32.GetProcessTimes.restype = ctypes.c_int
        self.callback_type = ctypes.WINFUNCTYPE(ctypes.c_int, p, ctypes.c_ssize_t)
        self.u32.EnumWindows.argtypes = (self.callback_type, ctypes.c_ssize_t)
        self.u32.EnumWindows.restype = ctypes.c_int
        self.u32.IsWindow.argtypes = (p,)
        self.u32.IsWindow.restype = ctypes.c_int
        self.u32.GetWindowThreadProcessId.argtypes = (p, ctypes.POINTER(d))
        self.u32.GetWindowThreadProcessId.restype = d
        self.u32.GetWindow.argtypes = (p, d)
        self.u32.GetWindow.restype = p
        self.u32.IsWindowVisible.argtypes = (p,)
        self.u32.IsWindowVisible.restype = ctypes.c_int
        self.u32.IsIconic.argtypes = (p,)
        self.u32.IsIconic.restype = ctypes.c_int
        self.u32.GetForegroundWindow.argtypes = ()
        self.u32.GetForegroundWindow.restype = p
        self.u32.ShowWindow.argtypes = (p, ctypes.c_int)
        self.u32.ShowWindow.restype = ctypes.c_int
        self.u32.PostMessageW.argtypes = (p, d, ctypes.c_size_t, ctypes.c_ssize_t)
        self.u32.PostMessageW.restype = ctypes.c_int

    def open(self, pid):
        handle = self.k32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            raise LifecycleError(f"OpenProcess({pid}) failed: {ctypes.WinError(ctypes.get_last_error())}")
        return handle

    def close(self, handle):
        self.k32.CloseHandle(handle)

    def creation_time(self, handle):
        created, exited, kernel, user = (FILETIME() for _ in range(4))
        if not self.k32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                        ctypes.byref(kernel), ctypes.byref(user)):
            raise LifecycleError(f"GetProcessTimes failed: {ctypes.WinError(ctypes.get_last_error())}")
        return (created.high << 32) | created.low

    def identity(self, handle):
        name = ctypes.create_unicode_buffer(32768)
        length = ctypes.c_uint32(len(name))
        returned = self.k32.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(length))
        error = ctypes.get_last_error()
        if not returned:
            failure = LifecycleError(f"QueryFullProcessImageNameW failed: {ctypes.WinError(error)}")
            failure.winerror = error
            failure.native_query = {'operation':'QueryFullProcessImageNameW','winerror':error,
                'handle':int(getattr(handle,'value',handle) or 0),'flags':0,'return_value':int(returned),
                'buffer_characters':len(name),'buffer_bytes':ctypes.sizeof(name),'output_characters':length.value}
            raise failure
        return name.value, self.creation_time(handle)

    def windows(self):
        found = []

        @self.callback_type
        def collect(hwnd, unused):
            found.append(hwnd)
            return 1

        if not self.u32.EnumWindows(collect, 0):
            raise LifecycleError(f"EnumWindows failed: {ctypes.WinError(ctypes.get_last_error())}")
        return found

    def is_window(self, hwnd):
        return bool(self.u32.IsWindow(hwnd))

    def window_pid(self, hwnd):
        pid = ctypes.c_uint32()
        if not self.u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
            return 0
        return pid.value

    def owner(self, hwnd):
        return self.u32.GetWindow(hwnd, 4) or 0  # GW_OWNER

    def visible(self, hwnd):
        return bool(self.u32.IsWindowVisible(hwnd))

    def minimized(self, hwnd):
        return bool(self.u32.IsIconic(hwnd))

    def foreground(self):
        return self.u32.GetForegroundWindow() or 0

    def show(self, hwnd, command):
        self.u32.ShowWindow(hwnd, command)  # Return value is PREVIOUS visibility.

    def post_close(self, hwnd):
        if not self.u32.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
            raise LifecycleError(f"PostMessageW(WM_CLOSE) failed: {ctypes.WinError(ctypes.get_last_error())}")


def _check_window(api, pid, hwnd):
    if not api.is_window(hwnd) or hwnd not in api.windows() or api.owner(hwnd):
        raise LifecycleError("stale, owned, or non-top-level window handle")
    if api.window_pid(hwnd) != pid:
        raise LifecycleError("window does not belong to the bound PID")


@contextmanager
def _verified(api, binding):
    handle = api.open(binding.pid)
    try:
        image, created = api.identity(handle)
        if _ck3_path(image) != binding.exe:
            raise LifecycleError("process executable path differs from binding")
        if created != binding.created_filetime:
            raise LifecycleError("process creation time differs from binding; rebind")
        _check_window(api, binding.pid, binding.hwnd)
        yield
    finally:
        api.close(handle)


def _snapshot(api, binding):
    visible = api.visible(binding.hwnd)
    minimized = api.minimized(binding.hwnd)
    foreground = api.foreground()
    foreground_pid = api.window_pid(foreground) if foreground else 0
    focus = "unknown" if not foreground_pid else ("focused" if foreground_pid == binding.pid else "unfocused")
    mode = ("hidden" if not visible else "minimized" if minimized else
            "visible_focus_unknown" if focus == "unknown" else "visible_" + focus)
    if not api.is_window(binding.hwnd) or api.window_pid(binding.hwnd) != binding.pid:
        raise LifecycleError("window disappeared or changed ownership during status read")
    return {"pid": binding.pid, "exe": binding.exe, "created_filetime": binding.created_filetime,
            "hwnd": hex(binding.hwnd), "visible_style": visible, "minimized": minimized,
            "focus": focus, "mode": mode}


def discover(pid, exe, api):
    expected = _ck3_path(exe)
    if type(pid) is not int or not 0 < pid < 2**32:
        raise LifecycleError("invalid PID")
    handle = api.open(pid)
    try:
        image, created = api.identity(handle)
        if _ck3_path(image) != expected:
            raise LifecycleError("process executable path differs from expected CK3 path")
        candidates = []
        for hwnd in api.windows():
            if api.is_window(hwnd) and not api.owner(hwnd) and api.window_pid(hwnd) == pid:
                candidates.append(_snapshot(api, Binding(pid, expected, created, hwnd)))
        return {"pid": pid, "exe": expected, "created_filetime": created, "windows": candidates}
    finally:
        api.close(handle)


def status(binding, api):
    with _verified(api, binding):
        return _snapshot(api, binding)


def set_mode(binding, mode, api):
    commands = {"hide": 0, "minimize": 7, "show": 4}  # SW_HIDE, SW_SHOWMINNOACTIVE, SW_SHOWNOACTIVATE
    if mode not in commands:
        raise LifecycleError("mode must be hide, minimize, or show")
    with _verified(api, binding):
        before = _snapshot(api, binding)
        reached = (before["mode"] == "hidden" if mode == "hide" else
                   before["mode"] == "minimized" if mode == "minimize" else
                   before["visible_style"] and not before["minimized"])
        if not reached:
            _check_window(api, binding.pid, binding.hwnd)
            api.show(binding.hwnd, commands[mode])
        _check_window(api, binding.pid, binding.hwnd)
        after = _snapshot(api, binding)
        matched = (after["mode"] == "hidden" if mode == "hide" else
                   after["mode"] == "minimized" if mode == "minimize" else
                   after["visible_style"] and not after["minimized"])
        if not matched:
            raise LifecycleError(f"requested {mode}, observed {after['mode']}; inspect before retrying")
        return {"requested": mode, "changed": not reached, "before": before, "after": after}


def request_close(binding, api):
    with _verified(api, binding):
        _check_window(api, binding.pid, binding.hwnd)
        api.post_close(binding.hwnd)
        return {"request_enqueued": True, "exit_confirmed": False,
                "pid": binding.pid, "hwnd": hex(binding.hwnd)}


def self_check():
    class Fake:
        def __init__(self):
            self.path = str(Path(__file__).resolve().parent / "self-check" / "binaries" / "ck3.exe")
            self.pid, self.created, self.hwnd = 42, 123456789, 0x1234
            self.window_owner_pid = self.pid
            self.listed, self.owner_hwnd = True, 0
            self.visible_hwnd, self.iconic, self.fg = True, False, self.hwnd
            self.operations = []

        def open(self, pid):
            if pid != self.pid:
                raise LifecycleError("PID unavailable")
            return pid

        def close(self, handle):
            pass

        def identity(self, handle):
            return self.path, self.created

        def windows(self):
            return [self.hwnd] if self.listed else []

        def is_window(self, hwnd):
            return self.listed and hwnd == self.hwnd

        def window_pid(self, hwnd):
            return self.window_owner_pid if hwnd == self.hwnd else 99

        def owner(self, hwnd):
            return self.owner_hwnd

        def visible(self, hwnd):
            return self.visible_hwnd

        def minimized(self, hwnd):
            return self.iconic

        def foreground(self):
            return self.fg

        def show(self, hwnd, command):
            self.operations.append(command)
            if command == 0:
                self.visible_hwnd = False
            elif command == 7:
                self.visible_hwnd, self.iconic = True, True
                self.fg = 99
            elif command == 4:
                self.visible_hwnd, self.iconic = True, False

        def post_close(self, hwnd):
            self.operations.append("close")

    api = Fake()
    binding = Binding(api.pid, api.path, api.created, api.hwnd)
    assert discover(api.pid, api.path, api)["windows"][0]["mode"] == "visible_focused"
    api.fg = 0
    assert status(binding, api)["mode"] == "visible_focus_unknown"
    api.fg = 99
    assert status(binding, api)["mode"] == "visible_unfocused"
    assert set_mode(binding, "minimize", api)["after"]["mode"] == "minimized"
    assert set_mode(binding, "hide", api)["after"]["mode"] == "hidden"
    assert set_mode(binding, "show", api)["after"]["mode"] == "visible_unfocused"
    assert request_close(binding, api)["exit_confirmed"] is False
    count = len(api.operations)
    for bad in (Binding(api.pid, api.path, api.created + 1, api.hwnd),
                Binding(api.pid, str(Path(api.path).parent.parent / "other" / "ck3.exe"), api.created, api.hwnd),
                Binding(api.pid + 1, api.path, api.created, api.hwnd),
                Binding(api.pid, api.path, api.created, 0x9999)):
        try:
            set_mode(bad, "hide", api)
        except LifecycleError:
            pass
        else:
            raise AssertionError("bad binding accepted")
    api.owner_hwnd = 0x3333
    try:
        set_mode(binding, "hide", api)
    except LifecycleError:
        pass
    else:
        raise AssertionError("owned window accepted")
    api.owner_hwnd, api.window_owner_pid = 0, 99
    try:
        set_mode(binding, "hide", api)
    except LifecycleError:
        pass
    else:
        raise AssertionError("wrong process window accepted")
    api.window_owner_pid, api.listed = api.pid, False
    try:
        request_close(binding, api)
    except LifecycleError:
        pass
    else:
        raise AssertionError("stale window accepted")
    assert len(api.operations) == count
    return {"self_check": "PASS", "cases": ["focus", "focus_unknown", "minimize", "hide", "show",
                                             "close_enqueued", "stale_creation", "wrong_path", "wrong_pid",
                                             "wrong_hwnd", "owned_window", "wrong_window_pid", "stale_window"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("self-check")
    for name in ("discover", "status", "mode", "close-request"):
        command = sub.add_parser(name)
        command.add_argument("--pid", type=int, required=True)
        command.add_argument("--exe", required=True, help="operator-verified absolute path to ck3.exe")
        if name != "discover":
            command.add_argument("--created-filetime", type=int, required=True)
            command.add_argument("--hwnd", type=lambda x: int(x, 0), required=True)
        if name == "mode":
            command.add_argument("--mode", choices=("hide", "minimize", "show"), required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "self-check":
            result = self_check()
        else:
            api = Win32()
            if args.command == "discover":
                result = discover(args.pid, args.exe, api)
            else:
                binding = Binding(args.pid, args.exe, args.created_filetime, args.hwnd)
                result = (status(binding, api) if args.command == "status" else
                          set_mode(binding, args.mode, api) if args.command == "mode" else
                          request_close(binding, api))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (LifecycleError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
