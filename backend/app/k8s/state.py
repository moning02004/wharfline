"""What a workload and its pods are doing, read from the API's answers and said in plain words."""

from __future__ import annotations

import re
from typing import Any

from .client import Kube, KubeError

# Reasons that don't go away by waiting a moment
BROKEN = {"image", "crash", "resources", "node", "config", "start"}


def key_of(t: dict[str, Any]) -> str:
    """Names a job's workload within its cluster."""
    return f"{t['namespace']}/{t['kind']}/{t['name']}"


def _short(text: str, n: int = 220) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n] + "…"


SURE_CRASHES = 3  # started again this often and still dying


def _waiting(c: dict[str, Any]) -> tuple[str, str, bool] | None:
    """(code, words, won't get better by waiting) of a container that can't start or keeps dying."""
    st = c.get("state") or {}
    wait, last = st.get("waiting") or {}, (c.get("lastState") or {}).get("terminated") or {}
    why, said = wait.get("reason") or "", wait.get("message") or ""
    if why in ("ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull", "RegistryUnavailable"):
        if why == "InvalidImageName":
            return "image", "이미지 이름이 잘못됐어요", True
        # first: "denied: … does not exist or may require login" doesn't say that the tag is missing
        if re.search(r"unauthorized|denied|forbidden|authentication", said, re.I):
            return "image", "이미지를 받지 못했어요 · 레지스트리가 로그인을 요구해요 (imagePullSecrets를 확인해 주세요)", False
        if re.search(r"not found|manifest unknown|does not exist", said, re.I):
            return "image", "이미지를 받지 못했어요 · 레지스트리에 이 태그가 없어요", True
        return "image", "이미지를 받지 못했어요", False
    if why == "CrashLoopBackOff" or (last and not c.get("ready") and int(c.get("restartCount") or 0) >= 2):
        n, code = int(c.get("restartCount") or 0), last.get("exitCode")
        cause = "메모리를 너무 많이 써서 꺼졌어요" if last.get("reason") == "OOMKilled" else f"종료 코드 {code}" if code is not None else ""
        return "crash", " · ".join(x for x in (f"계속 죽어요 ({n}번 다시 시작)", cause) if x), n >= SURE_CRASHES
    if why == "CreateContainerConfigError":
        return "config", f"설정을 찾지 못해 시작하지 못했어요 (ConfigMap·Secret 확인) · {_short(said)}", False
    if why in ("CreateContainerError", "RunContainerError"):
        return "start", f"컨테이너를 시작하지 못했어요 · {_short(said)}", False
    return None


def _unplaced(said: str) -> tuple[str, str]:
    lacks = [label for word, label in (("cpu", "CPU"), ("memory", "메모리"), ("ephemeral-storage", "디스크"), ("pods", "파드 자리")) if f"Insufficient {word}" in said]
    if lacks:
        return "resources", f"자원이 부족해서 자리를 잡지 못했어요 · 모자란 것: {', '.join(lacks)}"
    return "node", f"들어갈 수 있는 노드가 없어요 · {_short(said)}"


def pod_view(p: dict[str, Any], container: str = "") -> dict[str, Any]:
    """{name, state, tone, text, ready, restarts, image, node, startedAt, sure}. `sure`: broken for good. `state`: ready | starting | leaving | done | a code in BROKEN."""
    meta, spec, st = p.get("metadata") or {}, p.get("spec") or {}, p.get("status") or {}
    conds = {c.get("type"): c for c in st.get("conditions") or []}
    boxes = [*(st.get("initContainerStatuses") or []), *(st.get("containerStatuses") or [])]
    out = {"name": meta.get("name", ""), "ready": (conds.get("Ready") or {}).get("status") == "True", "restarts": sum(int(c.get("restartCount") or 0) for c in boxes),
           "image": next((c.get("image", "") for c in spec.get("containers") or [] if c.get("name") == container), ""), "node": spec.get("nodeName") or "",
           "startedAt": st.get("startTime") or meta.get("creationTimestamp"), "revision": (meta.get("labels") or {}).get("controller-revision-hash", ""), "sure": False}

    def say(state: str, tone: str, text: str) -> dict[str, Any]:
        return {**out, "state": state, "tone": tone, "text": text}

    if meta.get("deletionTimestamp"):
        return {**say("leaving", "neutral", "정리하는 중"), "ready": False}
    if out["ready"]:
        return say("ready", "ok", "준비됨")
    placed = conds.get("PodScheduled") or {}
    if placed.get("status") == "False":
        code, text = _unplaced(placed.get("message") or "")
        return say(code, "bad", text)
    for c in boxes:
        if bad := _waiting(c):
            return {**say(bad[0], "bad", bad[1]), "sure": bad[2]}
    if st.get("phase") == "Failed":
        return say("crash", "bad", "꺼졌어요" + (f" · {_short(st.get('message') or st.get('reason') or '')}" if st.get("message") or st.get("reason") else ""))
    if st.get("phase") == "Succeeded":
        return say("done", "neutral", "끝났어요")
    if any((c.get("state") or {}).get("running") for c in st.get("containerStatuses") or []):
        return say("starting", "warn", "떴지만 아직 준비 확인을 통과하지 못했어요")
    return say("starting", "warn", "시작하는 중")


def container_image(w: dict[str, Any], container: str) -> str | None:
    """The image set on the workload's container; None when it has no such container."""
    boxes = (((w.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
    return next((c.get("image", "") for c in boxes if c.get("name") == container), None)


def wanted(w: dict[str, Any]) -> int:
    n = (w.get("spec") or {}).get("replicas")
    return 1 if n is None else int(n)


def summary(w: dict[str, Any], container: str) -> dict[str, Any]:
    """What lists show without asking the cluster again."""
    return {"want": wanted(w), "ready": int((w.get("status") or {}).get("readyReplicas") or 0), "image": container_image(w, container) or ""}


def look(k: Kube, t: dict[str, Any]) -> dict[str, Any]:
    """The workload and its pods now: {want, ready, image, pods}. Raises KubeError."""
    w = k.workload(t)
    pods = [pod_view(p, t["container"]) for p in k.pods(t["namespace"], (w.get("spec") or {}).get("selector") or {})]
    return {**summary(w, t["container"]), "pods": sorted(pods, key=lambda p: (p["state"] in ("ready", "leaving"), p["name"]))}


def workloads(k: Kube, namespace: str) -> list[dict[str, Any]]:
    """Deployments and StatefulSets with their containers. A kind this login may not list is left out; neither allowed: raises."""
    out, refused = [], None
    for kind in ("Deployment", "StatefulSet"):
        try:
            found = k.items(k.workload_path(namespace, kind))
        except KubeError as e:
            if e.kind != "forbidden":
                raise
            refused = e
            continue
        for w in found:
            boxes = w["spec"]["template"]["spec"].get("containers") or []
            out.append({"kind": kind, "name": w["metadata"]["name"], "want": wanted(w), "ready": int((w.get("status") or {}).get("readyReplicas") or 0),
                        "containers": [{"name": c["name"], "image": c.get("image", "")} for c in boxes]})
    if refused and not out:
        raise refused
    return sorted(out, key=lambda x: x["name"])


def rolled_out(w: dict[str, Any], kind: str) -> tuple[bool, str]:
    """(finished, why it can't finish any more). The same conditions as `kubectl rollout status`."""
    spec, st, want = w.get("spec") or {}, w.get("status") or {}, wanted(w)
    if int(st.get("observedGeneration") or 0) < int((w.get("metadata") or {}).get("generation") or 0):
        return False, ""
    new = int(st.get("updatedReplicas") or 0)
    if kind == "Deployment":
        for c in st.get("conditions") or []:
            if c.get("type") == "Progressing" and c.get("reason") == "ProgressDeadlineExceeded":
                return False, "쿠버네티스가 정한 시간(progressDeadlineSeconds) 안에 새 파드가 준비되지 않았어요"
        return new >= want and int(st.get("replicas") or 0) <= new and int(st.get("availableReplicas") or 0) >= want, ""
    part = int((((spec.get("updateStrategy") or {}).get("rollingUpdate")) or {}).get("partition") or 0)
    if part:  # only the pods from this number up are updated, on purpose
        return new >= max(0, want - part) and int(st.get("readyReplicas") or 0) >= want, ""
    return int(st.get("readyReplicas") or 0) >= want and (want == 0 or st.get("updateRevision") == st.get("currentRevision")), ""


def cant_create(w: dict[str, Any]) -> str:
    """Pods could not even be made (a quota, a policy)."""
    for c in (w.get("status") or {}).get("conditions") or []:
        if c.get("type") == "ReplicaFailure" and c.get("status") == "True":
            said = c.get("message") or ""
            return "네임스페이스에 정해 둔 자원 한도를 넘어서 파드를 만들지 못했어요" if "exceeded quota" in said else f"파드를 만들지 못했어요 · {_short(said)}"
    return ""
