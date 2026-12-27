"""배포 후 확인: after a deploy, does the service really answer? Off unless the job asks for it (jobs.verify).

  {"kind": "http", "url": "http://127.0.0.1:8080/health", "status": 200, "timeout": 60}
  {"kind": "health", "timeout": 120}      its containers run, and are healthy when they have a health check

Each server the run deployed to checks itself, through its agent and as the job's account: an address like 127.0.0.1
means that server, and Wharfline itself never opens the address. It is the run's last step, after the domains are linked.
A job that runs docker compose is also watched for a while (app/composestate.py), asked for or not: `up -d` is content once a
container has started, even when it dies right after.
When it doesn't come good in time the run fails as `change` (ops/failure.py), which the 자동 대응 rules then take up.
A server that can't look (no curl, no such container) is `config`: nothing is known to be wrong with the new version.
"""

from __future__ import annotations

import asyncio
import re
import shlex
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel

from . import composestate, composeup

if TYPE_CHECKING:
    from .executor import Out, Plan

STEP = "배포 후 확인"
MARK = "# wharfline-verify"
URL_RE = re.compile(r"^https?://[^\s/@\\]+(/[^\s\\]*)?$")
TIMEOUT = {"http": 60, "health": 120}
CANT = 3  # the script's exit code for "this server can't look"


class VerifyIn(BaseModel):
    kind: Literal["off", "http", "health"]
    url: str = ""
    status: int = 200
    timeout: int | None = None


def check(v: VerifyIn | None) -> dict[str, Any] | None:
    """What a form sent, as it is kept; None when it is off."""
    if v is None or v.kind == "off":
        return None
    timeout = TIMEOUT[v.kind] if v.timeout is None else v.timeout
    if not 5 <= timeout <= 600:
        raise HTTPException(400, "배포 후 확인은 5초에서 600초까지 기다릴 수 있어요.")
    if v.kind == "health":
        return {"kind": "health", "timeout": timeout}
    url = v.url.strip()
    if len(url) > 500 or not URL_RE.match(url):
        raise HTTPException(400, "배포 후 확인 주소는 http://나 https://로 시작해야 해요. 예: http://127.0.0.1:8080/health")
    if not 100 <= v.status <= 599:
        raise HTTPException(400, "기대하는 응답 코드는 100에서 599 사이예요. 보통 200이에요.")
    return {"kind": "http", "url": url, "status": v.status, "timeout": timeout}


def text(v: dict[str, Any]) -> str:
    if v["kind"] == "http":
        return f"{v['url']} 이(가) {v['status']}(으)로 응답할 때까지 (최대 {v['timeout']}초)"
    return f"컨테이너가 정상으로 뜰 때까지 (최대 {v['timeout']}초)"


# ---------- what each server runs ----------
# Two good looks in a row: one can fall between two crashes.

HTTP = """
if command -v curl >/dev/null 2>&1; then
  look() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$U" 2>/dev/null; }
elif command -v wget >/dev/null 2>&1; then
  look() { wget -S -O /dev/null -T 10 -t 1 --max-redirect=0 "$U" 2>&1 | sed -n 's/^ *HTTP[^ ]* \\([0-9][0-9][0-9]\\).*/\\1/p' | head -n 1; }
else
  echo "이 서버에 curl도 wget도 없어서 주소를 확인할 수 없어요."; exit 3
fi
good=0; last=
while :; do
  c=$(look); [ -n "$c" ] || c=000
  if [ "$c" = "$W" ]; then
    good=$((good + 1))
    if [ $good -ge 2 ]; then echo "응답 $c · 정상이에요"; exit 0; fi
  else
    good=0
    if [ "$c" != "$last" ]; then
      if [ "$c" = 000 ]; then echo "아직 연결되지 않아요. 기다리는 중이에요"; else echo "응답 $c · $W 이(가) 나오길 기다려요"; fi
    fi
  fi
  last=$c
  [ "$(date +%s)" -lt "$END" ] || break
  sleep 2
done
if [ "$last" = 000 ]; then echo "$T초 동안 연결되지 않았어요."; else echo "$T초를 기다렸지만 응답이 $last 이에요. 기대한 응답은 $W 이에요."; fi
exit 1
"""

HEALTH = """
D=docker
if ! docker ps -q >/dev/null 2>&1; then
  if sudo -n docker ps -q >/dev/null 2>&1; then D="sudo -n docker"; else echo "이 계정으로는 docker를 볼 수 없어서 컨테이너를 확인할 수 없어요."; exit 3; fi
fi
REAL=$(cd "$P" 2>/dev/null && pwd -P)
find_all() {
  for f in "label=com.docker.compose.project.working_dir=$P" "label=com.docker.compose.project.working_dir=${REAL:-$P}" "label=com.docker.compose.project=$N" "name=^/?$N\\$"; do
    ids=$($D ps -aq --filter "$f" 2>/dev/null)
    if [ -n "$ids" ]; then echo "$ids"; return; fi
  done
}
before=; told=; none=0
while :; do
  ids=$(find_all); wait=; up=0; now=
  if [ -z "$ids" ]; then
    none=$((none + 1)); wait="컨테이너가 보이지 않아요"
    if [ $none -ge 4 ]; then echo "이 작업의 컨테이너를 찾지 못해서 확인할 수 없어요. 주소로 확인하는 방법을 써 주세요."; exit 3; fi
  else
    now=$($D inspect -f '{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}-{{end}} {{.State.ExitCode}} {{.RestartCount}}' $ids 2>/dev/null)
    while read -r name state health code restarts; do
      [ -n "$name" ] || continue
      name=${name#/}
      case "$state/$health" in
        running/healthy|running/-) up=$((up + 1)) ;;
        running/starting) wait="$name: 준비 중이에요" ;;
        running/*) wait="$name: 떠 있지만 헬스체크가 실패해요" ;;
        exited/*) [ "$code" = 0 ] || wait="$name: 꺼졌어요 (종료 코드 $code)" ;;
        restarting/*) wait="$name: 계속 재시작돼요 (종료 코드 $code)" ;;
        *) wait="$name: $state" ;;
      esac
    done <<EOF
$now
EOF
    if [ -z "$wait" ] && [ $up -eq 0 ]; then wait="떠 있는 컨테이너가 없어요"; fi
    if [ -z "$wait" ] && [ "$now" = "$before" ]; then echo "컨테이너 $up개가 정상이에요"; exit 0; fi
  fi
  before=$now
  if [ -n "$wait" ] && [ "$wait" != "$told" ]; then echo "$wait"; told=$wait; fi
  [ "$(date +%s)" -lt "$END" ] || break
  sleep 3
done
echo "$T초 동안 정상이 되지 않았어요. ${wait:-컨테이너가 자꾸 다시 시작돼요}"
exit 1
"""


def watch_text(w: dict[str, Any]) -> str:
    return f"올린 컨테이너가 꺼지거나 자꾸 다시 시작되지 않는지 {w['min']}초 동안 지켜봐요" + (f" (정상이 될 때까지 최대 {w['max']}초)" if w["strict"] else "")


def watch_plan(job: dict[str, Any]) -> dict[str, Any] | None:
    """How a run of this job is watched: at least `min` seconds, at most `max`. `strict`: someone asked that it be healthy by then."""
    v, seconds = job.get("verify"), composestate.watch_seconds(job)
    strict = bool(v and v["kind"] == "health") and composeup.uses(job.get("script"))
    if not seconds and not strict:
        return None
    return {"min": seconds, "max": max(seconds, v["timeout"]) if strict else seconds + composestate.GRACE, "strict": strict}


def script(v: dict[str, Any], folder: str, app: str) -> str:
    q = shlex.quote
    head = [MARK, f"T={int(v['timeout'])}", "END=$(( $(date +%s) + T ))"]
    if v["kind"] == "http":
        return "\n".join([*head, f"U={q(v['url'])}", f"W={int(v['status'])}"]) + HTTP
    return "\n".join([*head, f"P={q(folder)}", f"N={q(app)}"]) + HEALTH


async def run(plan: Plan, out: Out) -> bool:
    """The run's last step, on every server it deployed to."""
    from . import executor
    from . import store as s

    v, app = plan.verify, s.app_slug(plan.job_name)
    out.start(STEP)
    out.line("h", f"TASK [{STEP}] " + "*" * 24)
    if plan.watch:
        out.line("", watch_text(plan.watch))
        if v and v["kind"] == "health":
            v = None  # the watch looks at the same containers, and waits as long
    if v:
        out.line("", text(v))
    body = script(v, plan.service_path or f"/srv/{app}", app) if v else ""
    track = plan.track

    async def one(t: executor.Target) -> bool:
        if plan.watch:
            how = await composestate.watch(plan, out, t)
            if how == "bad" or (how != "ok" and plan.watch["strict"]):
                out.line("r", f"failed: [{t.name}]" + ("" if how == "bad" else " 확인할 수 없었어요"))
                (track.failed if how == "bad" else track.lost if how == "lost" else track.unseen).add(t.name)
                return False
            if not v:  # nobody asked for a check: a server that can't look doesn't fail the deploy
                out.line("g" if how == "ok" else "y", f"ok: [{t.name}]" + ("" if how == "ok" else " 새 버전은 올렸지만, 컨테이너가 계속 떠 있는지는 보지 못했어요"))
                return True
        try:
            rc = await executor.AgentConn(t).run(out, executor.SHELL, stdin=body, timeout=v["timeout"] + 60)
        except (executor.AgentError, ValueError) as e:
            out.line("r", f"failed: [{t.name}] {e}")
            track.lost.add(t.name)
            return False
        if rc == 0:
            out.line("g", f"ok: [{t.name}]")
            return True
        out.line("r", f"failed: [{t.name}]" + (" 확인할 수 없었어요" if rc == CANT else ""))
        (track.lost if rc < 0 else track.unseen if rc == CANT else track.failed).add(t.name)
        return False

    results = await asyncio.gather(*(one(t) for t in plan.targets))
    ok = all(results)
    if ok:
        out.line("g", f"✔ 배포 성공 · {plan.done_label} · 서버 {len(results)}대가 정상이에요")
    elif track.failed:
        out.line("r", f"✘ 배포 실패 · 새 버전을 올렸지만 서버 {len(track.failed)}대에서 정상으로 뜨지 않았어요")
    else:
        out.line("r", "✘ 새 버전은 올렸지만 잘 떴는지 확인하지 못했어요. 서비스를 직접 열어 보고, 작업의 '배포 후 확인' 설정을 살펴봐 주세요.")
    out.end(STEP, ok)
    return ok


def simulated_step(job: dict[str, Any], failed: bool, hosts: list[str]) -> dict[str, Any]:
    """The step in a played back run (tests, demos). An address that ends in /fail never answers."""
    v, w = job.get("verify"), watch_plan(job)
    if w and v and v["kind"] == "health":
        v = None
    lines = [("h", f"TASK [{STEP}] " + "*" * 24), *([("", watch_text(w))] if w else []), *([("", text(v))] if v else [])]
    if failed:
        return {"name": STEP, "lines": [*lines, ("y", "앞 단계가 실패해서 확인하지 않았어요")]}
    bad = bool(v) and v["kind"] == "http" and v["url"].endswith("/fail")
    lines += [("r" if bad else "g", f"{'failed' if bad else 'ok'}: [{h}]") for h in hosts]
    return {"name": STEP, "lines": lines, **({"fail": True} if bad else {})}
