import json
import tempfile
import unittest
from pathlib import Path

from pavcore import ModelModule
from pavcore.types import ProviderTurn
from pavlusha.meta import build_meta_agent
from pavlusha.services.history_window import read_history_window
from pavlusha.services.memory_store import MemoryStore


class HistorySessionTests(unittest.TestCase):
    def test_resume_partial_page_without_tool_or_reasoning_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            store = MemoryStore()
            self.addCleanup(store.close)
            note = store.scope("one").create("private", "tool-only-marker")
            steps = iter([dict(action="memory_read", id=note["id"]),
                          dict(action="finish", summary="готово")])

            class Provider:
                def worker_completion(self, *args, **kwargs):
                    return ProviderTurn(json.dumps(next(steps)), "reasoning-marker", "stop")

            def build(resume=False):
                return build_meta_agent(ModelModule(Provider()), work, root / "session", "edit",
                                        store=store, individual_scope="one", resume=resume,
                                        tool_allowlist=["memory_read", "finish"])

            with build() as agent:
                self.assertEqual(agent.chat("запрос🧃"), "готово")
                self.assertIn("tool-only-marker", str(agent.session.read_history()))
                page = read_history_window(agent.session, max_chars=2)
                self.assertEqual(page.cursor.offset, 2)
            entries = list(page.entries)
            with build(True) as restored:
                for _ in range(20):
                    if page.end:
                        break
                    page = read_history_window(restored.session, cursor=page.cursor,
                                               max_chars=2, max_steps=1)
                    entries.extend(page.entries)
                self.assertTrue(page.end)
            self.assertEqual("".join(e.text for e in entries), "запрос🧃готово")
            self.assertNotIn("marker", repr(entries))

    def test_sleep_reopens_database_and_session_at_partial_turn(self):
        from pavlusha.services.sleep_batch import SleepBatchCoordinator

        class Provider:
            def worker_completion(self, *args, **kwargs):
                return ProviderTurn(json.dumps(dict(action="finish", summary="ответ")), "hidden", "stop")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            seen = []
            for resume in (False, True):
                store = MemoryStore(root / "db")
                try:
                    with build_meta_agent(ModelModule(Provider()), work, root / "session", "edit",
                                          store=store, individual_scope="one", resume=resume,
                                          tool_allowlist=["finish"]) as agent:
                        if not resume:
                            self.assertEqual(agent.chat("запрос🧃"), "ответ")
                        reader = SleepBatchCoordinator(store, "one", agent.session,
                                                       core_limit=128, allow_publish=True, max_chars=3)
                        batch = reader.prepare()
                        if not resume:
                            self.assertTrue(batch.partial)
                            reader.apply(batch.batch_id, content="начало")
                        else:
                            self.assertEqual(batch.base_content, "начало")
                        seen.extend(e.text for e in batch.entries)
                        if resume:
                            for _ in range(10):
                                reader.apply(batch.batch_id)
                                batch = reader.prepare()
                                if batch is None:
                                    break
                                seen.extend(e.text for e in batch.entries)
                            self.assertIsNone(batch)
                            self.assertEqual(store.scope("one").core()["version"], 1)
                finally:
                    store.close()
            self.assertEqual("".join(seen), "запрос🧃ответ")
