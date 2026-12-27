"""자동 대응, stage 1: problems are noticed, told once, and told again when they are over."""

import threading
import time

import pytest
from sqlalchemy import select

from tests.conftest import DEPLOYER, OWNER, VIEWER, builtin_job, wait_run
from tests.ops_kit import add_run, change, member, rows, set_mode, tick, titles, wipe

ADMIN = "ops-admin@acme.kr"


@pytest.fixture
def ops(client, login, notify_sent):
    wipe()
    del notify_sent[:]
    yield notify_sent
    wipe()
    from app import notify
    from app import store as s
    from app.db import SessionLocal

    with SessionLocal() as db:
        s.set_setting(db, notify.SETTING, ntfy={"on": False, "server": "https://ntfy.sh", "topic": ""})
        db.commit()


@pytest.fixture
def servers(client):
    """Four servers with a real agent, all just seen."""
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.add(m.Inventory(id="i-ops", name="ops-inv", key="staging-deploy", hosts=[
            m.Host(name=f"ops-{n}", ip=f"10.8.0.{n}", port=22, ssh_user="deploy", grp="web", host_key="ok", status="on",
                   agent_id=f"ops-agent-{n}", agent_version="1", agent_seen=time.time()) for n in range(1, 5)]))
        db.commit()
        ids = [h.id for h in db.get(m.Inventory, "i-ops").hosts]
    yield ids
    with SessionLocal() as db:
        db.delete(db.get(m.Inventory, "i-ops"))
        db.commit()


@pytest.fixture
def job(client, login):
    name = "ops · notice"
    found = next((j for j in client.get("/api/jobs").json() if j["name"] == name), None)
    if not found:
        r = client.post("/api/jobs", json=builtin_job(name, "staging", "nginx:1.27"))
        assert r.status_code == 200, r.text
        found = r.json()
    return found


# ---------- servers ----------

def test_a_silent_agent_is_told_once_within_4_minutes_and_once_when_it_is_back(client, ops, servers):
    t0 = time.time()
    said_at = None
    for sec in range(0, 600, 15):  # the loop's own pace
        for h in servers[1:]:
            change("Host", h, agent_seen=t0 + sec)
        tick(t0 + sec)
        if ops and said_at is None:
            said_at = sec
    assert titles(ops) == ["🚨 ops-1 연결 끊김"]
    assert 180 <= said_at <= 240
    alerts = [a for a in client.get("/api/dashboard").json()["alerts"] if a.get("hostId") == servers[0]]
    assert len(alerts) == 1 and "알림 보냄" in alerts[0]["sub"]

    for h in servers:
        change("Host", h, agent_seen=t0 + 600)
    tick(t0 + 601)
    tick(t0 + 616)
    assert titles(ops)[1:] == ["✅ ops-1 다시 연결됐어요"]
    assert rows("OpsEvent", state="resolved") and not rows("OpsEvent", state="open")


def test_a_flapping_server_is_told_at_most_once_in_30_minutes(ops, servers):
    t = time.time()
    for _ in range(3):  # off 4 minutes, back 2 minutes
        for h in servers[1:]:
            change("Host", h, agent_seen=t + 240)
        change("Host", servers[0], agent_seen=t)
        tick(t + 240)
        change("Host", servers[0], agent_seen=t + 241)
        tick(t + 242)
        t += 360
    assert titles(ops) == ["🚨 ops-1 연결 끊김", "✅ ops-1 다시 연결됐어요"]


def test_most_servers_at_once_is_one_message(ops, servers):
    now = time.time()
    for h in servers[:3]:
        change("Host", h, agent_seen=now - 200)
    change("Host", servers[3], agent_seen=now)
    tick(now)
    assert titles(ops) == ["🚨 서버 3대가 한꺼번에 끊겼어요"]
    assert not rows("OpsEvent", kind="host.offline")


def test_right_after_a_start_agents_get_time_to_come_back(ops, servers):
    now = time.time()
    change("Host", servers[0], agent_seen=now - 900)
    for h in servers[1:]:
        change("Host", h, agent_seen=now)
    tick(now, started=now - 30)
    assert not ops
    for h in servers[1:]:
        change("Host", h, agent_seen=now + 200)
    tick(now + 200, started=now - 30)
    assert titles(ops) == ["🚨 ops-1 연결 끊김"]


def test_muted_and_switched_off(client, ops, servers):
    now = time.time()
    change("Host", servers[0], agent_seen=now - 200)
    for h in servers[1:]:
        change("Host", h, agent_seen=now)
    set_mode("notify_host_offline", "off")
    tick(now)
    [e] = rows("OpsEvent", kind="host.offline")  # still on the dashboard
    assert not ops and not rows("OpsAction")
    set_mode("notify_host_offline", "on")
    assert client.post(f"/api/ops/events/{e.id}/mute", json={}).status_code == 200
    change("OpsEvent", e.id, needs_eval=True)
    tick(now)
    assert not ops and rows("OpsAction")[0].state == "skipped"


# ---------- sending ----------

def test_a_failed_send_is_tried_again_three_times(monkeypatch, ops, servers):
    from app import notify

    def broken(url, body, headers):
        raise OSError("no route")

    monkeypatch.setattr(notify, "post", broken)
    now = time.time()
    change("Host", servers[0], agent_seen=now - 200)
    for h in servers[1:]:
        change("Host", h, agent_seen=now + 300)
    tick(now)
    [a] = rows("OpsAction")
    assert a.state == "planned" and a.not_before == pytest.approx(now + 60)
    tick(now + 30)
    assert rows("OpsAction")[0].snapshot["tries"] == 1
    tick(now + 61)
    tick(now + 122)
    assert rows("OpsAction", rule_key="notify_host_offline")[0].state == "failed"
    tick(now + 123)
    assert [e.kind for e in rows("OpsEvent")] == ["host.offline", "notify.failing"]


def test_no_channel_is_said_in_the_history(client, ops, servers):
    from app import notify
    from app import store as s
    from app.db import SessionLocal

    with SessionLocal() as db:
        s.set_setting(db, notify.SETTING, ntfy={"on": False, "server": "https://ntfy.sh", "topic": ""})
        db.commit()
    now = time.time()
    change("Host", servers[0], agent_seen=now - 200)
    for h in servers[1:]:
        change("Host", h, agent_seen=now)
    tick(now)
    [a] = client.get("/api/ops/actions").json()["items"]
    assert (a["state"], a["reason"], a["event"]["title"]) == ("skipped", "알림을 받을 곳이 없어요", "ops-1 연결 끊김")


def test_a_notice_cut_off_halfway_is_sent_again(ops, servers):
    now = time.time()
    change("Host", servers[0], agent_seen=now - 200)
    for h in servers[1:]:
        change("Host", h, agent_seen=now + 300)
    tick(now)
    [a] = rows("OpsAction")
    del ops[:]
    change("OpsAction", a.id, state="running", started_at=now - 10)
    tick(now)
    assert not ops
    tick(now + 200)
    assert len(ops) == 1


def test_two_loops_at_once_open_and_tell_once(ops, servers, job):
    """Even without the leader lock (a leader that lost only its connection)."""
    now = time.time()
    no = add_run(job, "run", started_at=now - 3600)
    change("Host", servers[0], agent_seen=now - 200)
    for h in servers[1:]:
        change("Host", h, agent_seen=now)
    errors: list = []

    def go() -> None:
        try:
            for _ in range(4):
                tick(now)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    change("Run", no, status="cancel")
    assert not errors
    assert sorted(e.kind for e in rows("OpsEvent")) == ["deploy.slow", "host.offline"]
    assert sorted(titles(ops)) == sorted(["🚨 ops-1 연결 끊김", f"⚠️ {job['name']} 배포가 오래 걸려요"])


def test_the_first_look_may_happen_twice_at_once(ops):
    from app import models as m
    from app.db import SessionLocal
    from app.ops import rules

    def first(i: int, gate: threading.Barrier, out: list) -> None:
        with SessionLocal() as db:
            db.scalar(select(m.Setting.key).limit(1))  # connected before the start
            gate.wait()
            try:
                out.append(rules.since(db, 1000.0 + i))
                db.commit()
            except Exception as e:  # noqa: BLE001
                out.append(e)

    for _ in range(10):
        with SessionLocal() as db:
            db.query(m.Setting).filter(m.Setting.key == "ops").delete()
            db.commit()
        gate, out = threading.Barrier(4), []
        threads = [threading.Thread(target=first, args=(i, gate, out)) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(out) == 4 and len(set(map(str, out))) == 1, out  # nobody failed, and all go by the same moment


def test_only_one_instance_leads(ops):
    from app.ops.loop import Leader

    a, b = Leader(), Leader()
    try:
        assert a.hold() and a.hold() and not b.hold()
        a.release()
        assert b.hold()
    finally:
        a.release()
        b.release()


# ---------- deploys ----------

def test_a_restart_during_a_deploy_is_told_and_the_job_is_not_left_running(client, ops, job):
    from app import runner
    from app.db import SessionLocal

    no = add_run(job, "run")
    change("Job", job["id"], last_status="run")
    with SessionLocal() as db:
        runner.mark_interrupted(db)
        runner.mark_interrupted(db)
    tick()
    tick()
    assert titles(ops) == [f"🚨 {job['name']} 배포가 중간에 끊겼어요"]
    run = client.get(f"/api/runs/{no}").json()
    assert run["status"] == "bad" and run["failure"]["kind"] == "unknown"
    assert "다시 시작" in run["events"][0]["text"]
    assert next(j for j in client.get("/api/jobs").json() if j["id"] == job["id"])["last"]["status"] == "bad"
    assert [e.kind for e in rows("OpsEvent")] == ["deploy.interrupted"]


def test_a_run_that_ends_closes_or_opens_the_problem_in_the_same_commit(client, ops, job, monkeypatch):
    from app import runner

    script = runner._script

    def failing(*a, **kw):
        steps = script(*a, **kw)
        steps[-1]["fail"] = True
        return steps

    monkeypatch.setattr(runner, "_script", failing)
    no = client.post(f"/api/jobs/{job['id']}/runs", json={"groups": [], "tag": "1.27"}).json()["no"]
    assert wait_run(client, no)["status"] == "bad"
    [e] = rows("OpsEvent")
    assert (e.kind, e.state, e.run_no, e.detail["failure"]["kind"]) == ("deploy.failed", "open", no, "change")
    [r] = [r for r in client.get("/api/runs").json() if r["no"] == no]
    assert r["origin"] == "manual"
    monkeypatch.setattr(runner, "_script", script)
    no = client.post(f"/api/jobs/{job['id']}/runs", json={"groups": [], "tag": "1.27"}).json()["no"]
    assert wait_run(client, no)["status"] == "ok"
    assert rows("OpsEvent")[0].state == "resolved"
    tick()
    assert not [t for t in titles(ops) if "해결" in t or "연결" in t]


def test_a_failure_that_was_not_recorded_is_found_later(ops, job):
    tick()  # from now on
    no = add_run(job, "bad", finished_at=time.time() + 1, failure={"kind": "change", "step": "배포", "hosts": []})
    old = add_run(job, "bad", finished_at=time.time() - 90000)
    tick(time.time() + 2)
    tick(time.time() + 20)
    assert [e.run_no for e in rows("OpsEvent", kind="deploy.failed")] == [no]
    assert old != no


def test_slow_compares_with_the_jobs_usual_time(ops, job):
    now = time.time()
    for _ in range(6):
        add_run(job, "ok", started_at=now - 5000, finished_at=now - 5000 + 200)
    no = add_run(job, "run", started_at=now - 500)
    tick(now)
    assert not rows("OpsEvent")  # 3 × 200 s not over yet
    tick(now + 150)
    [e] = rows("OpsEvent")
    assert e.kind == "deploy.slow" and "평소에는 3m 20s" in e.detail["text"]
    change("Run", no, status="ok", finished_at=now + 160)
    tick(now + 161)
    assert rows("OpsEvent")[0].state == "resolved"
    assert len(titles(ops)) == 1  # the deploy's own result is told by the deploy notification


def test_waiting_too_long(ops, job):
    now = time.time()
    tick(now)
    add_run(job, "approval", started_at=now + 1)
    add_run(job, "queued", started_at=now + 1)
    tick(now + 31 * 60 + 2)
    assert titles(ops) == [f"⚠️ {job['name']} 배포가 시작되지 못하고 있어요"]
    tick(now + 61 * 60 + 2)
    assert titles(ops)[1:] == [f"⚠️ {job['name']} 배포가 승인을 기다려요"]


# ---------- images ----------

@pytest.fixture
def auto_job(client, job):
    change("Job", job["id"], hook=True, hook_rule="any", hook_at=time.time() - 10, tag_now="1.27")
    yield job
    change("Job", job["id"], hook=False)


def _push(ref: str, tag: str, at: float) -> None:
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.add(m.ImageTag(image_ref=ref, name=tag, digest="sha256:" + "0" * 64, pushed="방금", pushed_at=at))
        db.commit()


def test_an_image_whose_deploy_was_lost_in_a_restart_is_found(ops, auto_job):
    from app import runner

    now = time.time()
    tick(now)
    _push(auto_job["image"], "ops-lost-1", now + 1)
    runner.pending[auto_job["id"]] = {}  # waiting for more pushes…
    tick(now + 700)
    assert not rows("OpsEvent")
    runner.pending.clear()  # …when Wharfline restarts
    tick(now + 700)
    [e] = rows("OpsEvent")
    assert e.kind == "image.missed" and e.detail["tag"] == "ops-lost-1"
    assert titles(ops) == [f"⚠️ {auto_job['name']}에 새 이미지가 배포되지 않았어요"]
    add_run(auto_job, "run", tag="ops-lost-1", origin="auto", started_at=now + 701)
    tick(now + 702)
    assert rows("OpsEvent", kind="image.missed")[0].state == "resolved"


def test_images_nobody_missed(ops, auto_job):
    now = time.time()
    tick(now)
    _push(auto_job["image"], "ops-old", now - 50)  # before Wharfline watched
    _push(auto_job["image"], "ops-manual", now + 1)
    add_run(auto_job, "ok", tag="1.26", origin="manual", started_at=now + 5)  # a person chose another version since
    tick(now + 5000)
    assert not rows("OpsEvent", kind="image.missed")
    _push(auto_job["image"], "ops-rule", now + 10)
    change("Job", auto_job["id"], hook_rule="date")  # not a tag this job follows
    tick(now + 5000)
    assert not rows("OpsEvent", kind="image.missed")


def test_hook_at_moves_only_when_what_it_follows_changes(auto_job):
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        j = db.get(m.Job, auto_job["id"])
        j.extra_images = [{"ref": "a/b", "var": "WEB", "tagNow": "1"}]
        db.flush()
        j.hook_at = None
        j.extra_images = [{"ref": "a/b", "var": "WEB", "tagNow": "2"}]
        j.hook = True
        assert j.hook_at is None
        j.hook_rule = "v"
        assert j.hook_at
        db.rollback()


# ---------- the page ----------

def test_who_may_do_what(client, ops, login):
    member(ADMIN, "Admin")
    for who, see, stop, change_ in ((OWNER, 200, 200, 200), (ADMIN, 200, 200, 403), (DEPLOYER, 403, 403, 403), (VIEWER, 403, 403, 403)):
        login(who)
        assert client.get("/api/ops/rules").status_code == see, who
        assert client.get("/api/ops/actions").status_code == see, who
        assert client.get("/api/ops/events").status_code == 200, who
        assert client.post("/api/ops/pause").status_code == stop, who
        assert client.post("/api/ops/resume").status_code == change_, who
        assert client.put("/api/ops/rules/notify_host_offline", json={"mode": "on", "params": {"minutes": 5}}).status_code == change_, who


def test_events_only_of_what_the_viewer_sees(client, ops, servers, job, login):
    now = time.time()
    change("Host", servers[0], agent_seen=now - 200)
    for h in servers[1:]:
        change("Host", h, agent_seen=now)
    add_run(job, "run", started_at=now - 3600)
    tick(now)
    assert {e["kind"] for e in client.get("/api/ops/events").json()} == {"host.offline", "deploy.slow"}
    member("ops-none@acme.kr", "Viewer")
    login("ops-none@acme.kr")
    assert client.get("/api/ops/events").json() == []


def test_rule_numbers_have_limits_and_pause_survives(client, ops, monkeypatch):
    assert client.put("/api/ops/rules/notify_host_offline", json={"mode": "on", "params": {"minutes": 1}}).status_code == 400
    assert client.put("/api/ops/rules/notify_host_offline", json={"mode": "observe"}).status_code == 400
    assert client.put("/api/ops/rules/nope", json={"mode": "on"}).status_code == 404
    out = client.put("/api/ops/rules/notify_host_offline", json={"mode": "on", "params": {"minutes": 5}}).json()
    assert next(r for r in out["rules"] if r["key"] == "notify_host_offline")["params"][0]["value"] == 5
    assert client.post("/api/ops/pause").json()["paused"]["by"]
    assert client.post("/api/ops/resume").json()["paused"] is None
    monkeypatch.setenv("WHARFLINE_OPS_ACTIONS", "0")
    assert client.get("/api/ops/rules").json()["paused"]["by"] == "서버 설정"
    assert client.post("/api/ops/resume").status_code == 409


def test_the_check_address_says_when_the_loop_stands_still(client, monkeypatch):
    from app.ops import loop

    assert client.get("/api/healthz/ops").json()["enabled"] is False
    monkeypatch.setenv("WHARFLINE_OPS_LOOP", "1")
    monkeypatch.setattr(loop.LOOP, "last", {"at": time.time() - 5})
    assert client.get("/api/healthz/ops").status_code == 200
    monkeypatch.setattr(loop.LOOP, "last", {"at": time.time() - 90})
    assert client.get("/api/healthz/ops").status_code == 503


def test_the_loop_itself_goes_round_and_stops(ops, monkeypatch):
    import asyncio

    from app.ops import loop

    rounds: list[float] = []
    monkeypatch.setattr(loop, "look", lambda now, started: rounds.append(now) or [])

    async def go() -> None:
        lp = loop.Loop()
        lp.start()
        await asyncio.sleep(0.5)
        lp.wake()
        await asyncio.sleep(loop.SETTLE + 0.5)
        assert lp.last["leader"] and lp.health()["ok"]
        await lp.stop()

    asyncio.run(go())
    assert len(rounds) == 2
