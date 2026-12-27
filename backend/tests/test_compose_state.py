"""서비스 상태와 로그 (app/composestate.py): what the containers are judged to be, the watch after a deploy, and what a run keeps."""

import json
import os
import shutil
import subprocess
import time

import pytest

from app import composestate as cs
from app import runner, verify
from app.ai import explain
from tests.test_ops_failure import OK, _plan, _why

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(not SH, reason="needs sh")
JOB = {"script": [{"name": "올리기", "run": "docker compose up -d"}], "files": []}


def _iso(ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.123456789Z", time.gmtime(time.time() - ago)) if ago >= 0 else "0001-01-01T00:00:00Z"


def _box(service: str, state: str = "running", up: float = 60, **kw) -> dict:
    return {"id": f"{service:0<64}", "name": f"/shop-{service}-1", "service": service, "oneoff": "False", "image": f"reg/shop/{service}:v2@sha256:ab", "created": _iso(up + 1),
            "restarts": 0, "state": state, "code": 0, "oom": False, "error": "", "started": _iso(up), "finished": _iso(-1), "health": "", **kw}


def _snap(*boxes: dict, want: str = "") -> list[str]:
    return [f"@now {int(time.time())}", *(f"@want {n}" for n in (want.split() or [b["service"] for b in boxes])), *("@box " + json.dumps(b) for b in boxes)]


def _judged(final: bool = True, **kw) -> tuple[str, str]:
    got = cs.parse(_snap(_box("be", **kw)))
    return cs.judge(got["boxes"][0], got["now"], got["now"] - 100, got["want"], final)


@pytest.mark.parametrize("box,state,word", [
    ({}, "ok", "정상"),
    ({"health": "healthy"}, "ok", "정상"),
    ({"health": "starting"}, "wait", "준비 중"),
    ({"health": "unhealthy"}, "bad", "헬스체크"),
    ({"state": "restarting", "code": 1, "restarts": 4}, "bad", "종료 코드 1"),
    ({"restarts": 4, "up": 2}, "bad", "4번"),
    ({"restarts": 4, "up": 300}, "ok", "정상"),  # it settled long ago
    ({"state": "exited", "code": 0}, "done", "마치고"),  # a migration
    ({"state": "exited", "code": 137, "oom": True, "finished": _iso(3)}, "bad", "메모리 부족"),
    ({"state": "exited", "code": 1, "finished": _iso(5000)}, "old", "전부터"),  # not this deploy's doing
    ({"state": "created"}, "bad", "시작하지 못"),
])
def test_what_a_container_is(box, state, word):
    got = _judged(**box)
    assert got[0] == state and word in got[1]


def test_what_is_read_from_a_server():
    got = cs.parse(["noise", "@box not json", *_snap(_box("db"), _box("be"), _box("job", oneoff="True"), want="be db")])
    assert [b["service"] for b in got["boxes"]] == ["be", "db"] and got["boxes"][0]["image"] == "reg/shop/be:v2" and got["boxes"][0]["name"] == "shop-be-1"


def test_what_was_already_off_is_not_called_up():
    b = cs.parse(_snap(_box("be", "exited", code=1, finished=_iso(5000))))["boxes"][0]
    now = time.time()
    assert cs.view(b, now, now - 60, ["be"])["off"] and "off" not in cs.view(b, now, now - 60, ["fe"])


def test_a_container_made_in_the_deploys_first_second_is_new():
    b = cs.parse(_snap(_box("be")))["boxes"][0]
    assert cs.view({**b, "created": 100.0}, 160.0, 100.7, ["be"])["fresh"] is True
    assert cs.view({**b, "created": 98.0}, 160.0, 100.7, ["be"])["fresh"] is False


def test_the_servers_docker_is_asked_with_a_template_it_knows():
    # `.Id` made docker fall back to raw JSON, where a container without a healthcheck then failed the whole line
    assert "{{json .ID}}" in cs.BOX and ".Id}}" not in cs.BOX


@needs_sh
def test_an_apps_own_secrets_never_leave_the_server(tmp_path):
    (tmp_path / "docker").write_bytes(b"""#!/bin/sh
case "$1 $3" in
  ps*) exit 0 ;;
  *".Config.Env"*) printf 'DB_PASSWORD=hunter22\\nDATABASE_URL=postgres://shop:s3cr3t.pw@db/shop\\nMODE=production\\nLOGIN_TOKEN=true\\n' ;;
  logs*) printf 'start hunter22 in production\\nurl postgres://shop:s3cr3t.pw@db/shop true\\n' ;;
esac
""")
    (tmp_path / "docker").chmod(0o755)
    r = subprocess.run([SH, "-s"], input=f'PATH="$(cd "$BIN" && pwd):$PATH"; D=docker\n{cs.LOGS}\nwl_log abc 50 9999\n'.encode(), capture_output=True,
                       env={**os.environ, "BIN": str(tmp_path).replace("\\", "/")}, timeout=50)
    said = r.stdout.decode()
    assert "hunter22" not in said and "s3cr3t.pw" not in said
    assert "in production" in said and "@db/shop true" in said


# ---------- the watch, and the end of a run ----------

def _server(snaps, log=()):
    """An agent whose docker shows snaps[0], snaps[1], … (the last one stays); a snap may be an answer of its own."""
    seen = {"n": 0, "asked": []}

    def reply(task):
        body = task.op.get("stdin") or ""
        if cs.MARK not in body:
            return OK
        seen["asked"].append(body)
        if "wl_log() {" in body:
            lines = list(log)
        else:
            lines = snaps[min(seen["n"], len(snaps) - 1)]
            seen["n"] += 1
            if isinstance(lines, dict):
                return lines
        for line in lines:
            task.on_line(line)
        return OK
    reply.seen = seen
    return reply


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(cs, "EVERY", 0.01)
    kept = {}
    real = cs.collect

    async def keep(plan, out, failed):
        kept["report"] = await real(plan, out, failed)
        return kept["report"]
    monkeypatch.setattr(cs, "collect", keep)
    return kept


def _watched(lo: float = 0, hi: float = 0.3, strict: bool = False, **kw):
    plan = _plan(1, watch={"min": lo, "max": hi, "strict": strict}, compose=JOB, app="shop", **kw)
    plan.steps.append(verify.STEP)
    return plan


FAILED = {"kind": "change", "step": verify.STEP, "hosts": ["web-1"]}


def test_a_deploy_whose_services_stay_up(fast, monkeypatch):
    server = _server([_snap(_box("be"), _box("cron"))])
    assert _why(_watched(), {"web-1": server}, monkeypatch) is None
    assert cs.summary(fast["report"]) .startswith("be, cron 정상")
    assert not any("wl_log() {" in x for x in server.seen["asked"])  # no logs of a deploy that went well


def test_one_dead_service_fails_the_deploy_and_leaves_its_log(fast, monkeypatch):
    be = _box("be", "exited", code=1, finished=_iso(0))
    log = [f"@log {be['id']}", "|2026-12-27T01:00:00Z could not connect to database: TOPSECRETVALUE", f"@health {be['id']}"]
    plan = _watched(secrets=["TOPSECRETVALUE"])
    assert _why(plan, {"web-1": _server([_snap(_box("fe"), be)], log)}, monkeypatch) == FAILED
    row = cs.bad_rows(fast["report"])[0]
    assert row["service"] == "be" and "could not connect" in row["log"] and "TOPSECRETVALUE" not in row["log"]
    assert cs.summary(fast["report"]).startswith("be 실패 (꺼졌어요 (종료 코드 1))")


def test_a_service_that_dies_later_within_the_watch(fast, monkeypatch):
    dead = _snap(_box("be", "exited", code=3, finished=_iso(0)))
    assert _why(_watched(lo=0.3, hi=1), {"web-1": _server([_snap(_box("be")), _snap(_box("be")), dead])}, monkeypatch) == FAILED


def test_a_service_that_comes_good_in_time(fast, monkeypatch):
    slow = _snap(_box("be", health="starting"))
    assert _why(_watched(hi=5), {"web-1": _server([slow, slow, _snap(_box("be", health="healthy"))])}, monkeypatch) is None


def test_still_starting_is_a_failure_only_when_a_health_check_was_asked_for(fast, monkeypatch):
    slow = _snap(_box("be", health="starting"))
    assert _why(_watched(), {"web-1": _server([slow])}, monkeypatch) is None
    assert _why(_watched(strict=True), {"web-1": _server([slow])}, monkeypatch) == FAILED


@pytest.mark.parametrize("snap", [{"ok": False, "rc": cs.CANT}, ["@now 1", "@want be"]])
def test_a_server_that_cannot_look_does_not_fail_a_deploy(snap, fast, monkeypatch):
    assert _why(_watched(), {"web-1": _server([snap])}, monkeypatch) is None
    assert _why(_watched(strict=True), {"web-1": _server([snap])}, monkeypatch)["kind"] == "config"


def test_a_step_that_failed_leaves_the_state_too(fast, monkeypatch):
    server = _server([_snap(_box("be", up=5000), want="be db")])

    def reply(task):
        got = server(task)
        return {"ok": False, "rc": 1} if task.op["op"] == "exec" and cs.MARK not in (task.op.get("stdin") or "") else got
    marks = {}
    emit = runner._emit
    monkeypatch.setattr(runner, "_emit", lambda no, ev: (marks.update({ev["i"]: ev["state"]}) if ev["t"] == "step" else None, emit(no, ev)))
    plan = _watched()
    assert _why(plan, {"web-1": reply}, monkeypatch)["step"] == "올리기"
    assert [marks[plan.steps.index(n)] for n in ("올리기", "확인")] == ["bad", "skip"]  # a step that never ran gets no green check
    assert fast["report"]["servers"][0]["missing"] == ["db"] and cs.standing(fast["report"]) == "지금 서버에서 db 컨테이너가 없어요. be: 배포 전 그대로 떠 있어요."


def test_a_diagnosis_that_breaks_does_not_change_how_the_run_ends(fast, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(cs, "look", boom)
    assert _why(_watched(), {"web-1": _server([_snap(_box("be"))])}, monkeypatch) is None and fast["report"] is None


def test_how_long_a_job_is_watched():
    assert verify.watch_plan(JOB) == {"min": cs.WATCH, "max": cs.WATCH + cs.GRACE, "strict": False}
    assert verify.watch_plan({**JOB, "watch": 0}) is None
    assert verify.watch_plan({"script": [{"name": "a", "run": "docker restart web"}]}) is None
    assert verify.watch_plan({**JOB, "watch": 0, "verify": {"kind": "health", "timeout": 90}}) == {"min": 0, "max": 90, "strict": True}


# ---------- what is kept, and said ----------

def _row(service: str, state: str = "bad", **kw) -> dict:
    return {"service": service, "name": f"shop-{service}-1", "state": state, "text": "꺼졌어요 (종료 코드 1)" if state == "bad" else "정상이에요", "image": "a", "code": 1, "health": "", "oom": False, "error": "", **kw}


def _report(*services: dict, missing=()) -> dict:
    return {"at": 1.0, "changed": True, "servers": [{"host": "web-1", "note": "", "services": list(services), "missing": list(missing)}]}


def test_the_stored_logs_have_a_limit_and_the_dead_ones_come_first():
    report = _report(_row("fe", "ok", log="f" * 900), _row("be", log="가" * 200 + "end"))
    cs.fit(report["servers"], 700)
    fe, be = report["servers"][0]["services"]
    assert be["log"].endswith("end") and "cut" not in be
    assert fe["cut"] and len(fe["log"].encode()) + len(be["log"].encode()) <= 700


def test_what_a_viewer_gets():
    x = cs.without_logs(_report(_row("be", log="secret line", probe="p", error="e")))["servers"][0]["services"][0]
    assert x["hidden"] and not {"log", "probe", "error"} & set(x)


def test_how_a_failed_deploy_left_the_servers():
    assert cs.standing(_report(_row("be"), _row("fe", "ok", fresh=True), _row("db", "ok", fresh=False))) == \
        "지금 서버에서 be만 정상이 아니에요. fe: 이번에 새로 떠서 정상이에요. db: 배포 전 그대로 떠 있어요."
    assert cs.standing(_report(_row("be", "ok", fresh=False))) == "서비스는 배포 전 그대로 떠 있어요."
    off = _report(_row("be", "old", off=True), _row("fe", "ok", fresh=False))
    assert cs.standing(off) == "지금 서버에서 fe: 배포 전 그대로 떠 있어요. be: 배포 전부터 꺼져 있었어요."
    assert cs.summary(off) == "fe 정상 (배포 전 그대로) · be 배포 전부터 꺼져 있음"
    assert "하나도" in cs.standing(_report(missing=["be"])) and cs.standing(None) == ""


@pytest.mark.parametrize("line,key", [
    ("psql: error: could not translate host name \"db-old\" to address: Name does not resolve", "db_connect"),
    ("Error: connect ECONNREFUSED 172.18.0.2:5432", "db_connect"),
    ("sqlalchemy.exc.OperationalError: (psycopg.OperationalError) connection failed", "db_connect"),
    ("PrismaClientInitializationError: Can't reach database server at `db:5432`", "db_connect"),
    ("com.mysql.cj.jdbc.exceptions.CommunicationsException: Communications link failure", "db_connect"),
    ("FATAL: password authentication failed for user \"shop\"", "db_auth"),
    ("Error: listen EADDRINUSE: address already in use :::3000", "port"),
    ("KeyError: 'COUPON_API_URL'", "env_missing"),
    ("Error: COUPON_API_URL is not set", "env_missing"),
    ("FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory", "memory"),
    ("ModuleNotFoundError: No module named 'app'", "program"),
    ("Error: getaddrinfo ENOTFOUND api.partner.kr", "name"),
])
def test_what_a_dead_service_said(line, key):
    cause, shown = explain.service_cause(_report(_row("fe", "ok"), _row("be", log=f"2026-12-27T01:00:00.1Z {line}\n")))
    assert cause.key == key and shown == line and cause.why.startswith("be가 ")


def test_a_service_killed_for_memory_and_one_without_words():
    assert explain.service_cause(_report(_row("be", oom=True, log="")))[0].key == "memory"
    assert "강제로" in explain.service_cause(_report(_row("be", code=137, log="")))[0].why
    assert "시작하지 못했어요" in explain.service_cause(_report(_row("be", error="OCI runtime create failed: odd")))[0].why
    assert "켜지자마자" in explain.service_cause(_report(_row("be", log="bye")))[0].why
    assert explain.service_cause(_report(_row("be", "ok"))) is None
