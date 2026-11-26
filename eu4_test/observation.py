"""只读回环观战。服务只保留最新一帧。"""
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time


PAGE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>EU4 只读观战</title>
<style>
body{margin:0;background:#141617;color:#e9e6dc;font:15px system-ui,sans-serif}
main{max-width:1200px;margin:auto;padding:clamp(12px,3vw,38px)}
header{display:flex;justify-content:space-between;align-items:baseline;gap:12px;margin-bottom:16px;flex-wrap:wrap}
h1{font-size:20px;margin:0;font-weight:600} #status{color:#bfc1b9;margin:0}
#frame{display:block;width:100%;aspect-ratio:16/9;object-fit:contain;background:#0b0d0e;border-radius:5px}
</style>
<main><header><h1>EU4 只读观战</h1><p id="status" role="status">等待游戏画面</p></header>
<img id="frame" alt="欧陆风云四实时观战画面"></main>
<script>
const frame = document.getElementById('frame');
const status = document.getElementById('status');
let sequence = 0, currentUrl;
async function refresh() {
  try {
    if (!document.hidden) {
      const response = await fetch('/frame.png', {cache:'no-store'});
      if (response.status === 503) {
        status.textContent = '等待游戏画面';
      } else if (!response.ok) {
        status.textContent = '观战已结束';
      } else {
        const next = Number(response.headers.get('X-Frame-Sequence'));
        const date = response.headers.get('X-Game-Date') || '';
        const firstDate = response.headers.get('X-Game-Date-Before') || date;
        if (next !== sequence) {
          const url = URL.createObjectURL(await response.blob());
          frame.src = url;
          if (currentUrl) URL.revokeObjectURL(currentUrl);
          currentUrl = url;
          sequence = next;
        } else {
          await response.body.cancel();
        }
        status.textContent = firstDate !== date ? firstDate + ' 至 ' + date : date || '实时画面';
      }
    }
  } catch (_) {
    status.textContent = '连接已断开';
  } finally {
    setTimeout(refresh, 600);
  }
}
refresh();
</script></html>""".encode("utf-8")


@dataclass(frozen=True)
class Frame:
    image: bytes
    game_date: str = ""
    action: str = ""
    date_before: str = ""


class WatchServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.latest = None
        self.sequence = 0
        self.requested_at = 0.0
        watch = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.headers.get("Host") != f"127.0.0.1:{watch.http.server_port}":
                    self.respond(403, "text/plain", b"Local host required")
                    return
                if self.path == "/":
                    self.respond(200, "text/html; charset=utf-8", PAGE)
                elif self.path == "/frame.png":
                    item, sequence = watch.request_frame()
                    if item is None:
                        self.respond(503, "text/plain", b"Waiting for the game")
                    else:
                        self.respond(200, "image/png", item.image,
                                     {"X-Frame-Sequence": str(sequence), "X-Game-Date": item.game_date,
                                      "X-Game-Date-Before": item.date_before or item.game_date})
                elif self.path == "/status":
                    with watch.lock:
                        data = json.dumps({"sequence": watch.sequence,
                                           "ready": watch.latest is not None}).encode("utf-8")
                    self.respond(200, "application/json", data)
                else:
                    self.respond(404, "text/plain", b"Not found")

            def do_POST(self):
                self.respond(405, "text/plain", b"Read only")

            def respond(self, code, mime, body, headers=None):
                self.send_response(code)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self' blob:; "
                                 "connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                 "frame-ancestors 'none'")
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *_):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/"
        self.thread = threading.Thread(target=self.http.serve_forever,
                                       kwargs={"poll_interval": .2}, daemon=True)
        self.thread.start()

    def wants_frame(self):
        with self.lock:
            return time.monotonic() - self.requested_at < 3

    def request_frame(self):
        with self.lock:
            self.requested_at = time.monotonic()
            return self.latest, self.sequence

    def publish(self, frame):
        if not frame.image.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("观战源需要 PNG 游戏帧")
        with self.lock:
            self.latest = frame
            self.sequence += 1

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()
        with self.lock:
            self.latest = None
