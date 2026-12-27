"""One deploy that applies a folder of yaml: read it, put the image in, let the cluster say what would change (a dry run
that changes nothing), apply it, then watch every workload in it.

Nothing is ever deleted: what is no longer in the folder stays in the cluster. Each run keeps what it applied
(Run.manifests), and going back applies that again, so the repo of today doesn't matter.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .. import models as m
from ..db import SessionLocal
from ..executor import Out
from . import manifests, state
from .client import Kube, KubeError
from .manifests import WORKLOADS, ManifestError
from .rollout import KubePlan, cannot, watch

STEPS = ["준비", "클러스터 연결", "매니페스트 읽기", "바뀌는 것 확인", "적용하기", "롤아웃 지켜보기", "마무리"]
WHAT = {"new": "만들어짐", "changed": "바뀜", "same": "그대로"}
TONE = {"new": "g", "changed": "y", "same": ""}


# ---------- what would change ----------

def _plain(o: dict[str, Any]) -> dict[str, Any]:
    """Without what the cluster keeps for itself."""
    meta = {k: v for k, v in (o.get("metadata") or {}).items() if k not in ("managedFields", "resourceVersion", "generation", "uid", "creationTimestamp")}
    return {**{k: v for k, v in o.items() if k != "status"}, "metadata": meta}


def differences(old: Any, new: Any, at: str = "") -> list[tuple[str, Any, Any]]:
    """[(path, before, after)] of the smallest parts that differ. List items go by their name where they have one."""
    if old == new:
        return []
    if isinstance(old, dict) and isinstance(new, dict):
        return [d for k in dict.fromkeys([*old, *new]) for d in differences(old.get(k), new.get(k), f"{at}.{k}" if at else str(k))]
    if isinstance(old, list) and isinstance(new, list) and all(isinstance(x, dict) and "name" in x for x in [*old, *new]) and [*old, *new]:
        a, b = {x["name"]: x for x in old}, {x["name"]: x for x in new}
        found = [d for k in dict.fromkeys([*a, *b]) for d in differences(a.get(k), b.get(k), f"{at}[{k}]")]
        return found or [(at, None, None)]  # only the order
    return [(at, old, new)]


def _tag(image: str) -> str:
    return image.partition("@")[0].rsplit("/", 1)[-1]


def words(found: list[tuple[str, Any, Any]], loose: bool = False) -> list[str]:
    """For people. Values are shown only for the image and the number of pods: others may be nobody's business."""
    out = []
    for path, old, new in found:
        if path.endswith("].image") and isinstance(old, str) and isinstance(new, str):
            same = _tag(old) == _tag(new) and old.partition("@")[0] == new.partition("@")[0]
            if same and loose:
                continue
            out.append(f"이미지 {_tag(old)} (다이제스트가 달라요)" if same else f"이미지 {_tag(old)} → {_tag(new)}")
        elif path in ("spec.replicas", "spec.minReplicas", "spec.maxReplicas"):
            out.append(f"{path.partition('.')[2]} {old if old is not None else '-'} → {new if new is not None else '-'}")
        else:
            out.append(path.replace("spec.template.spec.", "").replace("spec.jobTemplate.spec.template.spec.", ""))
    return out


def _friendly(o: dict[str, Any], e: KubeError) -> str:
    text = str(e)
    if e.status == 422 and "immutable" in text:
        if o["kind"] == "Job":
            return "Job은 한 번 만들면 이미지나 명령을 바꿀 수 없어요. 이름을 바꾸거나, 끝난 Job을 지운 뒤 다시 배포해 주세요"
        return f"이미 있는 {o['kind']}에서 바꿀 수 없는 항목이에요. 지우고 새로 만들어야 해요 · {text}"
    return text


def look(k: Kube, objects: list[dict[str, Any]], loose: bool = False) -> list[dict[str, Any]]:
    """What applying would do to each: {kind, name, what, changes, error, live, result}. Changes nothing. Blocking.
    `loose`: an image that only gained its digest counts as the same. Raises KubeError when the cluster is away."""
    out = []
    for o in objects:
        one = {"kind": o["kind"], "name": o["metadata"]["name"], "what": "", "changes": [], "error": "", "live": None, "result": None}
        out.append(one)
        try:
            try:
                one["live"] = k.get(k.object_path(o))
            except KubeError as e:
                if e.kind != "missing":
                    raise
            one["result"] = k.apply(o, dry=True)
        except KubeError as e:
            if e.kind in ("connect", "lost", "auth"):
                raise
            one["error"] = _friendly(o, e)
            continue
        one["changes"] = words(differences(_plain(one["live"]), _plain(one["result"])), loose) if one["live"] else []
        one["what"] = "new" if not one["live"] else "changed" if one["changes"] else "same"
        if o["kind"] in WORKLOADS and not one["error"]:
            box = next((c.get("name", "") for c in manifests.pod_spec(o).get("containers") or []), "")
            one["error"] = cannot(one["result"], {"kind": o["kind"], "name": one["name"], "container": box}, state.container_image(one["result"], box))
    return out


def _template(o: dict[str, Any] | None) -> Any:
    return ((o or {}).get("spec") or {}).get("template")


def note(looks: list[dict[str, Any]]) -> str:
    """Kubernetes doesn't start pods again for a changed ConfigMap; people expect it to."""
    if any(x["kind"] == "ConfigMap" and x["what"] == "changed" for x in looks) and not any(x["kind"] in WORKLOADS and _template(x["live"]) != _template(x["result"]) for x in looks):
        return "ConfigMap만 바뀌어서 떠 있는 파드는 다시 시작하지 않아요. 앱이 새 값을 읽으려면 파드가 다시 떠야 할 수 있어요."
    return ""


# ---------- the deploy ----------

def refs_for(tag: str, branch: str) -> list[str]:
    """The Git tag named like the image's tag when the repo has it, else the branch: as for Compose files from a repo."""
    from .. import store as s

    return ([tag] if tag not in ("latest", "-", branch) and s.BRANCH_RE.match(tag) else []) + [branch]


def _keep(no: int, kept: dict[str, Any]) -> None:
    with SessionLocal() as db:
        if r := db.get(m.Run, no):
            r.manifests = kept
            db.commit()


async def _objects(plan: KubePlan, out: Out) -> tuple[list[dict[str, Any]], str]:
    t = plan.target
    if plan.kept:
        out.line("", f"그때 적용한 매니페스트를 그대로 다시 적용해요 · 커밋 {plan.kept['commit']} · 리소스 {len(plan.kept['objects'])}개")
        return plan.kept["objects"], plan.kept["commit"]
    got = await manifests.read(plan.repo, refs_for(plan.tag, plan.repo["branch"]), t["path"])
    out.line("", f"{plan.repo['name']} · {got.ref} · 커밋 {got.commit} · {got.path} 폴더{' (kustomize)' if got.kustomize else ''}")
    objects = manifests.check(got.objects, t["namespace"])
    n = manifests.pin(objects, plan.image, plan.extra_vars["image_ref"])
    main = next((o for o in objects if (o["kind"], o["metadata"]["name"]) == (t["kind"], t["name"])), None)
    if main is None:
        raise ManifestError(f"이 폴더에 {t['kind']} {t['name']}이(가) 없어요. 작업을 편집해서 앱을 다시 골라 주세요.")
    if state.container_image(main, t["container"]) != plan.extra_vars["image_ref"]:
        raise ManifestError(f"{t['name']}의 컨테이너 {t['container']}이(가) 없거나 {plan.image} 이미지를 쓰지 않아요. 작업을 편집해서 앱을 다시 골라 주세요.")
    out.line("", f"이미지 {_tag(plan.extra_vars['image_ref'])}을(를) 컨테이너 {n}개에 넣었어요")
    return objects, got.commit


async def run(plan: KubePlan, out: Out) -> bool:
    t, track, name = plan.target, plan.track, plan.place

    out.start("클러스터 연결")
    try:
        k = await asyncio.to_thread(Kube, plan.conn)
        await asyncio.to_thread(k.may, "patch", "apps", "deployments", t["namespace"])  # proves the login
    except KubeError as e:
        out.line("r", f"✘ {e}")
        (track.before if e.kind in ("connect", "lost") else track.refused).add(name)
        out.end("클러스터 연결", False)
        return False
    out.line("g", f"ok: {plan.conn['server']} · 네임스페이스 {t['namespace']}")
    out.end("클러스터 연결")

    out.start("매니페스트 읽기")
    try:
        objects, commit = await _objects(plan, out)
    except ManifestError as e:
        for x in str(e).split(" / "):
            out.line("r", f"✘ {x}")
        (track.before if isinstance(e, manifests.RepoAway) else track.refused).add(name)
        out.end("매니페스트 읽기", False)
        return False
    out.end("매니페스트 읽기")

    # ---------- the dry run: any "no" ends it here, with nothing changed ----------
    out.start("바뀌는 것 확인")
    try:
        looks = await asyncio.to_thread(look, k, objects)
        pods = {x["name"]: {p["metadata"]["name"] for p in await asyncio.to_thread(k.pods, t["namespace"], x["live"]["spec"].get("selector") or {})}
                for x in looks if x["kind"] == "Deployment" and x["live"] and x["result"] and _template(x["live"]) != _template(x["result"])}
    except KubeError as e:
        out.line("r", f"✘ {e}")
        (track.before if e.kind in ("connect", "lost") else track.refused).add(name)
        out.end("바뀌는 것 확인", False)
        return False
    for x in looks:
        if x["error"]:
            out.line("r", f"✘ {x['kind']} {x['name']}: {x['error']}")
        else:
            out.line(TONE[x["what"]], f"{WHAT[x['what']]}: {x['kind']} {x['name']}" + (f" · {', '.join(x['changes'][:8])}{f' 외 {len(x['changes']) - 8}곳' if len(x['changes']) > 8 else ''}" if x["changes"] else ""))
    if any(x["error"] for x in looks):
        out.line("r", "✘ 클러스터가 받아 주지 않는 것이 있어서 아무것도 적용하지 않았어요")
        track.refused.add(name)
        out.end("바뀌는 것 확인", False)
        return False
    if text := note(looks):
        out.line("y", f"⚠ {text}")
    out.end("바뀌는 것 확인")

    out.start("적용하기")
    await asyncio.to_thread(_keep, plan.no, {"commit": commit, "cluster": t["cluster"], "namespace": t["namespace"], "objects": objects})
    done: list[dict[str, Any]] = []
    for o in objects:
        try:
            done.append(await asyncio.to_thread(k.apply, o))
        except KubeError as e:
            out.line("r", f"✘ {o['kind']} {o['metadata']['name']}: {_friendly(o, e)}")
            if done:
                out.line("r", f"앞의 {len(done)}개는 이미 적용됐어요")
            (track.lost if e.kind == "lost" else track.failed if done else track.before if e.kind == "connect" else track.refused).add(name)
            out.end("적용하기", False)
            return False
        track.changed.add(name)
    out.line("g", f"적용했어요 · 리소스 {len(done)}개")
    out.end("적용하기")

    # ---------- watch: the job's own workload first ----------
    out.start("롤아웃 지켜보기")
    todo = sorted((w for o, w in zip(objects, done) if o["kind"] in WORKLOADS), key=lambda w: w["metadata"]["name"] != t["name"])
    kinds = {o["metadata"]["name"]: o["kind"] for o in objects if o["kind"] in WORKLOADS}
    end, ok = time.monotonic() + plan.timeout, True
    for w in todo:
        who = w["metadata"]["name"]
        box = t["container"] if (w.get("kind") or kinds[who], who) == (t["kind"], t["name"]) else w["spec"]["template"]["spec"]["containers"][0]["name"]
        if len(todo) > 1:
            out.line("", f"— {w.get('kind') or kinds[who]} {who}")
        one = {**t, "kind": w.get("kind") or kinds[who], "name": who, "container": box}
        if not await watch(plan, out, k, state.container_image(w, box) or "", one, pods.get(who, set()) if one["kind"] == "Deployment" else set(), end):
            ok = False
            break
    out.end("롤아웃 지켜보기", ok)

    out.start("마무리")
    if ok:
        out.line("g", f"✔ 배포 성공 · {plan.done_label} · 리소스 {len(done)}개")
    elif track.lost:
        out.line("r", "✘ 배포가 어떻게 끝났는지 알 수 없어요. 클러스터 연결을 확인한 뒤 작업 화면에서 파드 상태를 봐 주세요.")
    else:
        out.line("r", "✘ 배포 실패 · 클러스터에는 새 설정이 적용된 채로 남아 있어요. 이전 버전으로 되돌리면 그때 매니페스트로 다시 맞춰져요.")
    out.end("마무리", ok)
    return ok
