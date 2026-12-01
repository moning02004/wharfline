"""Build repos of a deploy job: which Git repo's CI builds which of the job's images.

Job.build_repos is a list of rows:

  url     the address as pasted, cut to the repo ("https://github.com/acme/web"); "" for rows migrated
          from an owner/name whose host was never seen
  repo    its path in lower case ("acme/web"). A build is the row's when its repo and its host (from url) are the
          same; a row without an address can't compare hosts and takes any
  branch  only this branch's builds; None: any
  images  refs of the job's images its builds push. Empty: the job has no version to pick, the row covers all of it
  on      "tag": the images a build pushed, each with its own tag, deploy once the build succeeds (the usual
          way; at once when nobody will say how the build ends). "build": every successful build deploys, for
          repos that only push :latest
  check   nobody has said which images the repo builds: the job's auto-deploy waits until someone does

An image no row covers deploys on its own pushed tags. Rows are mostly made by Wharfline: a push event that
names its repo links the image (link), and so does another job that already has the image.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

Row = dict[str, Any]

MAX_ROWS = 10
REPO_RE = re.compile(r"^[^/\s]+(/[^/\s]+)+$")  # owner/name, or group/subgroup/name on GitLab
PAGE_RE = re.compile(r"/(?:-|src|tree|blob|actions|pulls|issues|commit|commits)(?:/.*)?$")  # a page inside the repo


def parse_url(text: str) -> tuple[str, str] | None:
    """(url, owner/name) of a pasted http(s) repo address; None when it isn't one. A login inside it is dropped."""
    text = text.strip()
    try:
        u = urlsplit(text)
        host, port = (u.hostname or "").lower(), u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not host or len(text) > 500 or any(c.isspace() for c in text):
        return None
    path = PAGE_RE.sub("", u.path.rstrip("/")).strip("/")
    if host in ("github.com", "www.github.com"):
        path = "/".join(path.split("/")[:2])  # any other page of the repo: /releases, /settings/hooks, …
    path = path.removesuffix(".git")
    if not REPO_RE.match(path) or len(path) > 255:
        return None
    return f"{u.scheme}://{host}{f':{port}' if port else ''}/{path}", path.lower()


def host_of(url: str | None) -> str:
    """Lower-case host of an http(s) address, with its port unless it is the usual one; "" when there is none.
    http and https are the same host."""
    try:
        u = urlsplit(url or "")
        host, port = (u.hostname or "").lower(), u.port
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not host:
        return ""
    if host == "www.github.com":
        host = "github.com"
    return host if port in (None, {"http": 80, "https": 443}[u.scheme]) else f"{host}:{port}"


def names(row: Row, repo: str, host: str) -> bool:
    """Is this the row's repo? Both the host and the path must be the same."""
    return row["repo"] == repo and host_of(row["url"]) in ("", host)


def refs_of(image: str | None, extras: list[dict] | None) -> list[str]:
    """Every image of a job once, the main one first."""
    return list(dict.fromkeys([*([image] if image else []), *(x["ref"] for x in extras or [])]))


def versions_of(image: str | None, extras: list[dict] | None) -> dict[str, set[str]]:
    """Images by the variable their version comes from ("" = the main image). Images watched only (a tag written in
    the file) have no version to pick, so they are left out."""
    out: dict[str, set[str]] = {"": {image}} if image else {}
    for x in extras or []:
        if x.get("var"):
            out.setdefault(x["var"], set()).add(x["ref"])
    return out


def pick_images(picked: list[str], on: str, image: str | None, extras: list[dict] | None) -> list[str]:
    """The images a row covers, in the job's order. Picks one itself only when the job has just one; else ValueError."""
    refs, versions = refs_of(image, extras), versions_of(image, extras)
    if unknown := [r for r in picked if r not in refs]:
        raise ValueError(f"{unknown[0]}은(는) 이 작업의 이미지가 아니에요.")
    if not picked:
        if len(refs) == 1:
            return refs
        if not versions:
            return []
        raise ValueError("이 레포가 빌드하는 이미지를 골라 주세요.")
    for var, group in versions.items() if on == "build" else ():  # pushed tags deploy image by image anyway
        if group & set(picked) and not group <= set(picked):
            raise ValueError(f"{', '.join(sorted(group))}은(는) 같은 변수({var}_TAG)로 버전을 정해서 함께 골라야 해요.")
    return [r for r in refs if r in picked]


def refit(rows: list[Row] | None, image: str | None, extras: list[dict] | None) -> list[Row]:
    """Rows kept while the job's images may have changed. A row that no longer says which images it builds needs a check."""
    refs, out = refs_of(image, extras), []
    for row in rows or []:
        if not row["check"]:
            try:
                row = {**row, "images": pick_images([r for r in row["images"] if r in refs], row["on"], image, extras)}
            except ValueError:
                row = {**row, "images": [], "check": True}
        out.append(row)
    return out


def link(rows: list[Row] | None, refs: list[str], ref: str, url: str, settles: bool) -> list[Row] | None:
    """A job's rows with `ref` (one of its images, `refs`) built by the repo at `url`; None when nothing changes.

    A row someone already has for the image always wins. `settles`: a row of this repo that needs a check is
    settled by it. That is safe because such a row only deploys what its builds really push.
    """
    rows, found = list(rows or []), parse_url(url)
    if not found or ref not in refs or any(covers(r, ref) for r in rows):
        return None
    url, repo = found
    same = [n for n, r in enumerate(rows) if names(r, repo, host_of(url))]
    unsure = [n for n in same if rows[n]["check"]]
    joined = next((n for n in same if rows[n]["on"] == "tag" and not rows[n]["check"]), None)
    if joined is not None:
        images = {*rows[joined]["images"], ref}
        rows[joined] = {**rows[joined], "images": [r for r in refs if r in images]}
    elif unsure and settles:
        rows[unsure[0]] = {**rows[unsure[0]], "images": [ref], "on": "tag", "check": False}
    elif same or len(rows) >= MAX_ROWS:
        return None  # someone set this repo up without the image
    else:
        rows.append({"url": url, "repo": repo, "branch": None, "images": [ref], "on": "tag", "check": False})
    return rows


def paused(rows: list[Row] | None) -> bool:
    return any(r["check"] for r in rows or [])


def covers(row: Row, ref: str) -> bool:
    return not row["check"] and (not row["images"] or ref in row["images"])


def follows(row: Row, repo: str, host: str, branch: str | None) -> bool:
    return names(row, repo, host) and (not row["branch"] or row["branch"] == branch)


def rows_for(rows: list[Row] | None, ref: str) -> list[Row]:
    return [r for r in rows or [] if covers(r, ref)]


def deploys_on_build(rows: list[Row] | None, ref: str) -> bool:
    """A build's success deploys this image, so its pushed tag alone must not (it would deploy twice)."""
    return any(r["on"] == "build" for r in rows_for(rows, ref))


def build_tags(rows: list[Row], image: str | None, default_tag: str, extras: list[dict] | None,
               tag: str | None) -> tuple[str | None, dict[str, str]]:
    """(main tag, {VAR: tag}) a successful build of these rows deploys; what is left out keeps the version running now.

    Without a known tag (the build pushed only :latest) each covered image goes to its default tag.
    """
    def hit(ref: str) -> bool:
        return any(covers(r, ref) for r in rows)

    extra = {x["var"]: tag or x.get("defaultTag") or "latest" for x in extras or [] if x.get("var") and hit(x["ref"])}
    if image:
        return (tag or default_tag) if hit(image) else None, extra
    # No main image: the run's tag is only its label, so it may name the build's tag when nothing else has a version.
    return (tag if not versions_of(image, extras) else None), extra


def image_targets(ref: str, image: str | None, extras: list[dict] | None) -> list[tuple[str, str]]:
    """What a new version of an image changes, as (key, ref). Of two builds that change the same key in one run,
    only the later one is deployed. Images that share a version variable share its key."""
    keys = [f"var:{var}" for var, refs in versions_of(image, extras).items() if ref in refs]
    if not keys or any(x["ref"] == ref and not x.get("var") for x in extras or []):
        keys.append(f"image:{ref}")  # the file writes its tag: a deploy takes the newest push of it
    return [(key, ref) for key in keys]


def build_targets(rows: list[Row], image: str | None, extras: list[dict] | None) -> list[tuple[str, str]]:
    """image_targets of everything a build of these rows brings. A row that names no image stands for its repo."""
    out: list[tuple[str, str]] = []
    for r in rows:
        if r["images"]:
            out += [t for ref in r["images"] for t in image_targets(ref, image, extras)]
        else:
            out.append((f"repo:{host_of(r['url'])}/{r['repo']}", ""))
    return list(dict.fromkeys(out))
