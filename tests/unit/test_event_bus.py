import asyncio

import pytest

from myclaude.core.bus.events import RunStartedEvent
from myclaude.core.events import EventBus, EventWriter


def started():
    return RunStartedEvent(run_id="r1", goal="demo", ts="now")


async def test_failing_observer_does_not_block_later_observers(caplog):
    bus = EventBus()
    received = []

    async def broken(event):
        raise RuntimeError("observer failed")

    async def record(event):
        received.append(event.type)

    bus.subscribe(broken)
    bus.subscribe(record)
    await bus.publish(started())
    assert received == ["run.started"]
    assert "run.started" in caplog.text


async def test_unsubscribe_during_dispatch_uses_a_stable_snapshot():
    bus = EventBus()
    calls = []

    async def once(event):
        calls.append("once")
        bus.unsubscribe(once)

    async def always(event):
        calls.append("always")

    bus.subscribe(once)
    bus.subscribe(always)
    await bus.publish(started())
    await bus.publish(started())
    assert calls == ["once", "always", "always"]


async def test_cancelled_handler_does_not_swallow_cancellation():
    bus = EventBus()

    async def cancel(event):
        raise asyncio.CancelledError

    bus.subscribe(cancel)
    with pytest.raises(asyncio.CancelledError):
        await bus.publish(started())


async def test_writer_detaches_on_exception_and_can_reopen(tmp_path):
    bus = EventBus()
    path = tmp_path / "events.jsonl"
    writer = EventWriter(path)
    with pytest.raises(RuntimeError):
        async with writer:
            writer.subscribe(bus)
            raise RuntimeError("run failed")
    async with writer:
        writer.subscribe(bus)
        await bus.publish(started())
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    assert bus.subscriber_count == 0
