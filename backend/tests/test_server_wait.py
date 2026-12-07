"""A server takes one deploy at a time: a run that needs a busy server waits for it instead of failing there."""

import asyncio
from types import SimpleNamespace

from app import executor


class Lines:
    def __init__(self):
        self.lines = []

    def line(self, cls, text):
        self.lines.append((cls, text))


def test_a_run_waits_for_a_busy_server_then_takes_all_of_its_servers(monkeypatch):
    monkeypatch.setattr(executor, "BUSY_TICK", 0.01)
    monkeypatch.setattr(executor, "BUSY", {"host:1": 7})
    plan = SimpleNamespace(no=8)
    targets = [SimpleNamespace(addr="host:1", name="web-1"), SimpleNamespace(addr="host:2", name="web-2")]
    out = Lines()

    async def go():
        waiter = asyncio.create_task(executor.wait_servers(plan, targets, out))
        await asyncio.sleep(0.05)
        assert not waiter.done() and "host:2" not in executor.BUSY  # nothing taken while one is busy
        del executor.BUSY["host:1"]  # run #7 ends
        await asyncio.wait_for(waiter, 1)

    asyncio.run(go())
    assert executor.BUSY == {"host:1": 8, "host:2": 8}
    text = "\n".join(t for _, t in out.lines)
    assert "대기: [web-1] 실행 #7" in text and "이어서 배포해요" in text


def test_a_cancel_stops_the_wait(monkeypatch):
    monkeypatch.setattr(executor, "BUSY_TICK", 0.01)
    monkeypatch.setattr(executor, "BUSY", {"host:1": 7})

    async def go():
        waiter = asyncio.create_task(executor.wait_servers(SimpleNamespace(no=8), [SimpleNamespace(addr="host:1", name="w")], Lines()))
        await asyncio.sleep(0.03)
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert executor.BUSY == {"host:1": 7}
