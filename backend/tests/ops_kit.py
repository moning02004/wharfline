"""Shared by the 자동 대응 tests: a clean slate, a clock moved by hand, and what was sent."""

import time

from sqlalchemy import delete, select

START = 200.0  # tests act as if Wharfline had been running this long already


def wipe() -> None:
    """No events, decisions or changed rules; ntfy on, so notices have somewhere to go."""
    from app import models as m
    from app import notify, runner
    from app import store as s
    from app.db import SessionLocal

    runner.pending.clear()
    with SessionLocal() as db:
        for t in (m.OpsAction, m.OpsEvent, m.OpsRule):
            db.execute(delete(t))
        for key in ("ops", notify.STATUS_SETTING):
            if row := db.get(m.Setting, key):
                db.delete(row)
        s.set_setting(db, notify.SETTING, ntfy={"on": True, "server": "https://ntfy.test", "topic": "ops"})
        # only what a test makes itself is looked at
        db.query(m.Run).filter(m.Run.status.in_(("queued", "approval", "run"))).update({"status": "cancel"})
        db.query(m.Host).update({"agent_seen": None})
        db.commit()


def tick(now: float | None = None, started: float | None = None) -> None:
    from app.ops import loop

    now = time.time() if now is None else now
    assert loop.tick(now, now - START * 10 if started is None else started) == []


def rows(model: str, **where) -> list:
    from app import models as m
    from app.db import SessionLocal

    t = getattr(m, model)
    with SessionLocal() as db:
        return list(db.scalars(select(t).filter_by(**where).order_by(t.id)))


def titles(sent: list) -> list[str]:
    return [body["title"] for url, body, _ in sent if "ntfy.test" in url]


def change(model: str, key, **values) -> None:
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        row = db.get(getattr(m, model), key)
        for k, v in values.items():
            setattr(row, k, v)
        db.commit()


def reachable_inventory(name: str = "ops-act-inv") -> str:
    """An inventory of its own whose servers all answer: the seeded ones collect servers other tests leave behind
    (waiting for an agent), and a rollback needs every server."""
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        if not db.scalar(select(m.Inventory).where(m.Inventory.name == name)):
            db.add(m.Inventory(id=name, name=name, key="staging-deploy", hosts=[
                m.Host(name=f"{name}-{n}", ip=f"10.9.0.{n}", port=22, ssh_user="deploy", grp="web", host_key="ok", status="on") for n in (1, 2)]))
            db.commit()
    return name


def add_run(job: dict, status: str, **values) -> int:
    from app import models as m
    from app.db import SessionLocal

    now = time.time()
    with SessionLocal() as db:
        no = db.scalar(select(m.run_no_seq.next_value()))
        db.add(m.Run(**{"no": no, "job": job["name"], "job_id": job["id"], "target": "전체", "tag": "1.27", "status": status, "by": "시스템", "trigger": "수동 실행",
                        "time": "방금", "duration": "-", "started_at": now, "origin": "manual", **values}))
        db.commit()
    return no


def set_mode(key: str, mode: str, **params) -> None:
    from app.db import SessionLocal
    from app.ops import rules

    with SessionLocal() as db:
        rules.save(db, key, mode, params, "test")
        db.commit()


def member(email: str, role: str) -> None:
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        if not db.get(m.Member, email):
            db.add(m.Member(email=email, name=email.split("@")[0], role=role, last="-"))
            db.commit()


def go(client, now: float | None = None) -> None:
    """A whole round: look and decide, then do it on the app's event loop."""
    from app.ops import act

    now = time.time() if now is None else now
    tick(now)
    client.portal.call(act.run_due, now)
    tick(now)


def last_action(action: str):
    found = [a for a in rows("OpsAction") if a.action == action]
    return found[-1] if found else None
