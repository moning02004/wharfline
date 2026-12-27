"""The loop: every 15 seconds, and right after a run ends, look (detect), decide (actions.evaluate), tell people, and do
what the rules decided (act.run_due).

One instance runs it: whoever holds a Postgres advisory lock on a connection of its own. The lock goes with the
connection, so a dead leader is replaced by itself. For a leader that lost only its connection, the unique keys of
ops_events and ops_actions keep a second one from doing anything twice.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

from sqlalchemy import delete, text
from sqlalchemy.engine import Connection

from .. import models as m
from ..db import SessionLocal, engine
from ..ai import advice
from . import act, actions, detect

log = logging.getLogger("wharfline.ops")

EVERY = 15.0
SETTLE = 0.3  # a run's end wakes the loop; things that end together are looked at together
STUCK = 60.0
LOCK_ID = 0x5768_6F70  # pg_advisory_lock id ("Whop"); prestart's migration lock is another
KEEP = 180 * 86400.0
TIDY_EVERY = 3600.0


def enabled() -> bool:
    return os.environ.get("WHARFLINE_OPS_LOOP", "1") != "0"


class Leader:
    """The advisory lock and the connection that holds it."""

    def __init__(self) -> None:
        self.conn: Connection | None = None

    def hold(self) -> bool:
        try:
            if self.conn is None:
                conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
                if not conn.scalar(text("select pg_try_advisory_lock(:id)"), {"id": LOCK_ID}):
                    conn.close()
                    return False
                self.conn = conn
            else:
                self.conn.execute(text("select 1"))  # still the connection that took the lock?
            return True
        except Exception:  # noqa: BLE001
            log.warning("lost the connection that holds the ops lock", exc_info=True)
            self.release()
            return False

    def release(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None:
            conn.invalidate()  # really closed, not handed back to the pool with the lock on it
            conn.close()


def look(now: float, started: float) -> list[str]:
    """One round without the lock: detect, decide, tell. Returns the parts that failed; each stands alone."""
    bad: list[str] = []

    def part(name: str, fn: Any, *args: Any) -> None:
        try:
            with SessionLocal() as db:
                fn(db, *args)
                db.commit()
        except Exception:  # noqa: BLE001
            log.exception("ops: %s failed", name)
            bad.append(name)

    part("settle", act.settle, now)
    at = detect.Look(now=now, started=started)
    for d in detect.DETECTORS:
        part(d.__name__, d, at)
    part("evaluate", actions.evaluate, now)
    part("notices", actions.send_notices, now)
    part("advice", advice.start, now)  # after the messages: they never wait for an AI
    part("follow_up", advice.follow_up, now)
    return bad


def tidy(now: float) -> None:
    with SessionLocal() as db:
        db.execute(delete(m.OpsEvent).where(m.OpsEvent.state == "resolved", m.OpsEvent.resolved_at < now - KEEP))
        db.commit()


class Loop:
    def __init__(self) -> None:
        self.started = time.time()
        self.leader = Leader()
        self.task: asyncio.Task | None = None
        self.event: asyncio.Event | None = None
        self.running: asyncio.AbstractEventLoop | None = None
        self.last: dict[str, Any] = {}
        self.tidied = 0.0

    def start(self) -> None:
        self.started, self.running, self.event = time.time(), asyncio.get_running_loop(), asyncio.Event()
        self.task = self.running.create_task(self.run())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.task = self.running = self.event = None
        await asyncio.to_thread(self.leader.release)

    def wake(self) -> None:
        loop, ev = self.running, self.event
        if loop and ev and not loop.is_closed():
            loop.call_soon_threadsafe(ev.set)

    async def run(self) -> None:
        while True:
            t0 = time.time()
            try:
                leads = await asyncio.to_thread(self.leader.hold)
                bad = await asyncio.to_thread(look, t0, self.started) if leads else []
                if leads:
                    await act.run_due(t0)
                if leads and t0 - self.tidied > TIDY_EVERY:
                    await asyncio.to_thread(tidy, t0)
                    self.tidied = t0
                self.last = {"at": time.time(), "took": round(time.time() - t0, 2), "leader": leads, "failed": bad}
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the next round tries again
                log.exception("ops loop round failed")
            try:
                await asyncio.wait_for(self.event.wait(), EVERY)
                self.event.clear()
                await asyncio.sleep(SETTLE)
            except asyncio.TimeoutError:
                pass

    def health(self) -> dict[str, Any]:
        """{enabled, ok, at, took, leader, failed}: ok means it went round within the last minute."""
        at = self.last.get("at")
        ok = not enabled() or time.time() - (at or self.started) < STUCK
        return {"enabled": enabled(), "ok": ok, "at": at, "took": self.last.get("took"), "leader": self.last.get("leader"), "failed": self.last.get("failed") or []}


LOOP = Loop()


def wake() -> None:
    LOOP.wake()


def tick(now: float | None = None, started: float = 0.0) -> list[str]:
    """One round by hand (tests, the local demo)."""
    return look(time.time() if now is None else now, started)
