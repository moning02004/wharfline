"""One deploy to Kubernetes: set the container's image, then watch until every pod runs it (executor.execute calls `run`).

Nothing but the image is changed. Applying a folder of yaml is apply.py, which watches with the same `watch`.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from ..executor import Out, Plan
from . import state
from .client import Kube, KubeError

STEPS = ["준비", "클러스터 연결", "이미지 바꾸기", "롤아웃 지켜보기", "마무리"]
TICK = 2.0  # seconds between looks at a rollout
GONE_FOR = 40.0  # a tag the registry doesn't have, for this long: about three tries of the cluster to pull it
LOST_AFTER = 60.0  # no answer from the cluster for this long: how it ended isn't known


@dataclass
class KubePlan(Plan):
    conn: dict[str, Any] = field(default_factory=dict)  # client.read_config
    target: dict[str, Any] = field(default_factory=dict)  # Job.kube
    place: str = ""  # "shop · web"
    timeout: float = 300.0
    # jobs that apply manifests (apply.py)
    image: str = ""  # the job's image, without a tag
    tag: str = ""
    kept: dict[str, Any] | None = None  # going back: what the run of that version applied (Run.manifests)


def minutes(sec: float) -> str:
    return f"{int(sec // 60)}분" if sec >= 60 and sec % 60 == 0 else f"{int(sec)}초"


async def run(plan: KubePlan, out: Out) -> bool:
    t, track, name = plan.target, plan.track, plan.place

    # ---------- connect ----------
    out.start("클러스터 연결")
    try:
        k = await asyncio.to_thread(Kube, plan.conn)
        w = await asyncio.to_thread(k.workload, t)
    except KubeError as e:
        text = f"{t['namespace']} 네임스페이스에 {t['kind']} {t['name']}이(가) 없어요" if e.kind == "missing" else str(e)
        out.line("r", f"✘ {text}")
        (track.before if e.kind in ("connect", "lost") else track.refused).add(name)
        out.end("클러스터 연결", False)
        return False
    now = state.container_image(w, t["container"])
    out.line("g", f"ok: {plan.conn['server']} · {t['kind']} {t['name']} · 파드 {state.wanted(w)}개")
    if why := cannot(w, t, now):
        out.line("r", f"✘ {why}")
        track.refused.add(name)
        out.end("클러스터 연결", False)
        return False
    out.end("클러스터 연결")

    # ---------- set the image ----------
    out.start("이미지 바꾸기")
    image = plan.extra_vars["image_ref"]  # tag@digest once pinned (executor.pin_images)
    out.line("", f"지금: {now}")
    if now == image:
        out.line("y", "이미 같은 이미지로 설정돼 있어서 바꾼 것은 없어요. 파드 상태만 확인할게요.")
    else:
        out.line("", f"바꿈: {image}")
        try:
            w = await asyncio.to_thread(k.set_image, t, image)
        except KubeError as e:
            out.line("r", f"✘ {e}")
            {"connect": track.before, "lost": track.lost}.get(e.kind, track.refused).add(name)
            out.end("이미지 바꾸기", False)
            return False
        out.line("y", f"changed: {t['kind']} {t['name']} · 컨테이너 {t['container']}")
    track.changed.add(name)
    out.end("이미지 바꾸기")

    # ---------- watch ----------
    out.start("롤아웃 지켜보기")
    ok = await watch(plan, out, k, image)
    out.end("롤아웃 지켜보기", ok)

    out.start("마무리")
    if ok:
        out.line("g", f"✔ 배포 성공 · {plan.done_label} · 파드 {state.wanted(w)}개")
    elif track.lost:
        out.line("r", "✘ 배포가 어떻게 끝났는지 알 수 없어요. 클러스터 연결을 확인한 뒤 작업 화면에서 파드 상태를 봐 주세요.")
    else:
        out.line("r", "✘ 배포 실패 · 클러스터에는 새 버전이 설정된 채로 남아 있어요. 이전 버전으로 되돌리면 다시 맞춰져요.")
    out.end("마무리", ok)
    return ok


def cannot(w: dict[str, Any], t: dict[str, Any], now: str | None) -> str:
    """Why setting an image on this workload would not roll anything out; "" when it would."""
    spec = w.get("spec") or {}
    if now is None:
        return f"{t['kind']} {t['name']}에 컨테이너 {t['container']}이(가) 없어요. 작업에서 컨테이너를 다시 골라 주세요"
    if spec.get("paused"):
        return "이 Deployment는 롤아웃이 멈춰 있어요(paused). `kubectl rollout resume`으로 다시 켠 뒤 배포해 주세요"
    if (spec.get("updateStrategy") or {}).get("type") == "OnDelete":
        return "이 StatefulSet은 업데이트 방식이 OnDelete라, 이미지를 바꿔도 파드가 저절로 바뀌지 않아요. RollingUpdate로 바꿔 주세요"
    return ""


async def watch(plan: KubePlan, out: Out, k: Kube, image: str, t: dict[str, Any] | None = None, before: set[str] | frozenset[str] = frozenset(),
                end: float | None = None) -> bool:
    """Until every pod runs the image and is ready. Says what changed since the last look, and each pod's trouble once.
    `before`: a Deployment's pods that are being replaced, for when old and new have the same image."""
    t, track, name = t or plan.target, plan.track, plan.place
    end, heard, shown = end or time.monotonic() + plan.timeout, time.monotonic(), ""
    told: set[tuple[str, str]] = set()
    swept: set[str] = set()
    gone: dict[str, float] = {}  # pod: since when the registry says it has no such tag
    full_text: dict[tuple[str, str], str] = {}  # the reason in detail: the cluster gives it only every other time
    while True:
        try:
            w = await asyncio.to_thread(k.workload, t)
            pods = [state.pod_view(p, t["container"]) for p in await asyncio.to_thread(k.pods, t["namespace"], w["spec"].get("selector") or {})]
        except KubeError as e:
            if e.kind in ("forbidden", "auth", "missing"):  # changed, but it can't be seen any more
                out.line("r", f"✘ {e if e.kind != 'missing' else '배포하는 사이에 워크로드가 지워졌어요'}")
                track.lost.add(name)
                return False
            if time.monotonic() - heard > LOST_AFTER or time.monotonic() > end:
                out.line("r", f"✘ {e}")
                track.lost.add(name)
                return False
            await asyncio.sleep(TICK)
            continue
        heard, want = time.monotonic(), state.wanted(w)
        rev = (w.get("status") or {}).get("updateRevision", "")
        seen = int((w.get("status") or {}).get("observedGeneration") or 0) >= int(w["metadata"].get("generation") or 0)
        new = [p for p in pods if p["state"] != "leaving" and (p["revision"] == rev if t["kind"] == "StatefulSet" else p["image"] == image and p["name"] not in before)]
        old = [p for p in pods if p not in new and p["state"] != "leaving"]
        if not seen:  # which pods are new isn't settled yet: a broken one may be from before
            new = []
        if seen:
            line = f"준비된 파드 {sum(p['ready'] for p in new)}/{want}" + (f" · 이전 버전 {len(old)}개 남음" if old else "")
            if line != shown:
                out.line("", line)
                shown = line
        finished, stuck = state.rolled_out(w, t["kind"])
        if finished and state.container_image(w, t["container"]) == image:
            if not want:
                out.line("y", "파드 수가 0으로 설정돼 있어서 뜬 파드는 없어요.")
            return True
        found = [((p["name"], p["state"]), f"{p['name']}: {p['text']}") for p in new if p["state"] in state.BROKEN]
        for key, x in found:
            if not full_text.get(key, "").startswith(x):
                full_text[key] = x
        found = [(key, full_text[key]) for key, _ in found]
        if full := state.cant_create(w):
            found.append((("", "create"), full))
        for key, x in found:
            if key not in told:
                told.add(key)
                out.line("r", f"⚠ {x}")
        if state.container_image(w, t["container"]) != image:
            out.line("r", "✘ 배포하는 사이에 누군가 이미지를 다른 것으로 바꿨어요")
            track.lost.add(name)
            return False
        if t["kind"] == "StatefulSet" and seen:
            await sweep(k, t, old, swept, out)
        for p in new:
            if p["state"] == "image" and p["sure"]:
                gone.setdefault(p["name"], heard)
            elif p["state"] != "image":
                gone.pop(p["name"], None)
        # Waiting on won't help: a tag that stays missing, or an app that died again and again
        sure = any(p["state"] == "crash" and p["sure"] or p["name"] in gone and heard - gone[p["name"]] >= GONE_FOR for p in new)
        if sure or stuck or time.monotonic() > end:
            why = "기다려도 나아지지 않을 실패라서 제한 시간 전에 끝냈어요" if sure else stuck or f"{minutes(plan.timeout)} 안에 새 파드가 모두 준비되지 않았어요"
            out.line("r", f"✘ {why}")
            for _, x in found:
                out.line("r", f"  {x}")
            if up := sum(p["ready"] for p in old):
                out.line("y", f"이전 버전 파드 {up}개는 아직 떠 있어서 요청을 받고 있어요.")
            track.failed.add(name)
            return False
        await asyncio.sleep(TICK)


async def sweep(k: Kube, t: dict[str, Any], old: list[dict[str, Any]], swept: set[str], out: Out) -> None:
    """A StatefulSet waits forever for a broken pod of another version before it replaces it, so going back never ends by
    itself (a known limit of Kubernetes). Such a pod serves nobody: remove it, and it comes back with the new setting."""
    for p in old:
        if p["state"] not in state.BROKEN or p["name"] in swept:
            continue
        swept.add(p["name"])
        try:
            await asyncio.to_thread(k.delete_pod, t["namespace"], p["name"])
            out.line("y", f"{p['name']}: 고장 난 채로 롤아웃을 막고 있어서 치웠어요. 새 설정으로 다시 떠요.")
        except KubeError as e:
            out.line("y", f"{p['name']}: 고장 난 채로 롤아웃을 막고 있어요. 직접 지워 주세요 (kubectl -n {t['namespace']} delete pod {p['name']}) · {e}")
