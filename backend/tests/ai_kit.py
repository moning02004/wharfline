"""Shared by the AI tests: a job of its own, a failed run with a log, and an AI that only writes down what it was sent."""

import time

from tests.conftest import builtin_job
from tests.ops_kit import add_run, change

NAME = "ai · kit"
IMAGE = "ghcr.io/acme/ai-kit"
SECRET = "Pa55-from-the-env-set"


def ai_settings(**values) -> None:
    from app import store as s
    from app.ai import provider
    from app.db import SessionLocal

    with SessionLocal() as db:
        s.set_setting(db, provider.SETTING, **{"on": False, "provider": "anthropic", "model": provider.DEFAULT_MODEL, "mcp": False, **values})
        provider.save_key(db, "")
        db.commit()


def make_job(client, **values) -> dict:
    from app import models as m
    from app.db import SessionLocal

    found = next((j for j in client.get("/api/jobs").json() if j["name"] == NAME), None)
    if not found:
        r = client.post("/api/jobs", json=builtin_job(NAME, "staging", f"{IMAGE}:v1.0.0"))
        assert r.status_code == 200, r.text
        found = r.json()
    with SessionLocal() as db:
        db.query(m.Run).filter(m.Run.job_id == found["id"]).delete()
        env = db.query(m.EnvSet).first()
        if ("AI_KIT", SECRET) not in [tuple(x) for x in env.get_vars()]:
            env.set_vars([*env.get_vars(), ["AI_KIT", SECRET]])
        db.commit()
    change("Job", found["id"], **{"tag_now": "v1.0.0", "protected": False, "last_status": "ok", "inventory": "staging", "editors": {}, **values})
    add_run(found, "ok", tag="v1.0.0", started_at=time.time() - 5000)
    return found


def failed(job: dict, *lines: str, kind: str = "change", tag: str = "v1.1.0", step: str = "상태 확인", **values) -> int:
    change("Job", job["id"], last_status="bad")
    return add_run(job, "bad", tag=tag, failure={"kind": kind, "step": step, "hosts": ["web-1"]}, log=[{"t": "line", "text": x, "c": ""} for x in lines], **values)


def count_runs(job: dict) -> int:
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        return db.query(m.Run).filter(m.Run.job_id == job["id"]).count()


def last_activity(n: int = 1) -> list:
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        return [(a.user, a.action, a.object, a.result) for a in db.query(m.Activity).order_by(m.Activity.id.desc()).limit(n)]
