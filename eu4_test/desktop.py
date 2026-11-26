"""在当前 Windows 桌面上操作本次运行拥有的 EU4 窗口。"""

from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as win
from dataclasses import dataclass
from pathlib import Path
import re
import sys
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import Popen
    from PIL.Image import Image


CLIENT_SIZE = (1600, 900)
BUTTONS = {
    "menu": ("tpl_1600_menu_single.png", (360, 680, 1100, 900), 0.88),
    "start": ("tpl_1600_cs_start.png", (1250, 800, 1600, 900), 0.86),
    "ming": ("tpl_1600_shield_ming.png", (250, 600, 1250, 830), 0.88),
    "mode": ("tpl_1600_dlg_start.png", (600, 560, 1200, 700), 0.88),
    "hud": ("tpl_1600_ingame_hud.png", (1440, 0, 1600, 86), 0.88),
    "paused": ("btn_paused.png", (1460, 0, 1600, 90), 0.88),
    "running": ("btn_running.png", (1460, 0, 1600, 90), 0.88),
    "intro_title": ("mng_intro_title.png", (625, 165, 975, 245), 0.90),
    "intro_close": ("mng_intro_close.png", (680, 760, 920, 820), 0.90),
    "console": ("console_open.png", (0, 0, 1100, 620), 0.90),
}
REQUIRED_TEMPLATES = tuple(spec[0] for name, spec in BUTTONS.items() if name != "console")
KEY_CODES = {
    "enter": 0x0D, "escape": 0x1B, "esc": 0x1B, "space": 0x20, "tab": 0x09,
    "backspace": 0x08, "bsp": 0x08, "tilde": 0xC0, "plus": 0xBB, "minus": 0xBD,
    **{f"f{number}": 0x6F + number for number in range(1, 13)},
}


class DesktopError(RuntimeError):
    """窗口、输入、标定或桌面状态无法确认。"""


class DesktopTimeout(DesktopError):
    """在阶段时限内没有观察到目标状态。"""


class _WindowBusy(DesktopError):
    """游戏载入期间不可发送输入。"""


@dataclass(frozen=True)
class Match:
    center: tuple[int, int]
    origin: tuple[int, int]
    score: float
    margin: float


def match_template(frame: Image, template: Image, region: tuple[int, int, int, int]) -> Match | None:
    """搜索限定客户区中的归一化互相关峰值，并量化次高候选。"""
    import numpy as np

    scene = np.asarray(frame.crop(region).convert("L"), dtype=np.float64)
    pattern = np.asarray(template.convert("L"), dtype=np.float64)
    height, width = scene.shape
    rows, columns = pattern.shape
    if rows > height or columns > width:
        return None
    pattern -= pattern.mean()
    norm = float(np.linalg.norm(pattern))
    if not norm:
        return None

    fft_shape = (height + rows - 1, width + columns - 1)
    a = np.fft.rfft2(scene, s=fft_shape, axes=(0, 1))
    b = np.fft.rfft2(pattern[::-1, ::-1], s=fft_shape, axes=(0, 1))
    corr = np.fft.irfft2(a * b, s=fft_shape, axes=(0, 1))[rows - 1:height, columns - 1:width]

    def box_sum(values):
        totals = np.pad(values, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
        return totals[rows:, columns:] - totals[:-rows, columns:] - totals[rows:, :-columns] + totals[:-rows, :-columns]

    sums = box_sum(scene)
    variance = np.maximum(box_sum(scene * scene) - sums * sums / pattern.size, 0.0)
    denominator = np.sqrt(variance) * norm
    scores = np.clip(np.divide(corr, denominator, out=np.zeros_like(corr), where=denominator > 1e-6), -1, 1)
    y, x = (int(axis) for axis in np.unravel_index(scores.argmax(), scores.shape))
    score = float(scores[y, x])
    x0, y0 = max(0, x - columns // 2), max(0, y - rows // 2)
    scores[y0:y + rows // 2 + 1, x0:x + columns // 2 + 1] = -1
    left, top, _, _ = region
    origin = (left + x, top + y)
    center = (origin[0] + columns // 2, origin[1] + rows // 2)
    return Match(center, origin, score, score - float(scores.max()))


class _KeyboardInput(ct.Structure):
    _fields_ = [("vk", win.WORD), ("scan", win.WORD), ("flags", win.DWORD),
                ("time", win.DWORD), ("extra", ct.c_size_t)]


class _MouseInput(ct.Structure):
    _fields_ = [("x", win.LONG), ("y", win.LONG), ("data", win.DWORD),
                ("flags", win.DWORD), ("time", win.DWORD), ("extra", ct.c_size_t)]


class _InputData(ct.Union):
    _fields_ = [("key", _KeyboardInput), ("mouse", _MouseInput)]


class _Input(ct.Structure):
    _fields_ = [("kind", win.DWORD), ("data", _InputData)]


class _BitmapHeader(ct.Structure):
    _fields_ = [("size", win.DWORD), ("width", win.LONG), ("height", win.LONG),
                ("planes", win.WORD), ("depth", win.WORD), ("compression", win.DWORD),
                ("image_size", win.DWORD), ("xppm", win.LONG), ("yppm", win.LONG),
                ("colors", win.DWORD), ("important", win.DWORD)]


class _BitmapInfo(ct.Structure):
    _fields_ = [("header", _BitmapHeader), ("color_table", win.DWORD)]


def _declare(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments


def _api():
    u = ct.WinDLL("user32", use_last_error=True)
    g = ct.WinDLL("gdi32", use_last_error=True)
    callback = ct.WINFUNCTYPE(win.BOOL, win.HWND, win.LPARAM)
    for name in ("IsWindowVisible", "IsIconic", "IsHungAppWindow", "SetForegroundWindow"):
        _declare(u, name, win.BOOL, win.HWND)
    for name in ("GetClientRect", "GetWindowRect"):
        _declare(u, name, win.BOOL, win.HWND, ct.POINTER(win.RECT))
    for name in ("GetWindowTextW", "GetClassNameW"):
        _declare(u, name, ct.c_int, win.HWND, win.LPWSTR, ct.c_int)
    _declare(u, "EnumWindows", win.BOOL, callback, win.LPARAM)
    _declare(u, "GetWindowThreadProcessId", win.DWORD, win.HWND, ct.POINTER(win.DWORD))
    _declare(u, "GetForegroundWindow", win.HWND)
    _declare(u, "ClientToScreen", win.BOOL, win.HWND, ct.POINTER(win.POINT))
    _declare(u, "WindowFromPoint", win.HWND, win.POINT)
    _declare(u, "GetAncestor", win.HWND, win.HWND, win.UINT)
    _declare(u, "SetCursorPos", win.BOOL, ct.c_int, ct.c_int)
    _declare(u, "GetCursorPos", win.BOOL, ct.POINTER(win.POINT))
    _declare(u, "SendInput", win.UINT, win.UINT, ct.POINTER(_Input), ct.c_int)
    _declare(u, "GetDC", win.HDC, win.HWND)
    _declare(u, "ReleaseDC", ct.c_int, win.HWND, win.HDC)
    _declare(u, "PrintWindow", win.BOOL, win.HWND, win.HDC, win.UINT)
    _declare(g, "CreateCompatibleDC", win.HDC, win.HDC)
    _declare(g, "CreateCompatibleBitmap", win.HBITMAP, win.HDC, ct.c_int, ct.c_int)
    _declare(g, "SelectObject", win.HANDLE, win.HDC, win.HANDLE)
    _declare(g, "DeleteObject", win.BOOL, win.HANDLE)
    _declare(g, "DeleteDC", win.BOOL, win.HDC)
    _declare(g, "GetDIBits", ct.c_int, win.HDC, win.HBITMAP, win.UINT, win.UINT,
             ct.c_void_p, ct.POINTER(_BitmapInfo), win.UINT)
    _declare(u, "SetProcessDPIAware", win.BOOL)
    u.SetProcessDPIAware()
    return u, g, callback


class GameDesktop:
    def __init__(self, process: Popen, templates: Path, run_dir: Path):
        if sys.platform != "win32":
            raise DesktopError("EU4 桌面驱动需要 Windows。")
        from PIL import Image

        self.process = process
        self.shots = Path(run_dir) / "shots"
        self.hwnd = None
        self.last_frame = None
        self.active_once = False
        self.templates = {}
        for button, (name, _, _) in BUTTONS.items():
            path = Path(templates) / name
            if button == "console" and not path.is_file():
                continue
            try:
                with Image.open(path) as pattern:
                    if pattern.format != "PNG":
                        raise DesktopError(f"标定模板须为 PNG：{name}")
                    self.templates[button] = pattern.convert("RGB")
            except OSError as exc:
                raise DesktopError(f"无法读取标定模板：{name}") from exc
        self.u, self.g, self.callback = _api()

    def _owner(self, hwnd):
        owner = win.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, ct.byref(owner))
        return owner.value

    def _client(self, hwnd):
        rect, origin = win.RECT(), win.POINT()
        if not self.u.GetClientRect(hwnd, ct.byref(rect)) or not self.u.ClientToScreen(hwnd, ct.byref(origin)):
            raise DesktopError("无法读取 EU4 客户区。")
        return origin.x, origin.y, rect.right - rect.left, rect.bottom - rect.top

    def _pick(self):
        candidates = []

        @self.callback
        def collect(hwnd, _):
            if self._owner(hwnd) != self.process.pid or not self.u.IsWindowVisible(hwnd):
                return True
            title = ct.create_unicode_buffer(256)
            window_class = ct.create_unicode_buffer(256)
            self.u.GetWindowTextW(hwnd, title, len(title))
            self.u.GetClassNameW(hwnd, window_class, len(window_class))
            signature = (title.value + " " + window_class.value).casefold()
            if "pdxdetect" in signature or not re.search(r"europa universalis|\beu4\b|clausewitz", signature):
                return True
            size = win.RECT()
            if self.u.GetClientRect(hwnd, ct.byref(size)) and size.right >= 640 and size.bottom >= 480:
                candidates.append((size.right * size.bottom, hwnd))
            return True

        if not self.u.EnumWindows(collect, 0):
            raise DesktopError("枚举顶层窗口失败。")
        candidates.sort(reverse=True)
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
            raise DesktopError("同一进程出现多个同尺寸的游戏窗口。")
        return candidates[0][1] if candidates else None

    def _window(self):
        if self.process.poll() is not None:
            raise DesktopError(f"本次 EU4 进程已退出，退出码 {self.process.returncode}。")
        if self.hwnd is None:
            self.hwnd = self._pick()
        if self.hwnd is not None and self._owner(self.hwnd) != self.process.pid:
            raise DesktopError("已识别窗口失去本次进程归属。")
        return self.hwnd

    def _owned_window(self):
        hwnd = self._window()
        if not hwnd or not self.u.IsWindowVisible(hwnd) or self.u.IsIconic(hwnd):
            raise DesktopError("本次 EU4 窗口不可见。")
        if self.u.IsHungAppWindow(hwnd):
            raise _WindowBusy("本次 EU4 窗口无响应。")
        return hwnd

    def _foreground(self):
        hwnd = self._owned_window()
        if self.u.GetForegroundWindow() != hwnd:
            raise DesktopError("EU4 失去前台焦点，已停止输入。")
        client = self._client(hwnd)
        if client[2:] != CLIENT_SIZE:
            raise DesktopError(f"游戏客户区为 {client[2:]}，标定要求 {CLIENT_SIZE}。")
        return hwnd, client

    def _activate_initial_window(self):
        hwnd = self._owned_window()
        if not self.active_once:
            self.active_once = True
            if self.u.GetForegroundWindow() != hwnd:
                self.u.SetForegroundWindow(hwnd)
                time.sleep(0.15)
        self._foreground()

    def _capture(self):
        from PIL import Image

        hwnd = self._owned_window()
        if self.active_once:
            self._foreground()
        x, y, width, height = self._client(hwnd)
        if width < 1 or height < 1 or width > 7680 or height > 4320:
            raise DesktopError(f"无效的 EU4 客户区：{width}×{height}。")
        outer = win.RECT()
        if not self.u.GetWindowRect(hwnd, ct.byref(outer)):
            raise DesktopError("无法读取本次 EU4 窗口的外框。")
        window_width, window_height = outer.right - outer.left, outer.bottom - outer.top
        crop_x, crop_y = x - outer.left, y - outer.top
        if not (0 <= crop_x <= window_width - width and 0 <= crop_y <= window_height - height):
            raise DesktopError("游戏客户区和窗口外框不匹配。")
        # 获取目标窗口自己的客户区，避免误录其上方的其他窗口。
        dc = self.u.GetDC(hwnd)
        if not dc:
            raise DesktopError("无法获取 EU4 窗口绘图上下文。")
        memory = bitmap = prior = None
        try:
            memory = self.g.CreateCompatibleDC(dc)
            bitmap = self.g.CreateCompatibleBitmap(dc, window_width, window_height)
            if not memory or not bitmap:
                raise DesktopError("无法建立 EU4 窗口截图位图。")
            prior = self.g.SelectObject(memory, bitmap)
            if not prior or prior == ct.c_void_p(-1).value:
                raise DesktopError("无法选择 EU4 窗口截图位图。")
            rendered = self.u.PrintWindow(hwnd, memory, 0x00000002)
            self.g.SelectObject(memory, prior)
            prior = None
            info = _BitmapInfo(_BitmapHeader(ct.sizeof(_BitmapHeader), window_width, -window_height, 1, 32))
            pixels = ct.create_string_buffer(window_width * window_height * 4)
            if rendered and self.g.GetDIBits(memory, bitmap, 0, window_height, pixels, ct.byref(info), 0) == window_height:
                frame = Image.frombytes("RGB", (window_width, window_height), pixels.raw, "raw", "BGRX")
                frame = frame.crop((crop_x, crop_y, crop_x + width, crop_y + height))
                if self.active_once:
                    self._foreground()
                minimum, maximum = frame.convert("L").getextrema()
                if minimum < maximum:
                    return frame
        finally:
            if prior and prior != ct.c_void_p(-1).value:
                self.g.SelectObject(memory, prior)
            if bitmap:
                self.g.DeleteObject(bitmap)
            if memory:
                self.g.DeleteDC(memory)
            self.u.ReleaseDC(hwnd, dc)

        # DirectX 可能不向 PrintWindow 提供画面。仅在前台且采样点都归属目标窗口时读屏。
        from PIL import ImageGrab

        try:
            self._foreground()
        except DesktopError:
            return None
        corners = ((0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1), (width // 2, height // 2))
        if not all(self._owns_point(hwnd, x + dx, y + dy) for dx, dy in corners):
            return None
        frame = ImageGrab.grab(bbox=(x, y, x + width, y + height), all_screens=True)
        if self._foreground() != (hwnd, (x, y, width, height)):
            raise DesktopError("截图期间游戏窗口发生移动。")
        if not all(self._owns_point(hwnd, x + dx, y + dy) for dx, dy in corners):
            return None
        minimum, maximum = frame.convert("L").getextrema()
        return frame if minimum < maximum else None

    def _owns_point(self, hwnd, x, y):
        hit = self.u.WindowFromPoint(win.POINT(x, y))
        return hit and self.u.GetAncestor(hit, 2) == hwnd

    def _store(self, frame, tag):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", tag):
            raise ValueError("无效的截图标记。")
        self.shots.mkdir(parents=True, exist_ok=True)
        file = self.shots / f"{tag}.png"
        frame.save(file)
        return file

    def screenshot(self, tag: str) -> Path:
        frame = self._capture()
        if frame is None:
            raise DesktopError("无法获取有内容的本次 EU4 窗口截图。")
        self.last_frame = frame
        return self._store(frame, tag)

    def _failure(self, tag):
        if self.last_frame is not None:
            self._store(self.last_frame, tag)

    def _match(self, frame, name, *, minimum_margin=0.025):
        if frame is None or frame.size != CLIENT_SIZE or name not in self.templates:
            return None
        _, region, threshold = BUTTONS[name]
        match = match_template(frame, self.templates[name], region)
        if match and match.score >= threshold and match.margin >= minimum_margin:
            return match
        return None

    def _wait(self, names, deadline, stage):
        while time.monotonic() < deadline:
            try:
                hwnd = self._window()
                frame = self._capture() if hwnd and not self.u.IsIconic(hwnd) else None
            except _WindowBusy:
                frame = None
            except DesktopError:
                self._failure(f"failed_{stage}")
                raise
            if frame is not None:
                self.last_frame = frame
                for name in names:
                    match = self._match(frame, name)
                    if match:
                        return name, match
            time.sleep(min(0.8, max(0.0, deadline - time.monotonic())))
        self._failure(f"timeout_{stage}")
        size = self.last_frame.size if self.last_frame else None
        raise DesktopTimeout(f"阶段 {stage} 未识别到 {', '.join(names)}，最后客户区尺寸 {size}。")

    def _send(self, *events, point=None):
        hwnd, _ = self._foreground()
        inputs = (_Input * len(events))(*events)
        if point is not None:
            current = win.POINT()
            if (not self.u.GetCursorPos(ct.byref(current)) or (current.x, current.y) != point
                    or not self._owns_point(hwnd, *point)):
                raise DesktopError("发送点击前鼠标位置或窗口命中发生变化。")
        if self.u.SendInput(len(inputs), inputs, ct.sizeof(_Input)) != len(inputs):
            raise DesktopError(f"Windows 没有完整发送输入，错误码 {ct.get_last_error()}。")

    def _move(self, x: int, y: int):
        hwnd, (left, top, width, height) = self._foreground()
        if not (0 <= x < width and 0 <= y < height):
            raise DesktopError("输入坐标超出本次游戏窗口。")
        x, y = x + left, y + top
        if not self._owns_point(hwnd, x, y) or not self.u.SetCursorPos(x, y):
            raise DesktopError("输入点由其他窗口遮盖，或鼠标无法定位。")
        if self._foreground()[0] != hwnd or not self._owns_point(hwnd, x, y):
            raise DesktopError("输入前窗口焦点或命中点发生变化。")
        return x, y

    def click(self, x: int, y: int) -> None:
        point = self._move(x, y)
        self._send(_Input(0, _InputData(mouse=_MouseInput(flags=2))), point=point)
        up = _Input(0, _InputData(mouse=_MouseInput(flags=4)))
        try:
            time.sleep(0.10)
        finally:
            if self.u.SendInput(1, ct.byref(up), ct.sizeof(_Input)) != 1:
                raise DesktopError("无法释放鼠标按键。")
        # EU4 按帧读取按钮与指针。等待游戏处理后，调用方才能移开鼠标。
        time.sleep(0.18)
        self._foreground()

    def key(self, key: str) -> None:
        code = KEY_CODES.get(key.lower())
        if code is None:
            raise ValueError(f"未标定的按键：{key}")
        self._send(*(_Input(1, _InputData(key=_KeyboardInput(vk=code, flags=flag))) for flag in (0, 2)))

    def type_text(self, text: str) -> None:
        if len(text) > 256 or any(ord(character) < 32 for character in text):
            raise ValueError("输入文本过长或含控制字符。")
        raw = text.encode("utf-16-le")
        for index in range(0, len(raw), 2):
            unit = int.from_bytes(raw[index:index + 2], "little")
            self._send(*(_Input(1, _InputData(key=_KeyboardInput(scan=unit, flags=flag))) for flag in (4, 6)))

    def wait_menu(self, timeout: float) -> None:
        self._wait(("menu",), time.monotonic() + timeout, "main_menu")

    def _click_state(self, name, deadline, stage):
        _, match = self._wait((name,), deadline, stage)
        self.click(*match.center)

    def enter_new_mng(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        self._wait(("menu",), deadline, "main_menu")
        self._activate_initial_window()
        self._click_state("menu", deadline, "main_menu")
        self._wait(("start",), deadline, "country_selection")
        self._move(1000, 300)  # 避免鼠标停在盾牌上触发遮挡匹配区域的提示。
        self._click_state("ming", deadline, "ming_shield")
        time.sleep(0.7)
        self._click_state("start", deadline, "country_start")
        name, match = self._wait(("hud", "mode"), deadline, "game_mode")
        if name == "mode":
            self.click(*match.center)  # 私有新档的默认模式为普通模式，以档内元数据验收。
            self._wait(("hud",), deadline, "in_game")
        self._store(self.last_frame, "in_game")
        self._dismiss_intro(deadline)

    def _dismiss_intro(self, deadline):
        limit = min(deadline, time.monotonic() + 5)
        frame = self._capture()
        if not self._match(frame, "intro_title"):
            return
        self.last_frame = frame
        close = self._match(frame, "intro_close")
        if not close:
            self._failure("failed_intro_close")
            raise DesktopError("识别到大明开局介绍，但无法确认关闭按钮。")
        self.click(*close.center)
        fallback_at = time.monotonic() + 1.5
        used_fallback = False
        while time.monotonic() < limit:
            frame = self._capture()
            if frame is not None:
                self.last_frame = frame
                if self._match(frame, "hud") and not self._match(frame, "intro_title"):
                    self._move(1000, 300)
                    self._store(frame, "intro_closed")
                    return
                if not used_fallback and time.monotonic() >= fallback_at and self._match(frame, "intro_title"):
                    self.key("escape")
                    used_fallback = True
            time.sleep(0.25)
        self._failure("failed_intro_close")
        raise DesktopTimeout("未确认大明开局介绍已关闭。")

    def set_running(self, running: bool) -> None:
        desired = "running" if running else "paused"
        self._foreground()
        for attempt in range(2):
            frame = self._capture()
            if frame is not None:
                self.last_frame = frame
            candidates = [(name, self._match(frame, name)) for name in ("paused", "running")]
            matches = [(name, match) for name, match in candidates if match is not None]
            if len(matches) != 1 or self._match(frame, "hud") is None:
                self._failure("failed_pause_state")
                raise DesktopError("无法唯一识别 EU4 地图中的暂停状态。")
            name, match = matches[0]
            if name == desired:
                return
            if attempt == 0:
                self.click(*match.center)
                self._move(1000, 300)
                time.sleep(0.75)
        self._failure("failed_pause_transition")
        raise DesktopError(f"EU4 没有切换到 {desired} 状态。")

    def set_speed_max(self) -> None:
        for _ in range(4):
            self._foreground()
            _, hud = self._wait(("hud",), time.monotonic() + 2.0, "speed_control")
            x, y = hud.origin
            self.click(x + 15, y + 14)
            self._move(1000, 300)
            time.sleep(0.32)

    def save_console(self, name: str) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}", name):
            raise ValueError("存档名必须为安全的 ASCII 文件名，不带扩展名。")
        frame = self._capture()
        if frame is not None:
            self.last_frame = frame
        if "console" not in self.templates or self._match(frame, "hud") is None:
            self._failure("failed_console_preflight")
            raise DesktopError("没有已标定的控制台模板或未确认进图，未发送存档命令。")
        if self._match(frame, "console") is None:
            self.key("tilde")
            self._wait(("console",), time.monotonic() + 2.5, "console_open")
        self.type_text(f"save {name}")
        self.key("enter")
        time.sleep(0.4)
        if self._match(self._capture(), "console") is not None:
            self.key("tilde")
