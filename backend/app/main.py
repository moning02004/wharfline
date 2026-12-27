import logging
import os
from contextlib import asynccontextmanager

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, union

from . import agentproto, authn, crypto
from . import models as m
from .db import SessionLocal, engine
from .prestart import alembic_config
from . import githooks, notify
from .ai import provider as ai_provider
from .ops import loop as ops_loop
from .routers import admin, agent, ai, auth, deploy, easy, envs, integrations, kubernetes, mcp, notifications, ops, resources
from .runner import mark_interrupted, resume_queued

log = logging.getLogger("wharfline")


def check_schema() -> None:
    """Schema changes go through Alembic (the `migrate` service), never on API start."""
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    if current != head:
        raise RuntimeError(f"database is at revision {current}, expected {head}. Run `python -m app.prestart` first.")


def check_keys() -> None:
    """Refuse to start without a master key, or if stored data needs a key that is not loaded."""
    ring = crypto.keyring()
    with SessionLocal() as db:
        used = set(db.scalars(union(*(select(t.kek_id).where(t.kek_id.is_not(None)) for t in (m.EnvSet, m.EnvVersion, m.JobSecretVars, m.Key, m.Registry, m.Member, m.Cluster)))))
        hook_secret = githooks.secret_envelope(db)
        if hook_secret:
            used.add(hook_secret.kek_id)
        notify_secret = notify.secret_envelope(db)
        if notify_secret:
            used.add(notify_secret.kek_id)
        ai_secret = ai_provider.secret_envelope(db)
        if ai_secret:
            used.add(ai_secret.kek_id)
        signing = agentproto.envelope(db)
        if signing:
            used.add(signing.kek_id)
        used |= set(db.scalars(select(m.RunArtifact.kek_id).where(m.RunArtifact.kek_id.is_not(None))))
    missing = used - set(ring.ids)
    if missing:
        raise RuntimeError(f"encrypted data uses master key(s) {sorted(missing)} that are not loaded")
    log.info("master keys ok (active: %s)", ring.active_id)


@asynccontextmanager
async def lifespan(_: FastAPI):
    check_schema()
    check_keys()
    with SessionLocal() as db:
        mark_interrupted(db)
    resume_queued()
    if ops_loop.enabled():
        ops_loop.LOOP.start()  # notices problems and acts on them (app/ops)
    try:
        yield
    finally:
        await ops_loop.LOOP.stop()


app = FastAPI(title="Wharfline API", version="0.4.0", lifespan=lifespan)

app.add_middleware(authn.AuthMiddleware)  # added first, so CORS (added next) wraps it

origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

for r in (auth, deploy, easy, resources, envs, admin, integrations, notifications, ops, ai, mcp, agent, kubernetes):
    app.include_router(r.router)
app.include_router(integrations.hooks)


@app.exception_handler(crypto.CryptoError)
async def crypto_error(request: Request, exc: crypto.CryptoError):
    # Tampered rows or missing keys: log the detail, tell the client nothing about why.
    log.error("decryption failed on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(status_code=500, content={"detail": "암호화된 데이터를 읽을 수 없어요. 관리자에게 알려 주세요."})


@app.get("/healthz")
@app.get("/api/healthz")  # same check through the frontend proxy, e.g. from a deploy script
def healthz():
    return {"ok": True}


@app.get("/api/healthz/ops")
def healthz_ops():
    """For an outside uptime check: is the loop that notices problems (app/ops) still going round? 503 when it isn't."""
    h = ops_loop.LOOP.health()
    return JSONResponse(status_code=200 if h["ok"] else 503, content={"ok": h["ok"], "enabled": h["enabled"], "at": h["at"]})
