import tempfile
import unittest
from pavlusha_web.research_store import ResearchStore


def rid(n):
    return f"{n:032x}"


CSV_A = "folio,side\n1,r\n2,v\n"
CSV_B = "folio,side\n1,r\n3,r\n"
CSV_C = "folio,side\n1,r\n9,v\n"


class HypothesesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ResearchStore(self.tmp.name)
        self.p = self.store.query({"op": "create", "title": "T", "question": "Q"})["id"]
        self.p2 = self.store.query({"op": "create", "title": "T2", "question": "Q2"})["id"]
        self.a = self.store.query({"op": "import", "project": self.p, "label": "A", "csv": CSV_A})["id"]
        self.b = self.store.query({"op": "import", "project": self.p, "label": "B", "csv": CSV_B})["id"]
        self.run = self.store.query(
            {"op": "compare", "project": self.p, "a": self.a, "b": self.b, "request_id": rid(1)}
        )["id"]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def propose(self, claim="Claim", n=10, project=None):
        return self.store.query(
            {"op": "propose", "project": project or self.p, "claim": claim, "request_id": rid(n)}
        )

    def record(self, hid, version, kind, text="note", run=None, key=None, n=20):
        return self.store.query(
            {
                "op": "record",
                "project": self.p,
                "id": hid,
                "version": version,
                "kind": kind,
                "text": text,
                "run": run,
                "key": key,
                "request_id": rid(n),
            }
        )

    def test_propose_list_get_newest_first(self):
        h1 = self.propose("First", 10)
        h2 = self.propose("Second", 11)
        self.assertEqual(h1["status"], "open")
        self.assertEqual(h1["version"], 1)
        self.assertEqual(
            [x["id"] for x in self.store.query({"op": "hypotheses", "project": self.p})["items"]],
            [h2["id"], h1["id"]],
        )
        d = self.store.query({"op": "hypothesis", "project": self.p, "id": h1["id"]})
        self.assertEqual(d["entries"], [])
        self.assertEqual(d["claim"], "First")

    def test_evidence_objection_and_transitions(self):
        h = self.propose()
        # support without linked entry fails
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "support", n=21)
        r = self.record(h["id"], 1, "evidence", "seen", run=self.run, key="1r", n=22)
        self.assertEqual(r["version"], 2)
        r = self.record(h["id"], 2, "objection", "but", run=self.run, key="2v", n=23)
        self.assertEqual(r["version"], 3)
        r = self.record(h["id"], 3, "support", "convincing", n=24)
        self.assertEqual(r["status"], "supported")
        # closed: evidence fails
        with self.assertRaises(ValueError):
            self.record(h["id"], 4, "evidence", "x", run=self.run, key="1r", n=25)
        r = self.record(h["id"], 4, "reopen", "reconsider", n=26)
        self.assertEqual((r["status"], r["version"]), ("open", 5))
        r = self.record(h["id"], 5, "reject", "no", n=27)
        self.assertEqual(r["status"], "rejected")
        d = self.store.query({"op": "hypothesis", "project": self.p, "id": h["id"]})
        self.assertEqual(
            [e["kind"] for e in d["entries"]], ["evidence", "objection", "support", "reopen", "reject"]
        )
        self.assertEqual([e["version"] for e in d["entries"]], [2, 3, 4, 5, 6])
        self.assertEqual(d["entries"][0]["run"], self.run)
        self.assertEqual(d["entries"][0]["key"], "1r")
        self.assertIsNone(d["entries"][2]["run"])

    def test_missing_foreign_run_and_hypothesis_bad_key(self):
        h = self.propose()
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "x", run="0" * 32, key="1r", n=30)
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "x", run=self.run, key="99r", n=31)
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "x", run=self.run, key="1R", n=32)
        with self.assertRaises(ValueError):
            self.record("0" * 32, 1, "evidence", "x", run=self.run, key="1r", n=33)
        with self.assertRaises(ValueError):
            self.store.query({"op": "hypothesis", "project": self.p, "id": "0" * 32})
        # foreign run: create run in p2
        a2 = self.store.query({"op": "import", "project": self.p2, "label": "A", "csv": CSV_A})["id"]
        b2 = self.store.query({"op": "import", "project": self.p2, "label": "B", "csv": CSV_B})["id"]
        run2 = self.store.query(
            {"op": "compare", "project": self.p2, "a": a2, "b": b2, "request_id": rid(2)}
        )["id"]
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "x", run=run2, key="1r", n=34)
        # foreign hypothesis
        with self.assertRaises(ValueError):
            self.store.query({"op": "hypothesis", "project": self.p2, "id": h["id"]})
        self.assertEqual(self.store.query({"op": "hypotheses", "project": self.p2})["items"], [])

    def test_stale_version_exact_message(self):
        h = self.propose()
        self.record(h["id"], 1, "evidence", "x", run=self.run, key="1r", n=40)
        with self.assertRaises(ValueError) as cm:
            self.record(h["id"], 1, "evidence", "y", run=self.run, key="1r", n=41)
        self.assertEqual(str(cm.exception), "Hypothesis changed. Reload before saving.")

    def test_duplicate_requests_shared_and_original_after_edits(self):
        h = self.propose("Dup", 50)
        self.assertEqual(self.propose("Dup", 50), h)
        with self.assertRaises(ValueError):
            self.propose("Other", 50)
        r = self.record(h["id"], 1, "evidence", "x", run=self.run, key="1r", n=51)
        self.record(h["id"], 2, "support", "ok", n=52)
        # identical retry returns original v2 response despite later edit
        self.assertEqual(self.record(h["id"], 1, "evidence", "x", run=self.run, key="1r", n=51), r)
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "different", run=self.run, key="1r", n=51)
        # cross-op reuse
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "x", run=self.run, key="1r", n=50)
        # same request_id in other project is independent
        self.assertNotEqual(self.propose("Dup", 50, project=self.p2)["id"], h["id"])

    def test_validation_strict(self):
        for bad in ["", "  ", "x" * 501, 123, None]:
            with self.assertRaises(ValueError):
                self.propose(bad, 60)
        with self.assertRaises(ValueError):
            self.store.query({"op": "propose", "project": self.p, "claim": "ok", "request_id": "ABC"})
        with self.assertRaises(ValueError):
            self.store.query(
                {"op": "propose", "project": self.p, "claim": "ok", "request_id": rid(61), "extra": 1}
            )
        h = self.propose(n=62)
        for v in [True, 0, -1, 1.0, "1"]:
            with self.assertRaises(ValueError):
                self.record(h["id"], v, "support", n=63)
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "support", "x", run=self.run, n=64)
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "x", run=None, key="1r", n=65)
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "bogus", "x", n=66)
        with self.assertRaises(ValueError):
            self.record(h["id"], 1, "evidence", "x" * 2001, run=self.run, key="1r", n=67)

    def test_preserved_history_after_new_source_versions(self):
        h = self.propose()
        self.record(h["id"], 1, "evidence", "x", run=self.run, key="1r", n=70)
        # new version of source A and a new run; old entry/run unchanged
        new = self.store.query({"op": "import", "project": self.p, "label": "A", "csv": CSV_C})
        another = self.store.query(
            dict(op="compare", project=self.p, a=new["id"], b=self.b, request_id=rid(71))
        )
        self.assertNotEqual(another["id"], self.run)
        d = self.store.query({"op": "hypothesis", "project": self.p, "id": h["id"]})
        self.assertEqual(d["entries"][0]["run"], self.run)
        self.assertEqual(d["entries"][0]["key"], "1r")
        self.assertEqual(
            self.store.query({"op": "run", "project": self.p, "run": self.run})["id"], self.run
        )

    def test_restart_persists(self):
        h = self.propose()
        self.record(h["id"], 1, "evidence", "x", run=self.run, key="1r", n=80)
        self.store.close()
        self.store = ResearchStore(self.tmp.name)
        d = self.store.query({"op": "hypothesis", "project": self.p, "id": h["id"]})
        self.assertEqual(d["version"], 2)
        self.assertEqual(len(d["entries"]), 1)
        self.assertEqual(
            self.store.query(
                {"op": "propose", "project": self.p, "claim": "Claim", "request_id": rid(10)}
            ),
            h,
        )

    def test_two_connections_compete_for_one_version(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        h = self.propose()
        barrier = Barrier(2)

        def save(store, n):
            barrier.wait(timeout=5)
            try:
                return store.query(
                    dict(
                        op="record",
                        project=self.p,
                        id=h["id"],
                        version=1,
                        kind="objection",
                        text="first line\nsecond line",
                        run=self.run,
                        key="2v",
                        request_id=rid(n),
                    )
                )["version"]
            except ValueError as exc:
                return str(exc)

        with ResearchStore(self.tmp.name) as other, ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(save, store, n) for n, store in enumerate((self.store, other), 100)]
            self.assertCountEqual(
                [j.result() for j in jobs], [2, "Hypothesis changed. Reload before saving."]
            )
        detail = self.store.query(dict(op="hypothesis", project=self.p, id=h["id"]))
        self.assertEqual(len(detail["entries"]), 1)
        self.assertEqual(detail["entries"][0]["text"], "first line\nsecond line")

    def test_foreign_update_cannot_reopen_or_append(self):
        foreign = self.propose(project=self.p2)
        with self.assertRaises(ValueError):
            self.record(foreign["id"], 1, "objection", run=self.run, key="2v")
        detail = self.store.query(dict(op="hypothesis", project=self.p2, id=foreign["id"]))
        self.assertEqual(detail["entries"], [])
        self.assertEqual(detail["version"], 1)


if __name__ == "__main__":
    unittest.main()
