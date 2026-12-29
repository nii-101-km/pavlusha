import os, sqlite3, stat, tempfile, unittest, uuid
from pathlib import Path
from pavlusha_web.dialog_store import DialogStore, Conflict

def rid(): return uuid.uuid4().hex
SETTINGS={"config":{"model":"x"},"workdir":"/tmp/ws","modules":["a"]}

class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.dir=Path(self.tmp.name)/"store"
        self.store=DialogStore(self.dir)
    def tearDown(self):
        try: self.store.close()
        except Exception: pass
        self.tmp.cleanup()
    def make(self, title="T", settings=None, draft=""):
        return self.store.create(title, SETTINGS if settings is None else settings, rid(), draft=draft)
    def run_to(self, d, state, text="answer"):
        v=self.store.save_draft(d["id"], "hello", d["draft_version"])
        run,_=self.store.begin(d["id"], rid(), v)
        self.store.finish(d["id"], run, text if state in ("done","question") else "", state)
        return run

    def test_initial_fields_and_list_filter(self):
        d=self.make(); self.assertIs(d["archived"], False); self.assertEqual(d["meta_version"],0)
        self.assertEqual(self.store.list_dialogs(), [{"id":d["id"],"title":"T","state":"idle","has_draft":False,"updated_ms":d and self.store.list_dialogs()[0]["updated_ms"],"archived":False,"meta_version":0}])
        self.assertEqual(self.store.list_dialogs(archived=True), [])
        self.assertEqual(self.store.list_dialogs(archived=False)[0]["id"], d["id"])

    def test_rename_roundtrip_and_stale(self):
        d=self.make("Old")
        snap=self.store.rename(d["id"], "  New Title  ", 0)
        self.assertEqual((snap["title"], snap["meta_version"], snap["archived"]), ("New Title",1,False))
        self.assertEqual(snap["draft_version"],0)  # meta and draft versions independent
        with self.assertRaises(Conflict): self.store.rename(d["id"], "Other", 0)
        self.assertEqual(self.store.get(d["id"])["title"], "New Title")
        self.assertEqual(self.store.rename(d["id"], "Third", 1)["meta_version"],2)

    def test_archive_restore_roundtrip_preserves(self):
        d=self.make("Keep"); run=self.run_to(d,"done")
        before=self.store.get(d["id"])
        self.assertEqual(self.store.save_draft(d["id"], "next draft", before["draft_version"]), before["draft_version"]+1)
        pre=self.store.get(d["id"])
        arch=self.store.set_archived(d["id"], True, pre["meta_version"])
        self.assertIs(arch["archived"], True); self.assertEqual(arch["meta_version"], pre["meta_version"]+1)
        self.assertEqual(arch["draft_version"], pre["draft_version"]+1)
        self.assertEqual((arch["draft"], arch["state"], arch["settings"], arch["messages"], arch["run_id"]), (pre["draft"], pre["state"], pre["settings"], pre["messages"], pre["run_id"]))
        self.assertEqual([x["id"] for x in self.store.list_dialogs(archived=True)], [d["id"]])
        self.assertEqual(self.store.list_dialogs(), [])
        self.assertEqual(self.store.get(d["id"])["archived"], True)  # readable
        restored=self.store.set_archived(d["id"], False, arch["meta_version"])
        self.assertIs(restored["archived"], False); self.assertEqual(restored["meta_version"], arch["meta_version"]+1)
        self.assertEqual(restored["draft_version"], arch["draft_version"]+1)
        self.assertEqual(restored["draft"], pre["draft"])

    def test_restart_persists_archive(self):
        d=self.make(); self.store.set_archived(d["id"], True, 0)
        self.store.close(); self.store=DialogStore(self.dir)
        snap=self.store.get(d["id"]); self.assertIs(snap["archived"], True); self.assertEqual(snap["meta_version"],1)
        self.assertEqual(self.store.set_archived(d["id"], False, 1)["archived"], False)

    def test_archived_rejects_draft_begin_rename_and_stale_after_restore(self):
        d=self.make(); self.store.save_draft(d["id"], "hi", 0)  # draft_version 1
        arch=self.store.set_archived(d["id"], True, 0)  # draft_version -> 2
        with self.assertRaises(ValueError): self.store.save_draft(d["id"], "x", 2)
        with self.assertRaises(ValueError): self.store.begin(d["id"], rid(), 2)
        with self.assertRaises(ValueError): self.store.rename(d["id"], "No", 1)
        self.store.set_archived(d["id"], False, 1)  # draft_version -> 3
        with self.assertRaises(Conflict): self.store.save_draft(d["id"], "x", 2)
        with self.assertRaises(Conflict): self.store.begin(d["id"], rid(), 2)
        self.assertEqual(self.store.save_draft(d["id"], "ok", 3), 4)

    def test_begin_replay_preserved_when_archived(self):
        d=self.make(); self.store.save_draft(d["id"], "hi", 0); req=rid()
        run,started=self.store.begin(d["id"], req, 1); self.assertTrue(started)
        self.store.finish(d["id"], run, "ok", "done")
        self.store.set_archived(d["id"], True, 0)
        self.assertEqual(self.store.begin(d["id"], req, 1), (run, False))
        with self.assertRaises(ValueError): self.store.begin(d["id"], rid(), self.store.get(d["id"])["draft_version"])

    def test_active_refusal(self):
        for state in ("running", "pending", "question"):
            d=self.make(f"{state}")
            if state=="running":
                self.store.save_draft(d["id"], "hi", 0); self.store.begin(d["id"], rid(), 1)
            else:
                self.run_to(d, state)
            with self.assertRaises(ValueError): self.store.set_archived(d["id"], True, 0)
            self.assertIs(self.store.get(d["id"])["archived"], False)
        for state in ("idle","done","error","stopped","cancelled"):
            d=self.make(f"ok-{state}")
            if state!="idle": self.run_to(d, state)
            self.assertIs(self.store.set_archived(d["id"], True, 0)["archived"], True)

    def test_set_archived_stale_and_invalid(self):
        d=self.make()
        with self.assertRaises(Conflict): self.store.set_archived(d["id"], True, 5)
        self.assertEqual(self.store.get(d["id"])["meta_version"],0)
        for bad in (1,0,"true",None,True.__class__):
            with self.assertRaises(ValueError): self.store.set_archived(d["id"], bad, 0)
        for bad in (True,1.0,-1,"0",None):
            with self.assertRaises(ValueError): self.store.set_archived(d["id"], True, bad)
            with self.assertRaises(ValueError): self.store.rename(d["id"], "X", bad)
        for bad in ("", "   ", "x"*121, "a\nb", "a\tb", "a\x00b", "a\x7fb", 1, None):
            with self.assertRaises(ValueError): self.store.rename(d["id"], bad, 0)
        for bad in (1,0,"x",None):
            with self.assertRaises(ValueError): self.store.list_dialogs(archived=bad)
        self.assertEqual(self.store.get(d["id"])["title"], "T")

    def test_isolation_and_list_order(self):
        a=self.make("A"); b=self.make("B"); c=self.make("C")
        self.store.set_archived(b["id"], True, 0)
        self.assertEqual([x["id"] for x in self.store.list_dialogs()], [c["id"], a["id"]])
        self.assertEqual([x["id"] for x in self.store.list_dialogs(archived=True)], [b["id"]])
        self.assertEqual(self.store.get(a["id"])["meta_version"],0)
        self.assertEqual(self.store.get(c["id"])["meta_version"],0)

    def test_legacy_migration_populated(self):
        self.store.close()
        db=self.dir/"dialogs.db"; db.unlink()
        conn=sqlite3.connect(str(db))
        conn.execute("CREATE TABLE dialogs(id TEXT PRIMARY KEY, title TEXT NOT NULL, settings TEXT NOT NULL, state TEXT NOT NULL, draft TEXT NOT NULL, draft_version INTEGER NOT NULL, run_id TEXT, updated_ms INTEGER NOT NULL, updated_order INTEGER NOT NULL, create_request_id TEXT NOT NULL, create_payload TEXT NOT NULL)")
        conn.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT, dialog_id TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL, run_id TEXT, session_id TEXT)")
        conn.execute("CREATE TABLE begin_requests(request_id TEXT PRIMARY KEY, dialog_id TEXT NOT NULL, expected INTEGER NOT NULL, run_id TEXT NOT NULL)")
        did, run, req = rid(), rid(), rid()
        conn.execute("INSERT INTO dialogs VALUES(?,?,?,?,?,?,?,?,?,?,?)", (did,"Legacy",'{"a":1}',"done","draft",3,run,123,1,req,"payload"))
        conn.execute("INSERT INTO messages(dialog_id,role,text,run_id) VALUES(?,?,?,?)", (did,"user","hello",run))
        conn.execute("INSERT INTO begin_requests VALUES(?,?,?,?)", (req,did,1,run))
        conn.commit(); conn.close(); os.chmod(db,0o600)
        self.store=DialogStore(self.dir)
        snap=self.store.get(did)
        self.assertEqual((snap["title"],snap["draft"],snap["draft_version"],snap["state"],snap["settings"]), ("Legacy","draft",3,"done",{"a":1}))
        self.assertIs(snap["archived"], False); self.assertEqual(snap["meta_version"],0)
        self.assertEqual(snap["messages"], [{"role":"user","text":"hello","run_id":run}])
        self.assertEqual(self.store.begin(did, req, 1), (run, False))  # replay preserved
        self.assertEqual(self.store.rename(did, "Migrated", 0)["meta_version"],1)
        self.store.close(); self.store=DialogStore(self.dir)  # idempotent reopen
        self.assertEqual(self.store.get(did)["title"], "Migrated")
        self.assertEqual(self.store.set_archived(did, True, 1)["draft_version"],4)

if __name__=="__main__": unittest.main()
