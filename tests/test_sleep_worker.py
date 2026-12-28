import unittest.mock
import threading
import unittest

from pavlusha.services.sleep_gate import SleepGate
from pavlusha.services.sleep_worker import SleepWorker

TIMEOUT = 5.0


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def wait_for(test, predicate, timeout=TIMEOUT, msg="condition not met"):
    deadline = threading.Event()
    # Poll with bounded waits; predicate is cheap and side-effect free.
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        deadline.wait(0.005)
    test.fail(msg)


class SleepWorkerTests(unittest.TestCase):
    def setUp(self):
        self._workers = []
        self._baseline_threads = threading.active_count()

    def tearDown(self):
        for w in self._workers:
            try:
                w.close(timeout=TIMEOUT)
            except Exception:
                pass
        # No thread leaks: all worker threads must be gone.
        wait_for(self, lambda: threading.active_count() <= self._baseline_threads,
                 msg="worker thread leaked")

    def make_worker(self, cycle, idle_delay=0.0, poll_interval=0.01, join_timeout=TIMEOUT):
        clock = FakeClock()
        gate = SleepGate(idle_delay=idle_delay, clock=clock)
        worker = SleepWorker(gate, cycle, poll_interval=poll_interval,
                             join_timeout=join_timeout)
        self._workers.append(worker)
        return worker, gate, clock

    # -- construction / start -------------------------------------------
    def test_no_thread_on_construction_and_duplicate_start(self):
        before = threading.active_count()
        worker, _, _ = self.make_worker(lambda should_cancel: None)
        self.assertEqual(threading.active_count(), before)
        self.assertEqual(worker.status, "not_started")
        self.assertFalse(worker.is_running)
        worker.start()
        self.assertTrue(worker.is_running)
        with self.assertRaises(RuntimeError):
            worker.start()
        worker.close()
        with self.assertRaises(RuntimeError):
            worker.start()

    def test_failed_start_can_retry(self):
        worker, _, _ = self.make_worker(lambda stop: None)
        with unittest.mock.patch.object(threading.Thread, "start", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                worker.start()
        self.assertFalse(worker.is_started)
        self.assertEqual(worker.status, "not_started")
        worker.start()
        self.assertTrue(worker.close())

    def test_gate_error_is_not_retried(self):
        worker, gate, _ = self.make_worker(lambda stop: None)
        with unittest.mock.patch.object(gate, "try_run", side_effect=RuntimeError) as attempt:
            worker.start()
            worker.request()
            wait_for(self, lambda: worker.status == "error")
            self.assertFalse(worker.pending)
            attempt.assert_called_once()

    def test_concurrent_start_close(self):
        worker, _, _ = self.make_worker(lambda stop: None)
        barrier = threading.Barrier(2)
        def launch():
            barrier.wait(TIMEOUT)
            try:
                worker.start()
            except RuntimeError:
                if not worker.is_closed:
                    raise
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(launch)
            barrier.wait(TIMEOUT)
            self.assertTrue(worker.close())
            future.result(timeout=TIMEOUT)
        self.assertFalse(worker.is_running)
        self.assertTrue(worker.is_closed)

    def test_validation(self):
        gate = SleepGate(idle_delay=0, clock=FakeClock())
        with self.assertRaises(TypeError):
            SleepWorker(None, lambda sc: None)
        with self.assertRaises(TypeError):
            SleepWorker(gate, None)
        with self.assertRaises(ValueError):
            SleepWorker(gate, lambda sc: None, poll_interval=0)
        with self.assertRaises(ValueError):
            SleepWorker(gate, lambda sc: None, join_timeout=-1)

    # -- explicit requests only ------------------------------------------
    def test_no_cycle_without_request_and_request_before_start(self):
        calls = []
        worker, _, _ = self.make_worker(lambda sc: calls.append(1))
        self.assertTrue(worker.request())  # held before start
        worker.start()
        wait_for(self, lambda: len(calls) == 1 and not worker.pending)
        self.assertEqual(worker.last_outcome, "completed")
        # No self-rescheduling: no further calls without a request.
        self.assertFalse(worker.pending)

    def test_coalescing_during_active_cycle(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []
        def cycle(should_cancel):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                release.wait(TIMEOUT)
        worker, _, _ = self.make_worker(cycle)
        worker.start()
        self.assertTrue(worker.request())
        self.assertTrue(entered.wait(TIMEOUT))
        self.assertTrue(worker.request())
        self.assertTrue(worker.request())  # coalesced into the one pending
        release.set()
        wait_for(self, lambda: len(calls) == 2 and not worker.pending)

    # -- gate behaviour ---------------------------------------------------
    def test_idle_delay_skip_is_not_lost(self):
        calls = []
        worker, _, clock = self.make_worker(lambda sc: calls.append(1), idle_delay=10.0)
        worker.start()
        self.assertTrue(worker.request())
        clock.advance(9.0)
        # Give the worker several poll cycles; it must not run yet.
        self.assertTrue(worker.pending)
        clock.advance(1.0)
        wait_for(self, lambda: len(calls) == 1)

    def test_foreground_blocks_and_exit_restarts_idle(self):
        calls = []
        worker, gate, clock = self.make_worker(lambda sc: calls.append(1), idle_delay=10.0)
        worker.start()
        clock.advance(10.0)
        with gate.foreground():
            self.assertTrue(worker.request())
            clock.advance(10.0)
            self.assertTrue(worker.pending)
        # Exit restarts idle: 10s must elapse again.
        clock.advance(9.0)
        self.assertTrue(worker.pending)
        clock.advance(1.0)
        wait_for(self, lambda: len(calls) == 1)

    def test_pause_blocks_and_resume_restarts_idle(self):
        calls = []
        worker, gate, clock = self.make_worker(lambda sc: calls.append(1), idle_delay=10.0)
        worker.start()
        clock.advance(10.0)
        gate.pause()
        self.assertTrue(worker.request())
        clock.advance(10.0)
        self.assertTrue(worker.pending)
        gate.resume()
        clock.advance(9.0)
        self.assertTrue(worker.pending)
        clock.advance(1.0)
        wait_for(self, lambda: len(calls) == 1)

    def test_callback_runs_outside_locks_and_can_pause(self):
        calls = []
        holder = {}
        def cycle(should_cancel):
            calls.append(1)
            holder["gate"].pause()  # would deadlock if gate lock held
            return "ok"
        worker, gate, _ = self.make_worker(cycle)
        holder["gate"] = gate
        worker.start()
        worker.request()
        wait_for(self, lambda: len(calls) == 1 and worker.last_outcome == "completed")
        gate.resume()

    # -- errors ------------------------------------------------------------
    def test_exception_no_retry_and_generic_status(self):
        calls = []
        def bad(should_cancel):
            calls.append(1)
            raise ValueError("secret-detail")
        worker, _, _ = self.make_worker(bad)
        worker.start()
        worker.request()
        wait_for(self, lambda: worker.last_outcome == "error")
        self.assertEqual(len(calls), 1)  # no automatic retry
        self.assertEqual(worker.status, "error")
        self.assertNotIn("secret-detail", repr(worker.status))
        self.assertNotIn("secret-detail", repr(worker.last_outcome))

    # -- close -------------------------------------------------------------
    def test_close_cancels_active_and_blocks_future_requests(self):
        entered = threading.Event()
        def cycle(should_cancel):
            entered.set()
            while not should_cancel():
                threading.Event().wait(0.005)
        worker, _, _ = self.make_worker(cycle)
        worker.start()
        worker.request()
        self.assertTrue(entered.wait(TIMEOUT))
        self.assertTrue(worker.close(timeout=TIMEOUT))
        self.assertFalse(worker.request())
        self.assertEqual(worker.status, "closed")
        self.assertFalse(worker.is_running)

    def test_close_timeout_then_retry(self):
        entered = threading.Event()
        release = threading.Event()
        def stubborn(should_cancel):
            entered.set()
            release.wait(TIMEOUT)  # ignores should_cancel
        worker, _, _ = self.make_worker(stubborn)
        worker.start()
        worker.request()
        self.assertTrue(entered.wait(TIMEOUT))
        with self.assertRaises(TimeoutError):
            worker.close(timeout=0.2)
        self.assertFalse(worker.request())
        release.set()
        self.assertTrue(worker.close(timeout=TIMEOUT))  # join retry
        self.assertFalse(worker.is_running)

    def test_close_from_worker_thread_does_not_deadlock(self):
        holder = {}
        results = []
        def cycle(should_cancel):
            results.append(holder["worker"].close(timeout=TIMEOUT))
        worker, _, _ = self.make_worker(cycle)
        holder["worker"] = worker
        worker.start()
        worker.request()
        wait_for(self, lambda: len(results) == 1)
        self.assertEqual(results, [False])  # signalled only, no self-join
        self.assertTrue(worker.close(timeout=TIMEOUT))

    def test_close_before_start(self):
        worker, _, _ = self.make_worker(lambda sc: None)
        self.assertTrue(worker.close())
        self.assertFalse(worker.request())
        with self.assertRaises(RuntimeError):
            worker.start()


if __name__ == "__main__":
    unittest.main()
