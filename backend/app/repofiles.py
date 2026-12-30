"""Jobs whose files come from a Git repo: each deploy takes them from the repo, and may ask first when they changed.

A Compose app (job.compose) has one file there: job.book. A file + script job made from a repo (job.repo set,
job.book = its compose file) has that file's folder: the compose file, its override, and the files it points to,
picked the way the repo autofill picks them (repodetect). A version the job tracks keeps reading its variable:
`image: x:v1.2` in the repo stays `image: x:${X_TAG}` in the job, as it was when the job was made.

check() reads the repo at the deployed version (a Git tag named like the image tag, else the branch) and says what
differs from the job's saved files; apply() saves them as the job's next file version. Both run before a deploy
starts, so a repo that can't be read stops it before any server is touched.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import bundles, executor, repodetect, runner
from . import models as m
from . import store as s

VAR_USE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(:?[-?+][^}]*)?\}|\$([A-Z_][A-Z0-9_]*)")
MAX_DIFF_LINES = 400


class SyncError(Exception):
    pass


@dataclass
class Sync:
    files: list[dict[str, str]]
    ref: str
    commit: str
    changes: list[dict[str, Any]] = field(default_factory=list)
    new_vars: list[str] = field(default_factory=list)

    @property
    def digest(self) -> str:
        """Names exactly these files: what someone confirmed in the deploy dialog."""
        return hashlib.sha256(json.dumps(sorted((f["path"], f["content"]) for f in self.files)).encode()).hexdigest()[:16]

    def view(self, job: m.Job) -> dict[str, Any]:
        return {"ref": self.ref, "commit": self.commit, "changes": self.changes, "newVars": self.new_vars,
                "digest": self.digest, "detect": job.detect_changes}


def from_repo(job: m.Job) -> bool:
    return job.script is not None and bool(job.repo) and bool(job.book)


async def fetch(repo: dict[str, Any], ref: str) -> tuple[list[dict[str, str]], str]:
    """The repo's text files at a branch or tag (executor.read_repo_files; tests replace it)."""
    return await executor.read_repo_files(repo, ref)


def _access(db: Session, job: m.Job) -> dict[str, Any]:
    repo = db.scalar(select(m.Repo).where(m.Repo.name == job.repo))
    if not repo:
        raise SyncError(f"파일을 가져올 저장소 {job.repo}을(를) 찾을 수 없어요.")
    key = s.repo_key(db, repo)
    if " · " in (repo.auth or "") and (not key or not key.has_secret):
        raise SyncError(f"저장소 {repo.name}에 쓰는 키를 찾을 수 없어요.")
    return executor.git_access(repo.name, repo.url, repo.branch, repo.auth, key)


def var_name(ref: str) -> str:
    """ghcr.io/acme/api-server → API_SERVER, as the job form names a new version variable."""
    v = re.sub(r"[^A-Z0-9]+", "_", ref.rsplit("/", 1)[-1].split(":")[0].upper()).strip("_")
    return v[:24] if re.match(r"^[A-Z]", v) else ""


def _follow_versions(files: list[dict[str, str]], job: m.Job, url: str) -> list[dict[str, str]]:
    """Written tags of images whose version the job picks (or the repo builds itself) become their variable."""
    tag_var = {x["ref"]: x.get("tagVar") or f"{x['var']}_TAG" for x in job.extra_images or [] if x.get("var")}
    if job.image:
        tag_var[job.image] = "IMAGE_TAG"
    found = [it for it in bundles.file_images(files) if it["literal"] is not None]
    own = set(repodetect.own_images([it["ref"] for it in found], url))
    out = []
    for f in files:
        content = f["content"]
        for it in found:
            try:
                ref = s.parse_image(it["ref"])[0]
            except Exception:  # noqa: BLE001 - not an image name Wharfline tracks
                continue
            var = tag_var.get(ref) or (f"{var_name(ref)}_TAG" if it["ref"] in own and var_name(ref) else "")
            if var:
                written = f"{it['ref']}:{it['literal']}" if f":{it['literal']}" in content else it["ref"]
                content = re.sub(rf"(image:\s*[\"']?){re.escape(written)}(?=[\"'\s]|$)", rf"\g<1>{it['ref']}:${{{var}}}", content, flags=re.M)
        out.append({**f, "content": content})
    return out


def pick(by_path: dict[str, str], job: m.Job, url: str) -> list[dict[str, str]]:
    path = job.book or ""
    if path not in by_path:
        raise SyncError(f"저장소에 {path}이(가) 없어요.")
    if job.compose:
        base = posixpath.basename(path)
        files = [{"path": base if bundles.is_compose_name(base) else bundles.DEFAULT_COMPOSE, "content": by_path[path]}]
    else:
        files = [{"path": f["path"], "content": f["content"]} for f in repodetect._compose_draft(by_path, path, url)["files"]]
    return _follow_versions(files, job, url)


def _changes(old: list[dict] | None, new: list[dict]) -> list[dict[str, Any]]:
    before, after = {f["path"]: f.get("content", "") for f in old or []}, {f["path"]: f["content"] for f in new}
    out = []
    for path in sorted(set(before) | set(after)):
        a, b = before.get(path), after.get(path)
        if a == b:
            continue
        diff = list(difflib.unified_diff((a or "").splitlines(), (b or "").splitlines(), "지금", "저장소", lineterm="", n=2))
        out.append({"path": path, "status": "added" if a is None else "removed" if b is None else "changed",
                    "diff": diff[:MAX_DIFF_LINES], "cut": len(diff) > MAX_DIFF_LINES})
    return out


def _needed_vars(db: Session, job: m.Job, files: list[dict], by_path: dict[str, str]) -> list[str]:
    """Variables the files read with no default, or the repo's .env example lists, that the job's .env set lacks."""
    if not job.env:
        return []
    env = db.scalar(select(m.EnvSet).where(m.EnvSet.name == job.env))
    have = set(env.var_names if env else [])
    jd = job.to_dict()
    auto = {"SERVICE_PATH", "ENV_FILE", "IMAGE", "IMAGE_TAG", "IMAGE_REF", "ROLLOUT_SERVICES", *runner.extra_image_vars(jd),
            *(x["fileVar"] for x in job.extra_images or [] if x.get("fileVar"))}  # 이미지마다 버전: the run fills its image: lines
    need: list[str] = []
    for f in files:
        if bundles.is_compose_name(f["path"]) or f["path"].rsplit("/", 1)[-1].lower().startswith(("compose.", "docker-compose.")):
            for mm in VAR_USE.finditer(f["content"]):
                name, default = mm.group(1) or mm.group(3), mm.group(2) or ""
                if not default.lstrip(":").startswith("-") and name not in need:
                    need.append(name)
    base = posixpath.dirname(job.book or "")
    for name in repodetect.ENV_EXAMPLES:
        p = posixpath.join(base, name) if base else name
        if p in by_path:
            need += [k for k, _ in bundles.parse_env(by_path[p]) if k not in need]
            break
    return [v for v in need if v not in have and v not in auto]


async def check(db: Session, job: m.Job, tag: str, extra_tags: dict[str, str] | None = None) -> Sync:
    """The repo's files for this deploy, and what differs from the job's saved ones."""
    repo = _access(db, job)
    jd = {**job.to_dict(), "extraTags": extra_tags or {}}
    pinned = executor.compose_ref_tag(jd, tag)
    for ref in ([pinned] if pinned else []) + [repo["branch"]]:
        try:
            got, commit = await fetch(repo, ref)
        except executor.RefNotFound as e:
            if ref != repo["branch"]:
                continue
            raise SyncError(str(e)) from e
        except executor.RepoFileError as e:
            raise SyncError(f"저장소에서 파일을 받지 못했어요. {e}") from e
        by_path = {f["path"]: f["content"] for f in got}
        files = pick(by_path, job, repo["url"])
        bad = bundles.image_line_problem(files)
        if bad:
            raise SyncError(bad)
        return Sync(files=files, ref=ref, commit=commit, changes=_changes(job.files, files), new_vars=_needed_vars(db, job, files, by_path))
    raise SyncError("저장소에서 파일을 받지 못했어요.")


def apply(db: Session, job: m.Job, sync: Sync) -> None:
    """Save the repo's files as the job's (a new file version when they changed), with the images they track."""
    from .routers.deploy import derived_images, save_file_version

    if not sync.changes:
        return
    save_file_version(db, job, job.files, sync.files)
    job.files = sync.files
    if not job.compose and job.script is not None:
        ref, extras = derived_images(db, sync.files, job.extra_images, job.tag_per_image)
        job.image, job.extra_images = ref or job.image, extras
    s.log_act(db, "저장소 파일 반영", f"{job.name} · {sync.ref}@{sync.commit} · " + ", ".join(c["path"] for c in sync.changes[:5]))
    db.flush()
