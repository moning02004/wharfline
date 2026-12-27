"""An AI writes on a problem that was just noticed: once, within the hour's limit, and into its message."""

import time

import pytest

from tests.ai_kit import SECRET, ai_settings, failed, make_job
from tests.conftest import DEPLOYER, OWNER
from tests.ops_kit import change, rows, set_mode, tick, titles, wipe


class Fake:
    model, demo = "claude-test", False

    def __init__(self):
        self.sent, self.error = [], None

    def advise(self, system, text):
        from app.ai.provider import Advice

        self.sent.append(text)
        if self.error:
            raise self.error
        return Advice(summary=f"포트가 겹쳤어요 {SECRET}", next="담당자에게\n알려 주세요.", sure=True)


@pytest.fixture
def ai(client, login, notify_sent, monkeypatch):
    from app.ai import advice, provider

    monkeypatch.delenv("WHARFLINE_AI_DEMO", raising=False)
    wipe()
    ai_settings(on=True, events=True, eventsSince=0, perHour=20)
    fake, queue = Fake(), []
    monkeypatch.setattr(provider, "current", lambda db: fake if provider.config(db)["on"] else None)
    monkeypatch.setattr(advice, "submit", queue.append)
    fake.answer = lambda: [advice._work(queue.pop(0)) for _ in list(queue)]
    fake.queue = queue
    fake.job = make_job(client)
    del notify_sent[:]
    fake.notices = notify_sent
    yield fake
    wipe()
    ai_settings(events=False, eventsSince=0, perHour=20)


def problem(kind="host.disk", key="x", now=None, **values):
    from app.db import SessionLocal
    from app.ops import events

    with SessionLocal() as db:
        e = events.report(db, events.Found(kind, key, "디스크가 부족해요", "91%", **values), now)
        db.commit()
        return e.id


def advice_of(eid):
    return next((a for a in rows_of() if a.event_id == eid), None)


def rows_of():
    from sqlalchemy import select

    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        return list(db.scalars(select(m.OpsAdvice).order_by(m.OpsAdvice.event_id)))


def look(**kw):
    """The loop without its detectors: they would end a problem no server has."""
    from app.ai import advice
    from app.db import SessionLocal
    from app.ops import actions

    now = kw.get("now") or time.time()
    for fn in (actions.evaluate, advice.start, actions.send_notices, advice.send_held):
        with SessionLocal() as db:
            fn(db, now)
            db.commit()


def bodies(ai):
    return [b["message"] for url, b, _ in ai.notices if "ntfy.test" in url]


# ---------- off ----------

@pytest.mark.parametrize("off", [{"events": False}, {"on": False}])
def test_nothing_is_asked_or_held_back_while_a_switch_is_off(ai, off):
    ai_settings(**{"on": True, "events": True, "eventsSince": 0, **off})
    problem()
    look()
    assert not ai.queue and not rows_of() and bodies(ai) == ["91%"]


def test_it_is_off_until_someone_turns_it_on(client, ai, login):
    from app import models as m
    from app.ai import provider
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.delete(db.get(m.Setting, provider.SETTING))
        db.commit()
        cfg = provider.config(db)
    assert (cfg["events"], cfg["perHour"]) == (False, 20)
    login(DEPLOYER, sudo=True)
    assert client.put("/api/ai/settings", json={"events": True}).status_code == 403


def test_turning_it_on_leaves_older_problems_alone(client, ai, login, monkeypatch):
    monkeypatch.setenv("WHARFLINE_AI_DEMO", "1")
    ai_settings(on=True, events=False)
    problem()
    login(OWNER)
    r = client.put("/api/ai/settings", json={"on": True, "events": True, "perHour": 5}).json()
    assert r["events"] and r["perHour"] == 5
    assert client.put("/api/ai/settings", json={"on": True}).json()["events"] is True  # not named: kept
    assert client.put("/api/ai/settings", json={"on": True, "perHour": 0}).status_code == 422
    look()
    assert not ai.queue
    new = problem(key="later")
    look()
    assert ai.queue == [new]


# ---------- what it says and where ----------

def test_a_problem_is_asked_about_once_and_its_message_waits_for_the_answer(client, ai):
    eid = problem()
    look()
    assert ai.queue == [eid] and not ai.notices
    assert client.get(f"/api/ai/events/{eid}/explain").json()["advice"]["state"] == "asking"
    ai.answer()
    look()
    assert bodies(ai) == ["91%\nAI: 포트가 겹쳤어요 •••• 권하는 일: 담당자에게 알려 주세요."]
    v = client.get(f"/api/ai/events/{eid}/explain").json()["advice"]
    assert v == {"state": "done", "summary": "포트가 겹쳤어요 ••••", "next": "담당자에게 알려 주세요.", "sure": True, "model": "claude-test", "demo": False}
    problem()  # still there
    look()
    assert len(ai.sent) == 1 and len(ai.notices) == 1


def test_a_message_waits_45_seconds_at_most(ai):
    problem()
    now = time.time()
    look(now=now)
    look(now=now + 40)
    assert not ai.notices
    look(now=now + 46)
    assert len(ai.notices) == 1 and "이미지" in bodies(ai)[0]  # the rules' words instead


def test_an_ai_that_fails_is_not_asked_again_and_the_rules_speak(client, ai):
    from app.ai.provider import AiError

    ai.error = AiError("바빠요")
    eid = problem()
    look()
    ai.answer()
    look()
    look()
    assert len(ai.sent) == 1 and advice_of(eid).state == "failed"
    c = client.get(f"/api/ai/events/{eid}/explain").json()
    assert c["advice"]["state"] == "failed" and "디스크가 차요" in c["why"] and "디스크가 차요" in bodies(ai)[0]


def test_an_answer_lost_in_a_restart_is_given_up(ai):
    eid = problem()
    now = time.time()
    look(now=now)
    look(now=now + 200)
    assert advice_of(eid).state == "failed"
    ai.answer()  # too late
    assert advice_of(eid).state == "failed" and len(ai.queue) == 0


# ---------- costs ----------

def test_the_hours_limit_and_the_worst_first(ai):
    ai_settings(on=True, events=True, eventsSince=0, perHour=2)
    small, big, other = problem(key="a"), problem(key="b", severity="bad"), problem(key="c")
    now = time.time()
    look(now=now)
    assert ai.queue == [big, small] and advice_of(other).state == "limit"
    assert len(ai.notices) == 1 and "디스크가 차요" in bodies(ai)[0]  # told from the rules, without waiting
    ai.answer()
    late = problem(key="d", now=now + 3601)
    look(now=now + 3601)
    assert ai.queue == [late]


def test_a_problem_that_comes_and_goes_reuses_what_was_said(ai):
    from app import models as m
    from app.db import SessionLocal
    from app.ops import events

    first = problem()
    look()
    ai.answer()
    with SessionLocal() as db:
        events.resolve(db, db.get(m.OpsEvent, first))
        db.commit()
    again = problem()
    look()
    assert again != first and not ai.queue and advice_of(again).state == "done" and advice_of(again).asked_at is None


# ---------- a failed deploy ----------

def end(job, *log):
    """A run ends badly, as the runner ends it."""
    from app import models as m
    from app import notify
    from app.ai import advice
    from app.db import SessionLocal
    from app.ops import events

    no = failed(job, *log)
    with SessionLocal() as db:
        events.run_ended(db, db.get(m.Run, no))
        db.commit()
        if not advice.hold(db, no):
            notify.notify_run(db, no, "bad")
        notify._pool.submit(lambda: None).result()
    return no


@pytest.fixture
def looping(monkeypatch):
    monkeypatch.setenv("WHARFLINE_OPS_LOOP", "1")
    from app.ops import loop

    monkeypatch.setattr(loop.LOOP, "last", {"at": time.time() + 999})


def drain():
    from app import notify

    for _ in range(4):
        notify._pool.submit(time.sleep, 0.05).result()


def test_a_failed_deploys_message_has_the_line_and_the_run_shows_it(client, ai, looping, login):
    set_mode("rollback_on_failure", "observe")
    no = end(ai.job, f"connecting with {SECRET}", "port is already allocated")
    assert not ai.notices
    tick()
    ai.answer()
    tick()
    drain()
    assert titles(ai.notices) == [f"❌ 배포 실패 · {ai.job['name']}"] and "AI: 포트가 겹쳤어요" in bodies(ai)[0]
    tick()
    drain()
    assert len(ai.notices) == 1
    sent = ai.sent[0]
    assert SECRET not in sent and "port is already allocated" in sent and "[최근 배포]" in sent and "[서버 상태]" in sent and "되돌릴 수 있는 버전: v1.0.0" in sent
    assert client.get(f"/api/ai/runs/{no}/explain").json()["advice"]["summary"] == "포트가 겹쳤어요 ••••"
    row = next(a for a in client.get("/api/dashboard").json()["alerts"] if a.get("run") == no)
    assert row["ai"] == {"summary": "포트가 겹쳤어요 ••••", "next": "담당자에게 알려 주세요.", "demo": False}
    login(DEPLOYER)
    assert client.get(f"/api/ai/runs/{no}/explain").status_code == 404


def test_a_failed_deploy_is_told_at_once_when_the_loop_is_not_running(ai):
    end(ai.job, "x")
    drain()
    assert len(ai.notices) == 1 and "AI" not in bodies(ai)[0]


def test_advice_starts_no_deploy(ai, looping):
    n = len(rows("OpsAction"))
    end(ai.job, "x")
    tick()
    before = [(a.action, a.state) for a in rows("OpsAction")]
    ai.answer()
    assert [(a.action, a.state) for a in rows("OpsAction")] == before and len(before) >= n


# ---------- who sees it ----------

def test_what_tells_about_other_jobs_is_not_shown(client, ai, login):
    from app import models as m
    from app.ai import advice
    from app.db import SessionLocal

    eid = problem()
    look()
    ai.answer()
    from app.ops import events  # noqa: F401
    from sqlalchemy import update

    with SessionLocal() as db:
        db.execute(update(m.OpsAdvice).values(job_ids=[ai.job["id"]]))
        db.commit()
        e = db.get(m.OpsEvent, eid)
        assert advice.view(db, e, db.get(m.Member, OWNER)) and advice.view(db, e, db.get(m.Member, DEPLOYER)) is None


def test_a_server_problem_tells_the_ai_about_the_server(ai):
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        h = db.query(m.Host).first()
        host, name, info = h.id, h.name, dict(h.agent_info or {})
    change("Host", host, agent_info={**info, "caps": ["health"], "disk": [{"path": "/", "total": 100, "free": 9}], "mem": {"total": 100, "free": 40},
                                     "containers": [{"name": "shop", "state": "running", "health": "unhealthy"}]})
    try:
        problem(host_id=host)
        look()
        ai.answer()
        assert name in ai.sent[0] and "디스크 / 91% 사용" in ai.sent[0] and "메모리 60% 사용" in ai.sent[0] and "컨테이너 shop: running (unhealthy)" in ai.sent[0]
    finally:
        change("Host", host, agent_info=info)


def test_the_demo_marks_its_examples_and_they_stay_there(client, ai, monkeypatch):
    from app.ai import provider
    from app.ai.demo import Demo

    monkeypatch.setattr(provider, "current", lambda db: Demo())
    eid = problem()
    look()
    ai.answer()
    look()
    assert "AI(예시 응답): 쓰지 않는 이미지나" in bodies(ai)[0]
    assert client.get(f"/api/ai/events/{eid}/explain").json()["advice"]["demo"] is True
    monkeypatch.setattr(provider, "current", lambda db: ai)
    assert client.get(f"/api/ai/events/{eid}/explain").json()["advice"] is None
