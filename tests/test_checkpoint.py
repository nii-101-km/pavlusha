import copy
import unittest

from pavcore.types import AgentError

from pavlusha.modules.project_state import ProjectState
from pavlusha.modules.project_state import model


def _result(value):
    return {"value": value, "summary": "", "finished": False, "paused": False}


def _turn(number, action, value=None):
    return {"turn_id": number, "action": action, "result": _result(value) if value is not None else None}


def _init_state():
    return model.initialize_project_state(
        model.empty_project_state(),
        {"design": [], "work": [{"objective": "create", "status": "ACTIVE", "deliverables": []},
                                {"objective": "verify", "status": "PLANNED", "deliverables": []}]},
        operation_count=0)


def _updated_state(state):
    return model.apply_project_changes(state, [
        {"op": "update_work", "id": "W001", "status": "DONE", "evidence": ["output"]},
        {"op": "update_work", "id": "W002", "status": "ACTIVE"}])


class CheckpointTests(unittest.TestCase):
    def _state_with_checkpoint(self):
        state = ProjectState()
        init = _init_state()
        state.committed(_turn(1, {"action": "project_init"}, {"status": "accepted", "project_state": init}))
        state.committed(_turn(2, {"action": "shell", "command": "x"}, {"status": "ok"}))
        state.committed(_turn(3, None))  # empty move: advances last committed only
        updated = _updated_state(state.project)
        state.committed(_turn(4, {"action": "project_update"}, {"status": "accepted", "project_state": updated}))
        state.committed(_turn(5, {"action": "shell", "command": "y"}, {"status": "ok"}))
        return state, init, updated

    def test_checkpoint_deepcopy_and_rollback_bound(self):
        state, init, updated = self._state_with_checkpoint()
        init["work"][0]["status"] = "DONE"  # mutating source must not leak
        self.assertEqual(state.project, updated)
        self.assertEqual(state.operations, 2)
        self.assertTrue(state.recover_overflow())
        self.assertEqual(state.project, _init_state())
        self.assertEqual(state.operations, 0)
        self.assertEqual(state.recovery_snapshot(), [5])
        self.assertFalse(state.recover_overflow())

    def test_no_checkpoint_and_new_revision_allows_recovery(self):
        state = ProjectState()
        self.assertFalse(state.recover_overflow())
        self.assertEqual(state.recovery_snapshot(), [])
        state, _, updated = self._state_with_checkpoint()
        self.assertTrue(state.recover_overflow())
        state.committed(_turn(6, {"action": "project_review_complete"}, {"status": "accepted", "project_state": updated}))
        self.assertTrue(state.recover_overflow())
        self.assertFalse(state.recover_overflow())

    def test_restore_recovery_replays_and_blocks_second_overflow(self):
        state, _, updated = self._state_with_checkpoint()
        self.assertTrue(state.recover_overflow())
        history = [
            _turn(1, {"action": "project_init"}, {"status": "accepted", "project_state": _init_state()}),
            _turn(2, {"action": "shell", "command": "x"}, {"status": "ok"}),
            _turn(3, None),
            _turn(4, {"action": "project_update"}, {"status": "accepted", "project_state": _updated_state(_init_state())}),
            _turn(5, {"action": "shell", "command": "y"}, {"status": "ok"}),
        ]
        restored = ProjectState()
        restored.restore_recovery(state.recovery_snapshot(), copy.deepcopy(history))
        self.assertEqual(restored.project, _init_state())
        self.assertEqual(restored.operations, 0)
        self.assertEqual(restored.recovery_snapshot(), [5])
        self.assertFalse(restored.recover_overflow())

    def test_restore_recovery_rejects_bad_marks(self):
        history = [_turn(1, {"action": "project_init"}, {"status": "accepted", "project_state": _init_state()})]
        for bad in ([2], [0], [1, 1], "1", [True]):
            with self.assertRaises(AgentError):
                ProjectState().restore_recovery(bad, copy.deepcopy(history))


if __name__ == "__main__":
    unittest.main()
