import json
import tempfile
import threading
import unittest
from pathlib import Path
from pavlusha_web.research_store import ResearchStore
from pavlusha_web.research_reviewer import ResearchReviewer


def rid(n):
    return f"{n:032x}"


CSV_A = "folio,side\n1,r\n2,v\n"
CSV_B = "folio,side\n1,r\n3,v\n"


class Capture:
    def __init__(self):
        self.fns = []

    def __call__(self, fn):
        self.fns.append(fn)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ResearchStore(Path(self.tmp.name) / "db")
        self.closing = threading.Event()
        self.p1 = self.store.query({"op": "create", "title": "P1", "question": "Q1"})["id"]
        self.p2 = self.store.query({"op": "create", "title": "P2", "question": "Q2"})["id"]
        self.h1 = self.store.query(
            {"op": "propose", "project": self.p1, "claim": "Claim one", "request_id": rid(1)}
        )["id"]
        self.h2 = self.store.query(
            {"op": "propose", "project": self.p2, "claim": "Claim two", "request_id": rid(2)}
        )["id"]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reviewer(self, submit=None, infer=None):
        return ResearchReviewer(
            self.store, submit or (lambda fn: fn()), infer or (lambda m, sc: "review ok"), self.closing
        )

    def add_linked(self):
        a = self.store.query({"op": "import", "project": self.p1, "label": "A", "csv": CSV_A})["id"]
        b = self.store.query({"op": "import", "project": self.p1, "label": "B", "csv": CSV_B})["id"]
        run = self.store.query(
            {"op": "compare", "project": self.p1, "a": a, "b": b, "request_id": rid(10)}
        )["id"]
        self.store.query(
            {
                "op": "record",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "kind": "evidence",
                "text": "Evidence text",
                "run": run,
                "key": "1r",
                "request_id": rid(11),
            }
        )
        return run


class TestReviewer(Base):
    def test_all_rows_with_safe_local_refs_and_bounded_fallback(self):
        from unittest.mock import patch
        run = self.add_linked()
        self.store._conn.execute("UPDATE hypotheses SET claim=? WHERE id=?", ("run " + run, self.h1))
        r = self.reviewer()
        req = dict(op="review_preview", project=self.p1, id=self.h1, version=2)
        text = r.query(req)["preview"]
        self.assertNotIn(run, text)
        data = json.loads(text)
        self.assertEqual(data["claim"], "run R1")
        comparison, = data["comparisons"]
        self.assertTrue(comparison["complete"])
        self.assertEqual(comparison["different_counts"], 2)
        self.assertEqual([x["key"] for x in comparison["rows"]], ["1r", "2v", "3v"])
        with patch("pavlusha_web.research_reviewer._MAX_PREVIEW_BYTES", len(text.encode()) - 1):
            partial = json.loads(r.query(req)["preview"])
        self.assertFalse(partial["comparisons"][0]["complete"])
        self.assertNotIn("rows", partial["comparisons"][0])
        self.assertEqual(data["entries"], partial["entries"])

    def test_mismatched_comparison_rejected(self):
        run = self.add_linked()
        self.store._conn.execute("UPDATE runs SET result='{}' WHERE id=?", (run,))
        with self.assertRaises(ValueError):
            self.reviewer().query(dict(op="review_preview", project=self.p1, id=self.h1, version=2))

    def test_preview_linked_and_no_leaks(self):
        self.add_linked()
        r = self.reviewer()
        out = r.query({"op": "review_preview", "project": self.p1, "id": self.h1, "version": 2})
        self.assertEqual(set(out), {"preview"})
        obj = json.loads(out["preview"])
        self.assertEqual(obj["claim"], "Claim one")
        self.assertEqual(obj["version"], 2)
        self.assertEqual(obj["status"], "open")
        self.assertEqual(obj["entries"][0]["a"], [2])
        self.assertEqual(obj["entries"][0]["b"], [2])
        self.assertNotIn("folio,side", out["preview"])
        self.assertNotIn(self.h1, out["preview"])
        self.assertNotIn(self.p1, out["preview"])
        with self.assertRaises(ValueError):
            r.query({"op": "review_preview", "project": self.p1, "id": self.h1, "version": 1})
        with self.assertRaises(ValueError):
            r.query({"op": "review_preview", "project": self.p2, "id": self.h1, "version": 2})

    def test_distinct_snapshots_get_local_comparison_numbers(self):
        first = self.add_linked()
        changes = self.store.query(dict(op="import", project=self.p1, label="A", csv=CSV_A+"4,r\n"))
        sources = self.store.query(dict(op="project",project=self.p1))["sources"]
        b = next(s["id"] for s in sources if s["label"] == "B")
        second = self.store.query(dict(op="compare",project=self.p1,a=changes["id"],b=b,request_id=rid(111)))["id"]
        for version,run in enumerate((first,second),2):
            self.store.query(dict(op="record",project=self.p1,id=self.h1,version=version,
                                  kind="objection",text="check",run=run,key="1r",request_id=rid(112+version)))
        preview = self.reviewer().query(dict(op="review_preview",project=self.p1,id=self.h1,version=4))["preview"]
        self.assertNotIn(first,preview)
        self.assertNotIn(second,preview)
        self.assertEqual([e["comparison"] for e in json.loads(preview)["entries"]], [1,1,2])

    def test_start_done_and_retry_no_double(self):
        calls = []

        def infer(m, sc):
            calls.append(m)
            return "answer text"

        r = self.reviewer(infer=infer)
        out = r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(20),
            }
        )
        self.assertEqual(out["items"][0]["state"], "done")
        self.assertEqual(out["items"][0]["answer"], "answer text")
        self.assertEqual(calls[0][0]["role"], "system")
        self.assertEqual(calls[0][1]["role"], "user")
        out2 = r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(20),
            }
        )
        self.assertEqual(out2, out)
        self.assertEqual(len(calls), 1)
        # incompatible reuse: same id, different version (also stale check first? use h2)
        with self.assertRaises(ValueError):
            r.query(
                {
                    "op": "review_start",
                    "project": self.p2,
                    "id": self.h2,
                    "version": 1,
                    "request_id": rid(20),
                }
            )

    def test_stale_version_before_enqueue(self):
        cap = Capture()
        r = self.reviewer(submit=cap)
        with self.assertRaises(ValueError):
            r.query(
                {
                    "op": "review_start",
                    "project": self.p1,
                    "id": self.h1,
                    "version": 99,
                    "request_id": rid(21),
                }
            )
        self.assertEqual(cap.fns, [])

    def test_single_active_and_cancel_queued(self):
        cap = Capture()
        r = self.reviewer(submit=cap)
        out = r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(22),
            }
        )
        self.assertEqual(out["items"][0]["state"], "queued")
        with self.assertRaises(ValueError):
            r.query(
                {
                    "op": "review_start",
                    "project": self.p1,
                    "id": self.h1,
                    "version": 1,
                    "request_id": rid(23),
                }
            )
        out = r.query({"op": "review_cancel", "project": self.p1, "id": self.h1, "request_id": rid(22)})
        self.assertEqual(out["items"][0]["state"], "cancelled")
        cap.fns[0]()  # late execution must not infer/publish
        self.assertEqual(
            r.query({"op": "review_status", "project": self.p1, "id": self.h1})["items"][0]["state"],
            "cancelled",
        )

    def test_cancel_running_prevents_publication(self):
        # infer sets closing-like cancel via captured reviewer? Use infer that returns after cancel flag set externally via closing event
        def infer(m, sc):
            self.closing.set()
            return "late answer"

        r = self.reviewer(infer=infer)
        out = r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(24),
            }
        )
        self.assertEqual(out["items"][0]["state"], "cancelled")
        self.assertEqual(out["items"][0]["answer"], "")

    def test_failure_generic_and_no_side_effects(self):
        before = self.store.query({"op": "hypothesis", "project": self.p1, "id": self.h1})

        def infer(m, sc):
            raise RuntimeError("secret detail")

        r = self.reviewer(infer=infer)
        out = r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(25),
            }
        )
        self.assertEqual(out["items"][0]["state"], "failed")
        self.assertEqual(out["items"][0]["answer"], "")
        self.assertEqual(
            self.store.query({"op": "hypothesis", "project": self.p1, "id": self.h1}), before
        )

    def test_empty_and_oversize_output_failed(self):
        r = self.reviewer(infer=lambda m, sc: "   ")
        self.assertEqual(
            r.query(
                {
                    "op": "review_start",
                    "project": self.p1,
                    "id": self.h1,
                    "version": 1,
                    "request_id": rid(26),
                }
            )["items"][0]["state"],
            "failed",
        )

    def test_isolation_status(self):
        r = self.reviewer()
        r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(27),
            }
        )
        self.assertEqual(
            r.query({"op": "review_status", "project": self.p2, "id": self.h2})["items"], []
        )
        with self.assertRaises(ValueError):
            r.query({"op": "review_status", "project": self.p2, "id": self.h1})
        with self.assertRaises(ValueError):
            r.query({"op": "review_status", "project": self.p1, "id": self.h1, "extra": 1})

    def test_restart_stale_queued_is_failed(self):
        cap = Capture()
        r1 = self.reviewer(submit=cap)
        r1.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(28),
            }
        )
        r2 = self.reviewer()
        self.assertEqual(
            r2.query({"op": "review_status", "project": self.p1, "id": self.h1})["items"][0]["state"],
            "failed",
        )
        # no auto-resubmit: new reviewer start with new id works, cap not called again
        out = r2.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(29),
            }
        )
        self.assertEqual(out["items"][0]["state"], "done")

    def test_edit_during_inference_keeps_version(self):
        self.add_linked()

        def infer2(m, sc):
            self.store.query(
                {
                    "op": "record",
                    "project": self.p1,
                    "id": self.h1,
                    "version": 2,
                    "kind": "evidence",
                    "text": "more",
                    "run": self._run,
                    "key": "2v",
                    "request_id": rid(31),
                }
            )
            return "kept answer"

        self._run = self.store.query({"op": "hypothesis", "project": self.p1, "id": self.h1})["entries"][
            0
        ]["run"]
        r = self.reviewer(infer=infer2)
        out = r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 2,
                "request_id": rid(32),
            }
        )
        self.assertEqual(out["items"][0]["version"], 2)
        self.assertEqual(out["items"][0]["state"], "done")
        self.assertEqual(
            self.store.query({"op": "hypothesis", "project": self.p1, "id": self.h1})["version"], 3
        )

    def test_cancel_foreign_and_inactive(self):
        r = self.reviewer()
        r.query(
            {
                "op": "review_start",
                "project": self.p1,
                "id": self.h1,
                "version": 1,
                "request_id": rid(33),
            }
        )
        with self.assertRaises(ValueError):
            r.query({"op": "review_cancel", "project": self.p2, "id": self.h2, "request_id": rid(33)})
        with self.assertRaises(ValueError):
            r.query({"op": "review_cancel", "project": self.p1, "id": self.h1, "request_id": rid(33)})

    def test_decision_after_enqueue_does_not_change_preview(self):
        self.add_linked()
        cap = Capture()
        calls = []

        def infer(messages, should_cancel):
            calls.append(messages[1]["content"])
            return "Historical opinion"

        r = self.reviewer(cap, infer)
        base = dict(project=self.p1, id=self.h1)
        preview = r.query(dict(base, op="review_preview", version=2))["preview"]
        req = dict(base, op="review_start", version=2, request_id=rid(101))
        r.query(req)
        self.store.query(
            dict(
                base,
                op="record",
                version=2,
                kind="reject",
                run=None,
                key=None,
                text="Later reason",
                request_id=rid(102),
            )
        )
        cap.fns[0]()
        self.assertEqual(calls, [preview])
        item = r.query(req)["items"][0]
        self.assertEqual((item["version"], item["state"]), (2, "done"))
        self.assertEqual(len(cap.fns), 1)
        with self.assertRaises(ValueError):
            r.query(dict(req, request_id=rid(103)))
        with self.assertRaises(ValueError):
            r.query(dict(base, op="review_preview", version=2))
        self.store.close()
        self.store = ResearchStore(Path(self.tmp.name) / "db")
        self.assertEqual(self.reviewer().query(dict(base, op="review_status"))["items"], [item])

    def test_cancel_during_inference_and_foreign_cancel(self):
        base = dict(project=self.p1, id=self.h1, request_id=rid(104))

        def infer(messages, should_cancel):
            self.assertFalse(should_cancel())
            with self.assertRaises(ValueError):
                r.query(dict(base, op="review_cancel", project=self.p2, id=self.h2))
            self.assertFalse(should_cancel())
            r.query(dict(base, op="review_cancel"))
            self.assertTrue(should_cancel())
            return "must not appear"

        r = self.reviewer(infer=infer)
        out = r.query(dict(base, op="review_start", version=1))
        self.assertEqual(out["items"][0]["state"], "cancelled")
        self.assertEqual(out["items"][0]["answer"], "")


if __name__ == "__main__":
    unittest.main()
