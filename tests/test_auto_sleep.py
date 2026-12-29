import threading
import time
import unittest

from pavlusha_web.auto_sleep import AutoSleep

A = "a" * 32
B = "b" * 32
C = "c" * 32


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class AutoSleepTests(unittest.TestCase):
    def setUp(self):
        self._schedulers = []

    def tearDown(self):
        for sched in self._schedulers:
            sched.close()
            sched.join(timeout=2)

    def make(self, seconds=0.1, busy=None, dispatch=None):
        lock = threading.RLock()
        dispatched = []
        state = {"busy": False}
        if busy is None:
            busy = lambda: state["busy"]
        if dispatch is None:
            dispatch = lambda key: dispatched.append(key)
        sched = AutoSleep(lock, seconds, busy, dispatch)
        self._schedulers.append(sched)
        return sched, lock, dispatched, state

    def test_validation(self):
        lock = threading.RLock()
        for bad in (True, 0, -1, float("inf"), float("nan"), "1"):
            with self.assertRaises((TypeError, ValueError)):
                AutoSleep(lock, bad, lambda: False, lambda k: None)
        with self.assertRaises(TypeError):
            AutoSleep(lock, 0.1, None, lambda k: None)
        with self.assertRaises(TypeError):
            AutoSleep(lock, 0.1, lambda: False, None)
        sched, _, _, _ = self.make()
        for bad_key in ("A" * 32, "a" * 31, "g" * 32, 123, None):
            with self.assertRaises(ValueError):
                sched.enqueue(bad_key)
        self.assertEqual(sched.seconds, 0.1)
        self.assertFalse(sched.paused)

    def test_no_thread_until_start_and_start_once(self):
        sched, _, dispatched, _ = self.make()
        sched.enqueue(A)
        time.sleep(0.15)
        self.assertEqual(dispatched, [])
        sched.start()
        with self.assertRaises(RuntimeError):
            sched.start()
        self.assertTrue(wait_for(lambda: dispatched == [A]))

    def test_fifo_coalescing_and_spacing(self):
        sched, _, dispatched, _ = self.make(seconds=0.08)
        sched.start()
        sched.enqueue(A)
        sched.enqueue(A)
        sched.enqueue(B)
        self.assertTrue(sched.queued(A))
        self.assertTrue(wait_for(lambda: dispatched == [A]))
        # Second dispatch must be spaced by a full delay.
        time.sleep(0.03)
        self.assertEqual(dispatched, [A])
        self.assertTrue(wait_for(lambda: dispatched == [A, B]))
        self.assertFalse(sched.queued(A))

    def test_pause_resume_resets_delay(self):
        sched, _, dispatched, _ = self.make(seconds=0.1)
        sched.start()
        sched.enqueue(A)
        sched.pause()
        self.assertTrue(sched.paused)
        time.sleep(0.15)
        self.assertEqual(dispatched, [])
        sched.resume()
        self.assertFalse(sched.paused)
        time.sleep(0.05)
        self.assertEqual(dispatched, [])  # full delay from resume
        self.assertTrue(wait_for(lambda: dispatched == [A]))

    def test_busy_blocks_until_activity(self):
        sched, _, dispatched, state = self.make(seconds=0.08)
        state["busy"] = True
        sched.start()
        sched.enqueue(A)
        time.sleep(0.15)
        self.assertEqual(dispatched, [])
        state["busy"] = False
        sched.activity()
        self.assertTrue(wait_for(lambda: dispatched == [A]))

    def test_activity_resets_idle_deadline(self):
        sched, _, dispatched, _ = self.make(seconds=0.12)
        sched.start()
        sched.enqueue(A)
        time.sleep(0.07)
        sched.activity()
        time.sleep(0.07)
        self.assertEqual(dispatched, [])
        self.assertTrue(wait_for(lambda: dispatched == [A]))

    def test_discard_and_usable_under_lock(self):
        sched, lock, dispatched, _ = self.make(seconds=0.08)
        sched.start()
        with lock:
            sched.enqueue(A)
            sched.enqueue(B)
            sched.discard(A)
            self.assertFalse(sched.queued(A))
            self.assertTrue(sched.queued(B))
        self.assertTrue(wait_for(lambda: dispatched == [B]))

    def test_close_idempotent_nonblocking_under_lock_and_join(self):
        sched, lock, dispatched, _ = self.make(seconds=0.08)
        sched.start()
        sched.enqueue(A)
        with lock:
            sched.close()
            sched.close()
        sched.join(timeout=2)
        self.assertFalse(sched._thread.is_alive())
        self.assertFalse(sched.queued(A))
        time.sleep(0.12)
        self.assertEqual(dispatched, [])

    def test_dispatch_exception_no_retry_and_survives(self):
        calls = []
        def dispatch(key):
            calls.append(key)
            if key == A:
                raise RuntimeError("boom")
        sched, _, _, _ = self.make(seconds=0.08, dispatch=dispatch)
        sched.start()
        sched.enqueue(A)
        sched.enqueue(B)
        self.assertTrue(wait_for(lambda: calls == [A, B]))
        time.sleep(0.12)
        self.assertEqual(calls, [A, B])  # A not retried
        self.assertTrue(sched._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
