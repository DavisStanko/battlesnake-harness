import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ab_test


class _Handler(BaseHTTPRequestHandler):
    captured = []
    status = 200

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(n)
        _Handler.captured.append(dict(self.headers))
        if _Handler.status != 200:
            self.send_response(_Handler.status)
            self.end_headers()
            return
        body = json.dumps({"move": "up"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class TestOpponents(unittest.TestCase):
    def _tmp(self, payload):
        f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(payload, f)
        f.close()
        return f.name

    def test_missing_file_fails_loudly(self):
        with self.assertRaises(SystemExit):
            ab_test.load_opponents("/nonexistent/opponents.json")

    def test_under_two_fails_loudly(self):
        good = [{"slug": "a", "url": "http://a"}, {"slug": "b", "url": "http://b"}]
        bad_payloads = [
            {"constrictor": [{"slug": "a", "url": "http://a"}], "royale": good, "standard": good},
            {"constrictor": good, "royale": good},  # missing standard
            {"constrictor": good, "royale": good,
             "standard": [{"slug": "a", "url": "http://a"}, {"slug": "a", "url": "http://a2"}]},
        ]
        for payload in bad_payloads:
            path = self._tmp(payload)
            try:
                with self.assertRaises(SystemExit):
                    ab_test.load_opponents(path)
            finally:
                os.unlink(path)

    def test_valid_and_shared_across_modes(self):
        payload = {m: [{"slug": "a", "url": "http://a", "author": "A"},
                       {"slug": "b", "url": "http://b", "author": "B"}] for m in ab_test.MODES}
        path = self._tmp(payload)
        try:
            d = ab_test.load_opponents(path)
            self.assertEqual([o.slug for o in d["standard"]], ["a", "b"])
            self.assertIs(d["standard"][0], d["royale"][0])
        finally:
            os.unlink(path)

    def test_request_has_browser_user_agent(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            opp = ab_test.Opponent("x", "X", f"http://127.0.0.1:{port}", "X")
            _Handler.captured.clear()
            _Handler.status = 200
            mv, dt, err = ab_test.request_move(opp, {"turn": 0})
            self.assertEqual(mv, "up")
            self.assertFalse(err)
            self.assertTrue(any("Mozilla" in h.get("User-Agent", "") for h in _Handler.captured))
            _Handler.status = 500
            mv2, _, err2 = ab_test.request_move(opp, {"turn": 0})
            self.assertIsNone(mv2)
            self.assertTrue(err2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_rate_limiter_caps_at_5_per_second(self):
        opp = ab_test.Opponent("x", "X", "http://127.0.0.1:9", "X")
        t0 = time.perf_counter()
        opp.rate_acquire()
        opp.rate_acquire()
        self.assertGreaterEqual(time.perf_counter() - t0, 0.15)


if __name__ == "__main__":
    unittest.main()
