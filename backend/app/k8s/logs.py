"""A pod's last log lines for the job's page, with what looks like a secret hidden.

Wharfline can't read the cluster's Secrets, so it can't know their values: it hides values by the name written next to
them, by their shape, and the pod's own plainly written variables with a secret's name. An app that prints a secret in
some other way still shows it, which the page says.
"""

from __future__ import annotations

import re
from typing import Any

from ..playinspect import SECRET_NAME
from .client import Kube, KubeError

LINES = 200
MAX_BYTES = 256 * 1024
HIDDEN = "••••••••"

NAMED = re.compile(
    r"""(?P<head>[\w.-]*(?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credentials?|authorization)[\w-]*\\?["']?\s*[:=]\s*)"""
    r"""(?P<value>\\?"(?:[^"\\]|\\.)*"?|'[^']*'?|(?:Bearer|Basic)\s+\S+|[^\s,;&}\]]+)""", re.I)
SHAPES = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"(?<=://)[^/\s:@]*:[^/\s@]+(?=@)"),  # https://user:password@host
    re.compile(r"(?i)(?<=\bBearer )[\w.~+/=-]{8,}|(?<=\bBasic )[\w+/=]{12,}"),
    re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"),  # JWT
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\b(?:gh[pousr]_|github_pat_|glpat-|xox[abprs]-|sk[-_](?:live|test|ant|proj)?[-_]?)[\w-]{16,}"),
)


def hide(text: str, known: list[str]) -> str:
    for x in sorted({k for k in known if len(k) >= 4}, key=len, reverse=True):
        text = text.replace(x, HIDDEN)
    for shape in SHAPES:
        text = shape.sub(HIDDEN, text)
    return NAMED.sub(lambda f: f["head"] + HIDDEN, text)


def read(k: Kube, t: dict[str, Any], pod: str, container: str, previous: bool) -> dict[str, Any]:
    """{pod, container, containers: [{name, restarts}], previous, text, note}. Only pods of the job's own workload. Raises KubeError."""
    p = next((x for x in k.pods(t["namespace"], (k.workload(t).get("spec") or {}).get("selector") or {}) if x["metadata"]["name"] == pod), None)
    if p is None:
        raise KubeError("missing", "이 파드는 이제 없어요. 새로 뜬 파드를 골라 주세요")
    spec, st = p.get("spec") or {}, p.get("status") or {}
    boxes = [*(spec.get("containers") or []), *(spec.get("initContainers") or [])]
    again = {c["name"]: int(c.get("restartCount") or 0) for key in ("containerStatuses", "initContainerStatuses") for c in st.get(key) or []}
    names = [c["name"] for c in boxes]
    use = container or (t["container"] if t["container"] in names else names[0])
    if use not in names:
        raise KubeError("missing", f"이 파드에 컨테이너 {use}이(가) 없어요")
    out = {"pod": pod, "container": use, "containers": [{"name": n, "restarts": again.get(n, 0)} for n in names], "previous": previous, "text": "", "note": ""}
    known = [str(e["value"]) for c in boxes for e in c.get("env") or [] if e.get("value") and SECRET_NAME.search(e["name"])]
    try:
        out["text"] = hide(k.log(t["namespace"], pod, use, LINES, MAX_BYTES, previous), known)
    except KubeError as e:
        if e.kind == "forbidden":
            raise KubeError("forbidden", "로그를 볼 권한이 없어요. 클러스터 관리자가 최소 권한 예시의 pods/log 줄을 더해야 해요") from e
        if e.status != 400:
            raise
        out["note"] = "다시 시작하기 전의 로그가 남아 있지 않아요." if previous else "컨테이너가 아직 시작하지 않아서 로그가 없어요."
    if not out["text"] and not out["note"]:
        out["note"] = "아직 남긴 로그가 없어요."
    return out
