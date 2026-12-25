#!/usr/bin/env python3
"""agents.py over real HTTP, with a made-up feed."""
import http.client, json, sys, threading, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agents


class Pages(unittest.TestCase):
    def setUp(self):
        self.calls = 0
        self.fail = False

        def snapshot():
            self.calls += 1
            if self.fail:
                raise ValueError("bad record")
            return {"n": self.calls}
        self.hub = agents.Hub(snapshot, tick=0.02)
        self.server = agents.Server(0, self.hub)
        threading.Thread(target=self.hub.run, daemon=True).start()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path, host=None, **headers):
        port = self.server.server_port
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(c.close)
        c.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}", **headers})
        return c.getresponse()

    def event(self, r):
        while True:
            line = r.readline()
            self.assertTrue(line, "the feed ended")
            if line.startswith(b"data: "):
                return json.loads(line[6:])

    def test_page(self):
        r = self.get("/")
        self.assertEqual(r.status, 200)
        self.assertIn(b"<title>Agents</title>", r.read())
        self.assertEqual(self.get("/", host=f"localhost:{self.server.server_port}").status, 200)

    def test_nothing_else_is_served(self):
        for p in ("/agents.py", "/../agents.py", "/.git/config"):
            self.assertEqual(self.get(p).status, 404)

    def test_other_hosts_and_sites_are_refused(self):
        for p in ("/", "/feed"):
            self.assertEqual(self.get(p, host="evil.example").status, 403)
            self.assertEqual(self.get(p, **{"Sec-Fetch-Site": "cross-site"}).status, 403)
        self.assertEqual(self.calls, 0)

    def test_a_followed_link_opens_the_page_only(self):
        link = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        self.assertEqual(self.get("/", **link).status, 200)
        self.assertEqual(self.get("/feed", **link).status, 403)
        self.assertEqual(self.get("/", **{**link, "Sec-Fetch-Dest": "iframe"}).status, 403)
        self.assertEqual(self.get("/", host="evil.example", **link).status, 403)

    def test_only_this_pc(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_feed_streams_and_survives_an_error(self):
        r = self.get("/feed")
        a, b = self.event(r), self.event(r)
        self.assertGreater(b["n"], a["n"])
        self.assertIn("at", b)
        self.fail = True
        while "error" not in (e := self.event(r)):
            pass
        self.assertEqual(e["error"], "ValueError: bad record")
        self.fail = False
        while "error" in self.event(r):
            pass

    def test_no_page_no_work(self):
        time.sleep(0.1)
        self.assertEqual(self.calls, 0)


if __name__ == "__main__":
    unittest.main()
