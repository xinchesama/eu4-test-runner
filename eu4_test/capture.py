"""将私有跑次的真实游戏帧接到只读观战和选定媒体范围。"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
import subprocess
from threading import Event, Lock, Thread
from time import monotonic

from .environment import write_json
from .media import MAX_FRAME_BYTES, MIB, PHASES, Mp4, encoder_path, game_date
from .observation import Frame, WatchServer
from .strategy import decide


CLIP_SECONDS = 8
RECORD_FAILURES = (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError)


class MediaRun:
    def __init__(self, policy, api, directory, *, decide_highlight=decide):
        self.policy = policy
        self.api = api
        self.directory = Path(directory)
        self.decide_highlight = decide_highlight
        self.ffmpeg = encoder_path() if policy.record or policy.ai_highlights else None
        self.viewer = WatchServer() if policy.watch else None
        self.pool = ThreadPoolExecutor(max_workers=1) if policy.ai_highlights else None
        self.mutex = Lock()
        self.stop = Event()
        self.started = monotonic()
        self.phase = "loading"
        self.phase_generation = 0
        self.previous = None
        self.first_digest = None
        self.distinct = False
        self.accepted = 0
        self.recording = None
        self.recording_done = False
        self.record_first = self.record_last = self.record_digest = None
        self.record_distinct = False
        self.ring = deque(maxlen=CLIP_SECONDS * policy.fps)
        self.available = None
        self.candidate = None
        self.overview = {"watch": policy.watch, "record": policy.record,
                         "ai_highlights": policy.ai_highlights, "artifacts": []}
        try:
            if self.viewer:
                self.overview["url"] = self.viewer.url
            write_json(self.directory / "media.json", self.overview)
            self.thread = Thread(target=self._sample, name="eu4-private-capture", daemon=True)
            self.thread.start()
        except BaseException:
            if self.viewer:
                self.viewer.close()
            if self.pool:
                self.pool.shutdown(wait=False, cancel_futures=True)
            raise

    def mark(self, phase):
        with self.mutex:
            if self.phase != phase:
                self.phase = phase
                self.phase_generation += 1

    def highlight(self, facts):
        if self.pool is None:
            return False
        with self.mutex:
            now = monotonic()
            if self.candidate is not None or not self.policy.scope.includes(
                    now - self.started, facts["date"], self.phase):
                return False
            frames = [frame for seen, frame in self.ring if seen >= now - 3]
            self.candidate = {
                "future": self.pool.submit(self.decide_highlight,
                    '根据给出的 EU4 游戏事件判断是否值得剪辑。无需查询。只返回 JSON 对象，'
                    '字段为 highlight 布尔值与 100 字以内的公开理由 rationale。',
                    facts, timeout=60),
                "frames": frames, "deadline": now + 4, "facts": dict(facts),
            }
            return True

    def _in_scope(self, seconds, before, after, phase):
        scope = self.policy.scope
        if scope.kind == "game_date" and before != after:
            return False
        return scope.includes(seconds, after, phase)

    def _sample(self):
        frame_path = self.directory / ".preview-frame.png"
        delay = 1 / self.policy.fps
        try:
            while not self.stop.is_set():
                start = monotonic()
                with self.mutex:
                    phase = self.phase
                    generation = self.phase_generation
                    pending = self.candidate
                if phase not in PHASES:
                    self.stop.wait(min(delay, .2))
                    continue
                wants_watch = self.viewer and (self.accepted < 3 or self.viewer.wants_frame())
                wants_record = self.policy.record and not self.recording_done
                wants_highlight = self.pool and (pending is None or pending["deadline"] > start)
                if not (wants_watch or wants_record or wants_highlight):
                    self.stop.wait(delay)
                    continue
                try:
                    stamp = self.api.call("time.get", timeout=5, audit=False)
                    before = stamp["date"]
                    game_date(before)
                    started_in_scope = self.policy.scope.includes(start - self.started, before, phase)
                    if not wants_watch and not started_in_scope:
                        self.stop.wait(delay)
                        continue
                    self.api.call("screenshot", "--scale", "50", "--out", str(frame_path),
                                  timeout=7, audit=False)
                    if not 0 < frame_path.stat().st_size <= MAX_FRAME_BYTES:
                        raise ValueError("单帧超过媒体预算")
                    data = frame_path.read_bytes()
                    if not data.startswith(bytes.fromhex("89504e470d0a1a0a")):
                        raise ValueError("抓帧结果不是 PNG")
                    after = self.api.call("time.get", timeout=5, audit=False)["date"]
                    game_date(after)
                    done = monotonic()
                    with self.mutex:
                        same_phase = generation == self.phase_generation
                    item = Frame(data, after, phase, before)
                    within = self._in_scope(done - self.started, before, after, phase)
                    if same_phase:
                        self._accept(item, done, started_in_scope and within)
                except RECORD_FAILURES as error:
                    self.overview["last_capture_error"] = str(error)
                finally:
                    frame_path.unlink(missing_ok=True)
                self.stop.wait(max(.05, delay - (monotonic() - start)))
        except OSError as error:
            self.overview["last_capture_error"] = str(error)

    def _accept(self, item, now, in_scope):
        digest = sha256(item.image).hexdigest()
        if self.first_digest is None:
            self.first_digest = digest
        self.distinct |= digest != self.first_digest
        self.accepted += 1
        if self.viewer and self.previous != (digest, item.game_date):
            self.viewer.publish(item)
        self.previous = digest, item.game_date
        if not in_scope:
            return
        if self.policy.record and not self.recording_done:
            if self.recording is None:
                self.recording = Mp4(self.directory / "recording.mp4", ffmpeg=self.ffmpeg,
                    fps=self.policy.fps, max_seconds=self.policy.max_seconds,
                    budget=self.policy.budget - (2*MIB if self.pool else 0))
            if self.recording.add(item.image):
                self.record_first = self.record_first or item.date_before
                self.record_last = item.game_date
                self.record_digest = self.record_digest or digest
                self.record_distinct |= digest != self.record_digest
            if not self.recording.can_write:
                self.recording_done = True
        if self.pool:
            with self.mutex:
                if self.candidate is None:
                    self.ring.append((now, item))
                elif now <= self.candidate["deadline"]:
                    frames = self.candidate["frames"]
                    if len(frames) < CLIP_SECONDS * self.policy.fps:
                        frames.append(item)
                    self.ring.clear()

    def close(self):
        self.stop.set()
        self.thread.join()
        try:
            if self.viewer:
                self.viewer.close()
            self.overview.update(frames_received=self.accepted, distinct_frames=self.distinct)
            if not self.distinct:
                self.overview["status"] = "evidence_missing"
                if self.recording:
                    self.recording.abort()
                return self.overview
            self.overview["status"] = "passed"
            if self.recording and self.record_distinct:
                result = self.recording.finish()
                self.overview["artifacts"].append(dict(result, kind="recording",
                    first_date=self.record_first, last_date=self.record_last))
            elif self.policy.record:
                if self.recording:
                    self.recording.abort()
                self.overview["status"] = "evidence_missing"
            if self.candidate:
                self._finish_highlight()
            return self.overview
        except RECORD_FAILURES as error:
            self.overview.update(status="runtime_error", message=str(error))
            return self.overview
        finally:
            if self.pool:
                self.pool.shutdown(wait=True, cancel_futures=True)
            write_json(self.directory / "media.json", self.overview)

    def _finish_highlight(self):
        proposal = self.candidate["future"].result()
        rationale = proposal.get("rationale")
        if type(proposal.get("highlight")) is not bool or not isinstance(rationale, str) or not 1 <= len(rationale.strip()) <= 100:
            raise ValueError("高光策略输出无效")
        self.overview["highlight_decision"] = {"selected": proposal["highlight"],
            "rationale": rationale.strip(), "event": self.candidate["facts"]}
        frames = self.candidate["frames"]
        if not proposal["highlight"]:
            return
        if len({sha256(frame.image).digest() for frame in frames}) < 2:
            self.overview["highlight_decision"]["status"] = "insufficient_frames"
            return
        clip = Mp4(self.directory / "highlight.mp4", ffmpeg=self.ffmpeg, fps=self.policy.fps,
                   max_seconds=CLIP_SECONDS, budget=2*MIB if self.policy.record else self.policy.budget)
        try:
            for frame in frames:
                if not clip.add(frame.image):
                    break
            result = clip.finish()
        except BaseException:
            if clip.process.poll() is None:
                clip.abort()
            raise
        self.overview["artifacts"].append(dict(result, kind="highlight",
            first_date=frames[0].date_before, last_date=frames[-1].game_date))
