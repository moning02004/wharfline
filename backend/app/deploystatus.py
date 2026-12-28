"""Where a commit is on its way out: built? deployed? — for GET /api/hooks/status.

Someone who pushed (often from a local Claude app, not a developer) asks with the repo's address and the commit,
and gets one `state` plus the links of the deployed service:

  no_build          no build of it reported yet (the Git host may not have called yet)
  build_queued      the CI build waits for a runner (queued on the Git host)
  building          the CI build runs
  build_failed      the build failed or was cancelled                             (done)
  waiting_deploy    built; an auto-deploy is queued (it starts ~20 s later, or after the run playing now)
  waiting_approval  a protected job's deploy waits for an Owner/Admin
  deploying         the deploy runs
  deployed          every deploy it started succeeded                             (done, ok)
  deploy_failed     a deploy failed, was cancelled or rejected                    (done)
  superseded        another build's version was deployed instead; not a failure   (done, see supersededBy)
  partly_deployed   only some of its images or jobs were deployed, the others were superseded  (done)
  no_deploy         built, but no job deploys it automatically                    (done)

`deploys[].images` says what happened to each image the build brought.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import buildrepos, githooks
from . import models as m
from . import runner

STARTING = "빌드가 완료되어 배포가 진행중이에요."  # queued and running read as one step
WAIT_WINDOW = 600  # a successful build with nothing queued after this long deploys nothing
RUN_DONE = {"ok": "ok", "bad": "failed", "cancel": "cancelled", "rejected": "rejected"}


def _deploys_automatically(job: m.Job, b: m.Build) -> bool:
    """Would this build's success start the job (integrations.auto_deploy / auto_deploy_build)?"""
    if not job.hook or githooks.is_test_tag(b.tag) or buildrepos.paused(job.build_repos):
        return False
    def fits(tag: str) -> bool:
        return githooks.tag_matches(job.hook_rule or "v", tag)

    rows = [r for r in job.build_repos or [] if buildrepos.follows(r, b.repo, b.host, b.branch)]
    if any(r["on"] == "build" for r in rows) and (not b.tag or fits(b.tag)):
        return True
    return any(r["on"] == "tag" and any(buildrepos.covers(r, x["image"]) and fits(x["tag"]) for x in b.pushed or []) for r in rows)


def _find_build(db: Session, repo: str, host: str, sha: str | None, branch: str | None) -> m.Build | None:
    q = select(m.Build).where(m.Build.repo == repo)
    if host:
        q = q.where(m.Build.host == host)
    if sha:
        q = q.where(m.Build.sha.startswith(sha))
    elif branch:
        q = q.where(m.Build.branch == branch)
    return db.scalar(q.order_by(m.Build.started_at.desc(), m.Build.id.desc()).limit(1))


def _runs_of(db: Session, b: m.Build, jobs: list[m.Job]) -> list[tuple[m.Run, list[m.RunBuild]]]:
    """Runs this build went into, newest first, each with the images it brought. An image brought to several runs
    of a job counts in the newest one."""
    found = db.execute(select(m.Run, m.RunBuild).join(m.RunBuild, m.RunBuild.run_no == m.Run.no)
                       .where(m.RunBuild.build_id == b.id).order_by(m.Run.no.desc(), m.RunBuild.id)).all()
    seen: set[tuple[str, str]] = set()
    out: dict[int, tuple[m.Run, list[m.RunBuild]]] = {}
    for run, part in found:
        if (run.job_id, part.image) not in seen:
            seen.add((run.job_id, part.image))
            out.setdefault(run.no, (run, []))[1].append(part)
    if b.tag and jobs:  # made before runs kept their build: auto-deploys of its tag after it
        known = {run.job_id for run, _ in found}
        older = db.scalars(select(m.Run).where(
            m.Run.build_id.is_(None), m.Run.tag == b.tag, m.Run.job_id.in_([j.id for j in jobs if j.id not in known]),
            m.Run.started_at >= b.started_at, m.Run.requested_by.is_(None)).order_by(m.Run.no.desc()))
        for run in older:
            if run.job_id not in known:
                known.add(run.job_id)
                out[run.no] = (run, [m.RunBuild(run_no=run.no, build_id=b.id, image="", replaced=False)])
    return sorted(out.values(), key=lambda x: x[0].no, reverse=True)


def _superseded_by(db: Session, b: m.Build, run: m.Run, part: m.RunBuild) -> dict[str, Any]:
    """The run that deployed another version of the image, and the build it came from. Only a build of the same repo
    is named: the caller's access to any other repo was never checked."""
    by = db.get(m.Build, part.replaced_by) if part.replaced_by else None
    if by and (by.repo, by.host) != (b.repo, b.host):
        by = None
    return {"number": (by.run_number or by.run_id) if by else None, "sha": by.sha if by else None, "branch": by.branch if by else None,
            "url": by.url if by else None, "job": run.job, "jobId": run.job_id, "no": run.no, "status": RUN_DONE.get(run.status, run.status)}


def links_of(jobs: list[m.Job]) -> list[dict[str, str]]:
    seen, out = set(), []
    for j in jobs:
        for x in j.links or []:
            if x["url"] not in seen:
                seen.add(x["url"])
                out.append({"name": x["name"], "url": x["url"], "job": j.name})
    return out


def commit_status(db: Session, repo: str, host: str, sha: str | None = None, branch: str | None = None) -> dict[str, Any]:
    repo, sha = repo.lower(), (sha or "").strip().lower() or None
    b = _find_build(db, repo, host, sha, branch)
    jobs = githooks.jobs_of_repo(db, repo, host or (b.host if b else ""))
    out: dict[str, Any] = {"repo": repo, "sha": sha, "build": None, "deploys": [], "supersededBy": None, "links": links_of(jobs),
                           "jobs": [{"id": j.id, "name": j.name, "autoDeploy": j.hook} for j in jobs]}

    def done(state: str, message: str, finished: bool, ok: bool = False) -> dict[str, Any]:
        return out | {"state": state, "message": message, "done": finished, "ok": ok}

    if not b:
        what = f"커밋 {sha[:8]}" if sha else f"{branch} 브랜치" if branch else repo
        return done("no_build", f"{what}의 빌드 소식이 아직 없어요. push 직후라면 잠시 뒤 다시 물어봐 주세요.", False)
    out["build"] = {"id": b.id, "number": b.run_number or b.run_id, "status": b.status, "step": b.step, "branch": b.branch,
                    "sha": b.sha, "tag": b.tag, "url": b.url, "startedAt": b.started_at, "updatedAt": b.updated_at}
    label = f"빌드 #{b.run_number or b.run_id}"
    if b.status == "queued":
        return done("build_queued", "빌드 순서를 기다리고 있어요.", False)  # no runner free yet
    if b.active:
        return done("building", "빌드중이에요.", False)  # the step is in build.step
    if b.status != "success":
        what = {"cancelled": "빌드가 취소되어", "skipped": "빌드를 건너뛰어서"}.get(b.status, "빌드에 실패해서")
        return done("build_failed", f"{what} 배포하지 않았어요.{f' {b.url} 에서 확인해보세요.' if b.url else ''}", True)

    names = {j.id: j for j in jobs}
    brought = _runs_of(db, b, jobs)
    for r, images in brought:
        parts = [{"image": x.image, "status": "superseded" if x.replaced else RUN_DONE.get(r.status, r.status),
                  "supersededBy": _superseded_by(db, b, r, x) if x.replaced else None} for x in images]
        out["deploys"].append({
            "job": r.job, "jobId": r.job_id, "no": r.no, "tag": r.tag, "startedAt": r.started_at, "images": parts,
            "status": "superseded" if all(x.replaced for x in images) else RUN_DONE.get(r.status, r.status),
            "links": [dict(x) for x in (names[r.job_id].links if r.job_id in names else None) or []]})
    replaced = [x for d in out["deploys"] for x in d["images"] if x["supersededBy"]]
    # From here on only the runs that deployed something of this build count.
    all_jobs = {r.job_id for r, _ in brought}
    runs = [r for r, images in brought if not all(x.replaced for x in images)]
    deployed_jobs = [names[j] for j in dict.fromkeys(r.job_id for r in runs) if j in names]
    if deployed_jobs:
        out["links"] = links_of(deployed_jobs)
    expected = [j for j in jobs if _deploys_automatically(j, b)]
    waiting = [j for j in expected if j.id in runner.pending and j.id not in all_jobs]
    if any(r.status == "run" for r in runs):
        return done("deploying", STARTING, False)
    if waiting or any(r.status == "queued" for r in runs) or (not brought and expected and time.time() - b.updated_at < WAIT_WINDOW):
        return done("waiting_deploy", STARTING, False)
    if any(r.status == "approval" for r in runs):
        return done("waiting_approval", "빌드가 완료되었어요. Owner나 Admin이 승인하면 배포를 시작합니다.", False)
    if not brought:
        return done("no_deploy", "빌드는 완료되었지만 자동으로 배포하는 작업이 없어요.", True)
    bad = [r for r in runs if r.status != "ok"]
    if bad:
        return done("deploy_failed", "배포가 끝나지 못했어요: " + ", ".join(f"{r.job} #{r.no}" for r in bad), True)
    if replaced:
        by = out["supersededBy"] = replaced[0]["supersededBy"]
        what = f"빌드 #{by['number']}" if by["number"] else "다른 버전"
        if not runs:
            return done("superseded", f"{label} 대신 {what}이(가) 배포에 들어갔어요({by['job']} #{by['no']}). 배포 실패는 아니에요.", True)
        return done("partly_deployed", f"{label}의 일부만 배포됐어요. 나머지는 {what}(으)로 대체됐어요({by['job']} #{by['no']}).", True)
    where = ", ".join(x["url"] for x in out["links"])
    return done("deployed", f"배포가 완료되었어요.{f' 링크를 확인해보세요. {where}' if where else ''}", True, True)


def with_deploy_stage(db: Session, job: m.Job, build: dict[str, Any] | None, tag_now: str | None,
                      memo: dict | None = None) -> dict[str, Any] | None:
    """A successful build shown next to a job, with where its deploy to that job is (`deployStage`):

      waiting    an auto-deploy of it is queued (빌드 완료 대기 시간, or after the run playing now)
      approval   its deploy waits for an Owner/Admin
      deploying  its deploy runs

    Once the job has deployed it (or the deploy ended, or another build replaced it) the build is left out (None), so
    빌드 성공 doesn't stay next to a job that already runs it; the job's own status tells how that deploy went. A
    successful build nothing deploys keeps no stage: a new version someone may deploy by hand.
    """
    if not build or build["status"] != "success":
        return build
    bid = build["id"]
    p = runner.pending.get(job.id)
    if p and (p["build"] == bid or any(x[2] == bid for x in p["brought"])):
        return build | {"deployStage": "waiting"}
    key = (bid, job.id)  # `memo`: kept while one list is made, where a job's images can share a build
    if memo is not None and key in memo:
        run = memo[key]
    else:
        run = db.scalar(select(m.Run).join(m.RunBuild, m.RunBuild.run_no == m.Run.no)
                        .where(m.RunBuild.build_id == bid, m.Run.job_id == job.id).order_by(m.Run.no.desc()).limit(1))
        if memo is not None:
            memo[key] = run
    if run:
        stage = {"queued": "waiting", "approval": "approval", "run": "deploying"}.get(run.status)
        return build | {"deployStage": stage} if stage else None
    if build["tag"] and build["tag"] == tag_now:  # deployed by hand
        return None
    b = db.get(m.Build, bid)
    if memo is not None:  # held, so the next job asking for this build finds it in the session instead of asking again
        memo[("build", bid)] = b
    if b and _deploys_automatically(job, b) and time.time() - b.updated_at < WAIT_WINDOW:
        return build | {"deployStage": "waiting"}  # between the delay ending and the run being made
    return build
