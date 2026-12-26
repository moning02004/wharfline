"""jobs.hook_hold: 자동 배포 held back for a while without touching the person's own switch (jobs.hook).

{"paused": {"reason", "at"}, "blocked": ["<image>:<tag>", …]}: paused stops every auto-deploy of the job, blocked only
the versions that failed and were rolled back. Values are replaced, never changed in place (JSONB).
"""

from __future__ import annotations

from typing import Any

from .. import models as m


def paused(job: m.Job) -> dict[str, Any] | None:
    return (job.hook_hold or {}).get("paused") or None


def blocked(job: m.Job, ref: str, tag: str) -> bool:
    return f"{ref}:{tag}" in ((job.hook_hold or {}).get("blocked") or [])


def reason(job: m.Job, wanted: list[tuple[str, str]]) -> str:
    """Why an auto-deploy of these (image, tag) must not go out now; "" when it may."""
    if p := paused(job):
        return f"자동 배포가 멈춰 있어요 ({p['reason']})"
    bad = [f"{ref.rsplit('/', 1)[-1]}:{tag}" for ref, tag in wanted if blocked(job, ref, tag)]
    return f"배포에 실패해서 되돌린 버전이에요: {', '.join(bad)}" if bad else ""


def pause(job: m.Job, why: str, now: float) -> None:
    job.hook_hold = {**(job.hook_hold or {}), "paused": {"reason": why, "at": now}}


def block(job: m.Job, versions: list[str]) -> None:
    if versions:
        job.hook_hold = {**(job.hook_hold or {}), "blocked": list(dict.fromkeys([*((job.hook_hold or {}).get("blocked") or []), *versions]))[-20:]}


def unblock(job: m.Job) -> None:
    """A newer version works: the failed ones are history."""
    if p := paused(job):
        job.hook_hold = {"paused": p}
    elif job.hook_hold:
        job.hook_hold = None
