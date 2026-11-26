"""Windows 主机互斥、桌面前置与本工具启动的进程归属。"""

from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import subprocess


class HostError(RuntimeError):
    pass


def _dll(name: str):
    if os.name != "nt":
        raise HostError("实机运行需要 Windows")
    return ct.WinDLL(name, use_last_error=True)


def _call(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype, function.argtypes = result, args
    return function


def desktop_status() -> str:
    user = _dll("user32")
    opened = _call(user, "OpenInputDesktop", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    close = _call(user, "CloseDesktop", wt.BOOL, wt.HANDLE)
    info = _call(user, "GetUserObjectInformationW", wt.BOOL, wt.HANDLE, ct.c_int,
                 wt.LPVOID, wt.DWORD, ct.POINTER(wt.DWORD))
    desktop = opened(0, False, 1)
    if not desktop:
        raise HostError(f"无法读取输入桌面（Windows {ct.get_last_error()}）")
    try:
        name = ct.create_unicode_buffer(256)
        size = wt.DWORD()
        if not info(desktop, 2, name, ct.sizeof(name), ct.byref(size)):
            raise HostError("无法确定当前 Windows 桌面名称")
        if name.value.casefold() != "default":
            raise HostError(f"需要解锁的 Windows 桌面，当前为 {name.value}")
        return name.value
    finally:
        close(desktop)


class _ProcessEntry(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD),
                ("heap", ct.c_size_t), ("module_id", wt.DWORD), ("threads", wt.DWORD),
                ("parent", wt.DWORD), ("priority", wt.LONG), ("flags", wt.DWORD),
                ("filename", wt.WCHAR * 260)]


def eu4_processes() -> list[int]:
    kernel = _dll("kernel32")
    snapshot = _call(kernel, "CreateToolhelp32Snapshot", wt.HANDLE, wt.DWORD, wt.DWORD)(2, 0)
    if not snapshot or snapshot == ct.c_void_p(-1).value:
        raise HostError(f"无法枚举进程（Windows {ct.get_last_error()}）")
    close = _call(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
    try:
        entry = _ProcessEntry()
        entry.size = ct.sizeof(entry)
        first = _call(kernel, "Process32FirstW", wt.BOOL, wt.HANDLE, ct.POINTER(_ProcessEntry))
        following = _call(kernel, "Process32NextW", wt.BOOL, wt.HANDLE, ct.POINTER(_ProcessEntry))
        alive = []
        if not first(snapshot, ct.byref(entry)):
            raise HostError(f"无法读取进程清单（Windows {ct.get_last_error()}）")
        while True:
            if entry.filename.casefold() == "eu4.exe":
                alive.append(entry.pid)
            if not following(snapshot, ct.byref(entry)):
                if ct.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise HostError(f"进程清单不完整（Windows {ct.get_last_error()}）")
                return alive
    finally:
        close(snapshot)


class GameLock:
    def __enter__(self):
        kernel = _dll("kernel32")
        create = _call(kernel, "CreateMutexW", wt.HANDLE, wt.LPVOID, wt.BOOL, wt.LPCWSTR)
        self.close = _call(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
        self.release = _call(kernel, "ReleaseMutex", wt.BOOL, wt.HANDLE)
        ct.set_last_error(0)
        self.handle = create(None, True, r"Global\EU4TestInteractiveGame.v1")
        if not self.handle:
            raise HostError(f"无法建立游戏互斥锁（Windows {ct.get_last_error()}）")
        if ct.get_last_error() == 183:
            self.close(self.handle)
            raise HostError("已有自动化测试持有游戏互斥锁")
        return self

    def __exit__(self, *_):
        self.release(self.handle)
        self.close(self.handle)


class ReadOnlyHandles:
    """拒绝其它进程通过现有的日常配置文件句柄写入、截断或替换。"""

    def __init__(self, paths):
        self.paths = paths

    def __enter__(self):
        kernel = _dll("kernel32")
        self.close = _call(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
        opened = _call(kernel, "CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD,
                       wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE)
        self.handles = []
        try:
            for path in self.paths:
                handle = opened(str(path), 0x80000000, 1, None, 3, 0x80, None)
                if handle == ct.c_void_p(-1).value:
                    error = ct.get_last_error()
                    if error in {2, 3}:
                        continue  # 文件不存在由前后快照对照发现新增。
                    raise HostError(f"无法保护日常文件 {path.name}（Windows {error}）")
                self.handles.append(handle)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        for handle in self.handles:
            self.close(handle)


class _BasicLimit(ct.Structure):
    _fields_ = [("process_time", ct.c_longlong), ("job_time", ct.c_longlong),
                ("flags", wt.DWORD), ("working_set_min", ct.c_size_t),
                ("working_set_max", ct.c_size_t), ("process_limit", wt.DWORD),
                ("affinity", ct.c_size_t), ("priority", wt.DWORD), ("scheduling", wt.DWORD)]


class _ExtendedLimit(ct.Structure):
    _fields_ = [("basic", _BasicLimit), ("io", ct.c_ulonglong * 6),
                ("process_memory", ct.c_size_t), ("job_memory", ct.c_size_t),
                ("peak_process", ct.c_size_t), ("peak_job", ct.c_size_t)]


class _MemoryCounters(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("page_faults", wt.DWORD),
                ("peak_working_set", ct.c_size_t), ("working_set", ct.c_size_t),
                ("pool", ct.c_size_t * 4), ("pagefile", ct.c_size_t), ("peak_pagefile", ct.c_size_t)]


def peak_working_set(process_handle) -> int | None:
    get_usage = _call(_dll("psapi"), "GetProcessMemoryInfo", wt.BOOL,
                      wt.HANDLE, ct.POINTER(_MemoryCounters), wt.DWORD)
    usage = _MemoryCounters()
    usage.size = ct.sizeof(usage)
    return int(usage.peak_working_set) if get_usage(process_handle, ct.byref(usage), usage.size) else None


class OwnedGame:
    """Job 随运行器关闭，进程控制仅使用对应 Popen 的内核句柄。"""

    def __init__(self, exe: Path, user_dir: Path, stdout):
        self.exe, self.user_dir, self.stdout = exe, user_dir, stdout

    def __enter__(self) -> subprocess.Popen:
        kernel = _dll("kernel32")
        self.close = _call(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
        create = _call(kernel, "CreateJobObjectW", wt.HANDLE, wt.LPVOID, wt.LPCWSTR)
        limits = _call(kernel, "SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int,
                       wt.LPVOID, wt.DWORD)
        assign = _call(kernel, "AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
        self.job = create(None, None)
        if not self.job:
            raise HostError(f"无法建立游戏进程组（Windows {ct.get_last_error()}）")
        self.process = None
        try:
            spec = _ExtendedLimit()
            # 杀掉本次游戏。游戏另行启动的任意子进程默认留在它们自己的生命周期中。
            spec.basic.flags = 0x2000 | 0x1000  # KILL_ON_JOB_CLOSE | SILENT_BREAKAWAY_OK
            if not limits(self.job, 9, ct.byref(spec), ct.sizeof(spec)):
                raise HostError(f"无法设置游戏进程清理约束（Windows {ct.get_last_error()}）")
            desktop_status()
            if eu4_processes():
                raise HostError("已经存在 EU4 进程")
            self.process = subprocess.Popen(
                [str(self.exe), f"--userdir={self.user_dir}"], cwd=self.exe.parent,
                stdin=subprocess.DEVNULL, stdout=self.stdout, stderr=subprocess.STDOUT,
            )
            if not assign(self.job, wt.HANDLE(int(self.process._handle))):
                raise HostError(f"无法确认游戏进程归属（Windows {ct.get_last_error()}）")
            return self.process
        except BaseException:
            try:
                if self.process is not None and self.process.poll() is None:
                    self.process.kill()
                    self.process.wait(timeout=15)
            finally:
                self.close(self.job)
            raise

    def __exit__(self, *_):
        self.close(self.job)
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired as err:
            raise HostError(f"游戏进程 {self.process.pid} 在清理后仍未退出") from err
