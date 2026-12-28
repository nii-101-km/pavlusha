"""Stdlib tests for pavlusha.services.sleep_gate (synthetic data only).

Deterministic: synchronisation uses threading.Event and bounded joins
only -- no timing sleeps.  The clock is a mutable fake.
"""
import threading
import time
import unittest

from pavlusha.services.sleep_gate import SleepGate

TIMEOUT = 5.0


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def join_bounded(test, thread):
    thread.join(TIMEOUT)
    test.assertFalse(thread.is_alive(), "thread did not finish within bound")


class SleepGateTests(unittest.TestCase):
    def make_gate(self, idle_delay=10.0):
        clock = FakeClock()
        return SleepGate(idle_delay=idle_delay, clock=clock), clock

    # -- validation ------------------------------------------------------
    def test_validation(self):
        for bad in (-1, -0.5, float("nan"), float("inf"), True, "10", None):
            with self.assertRaises((TypeError, ValueError), msg=repr(bad)):
                SleepGate(idle_delay=bad, clock=FakeClock())
        with self.assertRaises(TypeError):
            SleepGate(clock=42)
        gate, _ = self.make_gate()
        with self.assertRaises(TypeError):
            gate.try_run(None)
        with self.assertRaises(TypeError):
            gate.try_run("not callable")
        # Zero delay is valid and runs immediately.
        gate0, _ = self.make_gate(idle_delay=0)
        self.assertEqual(gate0.try_run(lambda should_cancel: "ok"), "ok")

    # -- idle / basic ----------------------------------------------------
    def test_reused_context_balances_nested_exits(self):
        gate, clock = self.make_gate(1)
        ctx = gate.foreground()
        with ctx:
            with ctx:
                self.assertIsNone(gate.try_run(lambda stop: True))
            clock.advance(5)
            self.assertIsNone(gate.try_run(lambda stop: True))
        self.assertIsNone(gate.try_run(lambda stop: True))
        clock.advance(1)
        self.assertTrue(gate.try_run(lambda stop: True))

    def test_idle_delay_and_result(self):
        gate, clock = self.make_gate(idle_delay=10.0)
        calls = []
        def cb(should_cancel):
            calls.append(should_cancel())
            return "result"
        self.assertIsNone(gate.try_run(cb))  # not idle yet
        clock.advance(9.9)
        self.assertIsNone(gate.try_run(cb))
        clock.advance(0.1)  # exactly 10.0 elapsed
        self.assertEqual(gate.try_run(cb), "result")
        self.assertEqual(calls, [False])  # called once, not cancelled

    def test_foreground_exit_restarts_idle(self):
        gate, clock = self.make_gate(idle_delay=10.0)
        clock.advance(10.0)
        with gate.foreground():
            self.assertIsNone(gate.try_run(lambda sc: "x"))
        # Exit restarts idle even though 10s had elapsed before entry.
        self.assertIsNone(gate.try_run(lambda sc: "x"))
        clock.advance(10.0)
        self.assertEqual(gate.try_run(lambda sc: "x"), "x")

    def test_concurrent_foreground_allowed_and_last_exit_restarts(self):
        gate, clock = self.make_gate(idle_delay=10.0)
        clock.advance(10.0)
        with gate.foreground():
            with gate.foreground():
                self.assertIsNone(gate.try_run(lambda sc: "x"))
            # Inner exit is not the last: still blocked, idle not restarted yet.
            self.assertIsNone(gate.try_run(lambda sc: "x"))
        self.assertIsNone(gate.try_run(lambda sc: "x"))  # last exit restarted
        clock.advance(10.0)
        self.assertEqual(gate.try_run(lambda sc: "x"), "x")

    # -- exceptions / cleanup --------------------------------------------
    def test_exception_propagates_and_gate_recovers(self):
        gate, clock = self.make_gate(idle_delay=0)
        boom = RuntimeError("boom")
        def bad(should_cancel):
            raise boom
        with self.assertRaises(RuntimeError) as ctx:
            gate.try_run(bad)
        self.assertIs(ctx.exception, boom)
        self.assertFalse(gate.is_sleeping)
        self.assertEqual(gate.try_run(lambda sc: "after"), "after")

    def test_callback_runs_without_lock_and_can_call_pause(self):
        # If the lock were held during the callback, pause() would deadlock.
        gate, clock = self.make_gate(idle_delay=0)
        def cb(should_cancel):
            gate.pause()
            return "ran"
        self.assertEqual(gate.try_run(cb), "ran")
        self.assertTrue(gate.is_paused)

    # -- active sleep exclusion / reentrancy ------------------------------
    def test_second_try_run_skipped_while_active_and_reentrant_skipped(self):
        gate, clock = self.make_gate(idle_delay=0)
        entered = threading.Event()
        release = threading.Event()
        results = {}
        def cb(should_cancel):
            entered.set()
            # Re-entrant try_run from the callback itself: skipped, no deadlock.
            results["reentrant"] = gate.try_run(lambda sc: "nested")
            self.assertTrue(release.wait(TIMEOUT))
            return "outer"
        t = threading.Thread(target=lambda: results.__setitem__("outer", gate.try_run(cb)))
        t.start()
        self.assertTrue(entered.wait(TIMEOUT))
        self.assertIsNone(gate.try_run(lambda sc: "second"))
        release.set()
        join_bounded(self, t)
        self.assertEqual(results["outer"], "outer")
        self.assertIsNone(results["reentrant"])

    def test_foreground_from_sleep_callback_raises_instead_of_deadlocking(self):
        gate, clock = self.make_gate(idle_delay=0)
        def cb(should_cancel):
            with self.assertRaises(RuntimeError):
                with gate.foreground():
                    pass
            return "ok"
        self.assertEqual(gate.try_run(cb), "ok")

    # -- foreground cancels and waits for actual exit ---------------------
    def test_foreground_cancels_and_waits_for_exit(self):
        gate, clock = self.make_gate(idle_delay=0)
        entered = threading.Event()
        release = threading.Event()
        cancelled_seen = threading.Event()
        observed = {}
        def cb(should_cancel):
            entered.set()
            deadline = time.monotonic() + TIMEOUT
            while not should_cancel():
                if time.monotonic() >= deadline:
                    return
            cancelled_seen.set()
            self.assertTrue(release.wait(TIMEOUT))
            observed["cancelled_on_exit"] = should_cancel()
            return "sleep-done"
        sleep_thread = threading.Thread(target=lambda: gate.try_run(cb))
        sleep_thread.start()
        self.assertTrue(entered.wait(TIMEOUT))
        fg_entered = threading.Event()
        def fg():
            with gate.foreground():
                fg_entered.set()
        fg_thread = threading.Thread(target=fg)
        fg_thread.start()
        # Cancellation observed => foreground has reserved priority and
        # is waiting; it cannot enter until release lets the callback exit.
        self.assertTrue(cancelled_seen.wait(TIMEOUT))
        self.assertFalse(fg_entered.is_set())
        release.set()
        join_bounded(self, sleep_thread)
        join_bounded(self, fg_thread)
        self.assertTrue(fg_entered.is_set())
        self.assertTrue(observed["cancelled_on_exit"])

    def test_waiting_foreground_blocks_fresh_sleep(self):
        # Deterministic variant: foreground reserves priority, then a
        # second try_run (from main) must be skipped while the first
        # sleep is still blocked.  We prove reservation by checking
        # try_run is skipped after foreground thread has signalled it
        # is about to enter (via a hook-free approach: start foreground,
        # wait until sleep observes cancellation, then try_run).
        gate, clock = self.make_gate(idle_delay=0)
        entered = threading.Event()
        release = threading.Event()
        cancelled_seen = threading.Event()
        def cb(should_cancel):
            entered.set()
            deadline = time.monotonic() + TIMEOUT
            while not should_cancel():
                if time.monotonic() >= deadline:
                    return
            cancelled_seen.set()
            self.assertTrue(release.wait(TIMEOUT))
            return "done"
        sleep_thread = threading.Thread(target=lambda: gate.try_run(cb))
        sleep_thread.start()
        self.assertTrue(entered.wait(TIMEOUT))
        fg_entered = threading.Event()
        def fg():
            with gate.foreground():
                fg_entered.set()
        fg_thread = threading.Thread(target=fg)
        fg_thread.start()
        # Cancellation observed => foreground has reserved priority and
        # is waiting for this callback to exit.
        self.assertTrue(cancelled_seen.wait(TIMEOUT))
        self.assertIsNone(gate.try_run(lambda sc: "fresh"))
        self.assertFalse(fg_entered.is_set())
        release.set()
        join_bounded(self, sleep_thread)
        join_bounded(self, fg_thread)
        self.assertTrue(fg_entered.is_set())

    # -- pause / resume ----------------------------------------------------
    def test_pause_prevents_and_resume_resets_idle(self):
        gate, clock = self.make_gate(idle_delay=10.0)
        clock.advance(10.0)
        gate.pause()
        gate.pause()  # idempotent
        self.assertIsNone(gate.try_run(lambda sc: "x"))
        gate.resume()
        # Resume restarted idle: not eligible until another 10s.
        self.assertIsNone(gate.try_run(lambda sc: "x"))
        clock.advance(10.0)
        self.assertEqual(gate.try_run(lambda sc: "x"), "x")

    def test_pause_cancels_active_sleep(self):
        gate, clock = self.make_gate(idle_delay=0)
        entered = threading.Event()
        release = threading.Event()
        observed = {}
        def cb(should_cancel):
            entered.set()
            self.assertTrue(release.wait(TIMEOUT))
            observed["cancelled"] = should_cancel()
            return "done"
        t = threading.Thread(target=lambda: gate.try_run(cb))
        t.start()
        self.assertTrue(entered.wait(TIMEOUT))
        gate.pause()
        release.set()
        join_bounded(self, t)
        self.assertTrue(observed["cancelled"])
        self.assertIsNone(gate.try_run(lambda sc: "x"))  # still paused

    # -- close -------------------------------------------------------------
    def test_close_cancels_and_is_permanent(self):
        gate, clock = self.make_gate(idle_delay=0)
        entered = threading.Event()
        release = threading.Event()
        observed = {}
        def cb(should_cancel):
            entered.set()
            self.assertTrue(release.wait(TIMEOUT))
            observed["cancelled"] = should_cancel()
            return "done"
        t = threading.Thread(target=lambda: gate.try_run(cb))
        t.start()
        self.assertTrue(entered.wait(TIMEOUT))
        gate.close()
        gate.close()  # idempotent
        release.set()
        join_bounded(self, t)
        self.assertTrue(observed["cancelled"])
        self.assertTrue(gate.is_closed)
        self.assertIsNone(gate.try_run(lambda sc: "x"))
        gate.resume()  # must not revive a closed gate
        self.assertIsNone(gate.try_run(lambda sc: "x"))

    # -- cancellation isolation --------------------------------------------
    def test_cancellation_flag_isolated_per_run(self):
        gate, clock = self.make_gate(idle_delay=0)
        flags = []
        def first(should_cancel):
            flags.append(should_cancel())
            gate.pause()  # cancels this run only
            flags.append(should_cancel())
            return "first"
        self.assertEqual(gate.try_run(first), "first")
        gate.resume()
        def second(should_cancel):
            flags.append(should_cancel())
            return "second"
        self.assertEqual(gate.try_run(second), "second")
        self.assertEqual(flags, [False, True, False])

    def test_multiple_waiters_all_enter_after_sleep_exits(self):
        gate, clock = self.make_gate(idle_delay=0)
        entered = threading.Event()
        release = threading.Event()
        def cb(should_cancel):
            entered.set()
            self.assertTrue(release.wait(TIMEOUT))
            return "done"
        sleep_thread = threading.Thread(target=lambda: gate.try_run(cb))
        sleep_thread.start()
        self.assertTrue(entered.wait(TIMEOUT))
        entered_fg = []
        def fg(name):
            with gate.foreground():
                entered_fg.append(name)
        threads = [threading.Thread(target=fg, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        release.set()
        join_bounded(self, sleep_thread)
        for t in threads:
            join_bounded(self, t)
        self.assertEqual(sorted(entered_fg), [0, 1, 2])


if __name__ == "__main__":
    unittest.main()
