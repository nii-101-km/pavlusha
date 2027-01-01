import hashlib, json, os, stat, tempfile, threading, unittest
from pathlib import Path
from pavlusha_web.research_store import ResearchStore

A = "folio,side\n1,r\n2,v\n1,r\n10,r\n"
B = "folio,side\n1,r\n2,r\n2,v\n3,v\n"


def req(n):
    return f"{n:032x}"


class ResearchStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "store"
        self.dir.mkdir(mode=0o700)
        self.store = ResearchStore(self.dir)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def create(self, title="T", q="Q?"):
        return self.store.query({"op": "create", "title": title, "question": q})

    def imp(self, pid, label, csv):
        return self.store.query({"op": "import", "project": pid, "label": label, "csv": csv})

    def test_create_list_and_json(self):
        p = self.create()
        json.dumps(p)
        self.assertEqual(self.store.query({"op": "list"}), {"projects": [p]})
        with self.assertRaises(ValueError):
            self.store.query({"op": "list", "extra": 1})
        with self.assertRaises(ValueError):
            self.store.query({"op": "nope"})
        with self.assertRaises(ValueError):
            self.store.query({"op": "create", "title": "", "question": "x"})
        with self.assertRaises(ValueError):
            self.store.query("nope")

    def test_import_versions_and_identical_repeat(self):
        p = self.create()
        a1 = self.imp(p["id"], "scan", A)
        self.assertEqual(a1["version"], 1)
        self.assertEqual(a1["sha256"], hashlib.sha256(A.encode()).hexdigest())
        self.assertEqual(self.imp(p["id"], "scan", A), a1)  # identical repeat
        a2 = self.imp(p["id"], "scan", B)
        self.assertEqual((a2["version"], a2["id"] != a1["id"]), (2, True))
        other = self.imp(p["id"], "other", A)
        self.assertEqual(other["version"], 1)
        proj = self.store.query({"op": "project", "project": p["id"]})
        self.assertEqual([s["id"] for s in proj["sources"]], [other["id"], a2["id"], a1["id"]])

    def test_compare_duplicates_order_and_run(self):
        p = self.create()
        a = self.imp(p["id"], "a", A)
        b = self.imp(p["id"], "b", B)
        r = self.store.query(
            {"op": "compare", "project": p["id"], "a": a["id"], "b": b["id"], "request_id": req(1)}
        )
        json.dumps(r)
        self.assertEqual(
            r["rows"],
            [
                {"key": "1r", "a": [2, 4], "b": [2]},
                {"key": "2r", "a": [], "b": [3]},
                {"key": "2v", "a": [3], "b": [4]},
                {"key": "3v", "a": [], "b": [5]},
                {"key": "10r", "a": [5], "b": []},
            ],
        )
        self.assertEqual(self.store.query({"op": "run", "project": p["id"], "run": r["id"]}), r)
        # idempotent repeat, changed args rejected
        self.assertEqual(
            self.store.query(
                {"op": "compare", "project": p["id"], "a": a["id"], "b": b["id"], "request_id": req(1)}
            ),
            r,
        )
        with self.assertRaises(ValueError):
            self.store.query(
                {"op": "compare", "project": p["id"], "a": b["id"], "b": a["id"], "request_id": req(1)}
            )
        with self.assertRaises(ValueError):
            self.store.query(
                {"op": "compare", "project": p["id"], "a": a["id"], "b": b["id"], "request_id": "XYZ"}
            )

    def test_old_version_still_comparable(self):
        p = self.create()
        a1 = self.imp(p["id"], "s", A)
        self.imp(p["id"], "s", B)
        b = self.imp(p["id"], "t", B)
        r = self.store.query(
            {"op": "compare", "project": p["id"], "a": a1["id"], "b": b["id"], "request_id": req(2)}
        )
        self.assertEqual(r["rows"][0], {"key": "1r", "a": [2, 4], "b": [2]})

    def test_isolation_cross_project(self):
        p1, p2 = self.create("1", "q"), self.create("2", "q")
        a = self.imp(p1["id"], "a", A)
        b = self.imp(p2["id"], "b", B)
        with self.assertRaises(ValueError):
            self.store.query(
                {"op": "compare", "project": p1["id"], "a": a["id"], "b": b["id"], "request_id": req(3)}
            )
        with self.assertRaises(ValueError):
            self.store.query({"op": "run", "project": p2["id"], "run": "x"})
        # same request_id in another project is independent
        a2 = self.imp(p2["id"], "a", A)
        r = self.store.query(
            {"op": "compare", "project": p2["id"], "a": a2["id"], "b": b["id"], "request_id": req(3)}
        )
        self.assertEqual(r["a"], a2["id"])

    def test_invalid_csv_line_numbers(self):
        p = self.create()
        cases = [
            ("side,folio\n1,r\n", "line 1"),
            ("folio,side\n0,r\n", "line 2"),
            ("folio,side\n1,x\n", "line 2"),
            ("folio,side\n1,r,extra\n", "line 2"),
            ("folio,side\n-1,r\n", "line 2"),
            ("folio,side\n1,r\n2\n", "line 3"),
            ("", "line 1"),
            ("folio,side\n1.5,r\n", "line 2"),
        ]
        for csv, needle in cases:
            with self.subTest(csv=csv):
                with self.assertRaisesRegex(ValueError, needle):
                    self.imp(p["id"], "x", csv)
        with self.assertRaises(ValueError):
            self.imp(p["id"], "x", "folio,side\n" + "1,r\n" * 1001)
        with self.assertRaises(ValueError):
            self.imp(p["id"], "x", "folio,side\n" + "1,r\n" * 100 + "x" * 70000)

    def test_restart_persistence(self):
        p = self.create()
        a = self.imp(p["id"], "a", A)
        b = self.imp(p["id"], "b", B)
        r = self.store.query(
            {"op": "compare", "project": p["id"], "a": a["id"], "b": b["id"], "request_id": req(4)}
        )
        self.store.close()
        self.store = ResearchStore(self.dir)
        self.assertEqual(self.store.query({"op": "list"}), {"projects": [p]})
        self.assertEqual(self.store.query({"op": "run", "project": p["id"], "run": r["id"]}), r)
        self.assertEqual(
            self.store.query(
                {"op": "compare", "project": p["id"], "a": a["id"], "b": b["id"], "request_id": req(4)}
            ),
            r,
        )
        self.assertEqual(self.imp(p["id"], "a", A), a)

    def test_permissions_and_symlinks(self):
        os.chmod(self.dir, 0o755)
        with self.assertRaises(ValueError):
            ResearchStore(self.dir)
        os.chmod(self.dir, 0o700)
        link = Path(self.tmp.name) / "link"
        link.symlink_to(self.dir, target_is_directory=True)
        with self.assertRaises(ValueError):
            ResearchStore(link)
        db = self.dir / "research.db"
        self.assertEqual(stat.S_IMODE(os.lstat(db).st_mode), 0o600)
        os.chmod(db, 0o644)
        self.store.close()
        with self.assertRaises(ValueError):
            ResearchStore(self.dir)

    def test_thread_safety(self):
        p = self.create()
        a = self.imp(p["id"], "a", A)
        b = self.imp(p["id"], "b", B)
        results = []

        def work(i):
            results.append(
                self.store.query(
                    {
                        "op": "compare",
                        "project": p["id"],
                        "a": a["id"],
                        "b": b["id"],
                        "request_id": req(100 + i),
                    }
                )
            )

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len({r["id"] for r in results}), 8)
        self.assertEqual(len(self.store.query({"op": "project", "project": p["id"]})["runs"]), 8)

    def test_closed(self):
        self.store.close()
        self.store.close()
        with self.assertRaises(ValueError):
            self.store.query({"op": "list"})


class ResearchBoundaries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        store = ResearchStore(self.root)
        self.addCleanup(store.close)
        self.query = store.query
        self.pid = self.query(dict(op="create", title="A", question="Q"))["id"]

    def test_isolation(self):
        q = self.query
        other = q(dict(op="create", title="B", question="Q"))["id"]
        a, b = [q(dict(op="import", project=self.pid, label=name, csv=A))["id"] for name in ("a", "b")]
        args = dict(op="compare", project=self.pid, a=a, b=b, request_id=req(1))
        run = q(args)
        self.assertEqual(q(dict(op="source", project=self.pid, source=a)), {"csv": A})
        for bad in (
            dict(args, project=other),
            dict(op="run", project=other, run=run["id"]),
            dict(op="source", project=other, source=b),
            dict(args, a=b, request_id=req(2)),
        ):
            with self.assertRaises(ValueError):
                q(bad)
        self.assertEqual(q(dict(op="project", project=other)), {"sources": [], "runs": []})

    def test_bad_line_and_encoding(self):
        for row in ('"unterminated', "1,\0", "1,v,bad"):
            with self.assertRaisesRegex(ValueError, "line 3"):
                self.query(
                    dict(op="import", project=self.pid, label="A", csv="folio,side\r\n1,r\r\n" + row)
                )
        with self.assertRaises(ValueError):
            self.query(dict(op="create", title="\ud800", question="Q"))
        self.assertFalse(self.query(dict(op="project", project=self.pid))["sources"])

    def test_symlink_parent(self):
        link = self.root / "alias"
        link.symlink_to(self.root)
        with self.assertRaises(ValueError):
            ResearchStore(link / "other")
        self.assertFalse((self.root / "other").exists())

    def test_concurrent_retry(self):
        from concurrent.futures import ThreadPoolExecutor

        a, b = [
            self.query(dict(op="import", project=self.pid, label=name, csv=A))["id"]
            for name in ("A", "B")
        ]
        request = dict(op="compare", a=a, b=b, project=self.pid, request_id=req(5))
        with ResearchStore(self.root) as second, ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(query, request) for query in (self.query, second.query) * 4]
            self.assertEqual(len({job.result()["id"] for job in jobs}), 1)
        self.assertEqual(len(self.query(dict(op="project", project=self.pid))["runs"]), 1)


if __name__ == "__main__":
    unittest.main()
