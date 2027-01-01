import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from pavlusha_web.research_store import ResearchStore
from pavlusha_web.research_export import export_project

CSV_A = "folio,side\n1,r\n1,r\n2,v\n"
CSV_B = "folio,side\n1,r\n3,v\n"


def rid(n):
    return f"{n:032x}"


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "db"
        self.store = ResearchStore(self.dir)
        self.pid = self.store.query(
            {"op": "create", "title": "Alpha Project", "question": "What changed?"}
        )["id"]
        self.a = self.store.query(
            {"op": "import", "project": self.pid, "label": "Catalog A", "csv": CSV_A}
        )["id"]
        self.b = self.store.query(
            {"op": "import", "project": self.pid, "label": "Catalog B", "csv": CSV_B}
        )["id"]
        self.run = self.store.query(
            {"op": "compare", "project": self.pid, "a": self.a, "b": self.b, "request_id": rid(1)}
        )["id"]
        self.hid = self.store.query(
            {"op": "propose", "project": self.pid, "claim": "Folio 1 changed", "request_id": rid(2)}
        )["id"]
        self.store.query(
            {
                "op": "record",
                "project": self.pid,
                "id": self.hid,
                "version": 1,
                "kind": "evidence",
                "text": "Evidence text",
                "run": self.run,
                "key": "1r",
                "request_id": rid(3),
            }
        )
        self.store.query(
            {
                "op": "record",
                "project": self.pid,
                "id": self.hid,
                "version": 2,
                "kind": "objection",
                "text": "Objection text",
                "run": self.run,
                "key": "2v",
                "request_id": rid(4),
            }
        )
        self.store.query(
            {
                "op": "record",
                "project": self.pid,
                "id": self.hid,
                "version": 3,
                "kind": "support",
                "text": "Support text",
                "run": None,
                "key": None,
                "request_id": rid(5),
            }
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def export(self, fmt="json", pid=None):
        return self.store.query({"op": "export", "project": pid or self.pid, "format": fmt})

    def add_reviews(self):
        cur = self.store._conn.cursor()
        cur.execute(
            "CREATE TABLE IF NOT EXISTS research_reviews(request_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, hypothesis_id TEXT NOT NULL, version INTEGER NOT NULL, state TEXT NOT NULL, answer TEXT NOT NULL, seq INTEGER NOT NULL)"
        )
        cur.execute(
            "INSERT INTO research_reviews VALUES(?,?,?,?,?,?,?)",
            (rid(10), self.pid, self.hid, 2, "done", "Stale opinion.", 1),
        )
        cur.execute(
            "INSERT INTO research_reviews VALUES(?,?,?,?,?,?,?)",
            (rid(11), self.pid, self.hid, 4, "done", "Current opinion.", 2),
        )
        cur.execute(
            "INSERT INTO research_reviews VALUES(?,?,?,?,?,?,?)",
            (rid(12), self.pid, self.hid, 4, "failed", "SECRET FAILED TEXT", 3),
        )
        cur.execute(
            "INSERT INTO research_reviews VALUES(?,?,?,?,?,?,?)",
            (rid(13), self.pid, self.hid, 4, "queued", "SECRET QUEUED TEXT", 4),
        )

    def test_json_structure_versions_duplicates(self):
        self.add_reviews()
        out = self.export()
        self.assertTrue(out["content"].endswith("\n"))
        self.assertEqual(out["counts"], {"sources": 2, "runs": 1, "hypotheses": 1, "reviews": 2})
        d = json.loads(out["content"])
        self.assertEqual(d["schema_version"], 1)
        self.assertEqual(d["project"], {"title": "Alpha Project", "question": "What changed?"})
        self.assertEqual([s["id"] for s in d["sources"]], ["S1", "S2"])
        self.assertEqual(d["sources"][0]["sha256"], hashlib.sha256(CSV_A.encode()).hexdigest())
        self.assertEqual(d["runs"][0]["a"], "S1")
        self.assertEqual(d["runs"][0]["b"], "S2")
        self.assertEqual(d["runs"][0]["rows"][0], {"key": "1r", "a": [2, 3], "b": [2]})
        h = d["hypotheses"][0]
        self.assertEqual((h["id"], h["status"], h["version"]), ("H1", "supported", 4))
        self.assertEqual(
            [(e["version"], e["kind"]) for e in h["history"]],
            [(2, "evidence"), (3, "objection"), (4, "support")],
        )
        self.assertEqual(h["history"][0]["run"], "R1")
        self.assertEqual(h["history"][0]["key"], "1r")
        self.assertEqual(
            [(r["version"], r["stale"], r["opinion"]) for r in d["reviews"]],
            [(2, True, "Stale opinion."), (4, False, "Current opinion.")],
        )
        self.assertTrue(all(r["kind"] == "model_opinion" for r in d["reviews"]))
        self.assertNotIn("SECRET", out["content"])
        self.assertNotIn(self.a, out["content"])
        self.assertNotIn(self.run, out["content"])
        self.assertNotIn(CSV_A, out["content"])
        self.assertIn("original catalogs", out["content"])

    def test_markdown(self):
        self.add_reviews()
        out = self.export("markdown")
        self.assertTrue(out["content"].endswith("\n"))
        self.assertIn("# Research Journal Export", out["content"])
        self.assertIn("[S1](#source-s1)", out["content"])
        self.assertIn("model opinion", out["content"].lower())
        self.assertIn("Stale: yes", out["content"])
        self.assertNotIn("SECRET", out["content"])
        self.assertNotIn(self.hid, out["content"])

    def test_cross_project_isolation(self):
        pid2 = self.store.query({"op": "create", "title": "Beta Secret Project", "question": "Other?"})[
            "id"
        ]
        self.store.query({"op": "import", "project": pid2, "label": "Beta Only", "csv": CSV_A})
        out = self.export()
        self.assertNotIn("Beta", out["content"])
        self.assertEqual(out["counts"]["sources"], 2)
        out2 = self.export(pid=pid2)
        self.assertIn("Beta Only", out2["content"])
        self.assertNotIn("Alpha", out2["content"])

    def test_deterministic_after_restart(self):
        first = self.export("markdown")["content"]
        self.store.close()
        self.store = ResearchStore(self.dir, existing_only=True)
        self.assertEqual(self.export("markdown")["content"], first)
        self.assertEqual(self.export("json")["content"], self.export("json")["content"])

    def test_no_reviews_table(self):
        out = self.export()
        self.assertEqual(out["counts"]["reviews"], 0)
        self.assertEqual(json.loads(out["content"])["reviews"], [])

    def test_malicious_markdown_inert(self):
        evil = "# Evil Heading\n\n<script>alert(1)</script>\n![x](http://evil.example)\n```\n[link](http://evil.example)"
        seq = self.store._conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM hypotheses").fetchone()[0]
        self.store._conn.execute(
            "INSERT INTO hypotheses(id,project_id,claim,status,version,seq) VALUES(?,?,?,?,?,?)",
            (rid(21), self.pid, evil, "open", 1, seq),
        )
        out = self.export("markdown")
        self.assertIn(evil, out["content"])  # preserved verbatim, inside a fence
        in_fence = False
        fence = ""
        for line in out["content"].splitlines():
            if line.startswith("```"):
                if not in_fence:
                    fence = line
                    in_fence = True
                elif line == fence:
                    in_fence = False
                continue
            if not in_fence:
                self.assertNotEqual(line, "# Evil Heading")
                self.assertNotIn("<script>", line)
                self.assertNotIn("![x]", line)
        self.assertEqual(json.loads(self.export("json")["content"])["hypotheses"][1]["claim"], evil)

    def test_invalid_inputs(self):
        bad = [
            None,
            [],
            {"op": "export", "project": self.pid},
            {"op": "export", "project": self.pid, "format": "json", "extra": 1},
            {"op": "list", "project": self.pid, "format": "json"},
            {"op": "export", "project": self.pid.upper(), "format": "json"},
            {"op": "export", "project": "zz", "format": "json"},
            {"op": "export", "project": self.pid, "format": "xml"},
            {"op": "export", "project": self.pid, "format": 1},
            {"op": "export", "project": rid(99), "format": "json"},
        ]
        for data in bad:
            with self.subTest(data=str(data)[:40]):
                with self.assertRaises(ValueError) as cm:
                    export_project(self.store, data)
                self.assertNotIn("Alpha", str(cm.exception))

    def test_path_and_credential_rejected(self):
        self.store.query(
            {"op": "propose", "project": self.pid, "claim": "password: hunter2", "request_id": rid(30)}
        )
        with self.assertRaises(ValueError):
            self.export()
        self.store.close()
        self.store = ResearchStore(self.dir, existing_only=True)
        self.store._conn.execute("UPDATE hypotheses SET claim=?", ("Ordinary claim",))
        self.store._conn.execute(
            "UPDATE projects SET title=? WHERE id=?", ("/tmp/example-catalog.csv", self.pid)
        )
        with self.assertRaises(ValueError):
            self.export()

    def test_inconsistent_cross_project_reference(self):
        pid2 = self.store.query({"op": "create", "title": "Other", "question": "Q?"})["id"]
        other_run = self.store.query({"op": "import", "project": pid2, "label": "X", "csv": CSV_A})["id"]
        other_run2 = self.store.query({"op": "import", "project": pid2, "label": "Y", "csv": CSV_B})[
            "id"
        ]
        orun = self.store.query(
            {"op": "compare", "project": pid2, "a": other_run, "b": other_run2, "request_id": rid(40)}
        )["id"]
        self.store._conn.execute(
            "UPDATE hypothesis_entries SET run=? WHERE hypothesis_id=? AND kind='evidence'",
            (orun, self.hid),
        )
        with self.assertRaises(ValueError):
            self.export()

    def test_no_database_mutation(self):
        self.add_reviews()
        tables = [
            r[0]
            for r in self.store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        ]
        before = {
            t: self.store._conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables
        }
        self.export("json")
        self.export("markdown")
        after = {
            t: self.store._conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables
        }
        self.assertEqual(before, after)
        self.assertFalse(self.store._conn.in_transaction)

    def test_legacy_prose_handles_and_hashes(self):
        self.add_reviews()
        db = self.store._conn
        claim = "run " + self.run + " " + self.a + " " + self.pid
        db.execute("UPDATE hypotheses SET claim=?", (claim,))
        db.execute("UPDATE hypothesis_entries SET text=?", (self.hid,))
        db.execute("UPDATE research_reviews SET answer=?", (self.run.upper(),))
        for fmt in ("markdown", "json"):
            content = self.export(fmt)["content"]
            for value in (self.pid, self.a, self.run, self.hid):
                self.assertNotIn(value, content.lower())
            self.assertIn("run R1 S1", content)
            self.assertIn(hashlib.sha256(CSV_A.encode()).hexdigest(), content)
        self.assertEqual(db.execute("SELECT claim FROM hypotheses").fetchone()[0], claim)

    def test_transaction_ownership(self):
        conn = self.store._conn
        conn.execute("BEGIN")
        self.export()
        self.assertTrue(conn.in_transaction)
        conn.rollback()
        with self.assertRaises(ValueError):
            self.export(pid=rid(99))
        self.assertFalse(conn.in_transaction)

    def test_oversized_rejected(self):
        self.store._conn.execute(
            "UPDATE projects SET question=? WHERE id=?", ("x" * (8 * 1024 * 1024 + 10), self.pid)
        )
        with self.assertRaises(ValueError):
            self.export()


if __name__ == "__main__":
    unittest.main()
