"""/api/mcp: tokens, both protocol generations, and what an outside agent may do."""

import time

import pytest

from tests.ai_kit import SECRET, ai_settings, count_runs, failed, last_activity, make_job
from tests.conftest import DEPLOYER, OWNER, VIEWER, wait_run
from tests.ops_kit import change

V = "io.modelcontextprotocol/protocolVersion"


@pytest.fixture
def job(client, login):
    from app import models as m
    from app.ai import limit
    from app.db import SessionLocal

    limit._seen.clear()
    ai_settings(mcp=True)
    with SessionLocal() as db:
        db.query(m.ApiToken).delete()
        db.commit()
    yield make_job(client)
    ai_settings()


@pytest.fixture
def token(client, job, login):
    def make(scope="run", email=OWNER, **values):
        login(email, sudo=True)
        r = client.post("/api/ai/tokens", json={"name": "내 노트북", "scope": scope, **values})
        assert r.status_code == 200, r.text
        client.cookies.clear()
        return r.json()
    return make


def rpc(client, tok, method, params=None, headers=None, rid=1):
    body = {"jsonrpc": "2.0", "method": method, **({"id": rid} if rid is not None else {}), **({"params": params} if params is not None else {})}
    return client.post("/api/mcp", json=body, headers={"X-Requested-With": "", **({"Authorization": f"Bearer {tok}"} if tok else {}), **(headers or {})})


def call(client, tok, name, **args):
    r = rpc(client, tok, "tools/call", {"name": name, "arguments": args}).json()["result"]
    text = r["content"][0]["text"]
    return text if r["isError"] else __import__("json").loads(text)


# ---------- tokens ----------

def test_a_token_is_shown_once_and_kept_as_a_hash(client, token, login):
    from app import models as m
    from app.db import SessionLocal

    t = token()
    assert t["token"].startswith("wfl_") and t["hint"] == t["token"][-4:]
    login(OWNER)
    assert t["token"] not in client.get("/api/ai/tokens").text and t["token"] not in str(last_activity(5))
    with SessionLocal() as db:
        assert t["token"] not in str(vars(db.get(m.ApiToken, t["id"])))


def test_making_one_needs_the_password_and_the_role(client, job, login):
    login(OWNER)
    assert client.post("/api/ai/tokens", json={"name": "a"}).json()["detail"] == "sudo_required"
    login(VIEWER, sudo=True)
    assert client.post("/api/ai/tokens", json={"name": "a", "scope": "run"}).status_code == 403
    assert client.post("/api/ai/tokens", json={"name": " "}).status_code == 400
    ai_settings(mcp=False)
    assert client.post("/api/ai/tokens", json={"name": "a"}).status_code == 400


def test_a_token_stops_working(client, token, login):
    t = token()
    ok = lambda: rpc(client, t["token"], "ping").status_code  # noqa: E731
    assert ok() == 200
    ai_settings(mcp=False)
    assert ok() == 403
    ai_settings(mcp=True)
    change("ApiToken", t["id"], expires_at=time.time() - 1)
    assert ok() == 401
    change("ApiToken", t["id"], expires_at=time.time() + 99)
    login(DEPLOYER)
    assert client.delete(f"/api/ai/tokens/{t['id']}").status_code == 404 and client.get("/api/ai/tokens").json() == []
    login(OWNER)
    assert client.delete(f"/api/ai/tokens/{t['id']}").json()["state"] == "revoked"
    r = rpc(client, t["token"], "ping")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")


def revoked() -> list[str]:
    return [obj for _, action, obj, _ in last_activity(6) if action == "API 토큰 폐기"]


@pytest.fixture
def helper(client, job, login):
    """A member of their own with two tokens, and one of the Owner's that must stay."""
    from app import authn
    from app import models as m
    from app.ai import tokens
    from app.db import SessionLocal

    email = "token-helper@acme.kr"
    with SessionLocal() as db:
        db.query(m.Activity).filter_by(action="API 토큰 폐기").delete()
        who = m.Member(email=email, name="토큰 도우미", role="Deployer", last="-", password_hash=authn.hash_password("x" * 12))
        db.add(who)
        db.flush()
        mine = [tokens.create(db, who, f"t{n}", "run", 30)[1] for n in range(2)]
        owner = tokens.create(db, db.get(m.Member, OWNER), "owner", "read", 30)[1]
        db.commit()
    works = lambda t: rpc(client, t, "ping").status_code == 200  # noqa: E731
    assert all(works(t) for t in [*mine, owner])
    login(OWNER, sudo=True)
    yield email, lambda: ([works(t) for t in mine], works(owner))
    with SessionLocal() as db:
        if who := db.get(m.Member, email):
            db.delete(who)
            db.commit()


def test_a_lower_role_ends_the_members_tokens_and_a_higher_one_does_not(client, helper):
    email, works = helper
    assert client.put(f"/api/members/{email}/role", json={"role": "Admin"}).status_code == 200
    assert works() == ([True, True], True)
    assert client.put(f"/api/members/{email}/role", json={"role": "Viewer"}).status_code == 200
    assert works() == ([False, False], True) and revoked() == ["토큰 도우미 · 2개 · 역할이 낮아짐"]
    client.put(f"/api/members/{email}/role", json={"role": "Deployer"})
    assert works() == ([False, False], True)  # they don't come back with the role


def test_a_password_reset_ends_the_members_tokens(client, helper):
    email, works = helper
    assert client.post(f"/api/members/{email}/password", json={}).status_code == 200
    assert works() == ([False, False], True) and revoked() == ["토큰 도우미 · 2개 · 비밀번호 재설정"]
    client.post(f"/api/members/{email}/password", json={})
    assert len(revoked()) == 1  # nothing left to end, nothing to say


def test_deleting_a_member_ends_their_tokens(client, helper):
    email, works = helper
    assert client.delete(f"/api/members/{email}").status_code == 200
    assert works() == ([False, False], True) and revoked() == ["토큰 도우미 · 2개 · 멤버 삭제"]


def test_the_cookie_is_no_way_in_and_the_token_no_way_elsewhere(client, token, login):
    t = token()
    assert client.get("/api/jobs", headers={"Authorization": f"Bearer {t['token']}"}).status_code == 401
    login(OWNER)
    assert rpc(client, None, "tools/list").status_code == 401
    assert rpc(client, t["token"], "ping", headers={"Origin": "https://evil.test"}).status_code == 403


def test_use_is_dated_and_limited(client, token, login, monkeypatch):
    from app.routers import mcp

    t = token()
    rpc(client, t["token"], "ping")
    login(OWNER)
    assert client.get("/api/ai/tokens").json()[0]["lastUsedAt"]
    monkeypatch.setattr(mcp, "PER_MINUTE", 1)
    assert rpc(client, t["token"], "ping").status_code == 429


# ---------- the protocol ----------

def test_the_older_handshake(client, token):
    t = token()["token"]
    r = rpc(client, t, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}}).json()["result"]
    assert r["protocolVersion"] == "2025-06-18" and r["serverInfo"]["name"] == "wharfline"
    assert rpc(client, t, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == "2025-11-25"
    n = rpc(client, t, "notifications/initialized", rid=None)
    assert n.status_code == 202 and n.content == b""
    names = [x["name"] for x in rpc(client, t, "tools/list", headers={"MCP-Protocol-Version": "2025-06-18"}).json()["result"]["tools"]]
    assert "get_run_log" in names and "deploy" in names
    assert rpc(client, t, "resources/list").json()["error"]["code"] == -32601
    assert client.get("/api/mcp").status_code == client.delete("/api/mcp").status_code == 405


def test_the_newer_one_without_a_handshake(client, token):
    t = token()["token"]
    meta = {"_meta": {V: "2026-07-28"}}
    head = lambda m, **kw: {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": m, **kw}  # noqa: E731
    r = rpc(client, t, "server/discover", meta, head("server/discover")).json()["result"]
    assert r["resultType"] == "complete" and "2026-07-28" in r["supportedVersions"]
    r = rpc(client, t, "tools/call", {"name": "list_jobs", "arguments": {}, **meta}, head("tools/call", **{"Mcp-Name": "=?base64?bGlzdF9qb2Jz?="})).json()["result"]
    assert r["resultType"] == "complete" and r["isError"] is False
    wrong = rpc(client, t, "tools/call", {"name": "list_jobs", **meta}, head("tools/call", **{"Mcp-Name": "deploy"}))
    assert wrong.status_code == 400 and wrong.json()["error"]["code"] == -32020
    assert rpc(client, t, "tools/list", meta).json()["error"]["code"] == -32020
    old = rpc(client, t, "tools/list", {"_meta": {V: "2030-01-01"}}, {"MCP-Protocol-Version": "2030-01-01", "Mcp-Method": "tools/list"})
    assert old.status_code == 400 and old.json()["error"]["code"] == -32022 and "2026-07-28" in old.json()["error"]["data"]["supported"]
    assert rpc(client, t, "initialize", meta, head("initialize")).status_code == 404


def test_broken_requests(client, token):
    t = {"Authorization": f"Bearer {token()['token']}"}
    assert client.post("/api/mcp", content=b"{", headers=t).json()["error"]["code"] == -32700
    assert client.post("/api/mcp", json=[1], headers=t).json()["error"]["code"] == -32600
    assert client.post("/api/mcp", content=b" " * 300_000, headers=t).status_code == 413
    assert rpc(client, t["Authorization"][7:], "tools/call", {"name": "nope"}).json()["error"]["code"] == -32602


# ---------- what it may do ----------

def test_logs_are_readable_without_the_secrets(client, token, job):
    no = failed(job, f"using {SECRET}", "API_TOKEN=abc123", "port is already allocated")
    t = token("read")["token"]
    log = call(client, t, "get_run_log", run_no=no)["log"]
    assert SECRET not in log and "abc123" not in log and "port is already allocated" in log
    said = call(client, t, "explain_run", run_no=no)
    assert "포트" in said["why"] and said["run_no"] == no
    assert any(j["name"] == job["name"] and j["previous"] == "v1.0.0" for j in call(client, t, "list_jobs")["jobs"])
    assert [r["run_no"] for r in call(client, t, "list_runs", job="ai · kit", status="bad")["runs"]] == [no]
    assert call(client, t, "list_servers")["servers"] and "events" in call(client, t, "list_open_events")
    assert last_activity(1)[0][0] == "AI(내 노트북)"


def test_a_read_token_changes_nothing(client, token, job):
    failed(job, "x")
    t, before = token("read")["token"], count_runs(job)
    names = {x["name"] for x in rpc(client, t, "tools/list").json()["result"]["tools"]}
    assert not {"deploy", "rollback", "retry", "pause_auto_ops"} & names
    for name in ("deploy", "rollback"):
        assert "읽기 전용" in call(client, t, name, job=job["id"])
    assert count_runs(job) == before and last_activity(1)[0][3] == "bad"


def test_a_run_token_deploys_as_its_member(client, token, job, login):
    failed(job, "x")
    t = token("run")["token"]
    r = call(client, t, "rollback", job="ai · kit")
    login(OWNER)
    run = wait_run(client, r["run_no"])
    assert run["by"] == "AI(내 노트북)" and run["tag"] == "v1.0.0" and run["requestedBy"] == OWNER


def test_a_protected_job_always_waits_for_a_person(client, token, job, login):
    change("Job", job["id"], protected=True)
    no = failed(job, "x")
    t = token("run")["token"]  # the Owner's own token
    r = call(client, t, "retry", run_no=no)
    assert r["status"] == "approval"
    assert "승인을 기다리고" in call(client, t, "deploy", job=job["id"])  # no pile of requests
    login(OWNER)
    client.post(f"/api/runs/{r['run_no']}/reject")


def test_a_token_loses_what_its_member_loses(client, token, job):
    failed(job, "x")
    change("Job", job["id"], editors={"members": [DEPLOYER], "groups": []})
    t = token("run", DEPLOYER)["token"]
    assert "권한" in call(client, t, "pause_auto_ops")
    change("Member", DEPLOYER, role="Viewer")
    try:
        assert "권한" in call(client, t, "rollback", job=job["id"])
        change("Job", job["id"], editors={})
        assert "찾지 못했어요" in call(client, t, "deploy", job=job["id"])
    finally:
        change("Member", DEPLOYER, role="Deployer")


def test_unknown_state_and_older_failures_are_not_retried(client, token, job):
    no = failed(job, "x", kind="unknown")
    t = token("run")["token"]
    assert "확인" in call(client, t, "retry", run_no=no)
    failed(job, "y")
    assert "그 뒤에 새 배포" in call(client, t, "retry", run_no=no)
    assert "값을 확인" in call(client, t, "retry", run_no="abc")
    assert "값을 확인" in call(client, t, "list_jobs", extra=1)


def test_pausing_auto_ops(client, token, job, login):
    t = token("run")["token"]
    assert "멈췄어요" in call(client, t, "pause_auto_ops")["message"]
    from app import store as s
    from app.db import SessionLocal

    with SessionLocal() as db:
        assert s.get_setting(db, "ops")["paused"]["by"] == "AI(내 노트북)"
        s.set_setting(db, "ops", paused=None)
        db.commit()
