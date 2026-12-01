"""Jobs say which repo builds which of their images; images no longer keep a build repo

jobs.build_repos replaces jobs.build_repo / build_branch and images.source_repo (rows: app/buildrepos.py).

- jobs.build_repo becomes a row that deploys when a build succeeds, as before. With several images it takes the
  ones linked to that repo, but only when every image with a version of its own was linked to some repo. When the
  main image is the only one with a version, it keeps getting the build's tag, unless the links say otherwise.
  Otherwise nobody knows which images the repo builds: the row gets check=true and the job's auto-deploy waits.
- images.source_repo becomes rows with on="tag": builds are shown, and pushed tags deploy, as before.
- The web address comes from the repo's builds; it stays empty when none was received.

Revision ID: e5b1d7a9c204
Revises: c3d8e1f5a7b9
Create Date: 2026-12-01 22:40:00.000000
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = 'e5b1d7a9c204'
down_revision: str | None = 'c3d8e1f5a7b9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def repo_url(repo: str, build_url: str | None) -> str:
    """https://host/owner/name from a build's page (https://host/owner/name/actions/runs/7)."""
    at = (build_url or "").lower().find(f"/{repo}/")
    if at < 0 or not (build_url or "").startswith(("http://", "https://")):
        return ""
    return (build_url or "")[:at + 1 + len(repo)]


def rows_for_job(build_repo: str | None, branch: str | None, image: str | None, extras: list[dict],
                 source: dict[str, str], urls: dict[str, str]) -> list[dict]:
    """The new rows of one job. `source`: image ref -> its linked repo."""
    refs = list(dict.fromkeys([*([image] if image else []), *(x["ref"] for x in extras)]))
    versions: dict[str, set[str]] = {"": {image}} if image else {}
    for x in extras:
        if x.get("var"):
            versions.setdefault(x["var"], set()).add(x["ref"])
    versioned = set().union(*versions.values()) if versions else set()

    def split(picked: list[str]) -> bool:  # takes only some of the images that share one version
        return any(g & set(picked) and not g <= set(picked) for g in versions.values())

    def row(repo: str, branch: str | None, images: list[str], on: str, check: bool = False) -> dict:
        return {"url": urls.get(repo, ""), "repo": repo, "branch": branch, "images": images, "on": on, "check": check}

    rows: list[dict] = []
    taken: set[str] = set()
    if build_repo:
        linked = [r for r in refs if source.get(r) == build_repo]
        if len(refs) == 1:
            rows.append(row(build_repo, branch, refs, "build"))
            return rows
        if not versioned:  # nothing to pick a version for: any build redeploys the whole job
            rows.append(row(build_repo, branch, [], "build"))
            return rows
        if any(r in versioned for r in linked) and all(source.get(r) for r in versioned) and not split(linked):
            rows.append(row(build_repo, branch, linked, "build"))
            taken = set(linked)
        elif set(versions) == {""} and not linked and not source.get(image or ""):
            rows.append(row(build_repo, branch, [image], "build"))
            taken = {image}
        else:
            rows.append(row(build_repo, branch, [], "build", check=True))
            taken = set(linked)
    for repo in dict.fromkeys(source[r] for r in refs if r in source and r not in taken):
        rows.append(row(repo, None, [r for r in refs if source.get(r) == repo and r not in taken], "tag"))
    return rows


def upgrade() -> None:
    op.add_column('jobs', sa.Column('build_repos', postgresql.JSONB(astext_type=sa.Text()),
                                    server_default=sa.text("'[]'::jsonb"), nullable=False))
    db = op.get_bind()
    source = {r.ref: r.source_repo for r in db.execute(sa.text("SELECT ref, source_repo FROM images WHERE source_repo <> ''"))}
    urls: dict[str, str] = {}
    for b in db.execute(sa.text("SELECT repo, url FROM builds WHERE url IS NOT NULL AND title NOT LIKE 'release wharfline-test-%'"
                                " ORDER BY updated_at DESC")):  # 시험 빌드 makes its addresses up
        if not urls.get(b.repo):
            urls[b.repo] = repo_url(b.repo, b.url)
    for j in db.execute(sa.text("SELECT id, image, extra_images, build_repo, build_branch FROM jobs")).all():
        if rows := rows_for_job(j.build_repo, j.build_branch, j.image, j.extra_images or [], source, urls):
            db.execute(sa.text("UPDATE jobs SET build_repos = CAST(:rows AS jsonb) WHERE id = :id"), {"rows": json.dumps(rows), "id": j.id})
    op.drop_index(op.f('ix_jobs_build_repo'), table_name='jobs')
    op.drop_column('jobs', 'build_branch')
    op.drop_column('jobs', 'build_repo')
    op.drop_index(op.f('ix_images_source_repo'), table_name='images')
    op.drop_column('images', 'source_repo')


def downgrade() -> None:
    """Best effort: a job keeps its first "build" row, an image the first repo a job names for it."""
    op.add_column('images', sa.Column('source_repo', sa.String(length=255), nullable=True))
    op.create_index(op.f('ix_images_source_repo'), 'images', ['source_repo'], unique=False)
    op.add_column('jobs', sa.Column('build_repo', sa.String(length=255), nullable=True))
    op.add_column('jobs', sa.Column('build_branch', sa.String(length=255), nullable=True))
    op.create_index(op.f('ix_jobs_build_repo'), 'jobs', ['build_repo'], unique=False)
    db = op.get_bind()
    for j in db.execute(sa.text("SELECT id, build_repos FROM jobs ORDER BY ord")).all():
        for r in j.build_repos:
            for ref in r["images"]:
                db.execute(sa.text("UPDATE images SET source_repo = :repo WHERE ref = :ref AND source_repo IS NULL"), {"repo": r["repo"], "ref": ref})
        if first := next((r for r in j.build_repos if r["on"] == "build"), None):
            db.execute(sa.text("UPDATE jobs SET build_repo = :repo, build_branch = :branch WHERE id = :id"),
                       {"repo": first["repo"], "branch": first["branch"], "id": j.id})
    op.drop_column('jobs', 'build_repos')
