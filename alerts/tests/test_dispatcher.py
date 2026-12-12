import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import dispatcher as D  # noqa: E402


def payload(n=1, status="firing", summary="loss 30%", **labels):
    labels = {"alertname": "PacketLossCritical", "severity": "critical", "url": "1.1.1.1", **labels}
    return {
        "status": status,
        "commonLabels": {"alertname": labels["alertname"], "severity": labels["severity"]},
        "alerts": [{"status": status, "labels": dict(labels, i=str(i)),
                    "annotations": {"summary": summary}, "startsAt": "2026-12-08T10:00:00Z"}
                   for i in range(n)],
    }


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(round(s, 6))
        self.t += s


class ScriptedTransport:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def __call__(self, url, body):
        self.calls.append((url, json.loads(body)))
        return self.results.pop(0)


CFG = D.Config(token="T0KEN", chat_id="42", api_base="http://tg", rate_per_min=60, burst=2,
               max_attempts=5, backoff_base=1, backoff_cap=10)


class Backoff(unittest.TestCase):
    def test_schedule_is_deterministic_and_capped(self):
        self.assertEqual([D.backoff_delay(i, 1, 10) for i in range(6)], [1, 2, 4, 8, 10, 10])
        self.assertEqual([D.backoff_delay(i, 0.5, 60) for i in range(3)], [0.5, 1, 2])


class Bucket(unittest.TestCase):
    def test_burst_then_paced(self):
        fc = FakeClock()
        b = D.TokenBucket(rate_per_sec=1.0, burst=2, clock=fc.clock, sleep=fc.sleep)
        for _ in range(5):
            b.acquire()
        # 2 free from burst, then one token per second.
        self.assertEqual(fc.sleeps, [1.0, 1.0, 1.0])
        self.assertAlmostEqual(fc.t, 3.0)

    def test_refill_caps_at_burst(self):
        fc = FakeClock()
        b = D.TokenBucket(1.0, 2, clock=fc.clock, sleep=fc.sleep)
        b.acquire(); b.acquire()
        fc.t += 100          # long idle must not bank 100 tokens
        for _ in range(3):
            b.acquire()
        self.assertEqual(fc.sleeps, [1.0])


class Render(unittest.TestCase):
    def test_escapes_html_in_labels_and_annotations(self):
        p = payload(summary="<script>x</script> & co", url="<b>evil</b>")
        text = D.render_message(p)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;x&lt;/script&gt; &amp; co", text)
        self.assertIn("url=&lt;b&gt;evil&lt;/b&gt;", text)
        self.assertTrue(text.startswith("\U0001F534 <b>PacketLossCritical</b> [CRITICAL]"))

    def test_resolved_icon(self):
        self.assertTrue(D.render_message(payload(status="resolved")).startswith(D.RESOLVED_ICON))

    def test_truncates_under_telegram_limit_on_line_boundary(self):
        text = D.render_message(payload(n=400, summary="x" * 50))
        self.assertLessEqual(len(text), D.TELEGRAM_MAX_CHARS)
        self.assertTrue(text.endswith("(truncated)"))
        self.assertEqual(text.count("<code>"), text.count("</code>"))

    def test_validation(self):
        for bad in ([], {}, {"alerts": []}, {"alerts": ["x"]}, {"alerts": [{"labels": []}]}):
            with self.assertRaises(D.PayloadError):
                D.validate_payload(bad)


class Send(unittest.TestCase):
    def make(self, results, cfg=CFG):
        fc = FakeClock()
        t = ScriptedTransport(results)
        return D.Dispatcher(cfg, transport=t, sleep=fc.sleep, clock=fc.clock), t, fc

    def test_retries_5xx_with_backoff_then_succeeds(self):
        d, t, fc = self.make([D.SendResult(502), D.SendResult(0, error="timeout"), D.SendResult(200)])
        self.assertTrue(d.send("hi"))
        self.assertEqual(fc.sleeps, [1, 2])
        self.assertEqual((d.metrics.sent, d.metrics.retries, d.metrics.failed), (1, 2, 0))
        url, body = t.calls[0]
        self.assertEqual(url, "http://tg/botT0KEN/sendMessage")
        self.assertEqual(body["chat_id"], "42")
        self.assertEqual(body["parse_mode"], "HTML")

    def test_429_honours_retry_after_when_larger(self):
        d, _, fc = self.make([D.SendResult(429, retry_after=7), D.SendResult(429, retry_after=0.1),
                              D.SendResult(200)])
        self.assertTrue(d.send("hi"))
        self.assertEqual(fc.sleeps, [7, 2])     # max(1,7), max(2,0.1)
        self.assertEqual(d.metrics.rate_limited_429, 2)

    def test_permanent_4xx_not_retried(self):
        d, t, fc = self.make([D.SendResult(401, error="Unauthorized")])
        self.assertFalse(d.send("hi"))
        self.assertEqual(len(t.calls), 1)
        self.assertEqual(fc.sleeps, [])
        self.assertEqual(d.metrics.failed, 1)

    def test_gives_up_after_max_attempts(self):
        d, t, fc = self.make([D.SendResult(500)] * 5)
        self.assertFalse(d.send("hi"))
        self.assertEqual(len(t.calls), 5)
        self.assertEqual(fc.sleeps, [1, 2, 4, 8])   # no sleep after the final attempt

    def test_dry_run_without_credentials(self):
        d, t, _ = self.make([], cfg=D.Config())
        self.assertTrue(d.send("hi"))
        self.assertEqual((len(t.calls), d.metrics.dry_run), (0, 1))

    def test_queue_sheds_when_full(self):
        cfg = D.Config(token="t", chat_id="c", queue_max=2)
        d, _, _ = self.make([], cfg=cfg)        # worker not started
        self.assertEqual([d.enqueue(payload()) for _ in range(3)], [True, True, False])
        self.assertEqual(d.metrics.dropped, 1)


class HttpEndToEnd(unittest.TestCase):
    """Real HTTP server + real urllib transport against a fake Telegram API."""

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.received = []
        self.fail_first = [True]
        outer = self

        class FakeTelegram(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if outer.fail_first[0]:
                    outer.fail_first[0] = False
                    data = json.dumps({"ok": False, "description": "Too Many Requests",
                                       "parameters": {"retry_after": 0.05}}).encode()
                    self.send_response(429)
                else:
                    outer.received.append((self.path, body))
                    data = b'{"ok":true}'
                    self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.tg = ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
        threading.Thread(target=self.tg.serve_forever, daemon=True).start()
        cfg = D.Config(token="abc", chat_id="-100", api_base=f"http://127.0.0.1:{self.tg.server_port}",
                       backoff_base=0.01, listen="127.0.0.1", port=0)
        self.srv = D.serve(cfg)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self.srv.dispatcher.shutdown(1)
        self.tg.shutdown(); self.tg.server_close()

    def post(self, raw):
        req = urllib.request.Request(self.base + "/alert", data=raw, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_alert_delivered_after_429(self):
        self.assertEqual(self.post(json.dumps(payload()).encode()), (200, {"queued": True}))
        deadline = time.time() + 5
        while not self.received and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.received), 1)
        path, body = self.received[0]
        self.assertEqual(path, "/botabc/sendMessage")
        self.assertIn("PacketLossCritical", body["text"])
        with urllib.request.urlopen(self.base + "/metrics") as r:
            m = r.read().decode()
        self.assertIn("dispatcher_messages_sent_total 1", m)
        self.assertIn("dispatcher_telegram_429_total 1", m)

    def test_rejects_bad_input(self):
        self.assertEqual(self.post(b"not json")[0], 400)
        self.assertEqual(self.post(b'{"alerts": []}')[0], 400)
        with urllib.request.urlopen(self.base + "/healthz") as r:
            self.assertEqual(json.loads(r.read())["ok"], True)

    def test_rejects_oversize(self):
        # Repeat: the 413 must arrive every time, not a TCP reset (was flaky on Windows).
        for _ in range(5):
            self.assertEqual(self.post(b" " * (D.MAX_BODY_BYTES + 1))[0], 413)

    def test_stalled_client_is_dropped(self):
        import socket
        self.srv.RequestHandlerClass.timeout = 0.5  # class is per-server, safe to tune
        with socket.create_connection(("127.0.0.1", self.srv.server_port), timeout=5) as s:
            s.sendall(b"POST /alert HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\n{")
            t0 = time.time()
            try:
                while s.recv(4096):
                    pass
            except ConnectionError:
                pass
            self.assertLess(time.time() - t0, 3, "server kept a stalled connection open")


if __name__ == "__main__":
    unittest.main()
