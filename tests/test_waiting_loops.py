"""A loop that waits with a time limit ends when it is cancelled, and does not hold the event loop.

``asyncio.wait_for`` of Python 3.11 loses a cancellation that arrives when its wait has just ended.
"""
import asyncio
from contextlib import asynccontextmanager

import pytest

from nexus_connector_core import (CapacityRetryWaiter, EventCursor, IndependentInventoryObserver,
                                  LaunchIntent, OpenOperation, SessionKey, ShutdownPolicy)
from nexus_connector_core.automation import _wait
from nexus_connector_core.journal import SQLiteJournal
from tests.test_pc02_containment import ContainNative, Factory, FakeClock, _context, _runtime

#: The cancellation arrives this many turns of the event loop after the wait ended.
turns = pytest.mark.parametrize("turns", range(5))


@asynccontextmanager
async def opened(tmp_path):
    journal, clock = SQLiteJournal(tmp_path / "journal.db"), FakeClock()
    runtime = _runtime(tmp_path, journal, Factory(ContainNative()), clock)
    authority = _context(clock.monotonic() + 30)
    prepared = await runtime.prepare(LaunchIntent("agent", "ws", "codex_app_server"), authority)
    await runtime.open(OpenOperation("open", "session", "epoch", prepared), authority)
    try:
        yield runtime
    finally:
        await runtime.shutdown(ShutdownPolicy(.1, .1))
        journal.close()


async def cancel(task, turns):
    for _ in range(turns):
        await asyncio.sleep(0)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=1)
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=1)
    assert done, "the loop went on after its cancellation"


@turns
def test_event_reader_keeps_its_cancellation(tmp_path, turns):
    async def run():
        async with opened(tmp_path) as runtime:
            async def read():
                async for _ in runtime.events(EventCursor("srv", "exe", "session", "epoch")):
                    pass
            task = asyncio.create_task(read())
            await asyncio.sleep(.05)
            async with runtime._event_changed:
                runtime._event_changed.notify_all()
            await cancel(task, turns)
    asyncio.run(run())


@turns
def test_automation_pause_keeps_its_cancellation(turns):
    async def run():
        stop = asyncio.Event()

        async def loop():
            while True:
                await _wait(stop, 5)
                await asyncio.sleep(.01)
        task = asyncio.create_task(loop())
        await asyncio.sleep(.02)
        stop.set()
        await cancel(task, turns)
    asyncio.run(run())


@turns
def test_inventory_observer_keeps_its_cancellation(turns):
    async def run():
        async def observe(adapter, cancel_requested):
            raise RuntimeError
        observer = IndependentInventoryObserver(observe, refresh_seconds=3600, retry_seconds=3600,
                                                max_retry_seconds=3600)
        observer.start()
        await asyncio.sleep(.05)
        observer.request_refresh()
        await cancel(next(iter(observer._tasks.values())), turns)
        observer.begin_shutdown()
        await asyncio.wait(set(observer._tasks.values()), timeout=1)
    asyncio.run(run())


@turns
def test_capacity_observer_keeps_its_cancellation(turns):
    async def run():
        async def revision():
            return 1
        waiter = CapacityRetryWaiter(revision, poll_seconds=5, recheck_seconds=5)

        async def work():
            while await waiter.wait(waiter.version):
                pass
        working = asyncio.create_task(work())
        await asyncio.sleep(.02)
        waiter._stop.set()
        waiter._stop.clear()
        await cancel(waiter._monitor, turns)
        waiter.stop()
        await working
    asyncio.run(run())


@pytest.mark.parametrize("second", [.3, 3])
def test_second_stop_request_does_not_hold_the_event_loop(tmp_path, second):
    """A close waits for its limit. Then a shutdown asks for the same session."""
    async def run():
        async with opened(tmp_path) as runtime:
            key = SessionKey("srv", "exe", "session")
            binding, loop = runtime._sessions[key], asyncio.get_running_loop()
            started = loop.time()
            runtime._schedule_force(key, binding, started + .8)
            await asyncio.sleep(.02)
            runtime._schedule_force(key, binding, started + second)
            await asyncio.sleep(.02)
            assert loop.time() - started < .25
            assert not binding.force_task.done()
            await asyncio.wait_for(binding.force_started.wait(), 2)
            assert loop.time() - started >= min(second, .8) - .05  # The clock of Windows has steps of 16 ms.
            assert binding.native.forced
    asyncio.run(run())
