"""按局授权的媒体范围、编码和留存。"""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import math
import os
from pathlib import Path
import re
import subprocess


PHASES = frozenset({"advance", "fixed", "ai"})
MAX_FRAME_BYTES = 2 * 1024 * 1024
MIB = 1024 * 1024


def game_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,2}\.[0-9]{1,2}", value):
        raise ValueError("游戏日期需要采用 年.月.日 格式")
    return date(*map(int, value.split(".")))


@dataclass(frozen=True)
class Scope:
    kind: str = "all"
    start: object = None
    end: object = None

    @classmethod
    def parse(cls, value):
        if value == {"type": "all"}:
            return cls()
        if not isinstance(value, dict):
            raise ValueError("录屏范围需要指定 type")
        kind = value.get("type")
        if (kind == "phase" and set(value) == {"type", "name"}
                and isinstance(value["name"], str) and value["name"] in PHASES):
            return cls(kind, value["name"])
        if kind in ("seconds", "game_date") and set(value) == {"type", "start", "end"}:
            start, end = value["start"], value["end"]
            if kind == "game_date":
                start, end = game_date(start), game_date(end)
            elif any(type(v) not in (int, float) or not 0 <= v <= 86400 for v in (start, end)):
                raise ValueError("秒数范围必须在 0 至 86400 之间")
            if start <= end:
                return cls(kind, start, end)
        raise ValueError("录屏范围无效")

    def includes(self, seconds, actual_date, phase):
        if self.kind == "all":
            return True
        if self.kind == "phase":
            return self.start == phase
        value = game_date(actual_date) if self.kind == "game_date" else seconds
        return self.start <= value <= self.end


@dataclass(frozen=True)
class MediaPolicy:
    watch: bool = False
    record: bool = False
    ai_highlights: bool = False
    scope: Scope = Scope()
    fps: int = 1
    max_seconds: int = 120
    max_mib: int = 16

    @classmethod
    def parse(cls, value):
        keys = {"watch", "record", "ai_highlights", "range", "fps", "max_seconds", "max_mib"}
        if not isinstance(value, dict) or set(value) - keys:
            raise ValueError("媒体配置存在无法识别的字段")
        settings = {}
        for name in ("watch", "record", "ai_highlights"):
            setting = value.get(name, False)
            if type(setting) is not bool:
                raise ValueError(f"{name} 需要填写 true 或 false")
            settings[name] = setting
        for name, default, lo, hi in (("fps", 1, 1, 2), ("max_seconds", 120, 3, 300),
                                      ("max_mib", 16, 4, 48)):
            setting = value.get(name, default)
            if type(setting) is not int or not lo <= setting <= hi:
                raise ValueError(f"{name} 必须在 {lo} 至 {hi} 之间")
            settings[name] = setting
        return cls(scope=Scope.parse(value.get("range", {"type": "all"})), **settings)

    @property
    def enabled(self):
        return self.watch or self.record or self.ai_highlights

    @property
    def budget(self):
        return self.max_mib * MIB


def encoder_path():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


class Mp4:
    def __init__(self, final, *, ffmpeg, fps, max_seconds, budget):
        self.final = final
        self.part = final.with_suffix(".part.mp4")
        self.limit = math.floor(fps * max_seconds)
        self.budget = budget
        self.frames = 0
        self.process = subprocess.Popen(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-n", "-f", "image2pipe",
             "-framerate", str(fps), "-c:v", "png", "-i", "pipe:0", "-an",
             "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264",
             "-threads", "1", "-preset", "veryfast", "-crf", "25", "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", "-fs", str(budget - min(budget // 8, 512 * 1024)),
             str(self.part)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )

    @property
    def can_write(self):
        return self.frames < self.limit and self.process.poll() is None

    def add(self, image):
        if len(image) > MAX_FRAME_BYTES:
            raise ValueError("单个游戏帧超过媒体预算")
        if not self.can_write:
            return False
        try:
            self.process.stdin.write(image)
        except BrokenPipeError:
            return False
        self.frames += 1
        return True

    def finish(self):
        try:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass
            try:
                result = self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.abort()
                raise RuntimeError("录像编码超时")
            size = self.part.stat().st_size if self.part.is_file() else 0
            if result or not self.frames or not 0 < size <= self.budget:
                raise RuntimeError("录像没有形成有效、限额内的 MP4")
            if self.final.exists():
                raise FileExistsError(self.final)
            self.part.rename(self.final)
            digest = sha256()
            with self.final.open("rb") as stream:
                for chunk in iter(lambda: stream.read(524288), b""):
                    digest.update(chunk)
            return {"file": self.final.name, "bytes": size, "sha256": digest.hexdigest(),
                    "frames_submitted": self.frames}
        finally:
            self.part.unlink(missing_ok=True)

    def abort(self):
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        self.process.wait(timeout=10)
        self.part.unlink(missing_ok=True)
