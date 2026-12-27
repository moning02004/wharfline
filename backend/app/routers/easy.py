"""Screens for people who don't do this for a living: 배포 전 확인 and 서비스."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import models as m
from .. import preflight, services
from .. import store as s
from ..db import get_db
from ..deps import require, require_login, viewer
from .deploy import all_jobs, seen_job

router = APIRouter(prefix="/api", tags=["easy"], dependencies=[Depends(require_login)])


class PreflightIn(BaseModel):
    tag: str = "latest"
    groups: list[str] = []
    extraTags: dict[str, str] = {}


@router.post("/jobs/{job_id}/preflight", dependencies=[Depends(require("run"))])
async def look_ahead(job_id: str, body: PreflightIn, db: Session = Depends(get_db)):
    """What this deploy would change and whether it can work. Changes nothing."""
    me = s.current_member(db)
    job = seen_job(db, job_id, me)
    tag = body.tag.strip() or "latest"
    extra = {k: v.strip() for k, v in body.extraTags.items() if v.strip()}
    found = await preflight.checks(db, job, body.groups, tag, extra)
    return {"changes": preflight.changes(db, job, body.groups, tag, extra, me), "checks": found, "blocked": any(x["state"] == "block" for x in found)}


@router.get("/services")
def list_services(db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    return services.view(all_jobs(db, who))
