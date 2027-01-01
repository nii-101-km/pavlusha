import copy
import json
import tempfile
import unittest
from pathlib import Path
from pavlusha_web.research_store import ResearchStore
from pavlusha_web.research_access import ResearchAccess


def rid(n):
    return f"{n:032x}"


def csv_text(pairs):
    return "folio,side\n" + "".join(f"{f},{s}\n" for f, s in pairs)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "store"
        self.store = ResearchStore(self.dir)
        q = self.store.query
        self.a = q({"op": "create", "title": "Alpha", "question": "Q A?"})["id"]
        self.b = q({"op": "create", "title": "Beta", "question": "Q B?"})["id"]
        self.a1 = q(
            {
                "op": "import",
                "project": self.a,
                "label": "s1",
                "csv": csv_text([(i, "r") for i in range(1, 26)]),
            }
        )["id"]
        self.a2 = q(
            {
                "op": "import",
                "project": self.a,
                "label": "s2",
                "csv": csv_text([(i, "v") for i in range(1, 26)]),
            }
        )["id"]
        self.b1 = q(
            {
                "op": "import",
                "project": self.b,
                "label": "s1",
                "csv": csv_text([(i, "r") for i in range(1, 6)]),
            }
        )["id"]
        self.b2 = q(
            {
                "op": "import",
                "project": self.b,
                "label": "s2",
                "csv": csv_text([(i, "v") for i in range(1, 6)]),
            }
        )["id"]
        self.run_a = q(
            {"op": "compare", "project": self.a, "a": self.a1, "b": self.a2, "request_id": rid(1)}
        )["id"]
        self.run_b = q(
            {"op": "compare", "project": self.b, "a": self.b1, "b": self.b2, "request_id": rid(2)}
        )["id"]
        self.hyp_a = q({"op": "propose", "project": self.a, "claim": "A claim", "request_id": rid(3)})[
            "id"
        ]
        self.hyp_b = q({"op": "propose", "project": self.b, "claim": "B claim", "request_id": rid(4)})[
            "id"
        ]
        # 10 evidence entries on hyp_a (versions 1..10 -> 11)
        for i in range(10):
            q(
                {
                    "op": "record",
                    "project": self.a,
                    "id": self.hyp_a,
                    "version": i + 1,
                    "kind": "evidence",
                    "text": f"evidence {i}",
                    "run": self.run_a,
                    "key": "1r",
                    "request_id": rid(10 + i),
                }
            )
        self.access = ResearchAccess(self.store, self.a)
        self.writer = ResearchAccess(self.store, self.a, write=True)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def assertVE(self, fn, *a, **k):
        with self.assertRaises(ValueError):
            fn(*a, **k)


class TestConstructor(Base):
    def test_invalid_projects(self):
        for bad in ["x", "A" * 32, "0" * 31, 123, None, True, b"0" * 32]:
            self.assertVE(ResearchAccess, self.store, bad)
        self.assertVE(ResearchAccess, self.store, "f" * 32)  # well-formed, nonexistent
        self.assertVE(ResearchAccess, None, self.a)
        self.assertVE(ResearchAccess, object(), self.a)
        self.assertVE(ResearchAccess, self.store, self.a, write=1)
        self.assertVE(ResearchAccess, self.store, self.a, write="yes")


class TestReads(Base):
    def test_overview_isolation_and_shape(self):
        r = self.access.invoke("research_overview", {})
        json.dumps(r)
        self.assertEqual((r["id"], r["title"], r["question"]), (self.a, "Alpha", "Q A?"))
        self.assertEqual(r["sources"]["total"], 2)
        self.assertEqual(r["runs"]["total"], 1)
        self.assertEqual(r["hypotheses"]["total"], 1)
        blob = json.dumps(r)
        self.assertNotIn(self.b, blob)
        self.assertNotIn("Beta", blob)
        self.assertNotIn(self.b1, blob)
        self.assertNotIn(self.run_b, blob)
        self.assertNotIn(self.hyp_b, blob)

    def test_overview_pagination_stable(self):
        seen, off = [], 0
        while True:
            r = self.access.invoke("research_overview", {"offset": off, "limit": 1})
            seen += [s["id"] for s in r["sources"]["items"]]
            if r["sources"]["next_offset"] is None:
                break
            off = r["sources"]["next_offset"]
        self.assertEqual(
            seen,
            [
                s["id"]
                for s in self.access.invoke("research_overview", {"limit": 20})["sources"]["items"]
            ],
        )
        self.assertEqual(set(seen), {self.a1, self.a2})

    def test_source_pagination_and_isolation(self):
        r = self.access.invoke("research_source", {"source": self.a1, "limit": 20})
        self.assertEqual(r["lines"]["total"], 26)  # header + 25 rows
        self.assertEqual(r["lines"]["items"][0], {"line": 1, "text": "folio,side"})
        self.assertEqual(r["lines"]["items"][1], {"line": 2, "text": "1,r"})
        self.assertEqual(r["lines"]["next_offset"], 20)
        r2 = self.access.invoke("research_source", {"source": self.a1, "offset": 20, "limit": 20})
        self.assertEqual(r2["lines"]["items"][0]["line"], 21)
        self.assertIsNone(r2["lines"]["next_offset"])
        self.assertVE(self.access.invoke, "research_source", {"source": self.b1})
        self.assertVE(self.access.invoke, "research_source", {"source": "f" * 32})

    def test_run_pagination_and_isolation(self):
        r = self.access.invoke("research_run", {"run": self.run_a, "limit": 20})
        self.assertEqual((r["a"], r["b"]), (self.a1, self.a2))
        self.assertEqual(r["rows"]["total"], 50)  # 25 r + 25 v keys
        self.assertVE(self.access.invoke, "research_run", {"run": self.run_b})

    def test_hypothesis_pagination_chronological(self):
        r = self.access.invoke("research_hypothesis", {"id": self.hyp_a, "limit": 8})
        self.assertEqual((r["claim"], r["status"], r["version"]), ("A claim", "open", 11))
        self.assertEqual([e["version"] for e in r["entries"]["items"]], list(range(2, 10)))
        self.assertEqual(r["entries"]["next_offset"], 8)
        r2 = self.access.invoke("research_hypothesis", {"id": self.hyp_a, "offset": 8})
        self.assertEqual([e["version"] for e in r2["entries"]["items"]], [10, 11])
        self.assertVE(self.access.invoke, "research_hypothesis", {"id": self.hyp_b})

    def test_reads_do_not_mutate_args_or_store(self):
        args = {"source": self.a1, "limit": 3}
        snapshot = copy.deepcopy(args)
        before = self.access.invoke("research_overview", {})
        self.access.invoke("research_source", args)
        self.assertEqual(args, snapshot)
        self.assertEqual(self.access.invoke("research_overview", {}), before)


class TestMalformed(Base):
    def test_bad_dispatch_and_pagination(self):
        for name, args in [
            ("list", {}),
            ("import", {}),
            ("research_list", {}),
            ("", {}),
            (123, {}),
            ("research_overview", []),
            ("research_overview", None),
        ]:
            self.assertVE(self.access.invoke, name, args)
        for bad in [
            {"offset": -1},
            {"offset": True},
            {"offset": 1.0},
            {"offset": "0"},
            {"limit": 0},
            {"limit": 21},
            {"limit": False},
            {"limit": "8"},
            {"extra": 1},
        ]:
            self.assertVE(self.access.invoke, "research_overview", bad)

    def test_injection_fields_rejected(self):
        for args in [
            {"source": self.a1, "project": self.b},
            {"source": self.a1, "op": "source"},
            {"source": self.a1, "path": "/etc/passwd"},
            {"source": self.a1, "sql": "SELECT 1"},
            {},
        ]:
            self.assertVE(self.access.invoke, "research_source", args)
        self.assertVE(self.access.invoke, "research_run", {"run": "../x"})
        self.assertVE(self.access.invoke, "research_hypothesis", {"id": 42})


class TestWrites(Base):
    def test_readonly_never_writes(self):
        self.assertVE(self.access.invoke, "research_propose", {"claim": "x", "request_id": rid(100)})
        self.assertVE(
            self.access.invoke,
            "research_record",
            {
                "id": self.hyp_a,
                "version": 11,
                "kind": "evidence",
                "text": "t",
                "run": self.run_a,
                "key": "1r",
                "request_id": rid(101),
            },
        )
        self.assertEqual(self.access.invoke("research_overview", {})["hypotheses"]["total"], 1)

    def test_handles_stay_out_of_agent_prose(self):
        h = self.writer.invoke("research_propose", {"claim": "run " + self.run_a, "request_id": rid(500)})
        self.writer.invoke("research_record", dict(id=h["id"], version=1, kind="evidence",
                           text="note " + h["id"], key="1r", run=self.run_a, request_id=rid(501)))
        saved = self.store.query(dict(op="hypothesis", project=self.a, id=h["id"]))
        self.assertNotIn(self.run_a, saved["claim"])
        self.assertNotIn(h["id"], saved["entries"][0]["text"])
        self.assertEqual(saved["entries"][0]["run"], self.run_a)

    def test_propose_and_record(self):
        h = self.writer.invoke("research_propose", {"claim": "New claim", "request_id": rid(200)})
        self.assertEqual((h["status"], h["version"]), ("open", 1))
        r = self.writer.invoke(
            "research_record",
            {
                "id": h["id"],
                "version": 1,
                "kind": "objection",
                "text": "doubt",
                "run": self.run_a,
                "key": "2v",
                "request_id": rid(201),
            },
        )
        self.assertEqual(r["version"], 2)

    def test_record_rejects_status_kinds_and_bad_links(self):
        base = {
            "id": self.hyp_a,
            "version": 11,
            "kind": "evidence",
            "text": "t",
            "run": self.run_a,
            "key": "1r",
            "request_id": rid(300),
        }
        for kind in ["support", "reject", "reopen", "Evidence", None, 1]:
            self.assertVE(
                self.writer.invoke, "research_record", {**base, "kind": kind, "request_id": rid(301)}
            )
        for i, patch in enumerate(
            [
                {"run": self.run_b},
                {"run": "f" * 32},
                {"key": "999r"},
                {"key": ""},
                {"key": None},
                {"run": None},
                {"version": True},
                {"version": 0},
                {"version": "11"},
                {"request_id": "XYZ"},
                {"request_id": "0" * 31},
                {"text": "  "},
                {"id": self.hyp_b},
            ]
        ):
            args = {**base, **patch}
            args.setdefault("request_id", rid(302 + i))
            self.assertVE(self.writer.invoke, "research_record", args)
        self.assertVE(self.writer.invoke, "research_record", {**base, "project": self.b})
        self.assertVE(self.writer.invoke, "research_record", {**base, "op": "record"})
        self.assertVE(
            self.writer.invoke,
            "research_propose",
            {"claim": "x", "request_id": rid(303), "project": self.b},
        )

    def test_stale_version(self):
        self.assertVE(
            self.writer.invoke,
            "research_record",
            {
                "id": self.hyp_a,
                "version": 10,
                "kind": "evidence",
                "text": "t",
                "run": self.run_a,
                "key": "1r",
                "request_id": rid(400),
            },
        )

    def test_retry_idempotent_and_after_restart(self):
        args = {"claim": "Retry claim", "request_id": rid(500)}
        first = self.writer.invoke("research_propose", args)
        self.assertEqual(self.writer.invoke("research_propose", dict(args)), first)
        self.assertVE(
            self.writer.invoke, "research_propose", {"claim": "Different", "request_id": rid(500)}
        )
        rec = {
            "id": first["id"],
            "version": 1,
            "kind": "evidence",
            "text": "t",
            "run": self.run_a,
            "key": "1r",
            "request_id": rid(501),
        }
        r1 = self.writer.invoke("research_record", rec)
        self.assertEqual(self.writer.invoke("research_record", dict(rec)), r1)
        self.store.close()
        self.store = ResearchStore(self.dir)
        writer2 = ResearchAccess(self.store, self.a, write=True)
        self.assertEqual(writer2.invoke("research_propose", dict(args)), first)
        self.assertEqual(writer2.invoke("research_record", dict(rec)), r1)
        got = writer2.invoke("research_hypothesis", {"id": first["id"]})
        self.assertEqual((got["version"], got["entries"]["total"]), (2, 1))


if __name__ == "__main__":
    unittest.main()
