"""Why a deploy failed, as far as it matters for what may follow.

  before_change  no server was changed: trying again is safe
  change         a deploy step failed on a server: going back may help
  partial        some servers have the new version, others could not be reached: neither helps
  unknown        contact was lost while a server was working: it may still be going
  config         a setting is wrong: the same would happen again

When it isn't certain, it is unknown.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

KINDS = ("before_change", "change", "partial", "unknown", "config")
LABELS = {
    "before_change": "서버를 바꾸기 전에 실패했어요",
    "change": "배포 단계에서 실패했어요",
    "partial": "일부 서버에는 배포하지 못했어요",
    "unknown": "서버가 어디까지 바뀌었는지 알 수 없어요",
    "config": "설정을 확인해야 해요",
}
CLUSTER_LABELS = {
    **LABELS,
    "before_change": "클러스터를 바꾸기 전에 실패했어요",
    "change": "새 버전으로 바꾸는 중에 실패했어요",
    "unknown": "클러스터에서 어디까지 바뀌었는지 알 수 없어요",
}


@dataclass
class Tracker:
    """Filled in by the executor as a run goes on: server names, by what happened to them."""

    missing: set[str] = field(default_factory=set)  # its agent didn't answer when the run started
    before: set[str] = field(default_factory=set)  # stopped before anything on it changed
    refused: set[str] = field(default_factory=set)  # the server or a setting said no, before anything changed
    changed: set[str] = field(default_factory=set)  # a deploy step started on it
    failed: set[str] = field(default_factory=set)  # a deploy step ended badly
    lost: set[str] = field(default_factory=set)  # contact lost, or stopped halfway, during a deploy step
    unseen: set[str] = field(default_factory=set)  # deployed, but it can't tell whether the service is up (app/verify.py)
    config: bool = False  # the run itself can't work as it is set up
    broken: bool = False  # the runner failed: nothing is known
    cluster: bool = False  # it deploys to a cluster: the names are workloads, not servers
    step: str = ""  # the first step that went wrong

    def at(self, step: str) -> None:
        self.step = self.step or step

    def result(self) -> dict[str, Any]:
        def out(kind: str, hosts: set[str]) -> dict[str, Any]:
            return {"kind": kind, "step": self.step, "hosts": sorted(hosts), **({"cluster": True} if self.cluster else {})}

        if self.broken or self.lost:
            return out("unknown", self.lost)
        if self.failed:
            return out("change", self.failed)
        if self.unseen:
            return out("config", self.unseen)
        untouched = self.missing | self.before | self.refused
        if self.changed:
            return out("partial" if untouched else "unknown", untouched)
        if self.config or (self.refused and not self.before and not self.missing):
            return out("config", self.refused)
        return out("before_change", untouched)


# The runner's own step names in plain words, as the screens show them (frontend/src/lib/steps.ts). Steps people wrote themselves keep their names.
STEPS = {"준비": "배포 준비", "플레이북 가져오기": "배포 방법 가져오기", "서버 연결": "서버에 연결", "파일 올리기": "배포 파일 보내기", ".env 전송": "설정값(.env) 보내기",
         "레지스트리 로그인": "이미지 저장소에 로그인", "플레이북 실행": "서버에서 배포 실행", "클러스터 연결": "클러스터에 연결", "이미지 바꾸기": "새 버전으로 바꾸기",
         "매니페스트 읽기": "설정(yaml) 가져오기", "바뀌는 것 확인": "바뀌는 것 미리 확인", "적용하기": "클러스터에 적용", "롤아웃 지켜보기": "새 버전이 다 뜨는지 확인",
         "마무리": "정리하고 마치기", "배포 후 확인": "잘 떴는지 확인"}


def label(f: dict[str, Any] | None) -> str:
    f = f or {}
    return (CLUSTER_LABELS if f.get("cluster") else LABELS).get(f.get("kind", ""), "")


def text(f: dict[str, Any] | None) -> str:
    """One line for people: what kind of failure, where."""
    if not f:
        return ""
    hosts = f.get("hosts") or []
    where = [f"“{STEPS.get(f['step'], f['step'])}” 단계" if f.get("step") else "", (", ".join(hosts[:3]) + (f" 외 {len(hosts) - 3}대" if len(hosts) > 3 else "")) if hosts else ""]
    return " · ".join([label(f)] + [w for w in where if w])
