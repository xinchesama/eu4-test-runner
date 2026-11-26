"""在不切换输入桌面的情况下隔离 Harmony 进程和异常对话框。"""
import ctypes as ct
from ctypes import wintypes as w
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

u = ct.WinDLL("user32", use_last_error=True)
k = ct.WinDLL("kernel32", use_last_error=True)
CB = ct.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

class Startup(ct.Structure):
    _fields_ = [("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                *[(x, w.DWORD) for x in ("x","y","xs","ys","cx","cy","fill","flags")],
                ("show", w.WORD), ("reserved2_count", w.WORD), ("reserved2", ct.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE)]

class LastInput(ct.Structure):
    _fields_ = [("size", w.UINT), ("tick", w.DWORD)]


class ProcessInfo(ct.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]

def api(lib, name, result, *params):
    f = getattr(lib, name)
    f.restype = result
    f.argtypes = params
    return f

create_desktop = api(u, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, ct.c_void_p, w.DWORD, w.DWORD, ct.c_void_p)
open_input = api(u, "OpenInputDesktop", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
close_desktop = api(u, "CloseDesktop", w.BOOL, w.HANDLE)
set_thread_desktop = api(u, "SetThreadDesktop", w.BOOL, w.HANDLE)
post_thread_message = api(u, "PostThreadMessageW", w.BOOL, w.DWORD, w.UINT, w.WPARAM, w.LPARAM)
enum_windows = api(u, "EnumDesktopWindows", w.BOOL, w.HANDLE, CB, w.LPARAM)
owner = api(u, "GetWindowThreadProcessId", w.DWORD, w.HWND, ct.POINTER(w.DWORD))
visible = api(u, "IsWindowVisible", w.BOOL, w.HWND)
foreground = api(u, "GetForegroundWindow", w.HWND)
cursor = api(u, "GetCursorPos", w.BOOL, ct.POINTER(w.POINT))
spawn = api(k, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, ct.c_void_p, ct.c_void_p, w.BOOL,
            w.DWORD, ct.c_void_p, w.LPCWSTR, ct.POINTER(Startup), ct.POINTER(ProcessInfo))
close_handle = api(k, "CloseHandle", w.BOOL, w.HANDLE)
terminate = api(k, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
wait = api(k, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
exit_code = api(k, "GetExitCodeProcess", w.BOOL, w.HANDLE, ct.POINTER(w.DWORD))
last_input = api(u, "GetLastInputInfo", w.BOOL, ct.POINTER(LastInput))
tick_count = api(k, "GetTickCount", w.DWORD)

WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
WM_QUIT = 0x0012


def input_idle_seconds():
    state = LastInput(ct.sizeof(LastInput), 0)
    if not last_input(ct.byref(state)):
        raise ct.WinError(ct.get_last_error())
    return ((tick_count() - state.tick) & 0xffffffff) / 1000

def windows(desktop):
    found = {}
    @CB
    def add(hwnd, _):
        pid = w.DWORD()
        owner(hwnd, ct.byref(pid))
        found[int(hwnd)] = (pid.value, bool(visible(hwnd)))
        return True
    ct.set_last_error(0)
    if not enum_windows(desktop, add, 0) and ct.get_last_error():
        raise ct.WinError(ct.get_last_error())
    return found

def snapshot(desktop):
    p = w.POINT()
    if not cursor(ct.byref(p)):
        raise ct.WinError(ct.get_last_error())
    return int(foreground() or 0), (p.x, p.y), windows(desktop)

class Child:
    def __init__(self, desktop_name, argv, cwd, *, environment=None):
        start = Startup()
        start.cb = ct.sizeof(start)
        start.desktop = "WinSta0\\" + desktop_name
        info = ProcessInfo()
        line = ct.create_unicode_buffer(subprocess.list2cmdline([str(arg) for arg in argv]))
        flags = subprocess.CREATE_NO_WINDOW
        block = None
        if environment:
            variables = {k.upper(): v for k, v in os.environ.items()}
            variables.update({k.upper(): v for k, v in environment.items()})
            content = "\0".join(f"{key}={value}" for key, value in sorted(variables.items()))
            block = ct.create_unicode_buffer(content + "\0")
            flags |= 0x400  # CREATE_UNICODE_ENVIRONMENT
        if not spawn(str(argv[0]), line, None, None, False, flags,
                     block, str(cwd), ct.byref(start), ct.byref(info)):
            raise ct.WinError(ct.get_last_error())
        self.handle = info.process
        self.pid = info.pid
        self.tid = info.tid
        close_handle(info.thread)

    def poll(self):
        code = w.DWORD()
        if not exit_code(self.handle, ct.byref(code)):
            raise ct.WinError(ct.get_last_error())
        return None if code.value == 259 else code.value

    def request_quit(self, desktop):
        """让辅助线程关联私有桌面，将退出消息投递给本进程的主线程。"""
        if self.wait_for_exit(0):
            return False
        if not any(pid == self.pid and owner(hwnd, None) == self.tid
                   for hwnd, (pid, _) in windows(desktop).items()):
            raise RuntimeError("私有桌面未找到本轮游戏主线程窗口")
        errors = []

        def post():
            if not set_thread_desktop(desktop) or not post_thread_message(self.tid, WM_QUIT, 0, 0):
                errors.append(ct.WinError(ct.get_last_error()))

        messenger = threading.Thread(target=post, name="EU4-private-quit")
        messenger.start()
        messenger.join()
        if errors:
            raise errors[0]
        return True

    def wait_for_exit(self, milliseconds):
        result = wait(self.handle, milliseconds)
        if result == WAIT_OBJECT_0:
            return True
        if result == WAIT_TIMEOUT:
            return False
        raise ct.WinError(ct.get_last_error())

    def close(self, *, graceful_seconds=0):
        started = time.monotonic()
        try:
            method = "graceful" if graceful_seconds else "already_exited"
            if not self.wait_for_exit(int(graceful_seconds * 1000)):
                method = "terminate"
                ct.set_last_error(0)
                if not terminate(self.handle, 1):
                    error = ct.get_last_error()
                    if not self.wait_for_exit(0):
                        raise ct.WinError(error)
                if not self.wait_for_exit(45000):
                    raise RuntimeError("私有进程在终止请求后 45 秒仍未发出退出信号")
            return {"method": method, "exit_code": self.poll(), "wait_seconds": round(time.monotonic() - started, 3)}
        finally:
            close_handle(self.handle)


class Desktops:
    def __enter__(self):
        self.name = "EU4-Harmony-" + uuid4().hex[:12]
        self.host = open_input(0, False, 0x0041)
        if not self.host:
            raise ct.WinError(ct.get_last_error())
        self.private = create_desktop(self.name, None, None, 0, 0x01ff, None)
        if not self.private:
            close_desktop(self.host)
            raise ct.WinError(ct.get_last_error())
        return self

    def __exit__(self, *_):
        close_desktop(self.private)
        close_desktop(self.host)

    def flood_test(self):
        code = "import ctypes; ctypes.windll.user32.MessageBoxW(0,'Private EU4 test','Private test',0x50000)"
        first = snapshot(self.host)
        python = Path(sys._base_executable)
        child = Child(self.name, [python, "-c", code], python.parent)
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                h = snapshot(self.host)
                private = [wid for wid, (pid, visible) in windows(self.private).items()
                           if pid == child.pid and visible]
                if any(pid == child.pid for pid, _ in h[2].values()):
                    raise RuntimeError("故障注入窗口到达宿主输入桌面")
                if private:
                    return {"private_popup_seen": True, "host_popup_seen": False,
                            "focus_changed": h[0] != first[0], "cursor_changed": h[1] != first[1]}
                if child.poll() is not None:
                    break
                time.sleep(0.1)
            raise RuntimeError("未在私有桌面看到故障注入窗口")
        finally:
            child.close()
