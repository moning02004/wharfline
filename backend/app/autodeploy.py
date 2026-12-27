"""Does a new tag of an image go out by itself for a job? One answer for the push that brings it (routers/integrations)
and for the check that it really went out (ops/detect.image_missed)."""

from __future__ import annotations

from sqlalchemy.orm import Session

from . import buildrepos, githooks
from . import models as m
from .ops import hold


def skip_reason(job: m.Job, ref: str, tag: str, built: m.Build | None) -> str | None:
    """Why a push of this tag doesn't deploy the job by itself; None when it does.

    unused | paused (its build repos need a check) | build (the build's success deploys it) | rule | branch
    """
    if ref not in buildrepos.refs_of(job.image, job.extra_images):
        return "unused"
    if buildrepos.paused(job.build_repos):
        return "paused"
    if buildrepos.deploys_on_build(job.build_repos, ref):
        return "build"  # with or without a new tag (integrations.auto_deploy_build)
    if not githooks.tag_matches(job.hook_rule or "v", tag):
        return "rule"
    rows = buildrepos.rows_for(job.build_repos, ref)
    if built and built.branch and rows and not any(r["branch"] in (None, built.branch) for r in rows):
        return "branch"  # one this job doesn't follow
    return None


def expected(db: Session, job: m.Job, ref: str, tag: str) -> tuple[bool, m.Build | None]:
    """(should this tag have gone out by itself by now, the build that pushed it)"""
    if not job.hook or githooks.is_test_tag(tag):
        return False, None
    if hold.reason(job, [(ref, tag)]):
        return False, None
    built, held = githooks.pushed_by(db, ref, tag)
    if held:
        return False, built  # its build still runs, or ended badly: nothing to deploy
    why = skip_reason(job, ref, tag, built)
    if why == "build":
        rows = [r for r in job.build_repos or [] if r["on"] == "build" and buildrepos.covers(r, ref)]
        ok = (built is not None and built.status == "success" and githooks.tag_matches(job.hook_rule or "v", tag)
              and any(buildrepos.follows(r, built.repo, built.host, built.branch) for r in rows))
        return ok, built
    return why is None, built


def tags_for(job: m.Job, ref: str, tag: str) -> tuple[str | None, dict[str, str]]:
    """(main image tag, {VAR: tag}) that deploying this tag changes; a watched-only image (written tag in the file) changes none."""
    return tag if job.image == ref else None, {x["var"]: tag for x in job.extra_images or [] if x["ref"] == ref and x["var"]}
