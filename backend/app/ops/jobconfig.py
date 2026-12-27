"""What a run deploys besides its images, so a later one can tell whether going back to an older image also fits."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models as m


def of(db: Session, job: m.Job) -> dict[str, Any]:
    """{files: bundle version, env: "name v3", setup: hash of the rest, remote: files come from a repo when it runs}"""
    env = db.scalar(select(m.EnvSet).where(m.EnvSet.name == job.env)) if job.env else None
    secret = db.get(m.JobSecretVars, job.id)
    setup = [job.repo, job.book, job.script, job.service_path, job.play_vars, job.run_user, job.compose, job.inventory,
             secret.nonce.hex() if secret else None]
    if job.kube:
        setup.append({k: v for k, v in job.kube.items() if k != "timeout"})
    repo = db.scalar(select(m.Repo).where(m.Repo.name == job.repo)) if job.repo else None
    # A script job's files are kept in the job (files_ver) even when they come from a repo; a playbook's and a
    # Compose app's are fetched when the run starts, so what an earlier run used isn't known here.
    # A cluster's manifests are kept with each run (Run.manifests), and going back applies those.
    remote = bool(repo and job.deploy_kind != "kubernetes" and repo.kind == "git" and (job.script is None or job.compose))
    return {"files": job.files_ver, "env": f"{env.name} v{env.ver}" if env else "",
            "setup": hashlib.sha256(json.dumps(setup, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16], "remote": remote}


def differences(then: dict[str, Any] | None, now: dict[str, Any]) -> list[str]:
    """What changed since, in words; [] when an older image would run with the same files and settings."""
    if not then:
        return ["마지막 성공 때의 설정 기록이 없어요"]
    out = []
    if then.get("files") != now["files"]:
        out.append("배포 파일이 바뀌었어요")
    if then.get("env") != now["env"]:
        out.append(".env가 바뀌었어요")
    if then.get("setup") != now["setup"]:
        out.append("작업 설정이 바뀌었어요")
    if now["remote"]:
        out.append("배포 파일을 저장소에서 가져와서 그때와 같은지 알 수 없어요")
    return out
