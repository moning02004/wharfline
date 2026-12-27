"""관리 › AI, the failure card, and the assistant."""

import time

import pytest

from tests.ai_kit import SECRET, ai_settings, count_runs, failed, last_activity, make_job
from tests.conftest import DEPLOYER, OWNER, VIEWER, wait_run
from tests.ops_kit import add_run, change


@pytest.fixture
def job(client, login, monkeypatch):
    from app.ai import limit

    limit._seen.clear()
    monkeypatch.delenv("WHARFLINE_AI_DEMO", raising=False)
    ai_settings()
    yield make_job(client)
    ai_settings()


class Fake:
    model, demo = "claude-test", False

    def __init__(self, calls=()):
        self.sent, self.calls, self.said = [], list(calls), []

    def test(self): ...

    def explain(self, system, text):
        from app.ai.provider import Explanation

        self.sent.append(text)
        return Explanation(what="멈췄어요", why=f"값 {SECRET}", steps=["다시"], sure=True)

    def chat(self, system, history, tools, run):
        self.sent += [x["text"] for x in history]
        self.tools = [t["name"] for t in tools]
        self.said = [run(n, a) for n, a in self.calls]
        return f"답 {SECRET}"


@pytest.fixture
def ai(job, monkeypatch):
    from app.ai import provider

    fake = Fake()
    monkeypatch.setattr(provider, "current", lambda db: fake)
    return fake


# ---------- settings ----------

KEY = "sk-ant-api03-" + "x" * 30


def test_the_key_is_kept_encrypted_and_never_shown(client, job, login):
    login(OWNER, sudo=True)
    r = client.put("/api/ai/settings", json={"on": True, "key": KEY})
    assert r.status_code == 200 and r.json()["hasKey"] and r.json()["on"] and KEY not in r.text
    assert KEY not in client.get("/api/ai/settings").text and client.get("/api/ai/status").json()["on"]
    from app import models as m
    from app.ai import provider
    from app.db import SessionLocal

    with SessionLocal() as db:
        assert KEY not in str(db.get(m.Setting, provider.SECRET_SETTING).value) and provider.load_key(db) == KEY
        assert KEY not in __import__("app.ai.scrub", fromlist=["x"]).for_db(db).text(f"key {KEY}")
    assert KEY not in str(last_activity(3))
    # taken away: AI can't stay on
    assert client.put("/api/ai/settings", json={"on": True, "key": ""}).status_code == 400
    assert client.put("/api/ai/settings", json={"on": False, "key": ""}).json()["hasKey"] is False


def test_who_may_change_settings(client, job, login):
    login(OWNER)
    assert client.put("/api/ai/settings", json={"key": KEY}).json()["detail"] == "sudo_required"
    assert client.put("/api/ai/settings", json={"mcp": True}).json()["detail"] == "sudo_required"
    assert client.put("/api/ai/settings", json={"on": True}).status_code == 400
    assert client.put("/api/ai/settings", json={"model": "gpt; rm"}).status_code == 400
    login(DEPLOYER, sudo=True)
    assert client.get("/api/ai/settings").status_code == client.put("/api/ai/settings", json={}).status_code == client.post("/api/ai/test", json={}).status_code == 403


# ---------- the card ----------

def test_the_card_needs_no_ai(client, job):
    no = failed(job, "$ curl -fsS http://x/health", "curl: (22) The requested URL returned error: 502")
    c = client.get(f"/api/ai/runs/{no}/explain").json()
    assert c["cause"] == "health" and "“상태 확인” 단계" in c["what"] and c["ai"] == {"on": False, "demo": False, "answer": None}
    assert [a["kind"] for a in c["actions"]] == ["rollback", "retry"] and c["actions"][0]["tag"] == "v1.0.0"
    assert client.post(f"/api/ai/runs/{no}/ask", json={}).status_code == 400


def test_nothing_changed_yet_means_try_again_not_back(client, job):
    no = failed(job, "toomanyrequests: rate limit", kind="before_change", step="이미지 받기")
    c = client.get(f"/api/ai/runs/{no}/explain").json()
    assert "그대로" in c["what"] and "rollback" not in [a["kind"] for a in c["actions"]]


def test_unknown_state_says_look_at_the_server_first(client, job):
    no = failed(job, "connection reset", kind="unknown")
    assert client.get(f"/api/ai/runs/{no}/explain").json()["actions"][0] == {"kind": "go", "label": "서버 확인", "to": "/inventory", "hint": "서버가 연결돼 있는지 먼저 확인해 주세요."}


def test_an_old_failure_points_to_what_came_after(client, job):
    no = failed(job, "x")
    later = add_run(job, "ok", tag="v1.2.0")
    c = client.get(f"/api/ai/runs/{no}/explain").json()
    assert c["resolved"]["run"] == later and [a["kind"] for a in c["actions"]] == ["run"]
    assert client.get(f"/api/ai/runs/{later}/explain").json() is None


def test_who_sees_the_card_and_its_buttons(client, job, login):
    no = failed(job, "x")
    login(DEPLOYER)
    assert client.get(f"/api/ai/runs/{no}/explain").status_code == client.post(f"/api/ai/runs/{no}/ask", json={}).status_code == 404
    change("Job", job["id"], editors={"members": [VIEWER], "groups": []})
    login(VIEWER)
    assert not {"retry", "rollback"} & {a["kind"] for a in client.get(f"/api/ai/runs/{no}/explain").json()["actions"]}


def test_what_goes_to_the_ai_has_no_secrets_and_is_asked_once(client, job, ai):
    no = failed(job, f"connecting with {SECRET}", "DB_PASSWORD=hunter2", "Authorization: Bearer abcdefgh12345678", "port is already allocated")
    a = client.post(f"/api/ai/runs/{no}/ask", json={}).json()
    sent = ai.sent[0]
    assert SECRET not in sent and "hunter2" not in sent and "abcdefgh12345678" not in sent and "port is already allocated" in sent
    assert SECRET not in str(a) and a["model"] == "claude-test"
    assert client.post(f"/api/ai/runs/{no}/ask", json={}).json() == a and len(ai.sent) == 1
    client.post(f"/api/ai/runs/{no}/ask", json={"again": True})
    assert len(ai.sent) == 2 and client.get(f"/api/ai/runs/{no}/explain").json()["ai"]["answer"]["what"] == "멈췄어요"
    assert SECRET not in client.get(f"/api/ai/runs/{no}/explain").text


def test_a_made_up_answer_stays_in_the_demo(client, job, login, monkeypatch):
    no = failed(job, "port is already allocated")
    ai_settings(on=True)
    monkeypatch.setenv("WHARFLINE_AI_DEMO", "1")
    assert client.get("/api/ai/status").json() == {"on": True, "demo": True, "mcp": False}
    assert client.post(f"/api/ai/runs/{no}/ask", json={}).json()["demo"] is True
    assert client.post("/api/ai/chat", json={"messages": [{"role": "user", "text": "ai kit 왜 실패했어?"}]}).json()["demo"] is True
    monkeypatch.delenv("WHARFLINE_AI_DEMO")
    assert client.get(f"/api/ai/runs/{no}/explain").json()["ai"] == {"on": False, "demo": False, "answer": None}


def test_a_problem_gets_the_same_card(client, job):
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        e = m.OpsEvent(**{"kind": "host.disk", "dedup_key": "ai-kit-disk", "state": "open", "severity": "warn", "title": "디스크가 부족해요", "detail": {"text": "91%"},
                "opened_at": time.time(), "first_at": time.time(), "last_at": time.time()})
        db.add(e)
        db.commit()
        eid = e.id
    c = client.get(f"/api/ai/events/{eid}/explain").json()
    assert "디스크" in c["what"] and c["actions"][0]["to"] == "/inventory"
    with SessionLocal() as db:
        db.delete(db.get(m.OpsEvent, eid))
        db.commit()


# ---------- usage ----------

def test_usage_by_feature_and_who_sees_it(client, job, login, monkeypatch):
    from datetime import date, timedelta

    from app import models as m
    from app.ai import usage
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.query(m.AiUsage).delete()
        db.add(m.AiUsage(day=date.today() - timedelta(days=7), feature="chat", model="claude-test", calls=5, sent=50, got=5))
        db.commit()
    usage.record("chat", "claude-test", 1000, 20)
    usage.record("chat", "claude-test", 500, 10)
    usage.record("chat", "claude-other", failed=True)
    usage.record("explain", "예시", 9, 9, demo=True)
    login(OWNER)
    r = client.get("/api/ai/usage?days=7").json()
    assert r["total"] == {"calls": 3, "failed": 1, "sent": 1500, "got": 30} and r["demo"] is False
    assert [f["key"] for f in r["features"] if f["calls"]] == ["chat"]
    assert client.get("/api/ai/usage").json()["total"]["calls"] == 8 and client.get("/api/ai/usage?days=5").status_code == 422
    # the demo's examples are counted apart
    ai_settings(on=True)
    monkeypatch.setenv("WHARFLINE_AI_DEMO", "1")
    client.post("/api/ai/chat", json={"messages": [{"role": "user", "text": "안녕"}]})
    r = client.get("/api/ai/usage").json()
    assert r["demo"] is True and r["total"]["calls"] == 2
    login(DEPLOYER)
    assert client.get("/api/ai/usage").status_code == 403


# ---------- the assistant ----------

def say(client, text="되돌려 줘"):
    r = client.post("/api/ai/chat", json={"messages": [{"role": "user", "text": text}]})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_change_waits_for_a_click(client, job, ai):
    failed(job, "x")
    ai.calls = [("list_runs", {"job": "ai · kit"}), ("rollback", {"job": job["id"]}), ("nope", {})]
    before = count_runs(job)
    r = say(client, f"되돌려 줘 {SECRET}")
    assert count_runs(job) == before and SECRET not in r["text"] and SECRET not in str(ai.sent)
    assert [bad for _, bad in ai.said] == [False, False, True] and "아직 실행되지 않았고" in ai.said[1][0]
    [card] = r["cards"]
    assert "v1.0.0" in card["title"]
    assert client.post("/api/ai/act", json={**card, "title": "다른 일"}).status_code == 409 and count_runs(job) == before
    done = client.post("/api/ai/act", json=card)
    assert done.status_code == 200, done.text
    run = wait_run(client, done.json()["run_no"])
    assert run["tag"] == "v1.0.0" and run["by"].startswith("AI 도우미(") and run["requestedBy"] == OWNER
    assert last_activity(20) and any(u.startswith("AI 도우미(") and a == "AI · 이전 버전으로 되돌리기" and o.startswith("ai · kit · #") for u, a, o, _ in last_activity(20))


def test_a_protected_job_waits_for_approval_even_for_the_owner(client, job, ai):
    change("Job", job["id"], protected=True)
    failed(job, "x")
    ai.calls = [("rollback", {"job": job["id"]})]
    [card] = say(client)["cards"]
    assert "승인" in " ".join(card["lines"])
    r = client.post("/api/ai/act", json=card).json()
    assert r["status"] == "approval" and client.get(f"/api/runs/{r['run_no']}").json()["status"] == "approval"
    client.post(f"/api/runs/{r['run_no']}/reject")


def test_the_assistant_can_do_no_more_than_the_person(client, job, ai, login):
    no = failed(job, "x")
    login(VIEWER)
    ai.calls = [("explain_run", {"run_no": no}), ("rollback", {"job": job["id"]})]
    r = say(client)
    assert r["cards"] == [] and all(bad for _, bad in ai.said) and not {"deploy", "rollback", "retry", "pause_auto_ops"} & set(ai.tools)
    assert client.post("/api/ai/act", json={"tool": "rollback", "args": {"job": job["id"]}, "title": "x"}).status_code == 400
    assert client.post("/api/ai/act", json={"tool": "get_run_log", "args": {"run_no": no}, "title": "x"}).status_code == 400


def test_it_is_off_without_a_key(client, job):
    assert client.post("/api/ai/chat", json={"messages": [{"role": "user", "text": "hi"}]}).status_code == 400
    assert client.post("/api/ai/act", json={"tool": "pause_auto_ops", "title": "x"}).status_code == 400


def test_a_failed_check_after_the_deploy_is_told_apart(client, job):
    from app import verify

    c = client.get(f"/api/ai/runs/{failed(job, '20초를 기다렸지만 응답이 502 이에요. 기대한 응답은 200 이에요.', step=verify.STEP)}/explain").json()
    assert c["cause"] == "verify_status" and "확인을 통과하지 못했어요" in c["what"]
    c = client.get(f"/api/ai/runs/{failed(job, '이 서버에 curl도 wget도 없어서 주소를 확인할 수 없어요.', kind='config', step=verify.STEP)}/explain").json()
    assert "새 버전은 올라갔지만" in c["what"] and "그대로" not in c["what"] and any(a["kind"] == "rollback" for a in c["actions"])


def test_no_card_for_what_the_check_before_a_deploy_stops(client, job, ai, monkeypatch):
    from app import registryclient

    monkeypatch.setattr(registryclient, "look", lambda *a: (None, "missing"))
    ai.calls = [("deploy", {"job": job["id"], "tag": "v9"})]
    assert say(client)["cards"] == [] and ai.said[0][1] and "레지스트리에 없는 버전" in ai.said[0][0]
    monkeypatch.setattr(registryclient, "look", lambda *a: (None, "denied"))
    [card] = say(client)["cards"]
    assert any(x.startswith("주의: 확인하지 못했어요") for x in card["lines"])
    monkeypatch.setattr(registryclient, "look", lambda *a: (None, "missing"))
    r, before = client.post("/api/ai/act", json=card), count_runs(job)
    assert r.status_code == 400 and "레지스트리에 없는 버전" in r.json()["detail"] and count_runs(job) == before
