"""서비스: jobs that deploy the same thing to different places, side by side, so a version checked in staging can go on to
production. Nobody sets this up: jobs belong together when they deploy the same image, or, without one, when their
names are the same but for the environment ("shop · staging", "shop · production").
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import object_session

from . import models as m

# (key, shown as, how far along, words in a job's or an inventory's name)
ENVS = [
    ("dev", "dev", 0, {"dev", "develop", "development", "개발"}),
    ("test", "test", 1, {"test", "qa", "테스트"}),
    ("staging", "staging", 2, {"staging", "stage", "stg", "스테이징", "검증"}),
    ("production", "production", 3, {"production", "prod", "prd", "live", "운영"}),
]
WORDS = {w for _, _, _, words in ENVS for w in words}
SPLIT = re.compile(r"[\s·._/()\[\]-]+")
VERSION = re.compile(r"^v?(\d+(?:\.\d+)*)$")


def words(name: str) -> list[str]:
    return [w for w in SPLIT.split(name.lower()) if w]


def env_of(job: m.Job) -> tuple[str, str, int]:
    """Its environment, from the job's name, else its inventory's (or namespace's, or what its cluster is for);
    ("", …, -1) when none says."""
    place, cluster = job.inventory, ""
    if job.deploy_kind == "kubernetes":
        place, db = job.kube["namespace"], object_session(job)
        c = db.get(m.Cluster, job.kube["cluster"]) if db else None
        cluster = c.env if c else ""
    for name in (job.name, place, cluster):
        got = set(words(name))
        for key, label, rank, names in reversed(ENVS):
            if got & names:
                return key, label, rank
    return "", place, -1


def app_of(job: m.Job) -> str:
    return "-".join(w for w in words(job.name) if w not in WORDS)


def images_of(job: m.Job) -> list[str]:
    return ([job.image] if job.image else []) + [x["ref"] for x in job.extra_images or [] if x.get("var")]


def running(job: m.Job) -> dict[str, str]:
    """{image: the version it runs now}; tag_now only moves when a deploy works."""
    now = {x["ref"]: x.get("tagNow") or "" for x in job.extra_images or [] if x.get("var")}
    if job.image:
        now[job.image] = job.tag_now
    return {ref: tag for ref, tag in now.items() if tag not in ("", "-")}


def group(jobs: list[m.Job]) -> list[list[m.Job]]:
    """Same main image and same name but for the environment; then same image alone, as long as no environment comes twice
    (an api and a worker made from one image stay apart)."""
    first: dict[tuple[str, str], list[m.Job]] = {}
    for j in jobs:
        ref = next(iter(images_of(j)), "")
        first.setdefault((ref, app_of(j)), []).append(j)
    out: list[tuple[str, list[m.Job]]] = []
    for (ref, _), got in first.items():
        envs = {env_of(j)[0] for j in got}
        home = next((x for r, x in out if ref and r == ref and "" not in envs and not envs & {env_of(j)[0] for j in x}), None)
        if home is None:
            out.append((ref, list(got)))
        else:
            home += got
    return [x for _, x in out]


def older(a: str, b: str) -> bool | None:
    """Is version a older than b? None when the names don't say."""
    x, y = VERSION.match(a), VERSION.match(b)
    if not x or not y:
        return None
    p, q = ([int(n) for n in v[1].split(".")] for v in (x, y))
    n = max(len(p), len(q))
    return p + [0] * (n - len(p)) < q + [0] * (n - len(q))


def promotion(src: m.Job, dst: m.Job) -> dict[str, Any] | None:
    """What going from src to dst would deploy; `ok` False with the reason when there is nothing to do. None: nothing in common."""
    has, now = running(src), running(dst)
    shared = [ref for ref in images_of(dst) if ref in images_of(src)]
    if not shared:
        return None
    base = {"from": src.id, "to": dst.id, "fromEnv": env_of(src)[1], "toEnv": env_of(dst)[1]}
    known = [ref for ref in shared if ref in has]
    if not known:
        return {**base, "ok": False, "why": f"{base['fromEnv']}에 아직 성공한 배포가 없어요"}
    moved = [ref for ref in known if has[ref] != now.get(ref)]
    if not moved:
        return {**base, "ok": False, "why": "두 곳의 버전이 같아요"}
    back = [ref for ref in moved if now.get(ref) and older(has[ref], now[ref])]
    if back:
        return {**base, "ok": False, "why": f"{base['toEnv']}이 더 새 버전이에요 ({now[back[0]]})"}
    extra = {x["var"]: has[x["ref"]] for x in dst.extra_images or [] if x.get("var") and x["ref"] in has}
    label = ", ".join(has[ref] if len(images_of(dst)) == 1 else f"{ref.rsplit('/', 1)[-1]} {has[ref]}" for ref in moved)
    # the main image keeps its version when src doesn't have it
    tag = has.get(dst.image, dst.tag_now) if dst.image else "-"
    return {**base, "ok": True, "why": "", "label": label, "tag": tag, "extraTags": extra, "checkedAt": src.last_at if src.last_status == "ok" else None}


def view(jobs: list[m.Job]) -> list[dict[str, Any]]:
    out = []
    for got in group(jobs):
        got = sorted(got, key=lambda j: (env_of(j)[2], j.ord))
        ref = next(iter(images_of(got[0])), "")
        known = [j for j in got if env_of(j)[2] >= 0]
        up = []
        for a, b in zip(known, known[1:]):
            if env_of(a)[2] < env_of(b)[2] and (p := promotion(a, b)):
                up.append(p)
        out.append({
            "name": app_of(got[0]) or ref.rsplit("/", 1)[-1] or got[0].name, "image": ref or None,
            "envs": [{"jobId": j.id, "job": j.name, "env": env_of(j)[0], "label": env_of(j)[1],
                      "versions": [{"name": r.rsplit("/", 1)[-1], "tag": running(j).get(r)} for r in images_of(j)],
                      "status": j.last_status, "at": j.last_at, "time": j.last_time, "protected": j.protected} for j in got],
            "promotions": up,
        })
    return sorted(out, key=lambda x: (-len(x["envs"]), x["name"]))
