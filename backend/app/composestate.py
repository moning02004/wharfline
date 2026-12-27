"""서비스 상태와 로그: what became of each service a compose job deploys.

`docker compose up -d` only starts containers: it ends well even when one dies a second later. So after a deploy the
containers are watched for a while (`watch`, part of the 배포 후 확인 step), and when a deploy fails, the state of every
service and the end of its log are read on the spot and kept with the run (`collect`). The job's page reads the same
whenever someone asks (`look`, `read_log`).

Everything goes through the agent's plain `exec`, so servers with an older agent work too. A container's log may hold
secrets: the values of its own variables with a secret's name are hidden on the server, before anything leaves it; what
Wharfline knows and what looks like a secret is hidden here (k8s/logs.py). Logs are never written to the run's log, which
Viewers read.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from . import composeup
from .agenthub import HUB, AgentError
from .k8s.logs import hide

if TYPE_CHECKING:
    from .executor import Out, Plan, Target

MARK = "# wharfline-services"
WATCH = 30  # seconds, when the job doesn't say
WATCH_MAX = 600
GRACE = 60  # how much longer a container that isn't ready yet may take, when nobody set a time
STEADY = 10  # a container that was started again counts as up once it has stayed up this long
EVERY = 3.0
CANT = 3  # the script's exit code for "this account can't see docker"

BAD_LINES, BAD_BYTES = 200, 48 * 1024  # kept of a service that isn't up
OK_LINES, OK_BYTES = 50, 8 * 1024
TOTAL = 512 * 1024  # of one run, all servers together
CALL_LINES = 600  # an agent sends at most 800 lines after a command ends
COLLECT_TIMEOUT = 60

UP, DONE, WAIT, BAD, OLD = "ok", "done", "wait", "bad", "old"


def watch_seconds(job: dict[str, Any]) -> int:
    """올린 뒤 지켜보기 of a job: 0 when it is off or the job has no compose."""
    if not composeup.uses(job.get("script")):
        return 0
    return WATCH if job.get("watch") is None else job["watch"]


# ---------- what a server runs ----------

BOX = ('@box {"id":{{json .ID}},"name":{{json .Name}},"service":{{json (index .Config.Labels "com.docker.compose.service")}},"oneoff":{{json (index .Config.Labels "com.docker.compose.oneoff")}},"image":{{json .Config.Image}},"created":{{json .Created}},'
       '"restarts":{{json .RestartCount}},"state":{{json .State.Status}},"code":{{json .State.ExitCode}},"oom":{{json .State.OOMKilled}},'
       '"error":{{json .State.Error}},"started":{{json .State.StartedAt}},"finished":{{json .State.FinishedAt}},'
       '"health":{{if .State.Health}}{{json .State.Health.Status}}{{else}}""{{end}}}')

DOCKER = """
D=docker
if ! docker ps -q >/dev/null 2>&1; then
  if sudo -n docker ps -q >/dev/null 2>&1; then D="sudo -n docker"; else exit 3; fi
fi
"""

SNAP = """
REAL=$(cd "$P" 2>/dev/null && pwd -P)
find_all() {
  ids=$(wl_compose ps -aq 2>/dev/null)
  if [ -n "$ids" ]; then echo "$ids"; return; fi
  for f in "label=com.docker.compose.project.working_dir=$P" "label=com.docker.compose.project.working_dir=${REAL:-$P}" "label=com.docker.compose.project=$N"; do
    ids=$($D ps -aq --filter "$f" 2>/dev/null)
    if [ -n "$ids" ]; then echo "$ids"; return; fi
  done
}
ids=$(find_all)
echo "@now $(date +%s)"
wl_compose config --services 2>/dev/null | sed 's/^/@want /'
[ -z "$ids" ] || $D inspect -f "$BOX" $ids 2>/dev/null
exit 0
"""

LOGS = r"""
wl_log() {
  S=$($D inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null | awk '
    { p = index($0, "="); if (!p) next; k = tolower(substr($0, 1, p - 1)); v = substr($0, p + 1)
      if (k ~ /pass|pwd|secret|token|credential|api_?key|access_?key|private_?key|auth|dsn|salt/ && length(v) >= 4 && v !~ /^(true|false|none|null)$/ && !(v ~ /^[0-9]+$/ && length(v) < 6)) print v
      if (match(v, /:\/\/[^\/@]*@/)) { u = substr(v, RSTART + 3, RLENGTH - 4); q = index(u, ":"); if (q && length(u) - q >= 4) print substr(u, q + 1) } }')
  echo "@log $1"
  $D logs --timestamps --tail "$2" "$1" 2>&1 | tail -c "$3" | wl_hide
  echo "@health $1"
  $D inspect -f '{{if .State.Health}}{{range .State.Health.Log}}{{json .Output}}{{println}}{{end}}{{end}}' "$1" 2>/dev/null | grep . | tail -n 1 | wl_hide
}
wl_hide() {
  tr -d '\000' | WL_S="$S" awk '
    BEGIN { n = split(ENVIRON["WL_S"], a, "\n"); for (i = 2; i <= n; i++) { x = a[i]; for (j = i - 1; j > 0 && length(a[j]) < length(x); j--) a[j + 1] = a[j]; a[j + 1] = x } }
    { s = $0; for (i = 1; i <= n; i++) { x = a[i]; if (length(x) < 4) continue; o = ""; while ((p = index(s, x)) > 0) { o = o substr(s, 1, p - 1) "••••••••"; s = substr(s, p + length(x)) } s = o s }
      print "|" substr(s, 1, 4000) }'
}
"""


def where(job: dict[str, Any], variables: dict[str, str], folder: str, app: str) -> str:
    """The start of every script here: the job's variables, its folder, and its own way of calling compose."""
    q = shlex.quote
    found = composeup.ups(job.get("script"))
    cmd, cd = (found[0].cmd, found[0].cd) if found else ("docker compose", "")
    return "\n".join([MARK, *(f"export {k}={q(v)}" for k, v in variables.items()), f"P={q(folder)}", f"N={q(app)}", f"BOX={q(BOX)}",
                      (f"cd {cd} 2>/dev/null || " if cd else "") + 'cd "$P" 2>/dev/null || true',
                      f'wl_compose() {{ {cmd} "$@"; }}', DOCKER])


async def ask(t: Target, body: str, timeout: float) -> tuple[int, list[str]]:
    """(exit code, what it printed). Raises AgentError when the server can't be asked."""
    from .executor import SHELL

    said: list[str] = []
    r = await HUB.call(t.id, {"op": "exec", "user": t.user, "cmd": SHELL, "stdin": body}, timeout, said.append)
    if r.get("error"):
        raise AgentError(r["error"])
    return int(r.get("rc", 255)), said


# ---------- reading it ----------

def _ts(text: str) -> float:
    """Docker's time, or 0 for "never"."""
    x = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", text or "")
    if not x or x[1] == "0001":
        return 0.0
    return datetime(*map(int, x.groups()), tzinfo=timezone.utc).timestamp()


def _image(text: str) -> str:
    """nginx:1.27 of docker.io/…/nginx:1.27@sha256:…"""
    return (text or "").partition("@")[0]


def parse(lines: list[str]) -> dict[str, Any]:
    """{now: the server's clock, want: [service names], boxes: [...]}"""
    out: dict[str, Any] = {"now": 0.0, "want": [], "boxes": []}
    for line in lines:
        kind, _, rest = line.partition(" ")
        if kind == "@now" and rest.strip().isdigit():
            out["now"] = float(rest)
        elif kind == "@want" and rest.strip():
            out["want"].append(rest.strip())
        elif kind == "@box":
            try:
                b = json.loads(rest)
            except ValueError:
                continue
            if b.pop("oneoff", "") == "True":
                continue  # someone's `docker compose run`
            name = str(b["name"]).lstrip("/")
            out["boxes"].append({**b, "name": name, "service": b.get("service") or name, "image": _image(b["image"]),
                                 "created": _ts(b["created"]), "started": _ts(b["started"]), "finished": _ts(b["finished"])})
    out["want"].sort()  # compose tells them in another order every time
    out["boxes"].sort(key=lambda b: (b["service"], b["name"]))
    return out


def judge(b: dict[str, Any], now: float, since: float | None, want: list[str], final: bool = True) -> tuple[str, str]:
    """(state, words). `since`: when the deploy began, on the server's clock. `final`: this is how it stays; else it is still being
    watched, and what may come good is `wait`."""
    st, code = b["state"], b["code"]
    ended = f"종료 코드 {code}" + (", 메모리 부족" if b["oom"] else "")
    if want and b["service"] not in want:
        return OLD, "지금 compose 파일에는 없는 서비스예요"
    if st == "running":
        if b["restarts"] and now - b["started"] < STEADY:
            return (BAD if final else WAIT), f"자꾸 다시 시작돼요 ({b['restarts']}번)"
        if b["health"] == "unhealthy":
            return BAD, "떠 있지만 헬스체크가 실패해요"
        if b["health"] == "starting":
            return WAIT, "준비 중이에요"
        return UP, "정상이에요"
    if st == "restarting":
        return BAD, f"계속 재시작돼요 ({ended})"
    if st == "exited":
        if code == 0 and not b["oom"]:
            return DONE, "할 일을 마치고 끝났어요"
        if since and b["finished"] and b["finished"] < since:
            return OLD, f"배포하기 전부터 꺼져 있었어요 ({ended})"
        return BAD, f"꺼졌어요 ({ended})"
    if st == "created":
        return (BAD if final else WAIT), "시작하지 못했어요"
    if st == "paused":
        return OLD, "일시 정지돼 있어요"
    return BAD, f"멈춰 있어요 ({st})"


def view(b: dict[str, Any], now: float, since: float | None, want: list[str]) -> dict[str, Any]:
    """A container as the pages and the run keep it."""
    state, words = judge(b, now, since, want)
    out = {"id": b["id"][:12], "name": b["name"], "service": b["service"], "state": state, "text": words, "image": b["image"], "code": b["code"],
           "restarts": b["restarts"], "health": b["health"], "oom": bool(b["oom"]), "error": hide(b["error"] or "", [])[:1000]}
    if state == OLD and (not want or b["service"] in want):
        out["off"] = True  # it should be up, and wasn't before the deploy either
    if b["started"]:  # by Wharfline's clock
        out["startedAt"] = time.time() - max(0.0, now - b["started"])
    if since is not None:
        out["fresh"] = b["created"] + 1 > since  # both were cut to whole seconds
    return out


# ---------- 올린 뒤 지켜보기 ----------

async def watch(plan: Plan, out: Out, t: Target) -> str:
    """Watch the containers on one server: "ok", "bad", "cant" (this server can't look) or "lost" (the agent went away)."""
    w, begun = plan.watch, time.time()
    body = where(plan.compose, plan.variables, plan.service_path, plan.app) + SNAP
    told: dict[str, str] = {}
    dead: set[str] = set()
    empty = 0

    def say(cls: str, text: str) -> None:
        out.line(cls, f"  [{t.name}] {text}")

    while True:
        at, why, got = time.time() - begun, "", None
        try:
            rc, said = await ask(t, body, 60)
            if rc == CANT:
                why = "이 계정으로는 docker를 볼 수 없어서 컨테이너를 확인할 수 없어요."
            else:
                got = parse(said)
        except AgentError as e:
            if at >= w["max"]:
                say("y", str(e))
                return "lost"
        if got is not None and not got["boxes"]:
            empty, got = empty + 1, None
            if empty >= 3:
                why = "이 작업의 컨테이너를 찾지 못해서 확인할 수 없어요."
        if why:
            say("y", why)
            return "cant"
        if got:
            since = got["now"] - (time.time() - plan.t0)
            rows = [(b, *judge(b, got["now"], since, got["want"], final=False)) for b in got["boxes"]]
            for b, state, words in rows:
                if words != told.get(b["name"], "정상이에요") and state in (BAD, WAIT, UP):
                    say("r" if state == BAD else "y" if state == WAIT else "", f"{b['name']}: {words}")
                told[b["name"]] = words
            bad = [(b, x) for b, s, x in rows if s == BAD]
            wait = [(b, x) for b, s, x in rows if s == WAIT]
            gone = {b["id"] for b, _ in bad if b["state"] in ("exited", "dead")}  # nothing starts these again
            looping = [b for b, _ in bad if b["state"] == "restarting" and b["restarts"] >= 3]
            if gone & dead or (looping and at >= w["min"]) or ((bad or wait) and at >= w["max"] and (bad or w["strict"] or any(b["restarts"] for b, _ in wait))):
                b, words = (bad or wait)[0]
                say("r", f"서비스 {len(bad or wait)}개가 정상으로 뜨지 않았어요. {b['name']}: {words}")
                return "bad"
            dead = gone
            if at >= w["min"] and not bad and (not wait or at >= w["max"]):
                n = sum(s == UP for _, s, _ in rows)
                if wait:
                    say("y", f"{wait[0][0]['name']}: 아직 준비 중이에요. 꺼지지는 않아서 배포는 성공으로 끝내요.")
                elif not n and w["strict"]:
                    say("r", "떠 있는 컨테이너가 없어요")
                    return "bad"
                say("", f"컨테이너 {n}개가 정상이에요")
                return "ok"
        await asyncio.sleep(EVERY)


# ---------- the end of a run ----------

def _clean(lines: list[str], known: list[str]) -> str:
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", "\n".join(lines))
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]", "", text)
    return hide(text, known)


async def _logs(t: Target, head: str, want: list[tuple[str, int, int]], known: list[str]) -> dict[str, dict[str, str]]:
    """{container id: {log, probe}} for [(id, lines, bytes)]"""
    out: dict[str, dict[str, str]] = {}
    calls: list[list[tuple[str, int, int]]] = [[]]
    for x in want:
        if sum(n for _, n, _ in calls[-1]) + x[1] > CALL_LINES:
            calls.append([])
        calls[-1].append(x)
    for call in filter(None, calls):
        _, said = await ask(t, head + LOGS + "\n".join(f"wl_log {i} {n} {b}" for i, n, b in call) + "\n", 60)
        parts: dict[tuple[str, str], list[str]] = {}
        cur: list[str] = []
        for line in said:
            if line.startswith("|"):
                cur.append(line[1:])
            elif line.startswith(("@log ", "@health ")):
                kind, _, i = line[1:].partition(" ")
                cur = parts.setdefault((i.strip(), kind), [])
        for i, _, _ in call:
            probe = "".join(parts.get((i, "health"), []))
            try:
                probe = str(json.loads(probe)) if probe else ""
            except ValueError:
                pass
            out[i] = {"log": _clean(parts.get((i, "log"), []), known), "probe": _clean([probe.strip()], known)[:2000]}
    return out


async def look(t: Target, head: str, elapsed: float | None = None, logs: bool = False, known: list[str] | None = None) -> dict[str, Any]:
    """One server's services now: {host, note, services, missing}. `elapsed`: seconds since the deploy began."""
    out: dict[str, Any] = {"host": t.name, "note": "", "services": [], "missing": []}
    try:
        rc, said = await ask(t, head + SNAP, 45)
        if rc == CANT:
            return {**out, "note": "이 작업의 서버 계정으로는 docker를 볼 수 없어요."}
        got = parse(said)
        since = got["now"] - elapsed if elapsed is not None else None
        out["services"] = [view(b, got["now"], since, got["want"]) for b in got["boxes"]]
        have = {b["service"] for b in got["boxes"]}
        out["missing"] = [n for n in got["want"] if n not in have]
        if logs and got["boxes"]:
            bad = [x["state"] in (BAD, WAIT) for x in out["services"]]
            want = [(b["id"], *((BAD_LINES, BAD_BYTES) if x else (OK_LINES, OK_BYTES))) for b, x in zip(got["boxes"], bad)]
            text = await _logs(t, head, sorted(want, key=lambda x: -x[1]), known or [])
            for b, x in zip(got["boxes"], out["services"]):
                x.update(text.get(b["id"]) or {})
    except AgentError as e:
        out["note"] = f"서버에 물어보지 못했어요. {e}"
    return out


async def one_log(t: Target, head: str, name: str, known: list[str]) -> dict[str, Any] | None:
    """{container, service, text, note} of one container of the job; None when it is gone. Raises AgentError."""
    rc, said = await ask(t, head + SNAP, 45)
    got = parse(said)
    b = next((b for b in got["boxes"] if b["name"] == name), None)
    if b is None:
        return None
    text = (await _logs(t, head, [(b["id"], BAD_LINES, 4 * BAD_BYTES)], known))[b["id"]]
    return {"container": name, "service": b["service"], "text": text["log"], "probe": text["probe"], "note": "" if text["log"] else "아직 남긴 로그가 없어요."}


def fit(servers: list[dict[str, Any]], total: int = TOTAL) -> None:
    """Keep what a run stores within `total` bytes: the services that aren't up go first, each keeps the end of its log."""
    left = total
    for x in sorted((x for srv in servers for x in srv["services"]), key=lambda x: x["state"] not in (BAD, WAIT)):
        log = (x.get("log") or "").encode()
        if len(log) > left:
            log = log[len(log) - left:] if left else b""
            x["cut"] = True
        if "log" in x:
            x["log"] = log.decode(errors="ignore")
        left -= len(log)


async def collect(plan: Plan, out: Out, failed: bool) -> dict[str, Any] | None:
    """What became of each service, kept with the run; the logs only when it failed. Never raises: it must not change how the run ends."""
    from .executor import mask

    targets = [t for t in plan.targets if t.name not in plan.track.missing]
    if not plan.compose or not targets:
        return None
    try:
        head = where(plan.compose, plan.variables, plan.service_path, plan.app)
        servers = await asyncio.wait_for(asyncio.gather(*(look(t, head, time.time() - plan.t0, failed, plan.secrets) for t in targets)), COLLECT_TIMEOUT)
        for srv in servers:
            for x in srv["services"]:
                for k in ("log", "probe", "error"):
                    if x.get(k):
                        x[k] = mask(x[k], plan.secrets)
        fit(servers)
        report = {"at": time.time(), "changed": bool(plan.track.changed), "servers": list(servers)}
        if failed:
            out.line("", f"지금 서비스 상태: {summary(report)}")
        return report
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        out.line("y", f"서비스 상태와 로그를 모으지 못했어요: {type(e).__name__}")
        return None


# ---------- in words ----------

def rows(report: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [{**x, "host": srv["host"]} for srv in (report or {}).get("servers") or [] for x in srv["services"]]


def bad_rows(report: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [x for x in rows(report) if x["state"] == BAD]


def _names(names: list[str]) -> str:
    names = list(dict.fromkeys(names))
    return ", ".join(names[:5]) + (f" 외 {len(names) - 5}개" if len(names) > 5 else "")


def summary(report: dict[str, Any] | None) -> str:
    """"be 실패 (계속 재시작돼요) · fe, cron 정상 · db 배포 전 그대로" """
    all_, out = rows(report), []
    bad = [x for x in all_ if x["state"] == BAD]
    if bad:
        out.append(f"{_names([x['service'] for x in bad])} 실패 ({bad[0]['text']})")
    missing = [n for srv in (report or {}).get("servers") or [] for n in srv["missing"]]
    if missing:
        out.append(f"{_names(missing)} 컨테이너 없음")
    down = {x["service"] for x in bad}
    if waiting := [x["service"] for x in all_ if x["state"] == WAIT and x["service"] not in down]:
        out.append(f"{_names(waiting)} 준비 중")
    fine = [x for x in all_ if x["state"] in (UP, DONE) and x["service"] not in down]
    new = [x["service"] for x in fine if x.get("fresh")]
    if new:
        out.append(f"{_names(new)} 정상")
    if kept := [x["service"] for x in fine if x["service"] not in new]:
        out.append(f"{_names(kept)} 정상 (배포 전 그대로)")
    if off := [x["service"] for x in all_ if x.get("off")]:
        out.append(f"{_names(off)} 배포 전부터 꺼져 있음")
    return " · ".join(out) or next((srv["note"] for srv in (report or {}).get("servers") or [] if srv["note"]), "이 작업의 컨테이너가 없어요")


def standing(report: dict[str, Any] | None) -> str:
    """How a failed deploy left the servers, for the failure card; "" when they couldn't be looked at."""
    all_ = rows(report)
    missing = [n for srv in (report or {}).get("servers") or [] for n in srv["missing"]]
    if not report or any(srv["note"] for srv in report["servers"]) or not (all_ or missing):
        return ""
    bad = [x for x in all_ if x["state"] in (BAD, WAIT)]
    fine = [x for x in all_ if x["state"] in (UP, DONE) and x["service"] not in {y["service"] for y in bad}]
    new, kept = [x["service"] for x in fine if x.get("fresh")], [x["service"] for x in fine if not x.get("fresh")]
    off = [x["service"] for x in all_ if x.get("off")]
    if not bad and not fine and not off:
        return "지금 서버에는 이 작업의 서비스가 하나도 떠 있지 않아요."
    if not bad and not missing and not new and not off:
        return "서비스는 배포 전 그대로 떠 있어요."
    out = []
    if bad:
        out.append(f"{_names([x['service'] for x in bad])}{'만' if fine else ''} 정상이 아니에요")
    if missing:
        out.append(f"{_names(missing)} 컨테이너가 없어요")
    if new:
        out.append(f"{_names(new)}: 이번에 새로 떠서 정상이에요")
    if kept:
        out.append(f"{_names(kept)}: 배포 전 그대로 떠 있어요")
    if off:
        out.append(f"{_names(off)}: 배포 전부터 꺼져 있었어요")
    return "지금 서버에서 " + ". ".join(out) + "."


def without_logs(report: dict[str, Any]) -> dict[str, Any]:
    """What someone who may not read an app's log gets."""
    return {**report, "servers": [{**srv, "services": [{**{k: v for k, v in x.items() if k not in ("log", "probe", "error")}, "hidden": bool(x.get("log"))}
                                                       for x in srv["services"]]} for srv in report["servers"]]}


def as_text(report: dict[str, Any] | None, limit: int = 12000) -> str:
    """The services that aren't up and the end of their logs, for an AI. Its secrets still have to be scrubbed."""
    if not report:
        return ""
    out = [f"서비스 상태: {summary(report)}"]
    for x in bad_rows(report)[:4]:
        body = "\n".join(v for v in (x.get("error"), x.get("probe"), (x.get("log") or "")[-limit // 3:]) if v)
        out.append(f"[{x['host']} · {x['service']} · {x['text']}]\n{body}")
    return "\n\n".join(out)[:limit]
