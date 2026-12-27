"""자동 대응, stage 2: trying again, going back, missed images, holding 자동 배포 back. Every condition of the design (4.3)."""

import time

import pytest

from tests.conftest import DEPLOYER, OWNER, builtin_job, make_session, set_session_cookie, wait_run
from tests.ops_kit import add_run, change, go, last_action, member, reachable_inventory, rows, set_mode, tick, titles, wipe
from tests.test_flow_ops_notice import ops  # noqa: F401 - the clean slate

IMAGE = "ghcr.io/acme/ops-act"
CONFIG = object()


@pytest.fixture
def job(client, login):
    from app import models as m
    from app.db import SessionLocal

    name = "ops · act"
    found = next((j for j in client.get("/api/jobs").json() if j["name"] == name), None)
    if not found:
        r = client.post("/api/jobs", json=builtin_job(name, reachable_inventory(), f"{IMAGE}:v1.0.0"))
        assert r.status_code == 200, r.text
        found = r.json()
    with SessionLocal() as db:
        db.query(m.Run).filter(m.Run.job_id == found["id"]).delete()
        db.commit()
    change("Job", found["id"], tag_now="v1.0.0", rollback=True, protected=False, hook=False, hook_hold=None, hook_rule="v", hook_at=1.0, last_status="ok", env="", inventory=reachable_inventory())
    good(found, "v1.0.0")
    yield found


def config_of(job: dict) -> dict:
    from app import models as m
    from app.db import SessionLocal
    from app.ops import jobconfig

    with SessionLocal() as db:
        return jobconfig.of(db, db.get(m.Job, job["id"]))


def good(job: dict, tag: str, **values) -> int:
    now = time.time()
    return add_run(job, "ok", **{"tag": tag, "started_at": now - 5000, "finished_at": now - 4900, "config": config_of(job), **values})


def bad(job: dict, tag: str = "v1.1.0", kind: str = "change", **values) -> int:
    """A deploy that just failed, recorded the way runner._finish does."""
    from app import models as m
    from app.db import SessionLocal
    from app.ops import events

    no = add_run(job, "bad", **{"tag": tag, "finished_at": time.time(), "failure": {"kind": kind, "step": "배포", "hosts": ["web-1"]}, **values})
    with SessionLocal() as db:
        events.run_ended(db, db.get(m.Run, no))
        db.commit()
    return no


def runs_of(client, job: dict) -> list[dict]:
    return sorted((r for r in client.get("/api/runs").json() if r["jobId"] == job["id"]), key=lambda r: r["no"])


def after(client, job: dict, no: int) -> list[dict]:
    """Runs made since, all finished."""
    got = [r for r in runs_of(client, job) if r["no"] > no]
    return [wait_run(client, r["no"]) if r["status"] in ("run", "queued") else r for r in got]


def failing(monkeypatch) -> None:
    """Every deploy from now on fails in its last step."""
    from app import runner

    script = runner._script

    def fail(*a, **kw):
        steps = script(*a, **kw)
        steps[-1]["fail"] = True
        return steps
    monkeypatch.setattr(runner, "_script", fail)


def why(a) -> str:
    return next((c.get("note") or c["label"] for c in a.snapshot["checks"] if c["ok"] is False), "")


# ---------- going back ----------

def test_it_starts_by_only_watching(client, ops, job):
    no = bad(job)
    go(client)
    a = last_action("rollback")
    assert (a.state, a.reason, a.run_no) == ("observed", "켜져 있었다면 v1.0.0으로 되돌렸을 거예요", None)
    assert all(c["ok"] for c in a.snapshot["checks"])
    assert not after(client, job, no)
    set_mode("rollback_on_failure", "on")  # turning it on later doesn't act on old failures
    go(client)
    assert not after(client, job, no)


def test_a_failed_deploy_goes_back_to_the_last_version_that_worked(client, ops, job):
    set_mode("rollback_on_failure", "on")
    good(job, "v0.9.0", started_at=time.time() - 9000)  # older than v1.0.0: 이전 버전 would be this one, and wrong
    no = bad(job)
    go(client)
    [r] = after(client, job, no)
    assert (r["status"], r["tag"], r["origin"], r["trigger"]) == ("ok", "v1.0.0", "rollback", f"자동 되돌리기 · #{no} 실패")
    go(client)
    a = last_action("rollback")
    assert (a.state, a.run_no) == ("ok", r["no"])
    assert [t for t in titles(ops) if "되돌" in t] == [f"✅ 이전 버전으로 되돌렸어요 · {job['name']}"]
    assert len(after(client, job, no)) == 1
    # the version that failed is not deployed by itself again; a newer one is
    assert client.get("/api/jobs").json() and rows("OpsAction", action="rollback")
    from app import models as m
    from app.db import SessionLocal
    from app.ops import hold

    with SessionLocal() as db:
        j = db.get(m.Job, job["id"])
        assert hold.blocked(j, IMAGE, "v1.1.0") and not hold.reason(j, [(IMAGE, "v1.2.0")])


@pytest.mark.parametrize("kind", ["before_change", "partial", "unknown", "config"])
def test_1_only_a_failure_during_the_change_goes_back(client, ops, job, kind):
    set_mode("rollback_on_failure", "on")
    no = bad(job, kind=kind)
    go(client)
    a = last_action("rollback")
    from app.ops import failure
    assert (a.state, why(a)) == ("skipped", failure.LABELS[kind])
    assert not after(client, job, no)


@pytest.mark.parametrize("origin", ["retry", "rollback"])
def test_1_runs_the_rules_made_are_left_alone(client, ops, job, origin):
    set_mode("rollback_on_failure", "on")
    no = bad(job, origin=origin)
    go(client)
    assert "더 하지 않아요" in why(last_action("rollback")) and not after(client, job, no)


def test_2_a_job_that_does_not_want_it(client, ops, job):
    set_mode("rollback_on_failure", "on")
    change("Job", job["id"], rollback=False)
    no = bad(job)
    go(client)
    assert "껐어요" in why(last_action("rollback")) and not after(client, job, no)


@pytest.mark.parametrize("tag_now,ran,says", [("-", "v1.1.0", "알 수 없어요"), ("latest", "v1.1.0", "알 수 없어요"), ("v1.0.0", "v1.0.0", "지금 버전과 같아요")])
def test_3_there_must_be_another_version(client, ops, job, tag_now, ran, says):
    set_mode("rollback_on_failure", "on")
    change("Job", job["id"], tag_now=tag_now)
    no = bad(job, tag=ran)
    go(client)
    assert says in why(last_action("rollback")) and not after(client, job, no)


def test_3_the_version_must_still_be_in_the_registry(client, ops, job, monkeypatch):
    from app import registryclient

    set_mode("rollback_on_failure", "on")
    monkeypatch.setattr(registryclient, "look", lambda *a: (None, "missing"))
    no = bad(job)
    go(client)
    assert "레지스트리에서 찾지 못했어요" in why(last_action("rollback")) and not after(client, job, no)


def test_3_a_tag_pushed_again_since_asks_first(client, ops, job):
    from app import models as m
    from app.db import SessionLocal

    set_mode("rollback_on_failure", "on")
    with SessionLocal() as db:
        t = db.query(m.ImageTag).filter_by(image_ref=IMAGE, name="v1.0.0").first()
        if not t:
            t = m.ImageTag(image_ref=IMAGE, name="v1.0.0", pushed="x", digest="")
            db.add(t)
        t.digest = "sha256:" + "1" * 64
        db.commit()
    no = bad(job)
    go(client)
    [r] = after(client, job, no)
    assert r["status"] == "approval" and "다시 푸시" in last_action("rollback").reason
    with SessionLocal() as db:
        db.query(m.ImageTag).filter_by(image_ref=IMAGE).update({"digest": ""})
        db.commit()


@pytest.mark.parametrize("then", [None, {"env": "x v0"}, {"files": 99}, {"setup": "other"}])
def test_4_other_files_or_settings_since_ask_first(client, ops, job, then):
    set_mode("rollback_on_failure", "on")
    good(job, "v1.0.0", config=None if then is None else {**config_of(job), **then})
    no = bad(job)
    go(client)
    [r] = after(client, job, no)
    assert r["status"] == "approval"
    a = last_action("rollback")
    assert a.state == "waiting_approval" and next(c for c in a.snapshot["checks"] if "그대로" in c["label"])["ok"] is None


def test_5_every_server_must_be_there(client, ops, job, monkeypatch):
    from app import store as s

    set_mode("rollback_on_failure", "on")
    no = bad(job)
    monkeypatch.setattr(s, "host_skip", lambda h: "응답 없음")
    go(client)
    assert "연결되지 않은 서버" in why(last_action("rollback"))
    monkeypatch.undo()
    assert not after(client, job, no)


def test_5_a_newer_deploy_wins(client, ops, job):
    from app import runner

    set_mode("rollback_on_failure", "on")
    no = bad(job)
    newer = add_run(job, "ok", tag="v1.2.0")
    go(client)
    assert why(last_action("rollback")) == f"그 사이 #{newer} 배포가 있었어요"
    no = bad(job, tag="v1.3.0")
    runner.pending[job["id"]] = {}
    go(client)
    runner.pending.clear()
    assert "기다리고 있어요" in why(last_action("rollback")) and not after(client, job, no)


def test_6_a_protected_job_always_asks(client, ops, job):
    """운영 보호: never by itself, whatever else is fine."""
    for key in ("rollback_on_failure", "retry_before_change"):
        set_mode(key, "on")
    change("Job", job["id"], protected=True)
    no = bad(job)
    go(client)
    [r] = after(client, job, no)
    assert (r["status"], r["origin"], r["tag"]) == ("approval", "rollback", "v1.0.0")
    a = last_action("rollback")
    assert (a.state, a.reason) == ("waiting_approval", "운영 보호 작업이라 승인을 받아요")
    assert any("승인 필요" in t for t in titles(ops))
    # one line on the dashboard: the failure, with the button to go back
    lines = [x for x in client.get("/api/dashboard").json()["alerts"] if job["name"] in x["title"]]
    assert [(x["kind"], x["run"]) for x in lines] == [("approval", r["no"])] and "v1.0.0으로 되돌릴 준비가 됐어요" in lines[0]["sub"]
    assert client.post(f"/api/runs/{r['no']}/approve").status_code == 200
    assert wait_run(client, r["no"])["status"] == "ok"
    go(client)
    assert last_action("rollback").state == "ok"
    # the other kind of failure, too
    wipe_actions()
    set_mode("retry_before_change", "on")
    no = bad(job, kind="before_change")
    go(client, time.time() + 61)
    [r] = after(client, job, no)
    assert (r["status"], r["origin"], r["tag"]) == ("approval", "retry", "v1.1.0")


def wipe_actions() -> None:
    from sqlalchemy import delete

    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.execute(delete(m.OpsAction))
        db.execute(delete(m.OpsEvent))
        db.commit()


# ---------- when going back fails ----------

def test_a_failed_rollback_is_the_end_of_it(client, ops, job, monkeypatch):
    for key in ("rollback_on_failure", "retry_before_change", "pause_after_failures", "deploy_missed"):
        set_mode(key, "on")
    change("Job", job["id"], hook=True)
    failing(monkeypatch)
    no = bad(job)
    now = time.time()
    go(client, now)
    [r] = after(client, job, no)
    assert (r["origin"], r["status"]) == ("rollback", "bad")
    for later in (1, 70, 400, 3700, 90000):
        go(client, now + later)
    assert len(after(client, job, no)) == 1  # no third deploy
    assert last_action("rollback").state == "skipped" and rows("OpsAction", run_no=r["no"])[0].state == "failed"
    assert [t for t in titles(ops) if "되돌리기도 실패" in t] == [f"🚨 {job['name']} 되돌리기도 실패했어요"]
    j = next(x for x in client.get("/api/jobs").json() if x["id"] == job["id"])
    assert j["hook"] is True and j["hookHold"]["paused"]["reason"] == "자동 되돌리기도 실패"
    # a push doesn't start one either
    from app import githooks
    from app import models as m
    from app.db import SessionLocal
    from app.routers import integrations

    with SessionLocal() as db:
        assert githooks.tag_matches("v", "v1.9.0")
        assert integrations._queue_image(db, db.get(m.Job, job["id"]), IMAGE, "v1.9.0", None) is False


# ---------- limits ----------

def test_a_version_is_rolled_back_once_and_a_job_twice_a_day(client, ops, job):
    set_mode("rollback_on_failure", "on")
    now = time.time()
    no = bad(job)
    go(client, now)
    assert len(after(client, job, no)) == 1
    no = bad(job)
    go(client, now + 700)
    assert why(last_action("rollback")) == "이 버전은 이미 한 번 되돌렸어요"
    no = bad(job, "v1.2.0")
    go(client, now + 710)
    assert len(after(client, job, no)) == 1
    no = bad(job, "v1.3.0")
    go(client, now + 1500)
    assert "오늘 이미 2번" in why(last_action("rollback")) and not after(client, job, no)


def test_ten_minutes_between_reactions(client, ops, job):
    set_mode("rollback_on_failure", "on")
    no = bad(job)
    go(client)
    after(client, job, no)
    go(client)
    no = bad(job, "v1.2.0")
    go(client)
    assert "10분" in why(last_action("rollback")) and not after(client, job, no)


def test_too_many_in_an_hour_stops_everything(client, ops, job):
    set_mode("rollback_on_failure", "on")
    now = time.time()
    [e] = [rows("OpsEvent")[0]] if rows("OpsEvent") else [None]
    from app import models as m
    from app.db import SessionLocal

    no = bad(job)
    e = rows("OpsEvent")[0]
    with SessionLocal() as db:
        for n in range(5):
            db.add(m.OpsAction(event_id=e.id, rule_key="x", action="retry", trigger_key=f"t{n}", state="ok", job_id="other", run_no=n + 1, created_at=now - 60, started_at=now - 60))
        db.commit()
    go(client, now)
    go(client, now + 1)
    assert not after(client, job, no) and "모두 멈췄어요" in last_action("rollback").reason
    assert client.get("/api/ops/rules").json()["paused"]["by"] == "자동 대응"
    assert "🚨 자동 대응을 모두 멈췄어요" in titles(ops)
    assert client.post("/api/ops/resume").json()["paused"] is None
    assert rows("OpsEvent", kind="ops.paused")[0].state == "resolved"


def test_stopping_everything_stops_what_has_not_started(client, ops, job, monkeypatch):
    set_mode("rollback_on_failure", "on")
    set_mode("retry_before_change", "on")
    no = bad(job)
    assert client.post("/api/ops/pause").status_code == 200
    go(client)
    assert why(last_action("rollback")) == "모두 멈추기가 켜져 있어요" and not after(client, job, no)
    client.post("/api/ops/resume")
    monkeypatch.setenv("WHARFLINE_OPS_ACTIONS", "0")
    no = bad(job, "v1.4.0")
    go(client)
    assert last_action("rollback").state == "skipped" and not after(client, job, no)


def test_nothing_is_tried_while_most_servers_are_away(client, ops, job):
    from app import models as m
    from app.db import SessionLocal
    from app.ops import events

    set_mode("rollback_on_failure", "on")
    no = bad(job)
    tick()
    with SessionLocal() as db:
        events.report(db, events.Found("system.network", "all", "끊김"), time.time())
        db.commit()
    from app.ops import act
    client.portal.call(act.run_due, time.time())
    assert last_action("rollback").state == "planned" and not after(client, job, no)
    client.portal.call(act.run_due, time.time() + 3700)
    assert "한 시간 안에" in last_action("rollback").reason
    assert m


# ---------- trying again ----------

def test_a_failure_before_the_change_is_tried_twice(client, ops, job, monkeypatch):
    set_mode("retry_before_change", "on")
    no = bad(job, kind="before_change")
    now = time.time()
    go(client, now)
    assert not after(client, job, no) and last_action("retry").state == "planned"

    from app import runner
    finish = runner._finish
    failing(monkeypatch)
    monkeypatch.setattr(runner, "_finish", lambda n, st, why=None: finish(n, st, {**why, "kind": "before_change"} if why else None))
    go(client, now + 61)
    [r] = after(client, job, no)
    assert (r["origin"], r["tag"], r["status"], r["trigger"]) == ("retry", "v1.1.0", "bad", f"자동 재시도 1번째 · #{no} 실패")
    go(client, now + 62)
    go(client, now + 120)
    assert len(after(client, job, no)) == 1  # the second waits five minutes
    go(client, now + 400)
    assert [x["status"] for x in after(client, job, no)] == ["bad", "bad"]
    for later in (401, 800, 5000):
        go(client, now + later)
    assert len(after(client, job, no)) == 2


def test_a_retry_that_works_says_so(client, ops, job):
    set_mode("retry_before_change", "on")
    no = bad(job, kind="before_change")
    go(client, time.time() + 61)
    [r] = after(client, job, no)
    assert r["status"] == "ok"
    go(client, time.time() + 62)
    assert last_action("retry").state == "ok" and any("다시 시도해서" in t for t in titles(ops))


@pytest.mark.parametrize("kind", ["change", "partial", "unknown", "config"])
def test_other_failures_are_not_tried_again(client, ops, job, kind):
    set_mode("retry_before_change", "on")
    no = bad(job, kind=kind)
    go(client, time.time() + 61)
    assert last_action("retry") is None and not after(client, job, no)


# ---------- 배포 전 확인 ----------

def due(client, job: dict, action: str) -> tuple[int, float]:
    """Something for this rule to do: (the job's last run, when to do it)."""
    now = time.time()
    if action == "deploy":
        set_mode("deploy_missed", "on")
        change("Job", job["id"], hook=True)
        tick(now)
        push(f"v2.{time.time_ns()}.0", now + 1)
        return runs_of(client, job)[-1]["no"], now + 700
    set_mode("retry_before_change" if action == "retry" else "rollback_on_failure", "on")
    return bad(job, kind="before_change" if action == "retry" else "change"), now + 61


def checked(a) -> dict:
    return next(c for c in a.snapshot["checks"] if c["label"].startswith("배포 전 확인"))


@pytest.mark.parametrize("action", ["retry", "rollback", "deploy"])
def test_what_the_dialog_calls_blocked_is_not_done(client, ops, job, action):
    no, when = due(client, job, action)
    change("Job", job["id"], env="gone.env")  # its .env set was deleted since
    seen = client.post(f"/api/jobs/{job['id']}/preflight", json={"tag": "v1.0.0"}).json()
    assert seen["blocked"]
    go(client, when)
    a = last_action(action)
    assert a.state == "skipped" and "gone.env" in a.reason and "작업 편집에서" in a.reason and a.run_no is None
    assert checked(a)["ok"] is False and not after(client, job, no)


@pytest.mark.parametrize("action", ["retry", "rollback", "deploy"])
def test_a_caution_is_written_down_and_it_goes_on(client, ops, job, monkeypatch, action):
    from app import preflight

    monkeypatch.setattr(preflight, "disk", lambda *a: preflight.item("disk", "디스크", "warn", "91% 사용"))
    no, when = due(client, job, action)
    go(client, when)
    end = time.time() + 5
    while time.time() < end and not after(client, job, no):
        time.sleep(0.05)
    [r] = after(client, job, no)
    a = last_action(action)
    assert r["status"] == "ok" and "91% 사용" in checked(a)["note"] and checked(a)["ok"] is True


@pytest.mark.parametrize("why_not,state", [("missing", "skipped"), ("unreachable", "running")])
def test_a_retry_asks_the_registry_first(client, ops, job, monkeypatch, why_not, state):
    from app import registryclient
    from app.ops import act

    no, when = due(client, job, "retry")
    tick(when)
    monkeypatch.setattr(registryclient, "look", lambda *a: (None, why_not))
    client.portal.call(act.run_due, when)
    a = last_action("retry")
    assert a.state == state and ("v1.1.0" in a.reason) == (state == "skipped")
    assert len(after(client, job, no)) == (state == "running")


# ---------- missed images ----------

def push(tag: str, at: float) -> None:
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.add(m.ImageTag(image_ref=IMAGE, name=tag, digest="", pushed="방금", pushed_at=at))
        db.commit()


def test_a_missed_image_goes_out_once(client, ops, job):
    set_mode("deploy_missed", "on")
    change("Job", job["id"], hook=True)
    now = time.time()
    tick(now)
    before = runs_of(client, job)[-1]["no"]
    push("v2.0.0", now + 1)
    go(client, now + 700)
    end = time.time() + 5
    while time.time() < end and not after(client, job, before):
        time.sleep(0.05)
    [r] = after(client, job, before)
    assert (r["tag"], r["status"], r["origin"]) == ("v2.0.0", "ok", "auto")
    go(client, now + 701)
    a = last_action("deploy")
    assert (a.state, a.run_no) == ("ok", r["no"])
    go(client, now + 5000)
    assert len(after(client, job, before)) == 1


def test_a_version_that_was_rolled_back_is_not_missed(client, ops, job):
    set_mode("deploy_missed", "on")
    change("Job", job["id"], hook=True, hook_hold={"blocked": [f"{IMAGE}:v2.1.0"]})
    now = time.time()
    tick(now)
    push("v2.1.0", now + 1)
    go(client, now + 700)
    assert not rows("OpsEvent", kind="image.missed")


# ---------- failing again and again ----------

def test_two_failures_in_a_row_hold_auto_deploy_back(client, ops, job, login):
    set_mode("pause_after_failures", "on")
    change("Job", job["id"], hook=True)
    bad(job)
    go(client)
    assert last_action("pause_hook") is None
    bad(job, "v1.2.0")
    go(client)
    assert last_action("pause_hook").state == "ok"
    assert f"⚠️ {job['name']} 자동 배포를 멈췄어요" in titles(ops)
    j = next(x for x in client.get("/api/jobs").json() if x["id"] == job["id"])
    assert j["hook"] and j["hookHold"]["paused"]["reason"] == "2번 연속 실패"
    login(DEPLOYER)
    assert client.post(f"/api/jobs/{job['id']}/hook-hold/clear").status_code in (403, 404)  # also when the job is hidden from them
    login(OWNER)
    assert client.post(f"/api/jobs/{job['id']}/hook-hold/clear").json()["hookHold"] is None
    assert rows("OpsEvent", kind="hook.paused")[0].state == "resolved"


def test_a_person_who_gets_it_working_ends_the_hold(client, ops, job):
    change("Job", job["id"], hook=True, hook_hold={"paused": {"reason": "2번 연속 실패", "at": 1}, "blocked": [f"{IMAGE}:v1.1.0"]})
    no = client.post(f"/api/jobs/{job['id']}/runs", json={"groups": [], "tag": "v1.1.0"}).json()["no"]
    assert wait_run(client, no)["status"] == "ok"
    assert next(x for x in client.get("/api/jobs").json() if x["id"] == job["id"])["hookHold"] is None


# ---------- approvals and restarts ----------

def test_an_approval_nobody_gives_expires(client, ops, job):
    set_mode("rollback_on_failure", "on")
    change("Job", job["id"], protected=True)
    no = bad(job)
    now = time.time()
    go(client, now)
    [r] = after(client, job, no)
    go(client, now + 3000)
    assert client.get(f"/api/runs/{r['no']}").json()["status"] == "approval"
    go(client, now + 3700)
    assert client.get(f"/api/runs/{r['no']}").json()["status"] == "rejected"
    a = last_action("rollback")
    assert a.state == "skipped" and "만료" in a.reason
    assert next(x for x in client.get("/api/jobs").json() if x["id"] == job["id"])["last"]["status"] == "bad"


def test_approving_looks_again(client, ops, job):
    set_mode("rollback_on_failure", "on")
    change("Job", job["id"], protected=True)
    no = bad(job)
    go(client)
    [r] = after(client, job, no)
    change("OpsAction", last_action("rollback").id, expires_at=time.time() - 1)
    assert client.post(f"/api/runs/{r['no']}/approve").status_code == 409
    change("OpsAction", last_action("rollback").id, expires_at=time.time() + 100)
    change("Job", job["id"], tag_now="v1.5.0")
    assert "바뀌었어요" in client.post(f"/api/runs/{r['no']}/approve").json()["detail"]
    change("Job", job["id"], tag_now="v1.0.0")
    newer = add_run(job, "ok", tag="v1.6.0")
    assert f"#{newer}" in client.post(f"/api/runs/{r['no']}/approve").json()["detail"]
    go(client)  # and it is cleared away
    assert client.get(f"/api/runs/{r['no']}").json()["status"] == "rejected"


def test_a_reaction_cut_off_by_a_restart_is_not_done_again(client, ops, job):
    from app.ops import act

    set_mode("rollback_on_failure", "on")
    no = bad(job)
    now = time.time()
    tick(now)
    assert act.claim(now).id == last_action("rollback").id  # …and Wharfline stops here
    go(client, now + 10)
    assert last_action("rollback").state == "running"
    go(client, now + 130)
    assert last_action("rollback").state == "unknown" and not after(client, job, no)
    assert "⚠️ 자동 대응이 끝났는지 알 수 없어요" in titles(ops)


def test_one_decision_makes_one_run(client, ops, job):
    from sqlalchemy.exc import IntegrityError

    add_run(job, "cancel", ops_action_id=777001)
    with pytest.raises(IntegrityError):
        add_run(job, "cancel", ops_action_id=777001)


def test_two_instances_claim_a_decision_once(client, ops, job):
    from concurrent.futures import ThreadPoolExecutor

    from app.ops import act

    set_mode("rollback_on_failure", "on")
    bad(job)
    now = time.time()
    tick(now)
    with ThreadPoolExecutor(6) as pool:
        got = [x for x in pool.map(lambda _: act.claim(now), range(6)) if x]
    assert len(got) == 1


# ---------- turning it on ----------

def test_turning_on_what_deploys_needs_the_password(client, ops, job):
    for key, code in (("rollback_on_failure", 403), ("retry_before_change", 403), ("pause_after_failures", 200)):
        r = client.put(f"/api/ops/rules/{key}", json={"mode": "on"})
        assert r.status_code == code, key
    set_session_cookie(client, make_session(OWNER, sudo=True))
    out = client.put("/api/ops/rules/rollback_on_failure", json={"mode": "on"}).json()
    rule = next(r for r in out["rules"] if r["key"] == "rollback_on_failure")
    assert rule["mode"] == "on" and "DB 변경은 되돌리지 못해요" in rule["warning"]
    assert {"name": job["name"], "protected": False} in rule["jobs"]
    assert client.get("/api/ops/modes").json() == {"rollback": "on", "paused": False}


def test_all_of_stage_2_starts_as_observe(client, ops):
    rules = {r["key"]: r["mode"] for r in client.get("/api/ops/rules").json()["rules"] if r["group"] == "act"}
    assert rules == dict.fromkeys(("deploy_missed", "retry_before_change", "rollback_on_failure", "pause_after_failures"), "observe")
    assert member


@pytest.mark.parametrize("word,a,b", [("v1.8.2", "를", "로"), ("v1.0.0", "을", "으로"), ("v1.8.1", "을", "로"), ("v1.3", "을", "으로"), ("도커", "를", "로"), ("서울", "을", "로")])
def test_korean_particles(word, a, b):
    from app.ops.act import josa
    assert (josa(word), josa(word, "으로", "로")) == (a, b)
