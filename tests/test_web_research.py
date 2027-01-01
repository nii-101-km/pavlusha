import json
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from pavlusha_web.__main__ import Launcher, make_handler
from pavlusha_web.research_store import ResearchStore


class ResearchAccess(unittest.TestCase):
    def test_explicit_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Launcher(tmp)
            handler = make_handler(app, "test")
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = threading.Thread(target=server.serve_forever, args=(0.02,))
                thread.start()
                try:
                    self.check_routes(server, app, Path(tmp))
                finally:
                    server.shutdown()
                    thread.join()

    def check_routes(self, server, app, root):
        def request(token="test", page=False, op="list", **headers):
            with closing(HTTPConnection(*server.server_address, timeout=3)) as client:
                if page:
                    client.request("GET", "/")
                else:
                    headers["X-Pavlusha-Token"] = token
                    client.request("POST", "/api/research", json.dumps({"op": op}), headers)
                result = client.getresponse()
                self.assertEqual(result.getheader("Cache-Control"), "no-store")
                return result.status, result.read()

        self.assertNotIn(b"open-research", request(page=True)[1])
        self.assertEqual(request()[0], 403)
        with ResearchStore(root / "research") as app.research:
            for folder in (root, root / "research", root / "research" / "nested"):
                with self.assertRaisesRegex(ValueError, "research journal"):
                    app.validate(dict(workdir=str(folder), config=str(root / "config"), task="Test"))
            self.assertIn(b'id="open-research"', request(page=True)[1])
            self.assertEqual(request(op="review_start")[0], 403)
            self.assertEqual(request(token="")[0], 403)
            self.assertEqual(request(Origin="https://invalid.example")[0], 403)
            self.assertEqual(request(Host="invalid.example")[0], 403)
            status, body = request()
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"projects": []})
