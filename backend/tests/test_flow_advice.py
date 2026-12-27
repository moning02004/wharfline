"""An AI writes on a problem that was just noticed: once, within the hour's limit, and never in the way of its message."""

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
    ai_settings(on=True, events=True, eventsSince=0, perHour=20, eventsNotify=False)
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
    ai_settings(events=False, eventsSince=0, perHour=20, eventsNotify=False)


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
    for fn in (actions.evaluate, actions.send_notices, advice.start, advice.follow_up):
        with SessionLocal() as db:
            fn(db, now)
            db.commit()


def bodies(ai):
    return [b["message"] for url, b, _ in ai.notices if "ntfy.test" in url]


# ---------- off ----------

@pytest.mark.parametrize("off", [{"events": False}, {"on": False}])
def test_nothing_is_asked_while_a_switch_is_off(ai, off):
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
    assert (cfg["events"], cfg["eventsNotify"], cfg["perHour"]) == (False, False, 20)
    login(DEPLOYER, sudo=True)
    assert client.put("/api/ai/settings", json={"events": True}).status_code == 403


def test_turning_it_on_leaves_older_problems_alone(client, ai, login, monkeypatch):
    monkeypatch.setenv("WHARFLINE_AI_DEMO", "1")
    ai_settings(on=True, events=False)
    problem()
    login(OWNER)
    r = client.put("/api/ai/settings", json={"on": True, "events": True, "perHour": 5, "eventsNotify": True}).json()
    assert r["events"] and r["eventsNotify"] and r["perHour"] == 5
    assert client.put("/api/ai/settings", json={"on": True}).json()["events"] is True  # not named: kept
    assert client.put("/api/ai/settings", json={"on": True, "perHour": 0}).status_code == 422
    look()
    assert not ai.queue
    new = problem(key="later")
    look()
    assert ai.queue == [new]


# ---------- what it says and where ----------

def test_a_problem_is_told_at_once_and_asked_about_once(client, ai):
    eid = problem()
    look()
    assert ai.queue == [eid] and bodies(ai) == ["91%"]  # nobody waits for the AI
    assert client.get(f"/api/ai/events/{eid}/explain").json()["advice"]["state"] == "asking"
    ai.answer()
    look()
    v = client.get(f"/api/ai/events/{eid}/explain").json()["advice"]
    assert v == {"state": "done", "summary": "포트가 겹쳤어요 ••••", "next": "담당자에게 알려 주세요.", "sure": True, "model": "claude-test", "demo": False}
    problem()  # still there
    look()
    assert len(ai.sent) == 1 and bodies(ai) == ["91%"]  # on screen only


SAID = "AI: 포트가 겹쳤어요 •••• 권하는 일: 담당자에게 알려 주세요."


@pytest.fixture
def second(ai):
    ai_settings(on=True, events=True, eventsSince=0, eventsNotify=True)


def test_the_answer_follows_as_a_second_message_when_that_is_chosen(ai, second):
    problem()
    look()
    assert bodies(ai) == ["91%"]
    ai.answer()
    look()
    look()
    assert bodies(ai) == ["91%", SAID] and titles(ai.notices)[1] == "⚠️ AI 요약 · 디스크가 부족해요"


@pytest.mark.parametrize("why", ["muted", "over", "rule off"])
def test_no_second_message_without_a_first_or_when_it_is_no_use(ai, second, why):
    from app import models as m
    from app.db import SessionLocal
    from app.ops import events

    if why == "rule off":
        set_mode("notify_host_health", "off")
    eid = problem()
    look()
    ai.answer()
    if why == "muted":
        change("OpsEvent", eid, muted_until=time.time() + 999)
    if why == "over":
        with SessionLocal() as db:
            events.resolve(db, db.get(m.OpsEvent, eid), quiet=True)
            db.commit()
    look()
    assert SAID not in bodies(ai) and not advice_of(eid).tell


def test_the_second_message_waits_for_the_first(ai, second, monkeypatch):
    from app import notify

    real = notify.post
    monkeypatch.setattr(notify, "post", lambda *a: 1 / 0)
    problem()
    now = time.time()
    look(now=now)
    ai.answer()
    look(now=now + 5)
    monkeypatch.setattr(notify, "post", real)
    look(now=now + 10)
    assert not ai.notices
    look(now=now + 61)  # the first one is tried again
    assert bodies(ai) == ["91%", SAID]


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
    assert c["advice"]["state"] == "failed" and "디스크가 차요" in c["why"]
    assert bodies(ai) == ["91%"]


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
    assert len(ai.notices) == 3  # all told, asked about or not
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
    """A run ends badly, through the runner's own end."""
    from app import models as m
    from app import runner
    from app.db import SessionLocal

    no = failed(job, *log)
    with SessionLocal() as db:
        events = db.get(m.Run, no).log
    runner.live[no] = {"done": False, "t0": time.time(), "events": list(events), "job_id": job["id"], "job_name": job["name"], "tag": "v1.1.0", "extra": {}, "subs": set(), "cancelled": False}
    try:
        runner._finish(no, "bad", {"kind": "change", "step": "상태 확인", "hosts": ["web-1"]})
    finally:
        runner.live.pop(no, None)
    drain()
    return no


def drain():
    from app import notify

    for _ in range(4):
        notify._pool.submit(time.sleep, 0.05).result()


@pytest.mark.parametrize("again", [False, True])
def test_a_failed_deploy_is_told_at_once_and_the_run_shows_the_answer(client, ai, login, again):
    ai_settings(on=True, events=True, eventsSince=0, eventsNotify=again)
    set_mode("rollback_on_failure", "observe")
    no = end(ai.job, f"connecting with {SECRET}", "port is already allocated")
    first = f"❌ 배포 실패 · {ai.job['name']}"
    assert titles(ai.notices) == [first] and "AI" not in bodies(ai)[0]  # before the loop even looked
    tick()
    decided = [(a.action, a.state) for a in rows("OpsAction")]
    ai.answer()
    tick()
    tick()
    drain()
    assert titles(ai.notices) == [first] + ([f"⚠️ AI 요약 · {ai.job['name']} 배포 실패"] if again else [])
    assert [(a.action, a.state) for a in rows("OpsAction")] == decided  # it only writes
    sent = ai.sent[0]
    assert SECRET not in sent and "port is already allocated" in sent and "[최근 배포]" in sent and "[서버 상태]" in sent and "되돌릴 수 있는 버전: v1.0.0" in sent
    assert client.get(f"/api/ai/runs/{no}/explain").json()["advice"]["summary"] == "포트가 겹쳤어요 ••••"
    row = next(a for a in client.get("/api/dashboard").json()["alerts"] if a.get("run") == no)
    assert row["ai"] == {"summary": "포트가 겹쳤어요 ••••", "next": "담당자에게 알려 주세요.", "demo": False}
    login(DEPLOYER)
    assert client.get(f"/api/ai/runs/{no}/explain").status_code == 404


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

    ai_settings(on=True, events=True, eventsSince=0, eventsNotify=True)
    monkeypatch.setattr(provider, "current", lambda db: Demo())
    eid = problem()
    look()
    ai.answer()
    look()
    assert "AI(예시 응답): 쓰지 않는 이미지나" in bodies(ai)[1]
    assert client.get(f"/api/ai/events/{eid}/explain").json()["advice"]["demo"] is True
    monkeypatch.setattr(provider, "current", lambda db: ai)
    assert client.get(f"/api/ai/events/{eid}/explain").json()["advice"] is None
