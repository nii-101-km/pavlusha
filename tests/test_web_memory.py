import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from pavlusha.services.memory_store import MemoryStore
from pavlusha_web.__main__ import Launcher, make_handler
from pavlusha_web.memory_view import MemoryView


class WebMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "notes #1"
        with closing(MemoryStore(self.root)) as store:
            with patch("pavlusha.services.memory_store.uuid4", return_value=uuid4()):
                self.note = store.scope("project-a").create("Visible", "First")
                store.scope("project-b").create("Private", "Second")
                store.scope("global").create("Shared", "Third")
        self.store = MemoryStore(self.root, read_only=True)
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("project-a")
        self.view = MemoryView({"individual": self.scope})

    def test_project_alias_and_identical_ids(self):
        request = dict(op="read", id=self.note["id"], scope="individual", version=1, offset=0)
        self.assertEqual(self.view.query(request)["content"], "First")
        for name in ("global", "project-b", "project-a"):
            with self.assertRaises(ValueError):
                self.view.query(dict(request, scope=name))
        with self.assertRaises(ValueError):
            MemoryView({"global": self.scope})
        with self.assertRaises(ValueError):
            MemoryView({"individual": self.store.scope(" Global ")})

    def test_no_creation_or_updates(self):
        missing = self.root / "missing"
        with self.assertRaises(ValueError):
            MemoryStore(missing, read_only=True)
        self.assertFalse(missing.exists())
        with self.assertRaises(sqlite3.OperationalError):
            self.scope.create("Forbidden")

    def test_local_http(self):
        app = Launcher(self.root.parent)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app, "test"))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def post(data, token="test", **headers):
            with closing(HTTPConnection(*server.server_address, timeout=3)) as client:
                headers["X-Pavlusha-Token"] = token
                client.request("POST", "/api/memory", json.dumps(data), headers)
                result = client.getresponse()
                self.assertEqual(result.getheader("Cache-Control"), "no-store")
                return result.status, json.loads(result.read())

        req = dict(op="scopes")
        self.assertEqual(post(req)[0], 403)
        app.memory_view = self.view
        self.assertEqual(post(req, token="")[0], 403)
        self.assertEqual(post(req, Origin="https://invalid.example")[0], 403)
        self.assertEqual(post(req, Host="invalid.example")[0], 403)
        self.assertEqual(post(req), (200, {"scopes": ["individual"]}))
        query = dict(op="list", scope="individual", area="all", query="", offset=0, parent_id=None)
        self.assertEqual(post(query)[1]["items"][0]["title"], "Visible")
        self.assertEqual(post(dict(query, scope="global"))[0], 400)
        self.assertEqual(post(dict(query, path="private"))[0], 400)

        from concurrent.futures import ThreadPoolExecutor
        update = dict(op="update", id=self.note["id"], scope="individual",
                      expected=1, title="New", content="Updated")
        self.assertEqual(post(update)[0], 400)
        with closing(MemoryStore(self.root, existing_only=True)) as writer:
            app.memory_view = MemoryView({"individual": writer.scope("project-a")}, allow_edit=True)
            self.assertEqual(post(update, token="")[0], 403)
            self.assertEqual(post(update, Origin="https://invalid.example")[0], 403)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(post, [update, dict(update, content="Other")]))
            self.assertEqual(sorted(code for code, _ in results), [200, 409])
            self.assertEqual(self.scope.read(self.note["id"])["version"], 2)
            self.assertEqual(writer.scope("global").read(self.note["id"])["content"], "Third")
            self.assertEqual(writer.scope("project-b").read(self.note["id"])["content"], "Second")

    def test_reserved_scope_and_existing_database(self):
        for alias in ("meta", " META ", "global"):
            with self.assertRaises(ValueError):
                MemoryView({"individual": self.store.scope(alias)}, allow_edit=True)
        missing = self.root / "missing"
        with self.assertRaises(ValueError):
            MemoryStore(missing, existing_only=True)
        self.assertFalse(missing.exists())
