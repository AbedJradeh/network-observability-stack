"""Alertmanager -> Telegram webhook dispatcher.

Stdlib only. Receives Alertmanager webhook v4 payloads on POST /alert, renders one
Telegram message per notification group, and delivers them from a single worker with:

  * token-bucket rate limiting (Telegram allows ~20 msg/min per group chat),
  * deterministic exponential backoff (base * 2**n, capped; no jitter so retry timing
    is reproducible in tests and logs), extended by Telegram's retry_after on HTTP 429,
  * no retry on permanent 4xx (bad token / chat id), retry on 5xx and network errors,
  * a bounded queue that sheds load (counted) instead of growing without limit.

If TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is empty it runs in dry-run mode and logs the
rendered message, so the stack works end to end without credentials.
"""
from __future__ import annotations

import html
import json
import logging
import os
import queue
import signal
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

log = logging.getLogger("dispatcher")

MAX_BODY_BYTES = 1 << 20          # 1 MiB; Alertmanager groups are far smaller
DRAIN_CAP_BYTES = 8 << 20         # oversize bodies up to this are drained so the 413 is readable
TELEGRAM_MAX_CHARS = 4096
SEVERITY_ICON = {"critical": "\U0001F534", "warning": "\U0001F7E0", "info": "\U0001F535"}
RESOLVED_ICON = "✅"


# --------------------------------------------------------------------------- config
def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "")
    if raw.strip() == "":
        return default
    try:
        val = float(raw)
    except ValueError:
        raise SystemExit(f"{name}={raw!r} is not a number")
    if not lo <= val <= hi:
        raise SystemExit(f"{name}={val} out of range [{lo}, {hi}]")
    return val


@dataclass(frozen=True)
class Config:
    token: str = ""
    chat_id: str = ""
    api_base: str = "https://api.telegram.org"
    rate_per_min: float = 20
    burst: float = 5
    max_attempts: int = 6
    backoff_base: float = 1.0
    backoff_cap: float = 60.0
    queue_max: int = 500
    listen: str = "0.0.0.0"
    port: int = 9087

    @property
    def dry_run(self) -> bool:
        return not (self.token and self.chat_id)

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
            api_base=os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/"),
            rate_per_min=_env_float("DISPATCH_RATE_PER_MIN", 20, 1, 600),
            burst=_env_float("DISPATCH_BURST", 5, 1, 100),
            max_attempts=int(_env_float("DISPATCH_MAX_ATTEMPTS", 6, 1, 20)),
            backoff_base=_env_float("DISPATCH_BACKOFF_BASE", 1, 0.01, 60),
            backoff_cap=_env_float("DISPATCH_BACKOFF_CAP", 60, 0.01, 3600),
            queue_max=int(_env_float("DISPATCH_QUEUE_MAX", 500, 1, 100000)),
            port=int(_env_float("DISPATCH_PORT", 9087, 1, 65535)),
        )


# --------------------------------------------------------------------------- primitives
def backoff_delay(attempt: int, base: float, cap: float) -> float:
    """Delay before retry number `attempt` (0-based): base*2^attempt, capped. Deterministic."""
    return min(cap, base * (2 ** attempt))


class TokenBucket:
    """Classic token bucket. `acquire` blocks (via injected sleep) until a token is available."""

    def __init__(self, rate_per_sec: float, burst: float,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.rate = rate_per_sec
        self.capacity = burst
        self.tokens = burst
        self.clock = clock
        self.sleep = sleep
        self.updated = clock()
        self.lock = threading.Lock()

    def _refill(self) -> None:
        now = self.clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def acquire(self, stop: threading.Event | None = None) -> bool:
        while True:
            with self.lock:
                self._refill()
                if self.tokens >= 1:
                    self.tokens -= 1
                    return True
                wait = (1 - self.tokens) / self.rate
            if stop is not None and stop.is_set():
                return False
            self.sleep(wait)


@dataclass
class Metrics:
    received: int = 0
    rejected: int = 0
    sent: int = 0
    dry_run: int = 0
    failed: int = 0
    retries: int = 0
    dropped: int = 0
    rate_limited_429: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def inc(self, name: str, n: int = 1) -> None:
        with self.lock:
            setattr(self, name, getattr(self, name) + n)

    def render(self, queue_depth: int) -> str:
        rows = [
            ("dispatcher_webhooks_received_total", "counter", self.received),
            ("dispatcher_webhooks_rejected_total", "counter", self.rejected),
            ("dispatcher_messages_sent_total", "counter", self.sent),
            ("dispatcher_messages_dry_run_total", "counter", self.dry_run),
            ("dispatcher_messages_failed_total", "counter", self.failed),
            ("dispatcher_send_retries_total", "counter", self.retries),
            ("dispatcher_messages_dropped_total", "counter", self.dropped),
            ("dispatcher_telegram_429_total", "counter", self.rate_limited_429),
            ("dispatcher_queue_depth", "gauge", queue_depth),
        ]
        out = []
        for name, kind, val in rows:
            out.append(f"# TYPE {name} {kind}\n{name} {val}")
        return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- rendering
class PayloadError(ValueError):
    pass


def validate_payload(data: object) -> dict:
    if not isinstance(data, dict):
        raise PayloadError("payload must be a JSON object")
    alerts = data.get("alerts")
    if not isinstance(alerts, list) or not alerts:
        raise PayloadError("payload.alerts must be a non-empty list")
    for a in alerts:
        if not isinstance(a, dict):
            raise PayloadError("each alert must be an object")
        for key in ("labels", "annotations"):
            if key in a and not isinstance(a[key], dict):
                raise PayloadError(f"alert.{key} must be an object")
    return data


def _e(v: object) -> str:
    """HTML-escape for Telegram parse_mode=HTML; label values are untrusted text."""
    return html.escape(str(v), quote=False)


def render_message(payload: dict) -> str:
    status = str(payload.get("status", "firing"))
    alerts = payload["alerts"]
    firing = [a for a in alerts if a.get("status", status) == "firing"]
    resolved = [a for a in alerts if a.get("status", status) == "resolved"]
    common = payload.get("commonLabels") or {}
    name = common.get("alertname") or (alerts[0].get("labels") or {}).get("alertname", "alert")
    sev = str(common.get("severity", (alerts[0].get("labels") or {}).get("severity", "")))

    icon = RESOLVED_ICON if not firing else SEVERITY_ICON.get(sev, "⚠️")
    head = f"{icon} <b>{_e(name)}</b>"
    if sev:
        head += f" [{_e(sev.upper())}]"
    head += f" — {len(firing)} firing, {len(resolved)} resolved"
    lines = [head]

    skip = {"alertname", "severity"}
    for a in firing + resolved:
        labels = a.get("labels") or {}
        ann = a.get("annotations") or {}
        mark = "FIRING" if a in firing else "RESOLVED"
        summary = ann.get("summary") or ann.get("description") or ""
        lines.append(f"\n<b>{mark}</b> {_e(summary)}")
        ctx = ", ".join(f"{_e(k)}={_e(v)}" for k, v in sorted(labels.items()) if k not in skip)
        if ctx:
            lines.append(f"<code>{ctx}</code>")
        if a.get("startsAt"):
            lines.append(f"since {_e(a['startsAt'])}")

    text = "\n".join(lines)
    if len(text) > TELEGRAM_MAX_CHARS:
        # Truncate on a line boundary so we never cut an HTML tag in half.
        cut = text.rfind("\n", 0, TELEGRAM_MAX_CHARS - 40)
        text = text[: cut if cut > 0 else TELEGRAM_MAX_CHARS - 40] + "\n… (truncated)"
    return text


# --------------------------------------------------------------------------- delivery
@dataclass
class SendResult:
    status: int            # HTTP status, or 0 for network error
    retry_after: float = 0.0
    error: str = ""


Transport = Callable[[str, bytes], SendResult]


def urllib_transport(url: str, body: bytes) -> SendResult:
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return SendResult(resp.status)
    except urllib.error.HTTPError as e:
        retry_after = 0.0
        try:
            detail = json.loads(e.read() or b"{}")
            retry_after = float((detail.get("parameters") or {}).get("retry_after", 0))
            err = str(detail.get("description", e.reason))
        except (ValueError, TypeError):
            err = str(e.reason)
        return SendResult(e.code, retry_after, err)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return SendResult(0, 0.0, str(e))


class Dispatcher:
    def __init__(self, cfg: Config, transport: Transport = urllib_transport,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.cfg = cfg
        self.transport = transport
        self.sleep = sleep
        self.metrics = Metrics()
        self.queue: queue.Queue[str] = queue.Queue(maxsize=cfg.queue_max)
        self.bucket = TokenBucket(cfg.rate_per_min / 60.0, cfg.burst, clock=clock, sleep=sleep)
        self.stop = threading.Event()
        self.worker: threading.Thread | None = None

    # -- producer side
    def enqueue(self, payload: dict) -> bool:
        text = render_message(payload)
        try:
            self.queue.put_nowait(text)
            return True
        except queue.Full:
            self.metrics.inc("dropped")
            log.error("queue full (%d), dropping message", self.cfg.queue_max)
            return False

    # -- consumer side
    def send(self, text: str) -> bool:
        """Deliver one message with retries. Returns True on success (or dry-run)."""
        if self.cfg.dry_run:
            self.metrics.inc("dry_run")
            log.info("DRY-RUN (no TELEGRAM_BOT_TOKEN/CHAT_ID):\n%s", text)
            return True

        url = f"{self.cfg.api_base}/bot{self.cfg.token}/sendMessage"
        body = json.dumps({"chat_id": self.cfg.chat_id, "text": text,
                           "parse_mode": "HTML", "disable_web_page_preview": True}).encode()
        for attempt in range(self.cfg.max_attempts):
            res = self.transport(url, body)
            if 200 <= res.status < 300:
                self.metrics.inc("sent")
                return True
            permanent = 400 <= res.status < 500 and res.status != 429
            if permanent:
                # Token never logged: only status and Telegram's description.
                log.error("permanent failure HTTP %d: %s", res.status, res.error)
                break
            if attempt + 1 >= self.cfg.max_attempts:
                log.error("giving up after %d attempts: HTTP %d %s",
                          attempt + 1, res.status, res.error)
                break
            delay = backoff_delay(attempt, self.cfg.backoff_base, self.cfg.backoff_cap)
            if res.status == 429:
                self.metrics.inc("rate_limited_429")
                delay = max(delay, res.retry_after)
            self.metrics.inc("retries")
            log.warning("send failed (HTTP %d %s), retry %d in %.2fs",
                        res.status, res.error, attempt + 1, delay)
            self.sleep(delay)
        self.metrics.inc("failed")
        return False

    def run_worker(self) -> None:
        while not (self.stop.is_set() and self.queue.empty()):
            try:
                text = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.bucket.acquire()
                self.send(text)
            except Exception:  # never let one bad message kill the worker
                self.metrics.inc("failed")
                log.exception("unexpected error delivering message")
            finally:
                self.queue.task_done()

    def start(self) -> None:
        self.worker = threading.Thread(target=self.run_worker, name="sender", daemon=True)
        self.worker.start()

    def shutdown(self, drain_timeout: float = 10.0) -> None:
        self.stop.set()
        if self.worker:
            self.worker.join(drain_timeout)


# --------------------------------------------------------------------------- HTTP
def make_handler(d: Dispatcher):
    class Handler(BaseHTTPRequestHandler):
        server_version = "netobs-dispatcher"
        timeout = 10  # per-socket read timeout: a stalled client cannot pin a thread

        def log_message(self, fmt, *args):  # route through logging, quieter
            log.debug("%s %s", self.address_string(), fmt % args)

        def _reply(self, code: int, body: str, ctype: str = "application/json") -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/healthz":
                ok = d.worker is not None and d.worker.is_alive()
                self._reply(200 if ok else 503, json.dumps({"ok": ok, "dry_run": d.cfg.dry_run}))
            elif self.path == "/metrics":
                self._reply(200, d.metrics.render(d.queue.qsize()), "text/plain; version=0.0.4")
            else:
                self._reply(404, '{"error":"not found"}')

        def do_POST(self):
            if self.path != "/alert":
                self._reply(404, '{"error":"not found"}')
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                d.metrics.inc("rejected")
                self._reply(411, '{"error":"content-length required"}')
                return
            if length <= 0 or length > MAX_BODY_BYTES:
                d.metrics.inc("rejected")
                self.close_connection = True
                # Drain a bounded amount so the client reads the 413 instead of a TCP
                # reset (closing with unread data sends RST). Beyond the cap, just close.
                if length <= DRAIN_CAP_BYTES:
                    try:
                        left = length
                        while left > 0:
                            chunk = self.rfile.read(min(65536, left))
                            if not chunk:
                                break
                            left -= len(chunk)
                    except OSError:
                        return
                self._reply(413, '{"error":"body size out of range"}')
                return
            try:
                payload = validate_payload(json.loads(self.rfile.read(length)))
            except (ValueError, PayloadError) as e:
                d.metrics.inc("rejected")
                self._reply(400, json.dumps({"error": str(e)[:200]}))
                return
            d.metrics.inc("received")
            # 200 even when shedding: a 5xx makes Alertmanager retry and amplify the flood.
            queued = d.enqueue(payload)
            self._reply(200, json.dumps({"queued": queued}))

    return Handler


def serve(cfg: Config, dispatcher: Dispatcher | None = None) -> ThreadingHTTPServer:
    d = dispatcher or Dispatcher(cfg)
    d.start()
    srv = ThreadingHTTPServer((cfg.listen, cfg.port), make_handler(d))
    srv.dispatcher = d  # type: ignore[attr-defined]
    return srv


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = Config.from_env()
    srv = serve(cfg)
    log.info("listening on %s:%d (dry_run=%s, rate=%.0f/min burst=%.0f, attempts=%d)",
             cfg.listen, cfg.port, cfg.dry_run, cfg.rate_per_min, cfg.burst, cfg.max_attempts)

    def _term(*_):
        threading.Thread(target=srv.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        srv.dispatcher.shutdown()  # type: ignore[attr-defined]
        log.info("stopped")


if __name__ == "__main__":
    main()
