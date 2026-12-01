"""Where a commit is on its way out: built? deployed? — for GET /api/hooks/status.

Someone who pushed (often from a local Claude app, not a developer) asks with the repo and the commit,
and gets one `state` plus the links of the deployed service:

  no_build          no build of it reported yet (the Git host may not have called yet)
  building          the CI build runs
  build_failed      the build failed or was cancelled                             (done)
  waiting_deploy    built; an auto-deploy is queued (it starts ~20 s later, or after the run playing now)
  waiting_approval  a protected job's deploy waits for an Owner/Admin
  deploying         the deploy runs
  deployed          every deploy it started succeeded                             (done, ok)
  deploy_failed     a deploy failed, was cancelled or rejected                    (done)
  no_deploy         built, but no job deploys it automatically                    (done)
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import githooks
from . import models as m
from . import runner

WAIT_WINDOW = 600  # a successful build with nothing queued after this long deploys nothing
RUN_DONE = {"ok": "ok", "bad": "failed", "cancel": "cancelled", "rejected": "rejected"}


def related_jobs(db: Session, repo: str) -> list[m.Job]:
    """Jobs that follow the repo, and jobs whose image (main or extra) that repo builds."""
    refs = set(db.scalars(select(m.Image.ref).where(m.Image.source_repo == repo)))
    out = []
    for job in db.scalars(select(m.Job).order_by(m.Job.ord)):
        if job.build_repo == repo or (not job.build_repo and (job.image in refs or any(x["ref"] in refs for x in job.extra_images or []))):
            out.append(job)
    return out


def _deploys_automatically(job: m.Job, b: m.Build) -> bool:
    """Would this build's success start the job (integrations.auto_deploy / auto_deploy_build)?"""
    if not job.hook or githooks.is_test_tag(b.tag):
        return False
    if job.build_repo:
        return (not job.build_branch or job.build_branch == b.branch) and (not b.tag or githooks.tag_matches(job.hook_rule or "v", b.tag))
    return bool(b.tag) and githooks.tag_matches(job.hook_rule or "v", b.tag)


def _find_build(db: Session, repo: str, sha: str | None, branch: str | None) -> m.Build | None:
    q = select(m.Build).where(m.Build.repo == repo)
    if sha:
        q = q.where(m.Build.sha.startswith(sha))
    elif branch:
        q = q.where(m.Build.branch == branch)
    return db.scalar(q.order_by(m.Build.started_at.desc(), m.Build.id.desc()).limit(1))


def _runs_of(db: Session, b: m.Build, jobs: list[m.Job]) -> list[m.Run]:
    """Runs this build started: those that keep its id, and (made before runs kept it) auto-deploys of its tag after it."""
    cond = [m.Run.build_id == b.id]
    if b.tag and jobs:
        cond.append((m.Run.build_id.is_(None)) & (m.Run.tag == b.tag) & (m.Run.job_id.in_([j.id for j in jobs]))
                    & (m.Run.started_at >= b.started_at) & (m.Run.requested_by.is_(None)))
    runs = db.scalars(select(m.Run).where(or_(*cond)).order_by(m.Run.no.desc())).all()
    latest: dict[str, m.Run] = {}
    for r in runs:  # newest first: one per job
        latest.setdefault(r.job_id, r)
    return list(latest.values())


def links_of(jobs: list[m.Job]) -> list[dict[str, str]]:
    seen, out = set(), []
    for j in jobs:
        for x in j.links or []:
            if x["url"] not in seen:
                seen.add(x["url"])
                out.append({"name": x["name"], "url": x["url"], "job": j.name})
    return out


def commit_status(db: Session, repo: str, sha: str | None = None, branch: str | None = None) -> dict[str, Any]:
    repo, sha = repo.lower(), (sha or "").strip().lower() or None
    jobs = related_jobs(db, repo)
    b = _find_build(db, repo, sha, branch)
    out: dict[str, Any] = {"repo": repo, "sha": sha, "build": None, "deploys": [], "links": links_of(jobs),
                           "jobs": [{"id": j.id, "name": j.name, "autoDeploy": j.hook} for j in jobs]}

    def done(state: str, message: str, finished: bool, ok: bool = False) -> dict[str, Any]:
        return out | {"state": state, "message": message, "done": finished, "ok": ok}

    if not b:
        what = f"커밋 {sha[:8]}" if sha else f"{branch} 브랜치" if branch else repo
        return done("no_build", f"{what}의 빌드 소식이 아직 없어요. push 직후라면 잠시 뒤 다시 물어봐 주세요.", False)
    out["build"] = {"id": b.id, "number": b.run_number or b.run_id, "status": b.status, "step": b.step, "branch": b.branch,
                    "sha": b.sha, "tag": b.tag, "url": b.url, "startedAt": b.started_at, "updatedAt": b.updated_at}
    label = f"빌드 #{b.run_number or b.run_id}"
    if b.active:
        return done("building", f"{label} 진행 중이에요{f' ({b.step})' if b.step else ''}.", False)
    if b.status != "success":
        return done("build_failed", f"{label}이(가) {'취소됐어요' if b.status == 'cancelled' else '실패했어요'}. 배포하지 않아요.", True)

    names = {j.id: j for j in jobs}
    runs = _runs_of(db, b, jobs)
    out["deploys"] = [{"job": r.job, "jobId": r.job_id, "no": r.no, "status": RUN_DONE.get(r.status, r.status), "tag": r.tag,
                       "startedAt": r.started_at, "links": [dict(x) for x in (names[r.job_id].links if r.job_id in names else None) or []]}
                      for r in runs]
    deployed_jobs = [names[r.job_id] for r in runs if r.job_id in names]
    if deployed_jobs:
        out["links"] = links_of(deployed_jobs)
    expected = [j for j in jobs if _deploys_automatically(j, b)]
    waiting = [j for j in expected if j.id in runner.pending and j.id not in {r.job_id for r in runs}]
    if any(r.status == "run" for r in runs):
        return done("deploying", f"{label} 성공. 배포 중이에요.", False)
    if waiting or (not runs and expected and time.time() - b.updated_at < WAIT_WINDOW):
        return done("waiting_deploy", f"{label} 성공. 곧 자동 배포가 시작돼요.", False)
    if any(r.status == "approval" for r in runs):
        return done("waiting_approval", f"{label} 성공. 배포가 Owner나 Admin의 승인을 기다려요.", False)
    if not runs:
        return done("no_deploy", f"{label}은(는) 성공했지만 자동으로 배포하는 작업이 없어요.", True)
    bad = [r for r in runs if r.status != "ok"]
    if bad:
        return done("deploy_failed", "배포가 끝나지 못했어요: " + ", ".join(f"{r.job} #{r.no}" for r in bad), True)
    where = ", ".join(x["url"] for x in out["links"])
    return done("deployed", f"배포가 끝났어요{f': {where}' if where else ''}.", True, True)
