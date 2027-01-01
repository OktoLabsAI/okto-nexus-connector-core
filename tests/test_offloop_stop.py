"""The journal worker always ends, and no caller waits on it without a limit."""
import asyncio
import threading
import time

import pytest

from nexus_connector_core.offloop import ExecutorClosed, ExecutorFull, OffLoopExecutor


class PausedFlag:
    """The stop flag of the worker. It holds the worker after its last look before it sleeps."""

    def __init__(self, flag):
        self.flag, self.asked, self.go, self.looks = flag, threading.Event(), threading.Event(), 0

    def is_set(self):
        answer = self.flag.is_set()
        if threading.current_thread().name == "t-stop":
            self.looks += 1
            if self.looks == 2:
                self.asked.set()
                self.go.wait(5)
        return answer

    def set(self):
        self.flag.set()


def test_stop_reaches_a_worker_that_is_about_to_sleep():
    executor = OffLoopExecutor(name="t-stop")
    flag = executor._stop = PausedFlag(executor._stop)
    executor.start(object)
    assert flag.asked.wait(2)
    executor.request_stop()
    flag.go.set()
    try:
        assert executor.join(2)
    finally:
        with executor._cond:
            executor._cond.notify_all()


def test_work_that_meets_the_stop_is_done_or_refused():
    executor = OffLoopExecutor(name="t-late")
    executor.start(object)
    check, answers = executor._check_open, []

    def stopped_after_the_check():
        check()
        # Another thread stops the worker here, unless the lock forbids it.
        stopper = threading.Thread(target=lambda: executor.close(timeout=5))
        stopper.start()
        stopper.join(.3)

    async def run():
        executor._check_open = stopped_after_the_check
        try:
            answers.append(await asyncio.wait_for(executor.submit(lambda resource: "done"), 2))
        except ExecutorClosed:
            answers.append("refused")
    asyncio.run(run())
    assert answers[0] in ("done", "refused")


def test_run_sync_does_not_wait_without_end_for_a_full_queue():
    executor = OffLoopExecutor(name="t-full", normal_capacity=1)
    release, started, outcome = threading.Event(), threading.Event(), []
    executor.start(object)
    executor.submit_nowait(lambda resource: (started.set(), release.wait(20)))
    assert started.wait(2)
    executor.submit_nowait(lambda resource: None)

    def call():
        begin = time.monotonic()
        with pytest.raises((ExecutorFull, TimeoutError)):
            executor.run_sync(lambda resource: None, timeout=.2)
        outcome.append(time.monotonic() - begin)
    caller = threading.Thread(target=call)
    caller.start()
    caller.join(3)
    try:
        assert outcome and outcome[0] < 2
    finally:
        release.set()
        caller.join(5)
        executor.close()
