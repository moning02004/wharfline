"""Clusters (리소스 › 클러스터) and the jobs that deploy to them. Runs, approvals and the rest of a job go through
routers/deploy.py like any other job's."""

import json
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import buildrepos, crypto, githooks
from .. import models as m
from .. import store as s
from ..db import get_db
from ..deps import build_scope, require, require_login, require_sudo, viewer
from ..k8s import check, client, logs, state
from ..ops import loop
from .deploy import (NO_EDIT, EditorsIn, LinkIn, check_auto_delay, check_editors, check_hook_rule, check_links, check_name, job_view,
                     seen_job)
from .resources import NAME_RE

router = APIRouter(prefix="/api", tags=["kubernetes"], dependencies=[Depends(require_login)])

ENVS = ("production", "staging", "development", "other")
K8S = Path(client.__file__).parent
KUBE_NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
MIN_TIMEOUT, MAX_TIMEOUT = 30, 3600


# ---------- clusters ----------

def cluster_view(c: m.Cluster, full: bool) -> dict:
    """`full`: also where it is and how Wharfline logs in, for those who manage clusters."""
    d = c.to_dict()
    return d if full else {k: v for k, v in d.items() if k not in ("server", "context", "auth", "broad")}


def get_cluster(db: Session, cluster_id: str) -> m.Cluster:
    c = db.get(m.Cluster, cluster_id)
    if not c:
        raise HTTPException(404, "클러스터를 찾을 수 없어요.")
    return c


def jobs_on(db: Session, cluster_id: str) -> list[m.Job]:
    return [j for j in db.scalars(select(m.Job).where(m.Job.deploy_kind == "kubernetes").order_by(m.Job.name)) if j.kube["cluster"] == cluster_id]


@router.get("/clusters")
def list_clusters(db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    full = s.can(who, "resources")
    jobs = [j for j in db.scalars(select(m.Job).where(m.Job.deploy_kind == "kubernetes").order_by(m.Job.name)) if s.can_see_job(who, j)]
    return [{**cluster_view(c, full), "jobs": [{"id": j.id, "name": j.name} for j in jobs if j.kube["cluster"] == c.id]}
            for c in db.scalars(select(m.Cluster).order_by(m.Cluster.ord))]


@router.get("/clusters/access-example", dependencies=[Depends(require("resources"))])
def access_example():
    """The least rights Wharfline needs, and the commands that make a kubeconfig with only those."""
    return {"rbac": (K8S / "rbac.yaml").read_text(encoding="utf8"), "commands": (K8S / "kubeconfig.sh").read_text(encoding="utf8")}


class ConfigIn(BaseModel):
    kubeconfig: str


class ClusterIn(BaseModel):
    name: str
    env: str
    kubeconfig: str = ""  # on edit, empty: keep the saved one


def try_config(text: str) -> tuple[dict, dict]:
    """(what is kept of a kubeconfig, what the cluster said). A cluster that can't be reached now isn't saved."""
    try:
        conn = client.read_config(text)
        return conn, client.probe(conn)
    except client.ConfigError as e:
        raise HTTPException(400, str(e)) from e
    except client.KubeError as e:
        raise HTTPException(400, f"{e}.") from e


@router.post("/clusters/test", dependencies=[Depends(require("resources"))])
def test_config(body: ConfigIn):
    """연결 테스트 before saving. Nothing is kept."""
    conn, found = try_config(body.kubeconfig)
    return {**found, "context": conn["context"], "server": conn["server"], "auth": conn["auth"]}


def check_cluster(db: Session, body: ClusterIn, self_id: str | None = None) -> str:
    name = body.name.strip()
    if not NAME_RE.match(name):
        raise HTTPException(400, "클러스터 이름은 영문이나 숫자로 시작하고, 영문·숫자·. _ - 로 64자까지 적어 주세요.")
    if db.scalar(select(m.Cluster.id).where(m.Cluster.name == name, m.Cluster.id != (self_id or ""))):
        raise HTTPException(400, "같은 이름의 클러스터가 있어요.")
    if body.env not in ENVS:
        raise HTTPException(400, "환경을 골라 주세요.")
    return name


def keep(c: m.Cluster, conn: dict) -> None:
    c.server, c.context, c.auth = conn["server"][:512], conn["context"][:255], conn["auth"]
    c.set_secret(json.dumps(conn))


@router.post("/clusters", dependencies=[Depends(require("resources")), Depends(require_sudo)])
def add_cluster(body: ClusterIn, db: Session = Depends(get_db)):
    name = check_cluster(db, body)
    conn, found = try_config(body.kubeconfig)
    c = m.Cluster(id=s.new_id("c"), name=name, env=body.env, created_by=s.actor_name(db), info={})
    keep(c, conn)
    db.add(c)
    db.flush()
    check.save(db, c.id, "", {}, c.created_at, **found)
    s.log_act(db, "클러스터 추가", f"{name} · {conn['server']}")
    db.commit()
    return cluster_view(c, True)


@router.put("/clusters/{cluster_id}", dependencies=[Depends(require("resources")), Depends(require_sudo)])
def update_cluster(cluster_id: str, body: ClusterIn, db: Session = Depends(get_db)):
    c = get_cluster(db, cluster_id)
    name, changed = check_cluster(db, body, c.id), []
    if (name, body.env) != (c.name, c.env):
        changed.append("이름·환경")
    c.name, c.env = name, body.env
    if body.kubeconfig.strip():
        conn, _ = try_config(body.kubeconfig)
        keep(c, conn)
        db.flush()
        check.test(db, c)
        changed.append("접속 정보")
    if changed:
        s.log_act(db, "클러스터 수정", f"{name} · {', '.join(changed)}")
    db.commit()
    loop.wake()
    return cluster_view(c, True)


@router.post("/clusters/{cluster_id}/test", dependencies=[Depends(require("resources"))])
def test_cluster(cluster_id: str, db: Session = Depends(get_db)):
    c = check.test(db, get_cluster(db, cluster_id))
    s.log_act(db, "클러스터 연결 테스트", f"{c.name} · {c.error or '연결됨'}", "warn" if c.error else "ok")
    db.commit()
    loop.wake()
    return cluster_view(c, True)


@router.delete("/clusters/{cluster_id}", dependencies=[Depends(require("resources")), Depends(require_sudo)])
def delete_cluster(cluster_id: str, db: Session = Depends(get_db)):
    """Only Wharfline forgets it; nothing in the cluster changes."""
    c = get_cluster(db, cluster_id)
    if users := [j.name for j in jobs_on(db, c.id)]:
        raise HTTPException(400, f"배포 작업 {len(users)}개에서 쓰고 있어 지울 수 없어요: {', '.join(users[:3])}{f' 외 {len(users) - 3}개' if len(users) > 3 else ''}")
    s.log_act(db, "클러스터 삭제", c.name, "warn")
    db.delete(c)
    db.commit()
    loop.wake()
    return {"ok": True}


@router.get("/clusters/{cluster_id}/workloads", dependencies=[Depends(require("job_create"))])
def list_workloads(cluster_id: str, namespace: str, db: Session = Depends(get_db)):
    """Deployments and StatefulSets of a namespace, for the job form. Asks the cluster."""
    if not KUBE_NAME.match(namespace):
        raise HTTPException(400, "네임스페이스 이름을 확인해 주세요. 영문 소문자, 숫자, - 만 쓸 수 있어요.")
    conn = get_cluster(db, cluster_id).connection()
    db.close()  # not held while the cluster answers
    try:
        return state.workloads(client.Kube(conn), namespace)
    except client.KubeError as e:
        raise HTTPException(400, f"{e}.") from e


# ---------- jobs ----------

class KubeIn(BaseModel):
    cluster: str
    namespace: str
    kind: str = Field(pattern="^(Deployment|StatefulSet)$")
    name: str
    container: str
    timeout: int = 300  # seconds a rollout may take


class KubeJobIn(BaseModel):
    name: str
    kube: KubeIn
    hook: bool = False
    hookRule: str = "v"
    autoDelay: int | None = None
    protected: bool = True
    rollback: bool = True
    editors: EditorsIn = Field(default_factory=EditorsIn)
    links: list[LinkIn] | None = None  # None: none on create, keep the saved ones on edit


def check_kube(db: Session, k: KubeIn, before: m.Job | None) -> tuple[dict, str, str]:
    """(Job.kube, image ref, the tag set on the workload now). The image is the container's own, so nobody types it.
    An edit that leaves the target alone doesn't ask the cluster, which may be away."""
    c = get_cluster(db, k.cluster)
    if not MIN_TIMEOUT <= k.timeout <= MAX_TIMEOUT:
        raise HTTPException(400, f"제한 시간은 {MIN_TIMEOUT}초에서 {MAX_TIMEOUT // 60}분 사이로 적어 주세요.")
    if not KUBE_NAME.match(k.namespace) or not KUBE_NAME.match(k.name) or not KUBE_NAME.match(k.container):
        raise HTTPException(400, "네임스페이스, 워크로드, 컨테이너를 골라 주세요.")
    new = k.model_dump()
    if before and before.kube and all(before.kube[x] == new[x] for x in ("cluster", "namespace", "kind", "name", "container")):
        return new, before.image, before.tag_now
    for j in jobs_on(db, k.cluster):  # two jobs on one container would undo each other's versions
        if (not before or j.id != before.id) and all(j.kube[x] == new[x] for x in ("namespace", "kind", "name", "container")):
            raise HTTPException(400, f"이 컨테이너는 배포 작업 '{j.name}'에서 이미 배포하고 있어요.")
    try:
        w = client.Kube(c.connection()).workload(new)
    except client.KubeError as e:
        raise HTTPException(400, f"{k.namespace} 네임스페이스에 {k.kind} {k.name}이(가) 없어요." if e.kind == "missing" else f"{e}.") from e
    image = state.container_image(w, k.container)
    if image is None:
        raise HTTPException(400, f"{k.name}에 컨테이너 {k.container}이(가) 없어요.")
    ref, tag = s.parse_image(image.partition("@")[0])
    return new, ref, tag if ":" in image.partition("@")[0].rsplit("/", 1)[-1] else "-"  # no tag written: the version isn't known


@router.post("/kube-jobs", dependencies=[Depends(require("job_create"))])
def create_kube_job(body: KubeJobIn, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope), who: m.Member | None = Depends(viewer)):
    me = s.current_member(db)
    if not s.can(me, "run_protected"):
        body.protected, body.hook, body.hookRule, body.autoDelay = True, False, "v", None  # as for any job a Deployer makes
    name = check_name(db, body.name)
    kube, ref, tag = check_kube(db, body.kube, None)
    s.ensure_image(db, ref, "latest" if tag == "-" else tag, pushed="클러스터에서 확인")
    db.flush()
    job = m.Job(id=s.new_id("j"), name=name, deploy_kind="kubernetes", kube=kube, image=ref, tag_now=tag, extra_images=[], inventory="", targets=[], env="",
                hook=body.hook, hook_rule=check_hook_rule(body.hookRule), auto_delay=check_auto_delay(body.autoDelay), protected=body.protected,
                rollback=body.rollback, editors=check_editors(db, body.editors), created_by=me.email if me else None, links=check_links(body.links or []))
    refs = buildrepos.refs_of(ref, [])
    job.build_repos = githooks.with_known(db, [], refs, refs)
    db.add(job)
    s.log_act(db, "배포 작업 생성", f"{name} · 쿠버네티스 {kube['namespace']}/{kube['name']}")
    db.commit()
    check.one(kube["cluster"])
    db.expire_all()
    return job_view(db, job, scope, who)


@router.put("/kube-jobs/{job_id}", dependencies=[Depends(require("job_edit"))])
def update_kube_job(job_id: str, body: KubeJobIn, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope), who: m.Member | None = Depends(viewer)):
    me = s.current_member(db)
    job = seen_job(db, job_id, me)
    if not s.can_edit(me, job):
        raise HTTPException(403, NO_EDIT)
    if job.deploy_kind != "kubernetes":
        raise HTTPException(400, "쿠버네티스 작업이 아니에요.")
    if not s.can(me, "run_protected"):  # Deployers can't change 운영 보호 or 자동 배포
        body.protected, body.hook, body.hookRule, body.autoDelay = job.protected, job.hook, job.hook_rule, job.auto_delay
    name = check_name(db, body.name, self_id=job.id)
    kube, ref, tag = check_kube(db, body.kube, job)
    moved = any(kube[k] != job.kube[k] for k in kube if k != "timeout")
    if moved and db.scalar(select(m.Run.no).where(m.Run.job_id == job.id, m.Run.status.in_(("run", "approval", "queued"))).limit(1)):
        raise HTTPException(400, "배포가 진행 중이거나 승인이나 차례를 기다리고 있어서 대상을 바꿀 수 없어요.")
    if moved:
        s.ensure_image(db, ref, "latest" if tag == "-" else tag, pushed="클러스터에서 확인")
        db.flush()
        if ref != job.image:
            refs = buildrepos.refs_of(ref, [])
            job.build_repos = githooks.with_known(db, buildrepos.refit(job.build_repos, ref, []), refs, refs)
    job.name, job.kube, job.image, job.tag_now = name, kube, ref, tag
    job.hook, job.hook_rule, job.auto_delay = body.hook, check_hook_rule(body.hookRule), check_auto_delay(body.autoDelay)
    job.protected, job.rollback, job.editors = body.protected, body.rollback, check_editors(db, body.editors)
    if body.links is not None:
        job.links = check_links(body.links)
    if db.is_modified(job):
        s.log_act(db, "배포 작업 수정", f"{name}{' · 배포 대상' if moved else ''}")
    db.commit()
    if moved:
        check.one(kube["cluster"])
        db.expire_all()
    return job_view(db, job, scope, who)


@router.get("/jobs/{job_id}/pods")
def job_pods(job_id: str, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The workload and its pods right now, for the job's page: {ok, error, want, ready, image, tag, pods}."""
    job = seen_job(db, job_id, who)
    if job.deploy_kind != "kubernetes":
        raise HTTPException(400, "쿠버네티스 작업이 아니에요.")
    kube, c = job.kube, db.get(m.Cluster, job.kube["cluster"])
    empty = {"ok": False, "want": None, "ready": None, "image": "", "tag": "", "pods": []}
    if not c:
        return {**empty, "error": "이 작업의 클러스터가 지워졌어요."}
    try:
        conn = c.connection()
        db.close()  # not held while the cluster answers
        seen = state.look(client.Kube(conn, check.TIMEOUT), kube)
    except client.KubeError as e:
        return {**empty, "error": f"{kube['namespace']} 네임스페이스에 {kube['kind']} {kube['name']}이(가) 없어요." if e.kind == "missing" else f"{e}."}
    except crypto.CryptoError:
        return {**empty, "error": "저장된 접속 정보를 풀 수 없어요."}
    name = seen["image"].partition("@")[0].rsplit("/", 1)[-1]
    return {**seen, "ok": True, "error": "", "tag": name.partition(":")[2]}


@router.get("/jobs/{job_id}/pods/{pod}/log", dependencies=[Depends(require("run"))])
def pod_log(job_id: str, pod: str, container: str = "", previous: bool = False, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The last lines of a pod's log, secrets hidden (k8s/logs.py). An app's log may say more than a deploy's: not for Viewers."""
    job = seen_job(db, job_id, who)
    if job.deploy_kind != "kubernetes":
        raise HTTPException(400, "쿠버네티스 작업이 아니에요.")
    kube, conn = job.kube, get_cluster(db, job.kube["cluster"]).connection()
    db.close()  # not held while the cluster answers
    try:
        return logs.read(client.Kube(conn), kube, pod, container, previous)
    except client.KubeError as e:
        raise HTTPException(400, f"{e}.") from e
