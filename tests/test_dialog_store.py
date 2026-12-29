import os, stat, tempfile, threading, unittest, uuid
from pathlib import Path
from pavlusha_web.dialog_store import DialogStore, Conflict

def rid(): return uuid.uuid4().hex
def is_hex32(v): return isinstance(v,str) and len(v)==32 and all(c in '0123456789abcdef' for c in v)
SETTINGS={"config":{"model":"x"},"workdir":"/tmp/ws","modules":["a"]}

class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.dir=Path(self.tmp.name)/"store"
        self.store=DialogStore(self.dir)
    def tearDown(self):
        self.store.close(); self.tmp.cleanup()
    def make(self, title="T", settings=None):
        return self.store.create(title, SETTINGS if settings is None else settings, rid())
    def draft_and_begin(self, d):
        v=self.store.save_draft(d["id"], "hello", 0)
        return self.store.begin(d["id"], rid(), v)

    def test_create_initial_and_permissions(self):
        d=self.make()
        self.assertTrue(is_hex32(d["id"])); self.assertEqual(d["state"],"idle"); self.assertEqual(d["draft"],"")
        self.assertEqual(d["draft_version"],0); self.assertIsNone(d["run_id"]); self.assertEqual(d["messages"],[])
        self.assertEqual(d["settings"],SETTINGS)
        self.assertEqual(stat.S_IMODE(os.lstat(self.dir).st_mode),0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(self.dir/"dialogs.db").st_mode),0o600)
        self.assertEqual(self.store.list_dialogs()[0]["has_draft"],False)

    def test_create_replay_and_changed_payload(self):
        r=rid(); d=self.store.create("A", SETTINGS, r)
        self.assertEqual(self.store.create("A", SETTINGS, r)["id"], d["id"])
        with self.assertRaises(ValueError): self.store.create("B", SETTINGS, r)
        with self.assertRaises(ValueError): self.store.create("A", {"x":1}, r)
        self.assertEqual(len(self.store.list_dialogs()),1)

    def test_restart_persists_and_no_recovery(self):
        d=self.make(); run,_=self.draft_and_begin(d)
        self.store.close()
        s2=DialogStore(self.dir); self.store=s2
        snap=s2.get(d["id"])
        self.assertEqual(snap["state"],"running"); self.assertEqual(snap["run_id"],run)
        self.assertEqual(snap["messages"],[{"role":"user","text":"hello","run_id":run}])
        s2.finish(d["id"], run, "answer", "done")
        s2.close(); s3=DialogStore(self.dir); self.store=s3
        self.assertEqual(s3.get(d["id"])["messages"][-1]["text"],"answer")

    def test_save_draft_cas_stale_and_limits(self):
        d=self.make()
        self.assertEqual(self.store.save_draft(d["id"],"one",0),1)
        with self.assertRaises(Conflict): self.store.save_draft(d["id"],"two",0)
        self.assertEqual(self.store.get(d["id"])["draft"],"one")
        with self.assertRaises(ValueError): self.store.save_draft(d["id"],"x"*32001,1)
        with self.assertRaises(ValueError): self.store.save_draft(d["id"],"ok",True)
        with self.assertRaises(ValueError): self.store.save_draft(d["id"],"ok",1.0)

    def test_begin_finish_flow_and_draft_during_run(self):
        d=self.make(); run,started=self.draft_and_begin(d)
        self.assertTrue(started); self.assertTrue(is_hex32(run))
        snap=self.store.get(d["id"]); self.assertEqual((snap["draft"],snap["draft_version"],snap["state"]),("",2,"running"))
        self.store.save_draft(d["id"],"next",2)
        self.store.finish(d["id"], run, "done text", "done")
        snap=self.store.get(d["id"])
        self.assertEqual(snap["draft"],"next"); self.assertEqual(snap["state"],"done")
        self.assertEqual([m["role"] for m in snap["messages"]],["user","assistant"])
        with self.assertRaises(ValueError): self.store.finish(d["id"], run, "again", "done")

    def test_begin_replay_after_completion_and_reuse(self):
        d=self.make(); self.store.save_draft(d["id"],"hi",0); r=rid()
        run,started=self.store.begin(d["id"], r, 1); self.assertTrue(started)
        self.store.finish(d["id"], run, "ok", "done")
        self.assertEqual(self.store.begin(d["id"], r, 1),(run,False))
        with self.assertRaises(ValueError): self.store.begin(d["id"], r, 2)
        with self.assertRaises(ValueError): self.store.begin(self.make()["id"], r, 1)

    def test_begin_blank_stale_and_running(self):
        d=self.make()
        with self.assertRaises(ValueError): self.store.begin(d["id"], rid(), 0)
        self.store.save_draft(d["id"],"hi",0)
        with self.assertRaises(Conflict): self.store.begin(d["id"], rid(), 0)
        self.store.begin(d["id"], rid(), 1)
        with self.assertRaises(ValueError): self.store.begin(d["id"], rid(), 2)

    def test_finish_rules(self):
        d=self.make(); run,_=self.draft_and_begin(d)
        with self.assertRaises(ValueError): self.store.finish(d["id"], rid(), "x", "done")
        with self.assertRaises(ValueError): self.store.finish(d["id"], run, "  ", "done")
        with self.assertRaises(ValueError): self.store.finish(d["id"], run, "x", "idle")
        with self.assertRaises(ValueError): self.store.finish(d["id"], run, "x"*100001, "error")
        self.store.finish(d["id"], run, "", "error")
        self.assertEqual(self.store.get(d["id"])["messages"], [{"role":"user","text":"hello","run_id":run}])

    def test_concurrent_begin_single_winner(self):
        d=self.make(); self.store.save_draft(d["id"],"hi",0)
        results=[]; errors=[]
        def worker():
            try: results.append(self.store.begin(d["id"], rid(), 1))
            except Exception as e: errors.append(e)
        threads=[threading.Thread(target=worker) for _ in range(8)]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(len(results),1); self.assertTrue(results[0][1]); self.assertEqual(len(errors),7)
        self.assertEqual(len(self.store.get(d["id"])["messages"]),1)

    def test_concurrent_save_draft_single_winner(self):
        d=self.make(); results=[]
        def worker(i):
            try: results.append(self.store.save_draft(d["id"], f"v{i}", 0))
            except Conflict: pass
        threads=[threading.Thread(target=worker,args=(i,)) for i in range(6)]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(results,[1])

    def test_isolation_and_list_order(self):
        a=self.make("A"); b=self.make("B")
        self.store.save_draft(a["id"],"draft-a",0)
        self.assertEqual(self.store.get(b["id"])["draft"],"")
        self.assertEqual([x["id"] for x in self.store.list_dialogs()],[a["id"],b["id"]])
        self.assertTrue(self.store.list_dialogs()[0]["has_draft"])

    def test_invalid_inputs(self):
        for bad in ["", " ", "x"*121, 1, None]:
            with self.assertRaises(ValueError): self.store.create(bad, SETTINGS, rid())
        for bad in [[], "x", {"a":(1,)}, {"a":float("nan")}, {1:"x"}, {"a":b"x"}]:
            with self.assertRaises(ValueError): self.store.create("T", bad, rid())
        with self.assertRaises(ValueError): self.store.create("T", SETTINGS, "ABC")
        with self.assertRaises(ValueError): self.store.get("A"*32)
        with self.assertRaises(ValueError): self.store.get(rid())
        with self.assertRaises(ValueError): self.store.get(True)

    def test_symlink_and_nonprivate_db_rejected(self):
        self.store.close()
        target=Path(self.tmp.name)/"real.db"; target.write_bytes(b"")
        link=self.dir/"dialogs.db"
        link.unlink(); os.symlink(target, link)
        with self.assertRaises(ValueError): DialogStore(self.dir)
        link.unlink(); link.write_bytes(b""); os.chmod(link,0o644)
        with self.assertRaises(ValueError): DialogStore(self.dir)
        link.write_bytes(b"not a sqlite database"); os.chmod(link,0o600)
        with self.assertRaises(ValueError): DialogStore(self.dir)

    def test_close(self):
        self.store.close(); self.store.close()
        with self.assertRaises(ValueError): self.store.list_dialogs()

if __name__=="__main__": unittest.main()
