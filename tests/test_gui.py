"""The window's server: who may talk to it, what it will run, and a full job through it."""
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from salvage import gui  # noqa: E402


class TestGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = gui.App()
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler)
        gui.Handler.app, gui.Handler.port = cls.app, cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{gui.Handler.port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="salvage-gui-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def call(self, path, body=None, key=None, host=None):
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"X-Salvage-Key": self.app.token if key is None else key})
        if host:
            req.add_header("Host", host)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read()) if "json" in r.headers["Content-Type"] else r.read()
        except urllib.error.HTTPError as e:
            return e.code, None

    def wait(self):
        for _ in range(600):
            st, j = self.call("/api/job")
            if not j["running"]:
                return j
            time.sleep(0.2)
        self.fail("job did not finish")

    def test_strangers_are_refused(self):
        self.assertEqual(self.call("/api/devices", key="guess")[0], 403)
        self.assertEqual(self.call("/api/devices", key="")[0], 403)
        self.assertEqual(self.call("/api/devices", host="attacker.example:80")[0], 403)
        self.assertEqual(self.call("/?k=" + self.app.token)[0], 200)

    def test_only_known_actions_and_sources(self):
        for body in ({"action": "rescue", "source": "E: && del", "folder": self.dir},
                     {"action": "format", "source": "disk1", "folder": self.dir},
                     {"action": "rescue", "source": "disk1", "folder": "relative"}):
            self.assertEqual(self.call("/api/start", body)[0], 400, body)

    def test_only_this_sessions_folders(self):
        for path in ("/api/map?folder=", "/api/report?folder="):
            self.assertEqual(self.call(path + urllib.parse.quote("C:\\Windows"))[0], 400)
        self.assertEqual(self.call("/api/open", {"folder": "C:\\Windows"})[0], 400)

    def test_devices_include_practice_devices(self):
        st, d = self.call("/api/devices")
        self.assertEqual(st, 200)
        self.assertIn("sim:camera-card", [s["source"] for s in d["sims"]])

    def test_a_rescue_then_files_through_the_window(self):
        folder = os.path.join(self.dir, "card")
        self.assertEqual(self.call("/api/start", {"action": "rescue", "source": "sim:camera-card",
                                                  "folder": folder})[0], 200)
        j = self.wait()
        self.assertEqual(j["code"], 0, "\n".join(j["lines"][-20:]))
        st, m = self.call("/api/map?folder=" + urllib.parse.quote(folder))
        self.assertEqual(m["kind"], "disk")
        self.assertTrue(any(b > 0 for g, b in m["bins"]), "the map should show the bad spots")
        self.assertEqual(self.call("/api/start", {"action": "files", "folder": folder})[0], 200)
        j = self.wait()
        self.assertEqual(j["code"], 0)
        st, r = self.call("/api/report?folder=" + urllib.parse.quote(folder))
        self.assertIn("IMG_0005.JPG  (512 of", r["text"])
        self.assertIn("7 deleted files found", r["text"])

    def test_stop_is_a_clean_stop(self):
        folder = os.path.join(self.dir, "stop")
        self.call("/api/start", {"action": "phone", "source": "sim:phone", "folder": folder})
        self.call("/api/stop", {})
        j = self.wait()
        self.assertIn(j["code"], (0, 130), "\n".join(j["lines"][-10:]))


if __name__ == "__main__":
    unittest.main()
