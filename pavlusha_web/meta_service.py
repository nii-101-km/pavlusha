"""One private Meta chat collection per trusted model and memory store."""
import hashlib
import json
import multiprocessing
import threading
from contextlib import closing
from dataclasses import replace

from pavlusha.services.memory_store import MemoryStore
from pavlusha.services.sleep_session import _validate_base_url
from .dialog_store import DialogStore, Conflict
from .meta_settings import MetaNotesView, MetaSettings, validated_chat_settings
from .meta_chat import run_meta_turn, _validate_message


def _worker(pipe, model, directory, store_id, root, agent_write, text, resume):
    try:
        with closing(MemoryStore(directory, existing_only=True)) as store:
            if store.store_id != store_id:
                return
            work = root / "work"
            work.mkdir(mode=0o700, parents=True, exist_ok=True)
            answer = run_meta_turn(model, work, root / "session", text, store=store, resume=resume,
                                   agent_write=agent_write)
            pipe.send_bytes(answer.encode())
    except Exception:
        # Model, storage and transport errors may contain private data.
        return
    finally:
        pipe.close()


def _run(closing_event, *args):
    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    with reader, writer:
        child = ctx.Process(target=_worker, args=(writer, *args))
        child.start()
        writer.close()
        try:
            while not closing_event.is_set():
                if reader.poll(.1):
                    return reader.recv_bytes(400000).decode("utf-8")
            raise RuntimeError("Closing")
        finally:
            child.join(.5)
            if child.is_alive():
                child.terminate()
                child.join(2)
            if child.is_alive():
                child.kill()
                child.join()
            child.close()


class MetaChats:
    def __init__(self, launcher, model, store, runner=_run, *, edit_notes=False, can_write=False):
        _validate_base_url(model.url)
        if model.backend == "perplexity-agent" or model.context_snapshot_dir or model.ninfer_snapshots or store.path is None:
            raise ValueError("Unsupported Meta configuration")
        identity = json.dumps([model.to_dict(), store.store_id], sort_keys=True).encode()
        self.root = launcher.data_dir / "meta" / hashlib.sha256(identity).hexdigest()
        self.settings = MetaSettings(self.root, model, can_write=can_write)
        self.notes = MetaNotesView(store, allow_edit=edit_notes)
        self.can_write = can_write
        self.db = DialogStore(self.root)
        self.model = model
        self.directory = store.path.parent
        self.store_id = store.store_id
        self.store = store
        self.dialogs = launcher.dialogs
        self.runner = runner
        self.lock = threading.RLock()
        self.active = None

    def close(self):
        # The shared dialog pool must be drained before closing storage.
        self.db.close()

    def query(self, data):
        with self.lock:
            if self.dialogs.closing.is_set():
                raise ValueError("Closed")
            op = data.get("op")
            if op in ("settings", "save_settings"):
                return self.settings.query(data)
            if op == "notes" and set(data) == {"op", "request"}:
                return self.notes.query(data["request"])
            if op == "cores" and set(data) == {"op"}:
                result = {}
                for name in ("global", "meta"):
                    core = self.store.scope(name).core()
                    result[name] = dict(version=core["version"], content=core["content"][:64000],
                                        truncated=len(core["content"]) > 64000)
                return result
            if op == "list" and set(data) == {"op"}:
                return {"items": [{"id": r["id"], "title": r["title"]} for r in self.db.list_dialogs()]}
            if op == "new" and set(data) == {"op", "request_id"}:
                defaults = self.settings.query({"op": "settings"})["settings"]
                row = self.db.create("MetaPavlusha", defaults, data["request_id"])
                return {"id": row["id"]}
            key = data.get("id")
            row = self.db.get(key)
            # Older chats have empty settings, always use the original read-only profile.
            options = validated_chat_settings(row["settings"]) if row["settings"] else {}
            write = options.pop("agent_write", False)
            revoked = write and not self.can_write
            if op == "get" and set(data) == {"op", "id"}:
                state = row["state"]
                if state == "running":
                    state = "running" if self.active == key else "pending"
                return dict(id=key, state=state, version=row["draft_version"],
                            agent_write=write and not revoked, revoked=revoked,
                            messages=[dict(role=m["role"], text=m["text"]) for m in row["messages"]])
            if op != "send" or set(data) != {"op", "id", "text", "expected", "request_id"}:
                raise ValueError("Invalid request")
            _validate_message(data["text"])
            if revoked:
                raise ValueError("Meta write permission revoked")
            model = replace(self.model, **options)
            if self.active or row["state"] not in ("idle", "done"):
                raise Conflict("Busy or interrupted")
            run, started = self.db.begin(key, data["request_id"], data["expected"], text=data["text"])
            if not started:
                raise Conflict("Duplicate request")
            with self.dialogs.lock:
                self.active = key
                if self.dialogs.sleep:
                    self.dialogs.sleep.interrupt()
                self.dialogs.pool.submit(self._execute, key, run, data["text"], row["state"] == "done",
                                         model, write)
            return {"id": key}

    def _execute(self, key, run, text, resume, model, write):
        answer, state = "", "pending"
        try:
            if not self.dialogs.closing.is_set():
                answer = self.runner(self.dialogs.closing, model, self.directory, self.store_id,
                                     self.root / key, write, text, resume)
                state = "done"
        except Exception:
            state = "pending"
        finally:
            with self.lock:
                try:
                    self.db.finish(key, run, answer, state)
                    if state == "done" and not resume:
                        self.db.rename(key, " ".join(text.split())[:55], 0)
                finally:
                    with self.dialogs.lock:
                        self.active = None
                        if self.dialogs.sleep:
                            self.dialogs.sleep.activity()
