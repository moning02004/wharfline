"""The Operator role: deploys and changes .env sets without seeing the saved values (docs/security-hardening.md, B)."""

import pytest

from tests.conftest import DEPLOYER, OWNER, builtin_job, wait_run

OPERATOR = "operator@acme.kr"
NO_PERM = "이 작업을 할 권한이 없어요."
TEXT = "# db\nDB_URL=postgres://u:old-secret@db/app  # primary\n\nTOKEN='old token'\nPLAIN=1\n"


@pytest.fixture
def operator(client):
    """An Operator who belongs to no group (the seed has none)."""
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        if not db.get(m.Member, OPERATOR):
            db.add(m.Member(email=OPERATOR, name="배포 담당", role="Operator", tfa=False, last="방금"))
            db.commit()
    return OPERATOR


def _forbidden(r) -> bool:
    return r.status_code == 403 and r.json()["detail"] == NO_PERM


def _env(client, name: str) -> dict:
    return next(e for e in client.get("/api/envs").json() if e["name"] == name)


def _job(client, name: str, editors: list[str], env: str | None = None, **extra) -> dict:
    """Made by the signed-in member, given to `editors`; with the saved set `env` when named."""
    if env:
        extra |= {"envMode": "existing", "envName": env}
    r = client.post("/api/jobs", json=builtin_job(name, "staging", "nginx:1.27", editors={"groups": [], "members": editors}, **extra))
    assert r.status_code == 200, r.text
    return r.json()


def _new_env(client, name: str, text: str = TEXT) -> dict:
    r = client.post("/api/envs", json={"name": name, "text": text})
    assert r.status_code == 200, r.text
    return r.json()


def _run(client, job: dict):
    return client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "latest", "groups": []})


def _edit_body(job: dict, **changes) -> dict:
    return {"name": job["name"], "playbook": {"source": "builtin"}, "inventory": job["inventory"], "targets": job["targets"],
            "image": f"{job['image']}:{job['defaultTag']}", "envMode": "keep", "envVars": [], "hook": job["hook"], "protected": job["protected"],
            "lock": job["lock"], "rollback": job["rollback"], "editors": job["editors"]} | changes


# ---------- the role itself ----------

def test_only_an_owner_gives_the_role_and_nobody_gets_it_on_their_own(client, login, operator):
    members = {x["email"]: x["role"] for x in client.get("/api/members").json()}
    assert [e for e, r in members.items() if r == "Operator"] == [OPERATOR]  # the seeded members kept their roles
    url = f"/api/members/{DEPLOYER}/role"
    login(OPERATOR, sudo=True)
    assert client.put(url, json={"role": "Operator"}).status_code == 403
    assert client.put(f"/api/members/{OPERATOR}/role", json={"role": "Admin"}).status_code == 403
    login(OWNER)
    assert client.put(url, json={"role": "Operator"}).json()["role"] == "Operator"
    assert client.put(url, json={"role": "Deployer"}).json()["role"] == "Deployer"


def test_the_permission_table():
    from app import store as s

    allowed = {role: {a for a, roles in s.PERMS.items() if role in roles} for role in s.ROLES}
    assert allowed["Operator"] == allowed["Deployer"] | {"env_write"}
    assert allowed["Operator"] < allowed["Admin"] < allowed["Owner"]
    assert allowed["Deployer"] == {"run", "job_create", "job_edit"} and allowed["Viewer"] == set()


# ---------- deploying ----------

def test_operator_deploys_and_asks_for_approval_on_protected_jobs(client, login, operator):
    opened, prod = _job(client, "op · open", [OPERATOR]), _job(client, "op · prod", [OPERATOR], protected=True)
    hidden = _job(client, "op · hidden", [])
    login(OPERATOR)
    r = _run(client, opened)
    assert r.status_code == 200, r.text
    assert wait_run(client, r.json()["no"])["status"] == "ok"

    r = _run(client, prod)
    assert r.json()["status"] == "approval"
    assert _forbidden(client.post(f"/api/runs/{r.json()['no']}/approve"))
    assert _forbidden(client.post(f"/api/runs/{r.json()['no']}/reject"))
    assert _run(client, hidden).status_code == 404

    # Neither 운영 보호 nor 자동 배포 can be changed by editing the job.
    after = client.put(f"/api/jobs/{prod['id']}", json=_edit_body(prod, protected=False, hook=True)).json()
    assert after["protected"] is True and after["hook"] is False
    assert client.put(f"/api/jobs/{prod['id']}/hook", json={"on": True}).status_code == 403


def test_operator_manages_no_resources_or_members(client, login, operator):
    inv = client.get("/api/inventory").json()[0]
    login(OPERATOR, sudo=True)
    assert _forbidden(client.post("/api/inventory", json={"name": "op-inv", "key": "prod-deploy"}))
    assert _forbidden(client.post(f"/api/inventory/{inv['id']}/ping"))
    assert _forbidden(client.post("/api/keys", json={"mode": "gen", "name": "op-key"}))
    assert _forbidden(client.post("/api/registries", json={"host": "ghcr.io"}))
    assert _forbidden(client.post("/api/images", json={"image": "nginx:1.29"}))
    assert _forbidden(client.post("/api/integrations/git/secret"))
    assert client.post("/api/members/import", json={"text": "g, a@b.com, A"}).status_code == 403
    assert client.delete(f"/api/members/{DEPLOYER}").status_code == 403
    assert _forbidden(client.put("/api/security/brand", json={"name": "x"}))
    assert _forbidden(client.get("/api/ops/rules")) and _forbidden(client.post("/api/ops/pause", json={}))


# ---------- environment variables ----------

def test_operator_changes_variables_without_seeing_any(client, login, operator):
    env = _new_env(client, "op.shared")
    _job(client, "op · env", [OPERATOR], env="op.shared")
    url = f"/api/envs/{env['id']}"
    body = {"set": [["TOKEN", "new # one"], ["ADDED", "x y"]], "remove": ["PLAIN"]}

    login(OPERATOR)
    assert _env(client, "op.shared")["canEdit"] is True
    assert client.patch(url, json=body).json()["detail"] == "sudo_required"

    login(OPERATOR, sudo=True)
    assert _forbidden(client.get(f"{url}/values"))
    assert _forbidden(client.get(f"{url}/values?purpose=edit"))
    assert _forbidden(client.get(f"{url}/values?ver=1"))
    assert _forbidden(client.post(f"{url}/copied"))
    assert _forbidden(client.put(url, json={"text": "A=1\n"}))  # replacing the whole set takes someone who sees it
    r = client.patch(url, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["ver"] == 2 and "secret" not in r.text and "new # one" not in r.text
    assert "secret" not in client.get(f"{url}/history").text

    login(OWNER, sudo=True)
    now = client.get(f"{url}/values").json()
    assert now["text"] == "# db\nDB_URL=postgres://u:old-secret@db/app  # primary\n\nTOKEN=\"new # one\"\nADDED=x y\n"
    assert now["vars"] == [["DB_URL", "postgres://u:old-secret@db/app"], ["TOKEN", "new # one"], ["ADDED", "x y"]]
    act = next(a for a in client.get("/api/activity").json()["items"] if a["action"] == "환경 변수 수정")
    assert act["object"] == "op.shared v2 · 추가 ADDED / 수정 TOKEN / 삭제 PLAIN"

    # They can take their own change back, still without seeing values.
    login(OPERATOR, sudo=True)
    assert client.post(f"{url}/restore", json={"ver": 1}).json()["ver"] == 3
    login(OWNER, sudo=True)
    assert client.get(f"{url}/values").json()["text"] == TEXT


def test_answers_do_not_tell_whether_a_guess_was_right(client, login, operator):
    env = _new_env(client, "op.guess", "PIN=1234\n")
    login(OPERATOR, sudo=True)
    wrong = client.patch(f"/api/envs/{env['id']}", json={"set": [["PIN", "1234"]]})
    assert wrong.status_code == 200 and wrong.json()["ver"] == 2


def test_a_set_that_a_hidden_job_uses_stays_closed(client, login, operator):
    env = _new_env(client, "op.mixed")
    _job(client, "op · mixed mine", [OPERATOR], env="op.mixed")
    _job(client, "op · mixed hidden", [], env="op.mixed")
    login(OPERATOR, sudo=True)
    assert _env(client, "op.mixed")["canEdit"] is False
    for r in (client.patch(f"/api/envs/{env['id']}", json={"set": [["PLAIN", "2"]]}), client.post(f"/api/envs/{env['id']}/restore", json={"ver": 1})):
        assert r.status_code == 403 and "볼 수 없는 작업" in r.json()["detail"]
    login(OWNER)
    assert _env(client, "op.mixed")["canEdit"] is True
    shown = client.get("/api/envs", headers={"X-View-As": OPERATOR}).json()
    assert next(e for e in shown if e["name"] == "op.mixed")["canEdit"] is False  # the preview shows what they would see


def test_operator_adds_sets_but_cannot_paste_over_one_in_the_job_form(client, login, operator):
    login(OPERATOR, sudo=True)
    _new_env(client, "op.own", "A=1\n")
    r = client.post("/api/jobs", json=builtin_job("op · pasted", "staging", "nginx:1.27", envMode="paste", envText="A=1\n"))
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["env"] == "op.pasted" and job["protected"] is True
    assert _forbidden(client.put(f"/api/jobs/{job['id']}", json=_edit_body(job, envMode="paste", envText="A=2\n")))


def test_deployer_still_cannot_change_variables(client, login):
    env = _new_env(client, "op.deployer")
    login(DEPLOYER, sudo=True)
    assert _env(client, "op.deployer")["canEdit"] is False
    assert _forbidden(client.patch(f"/api/envs/{env['id']}", json={"set": [["PLAIN", "2"]]}))
    assert _forbidden(client.post(f"/api/envs/{env['id']}/restore", json={"ver": 1}))
    assert _forbidden(client.post("/api/envs", json={"name": "op.no", "text": "A=1\n"}))


@pytest.mark.parametrize("body, part", [
    ({}, "하나 이상"),
    ({"set": [["1BAD", "x"]]}, "변수 이름"),
    ({"remove": ["NOPE"]}, "이 세트에 없어요"),
    ({"set": [["PLAIN", "x"]], "remove": ["PLAIN"]}, "바꾸면서"),
    ({"remove": ["DB_URL", "TOKEN", "PLAIN"]}, "하나는 남아"),
    ({"set": [["PLAIN", "a\nEVIL=1"]]}, "한 줄로"),
])
def test_bad_changes_are_refused_and_nothing_is_saved(client, login, body, part):
    env = next((e for e in client.get("/api/envs").json() if e["name"] == "op.bad"), None) or _new_env(client, "op.bad")
    login(OWNER, sudo=True)
    r = client.patch(f"/api/envs/{env['id']}", json=body)
    assert r.status_code == 400 and part in r.json()["detail"]
    assert _env(client, "op.bad")["ver"] == 1


@pytest.mark.parametrize("value", ["", "plain", "a b", "a # b", "#x", " lead", 'say "hi"', "it's", '"q"', "'q'", "a=b", "C:\\dir\\", "$X"])
def test_a_written_line_reads_back_the_same(value):
    from app import store as s

    for comment in ("", "# note"):
        line = s.env_write_line("K", value, comment)
        assert s.env_line(line) == ("K", value) and s.env_comment(line) == comment


# ---------- putting a saved set on a job ----------

ATTACH = "작업에 넣을 권한이 없어요"


def _attach(client, name: str, env: str, mode: str = "existing"):
    return client.post("/api/jobs", json=builtin_job(name, "staging", "nginx:1.27", envMode=mode, envName=env))


@pytest.mark.parametrize("who", ["deployer", "operator"])
def test_a_set_of_hidden_jobs_cannot_be_put_on_or_copied_to_ones_own_job(client, login, operator, who):
    me = OPERATOR if who == "operator" else DEPLOYER
    _new_env(client, f"at.{who}.hidden")
    _job(client, f"at · {who} hidden", [], env=f"at.{who}.hidden")
    mine = _job(client, f"at · {who} mine", [me])
    login(me, sudo=True)
    for r in (_attach(client, f"at · {who} new", f"at.{who}.hidden"), _attach(client, f"at · {who} new", f"at.{who}.hidden", "copy"),
              client.put(f"/api/jobs/{mine['id']}", json=_edit_body(mine, envMode="existing", envName=f"at.{who}.hidden"))):
        assert r.status_code == 403 and ATTACH in r.json()["detail"]
    assert _env(client, f"at.{who}.hidden")["canAttach"] is False
    jobs = {j["name"]: j for j in client.get("/api/jobs").json()}
    assert f"at · {who} new" not in jobs and jobs[mine["name"]]["env"] == ""

    login(OWNER)  # as before for those who may see values
    assert client.put(f"/api/jobs/{mine['id']}", json=_edit_body(mine, envMode="existing", envName=f"at.{who}.hidden")).status_code == 200


def test_a_set_already_on_the_job_stays_even_when_a_hidden_job_shares_it(client, login, operator):
    _new_env(client, "at.shared")
    _job(client, "at · shared hidden", [], env="at.shared")
    job = _job(client, "at · shared mine", [DEPLOYER], env="at.shared")
    login(DEPLOYER)
    for change in ({"envMode": "keep"}, {"envMode": "existing", "envName": "at.shared"}):
        r = client.put(f"/api/jobs/{job['id']}", json=_edit_body(job, **change))
        assert r.status_code == 200 and r.json()["env"] == "at.shared", r.text
    assert wait_run(client, _run(client, job).json()["no"])["status"] == "ok"
    assert _attach(client, "at · shared copy", "at.shared", "copy").status_code == 200  # 복제 of a job they see still works
    assert _attach(client, "at · shared again", "at.shared").status_code == 403


def test_sets_of_visible_jobs_can_be_put_on_another_and_unused_ones_follow_the_right_to_change(client, login, operator):
    _new_env(client, "at.visible")
    _job(client, "at · visible", [DEPLOYER], env="at.visible")
    _new_env(client, "at.unused")
    login(DEPLOYER)
    assert _attach(client, "at · second", "at.visible").status_code == 200
    assert _attach(client, "at · unused dep", "at.unused").status_code == 403
    login(OPERATOR)
    assert _attach(client, "at · unused op", "at.unused").status_code == 200


def test_the_newer_screens_treat_an_operator_as_a_deployer(client, login, operator, monkeypatch):
    """배포 전 확인, 서비스 and going on to production, 배포 후 확인, and an AI acting for them."""
    from app.ai import provider
    from tests.test_flow_ai import Fake

    ref, got = "ghcr.io/acme/op-new", {}
    login(OWNER, sudo=True)
    v = {"kind": "http", "url": "http://127.0.0.1:8080/health", "status": 200, "timeout": 30}
    both = {"groups": [], "members": [DEPLOYER, operator]}
    stg = client.post("/api/jobs", json=builtin_job("op-new · staging", "staging", ref, editors=both)).json()
    prod = client.post("/api/jobs", json=builtin_job("op-new · production", "production", ref, editors=both, protected=True)).json()
    for who in (DEPLOYER, operator):
        login(who)
        up = client.post(f"/api/jobs/{stg['id']}/runs", json={"tag": f"v1.{len(got)}.0"})
        assert up.status_code == 200 and wait_run(client, up.json()["no"])["status"] == "ok", up.text
        look = client.post(f"/api/jobs/{prod['id']}/preflight", json={"tag": f"v1.{len(got)}.0"})
        p = next(x for x in client.get("/api/services").json() if x["name"] == "op-new")["promotions"][0]
        asked = client.post(f"/api/jobs/{prod['id']}/runs", json={"tag": p["tag"], "extraTags": p["extraTags"]}).json()
        assert _forbidden(client.post(f"/api/runs/{asked['no']}/approve"))
        fake = Fake([("deploy", {"job": stg["id"], "tag": "v1.0.0"}), ("pause_auto_ops", {})])
        monkeypatch.setattr(provider, "current", lambda db, fake=fake: fake)
        cards = client.post("/api/ai/chat", json={"messages": [{"role": "user", "text": "배포"}]}).json()["cards"]
        mine = client.post("/api/jobs", json=builtin_job(f"op-check-{len(got)}", "staging", "nginx:1.27", verify=v))
        login(OWNER)
        client.post(f"/api/runs/{asked['no']}/reject")
        got[who] = (look.status_code, look.json()["changes"]["approval"], p["ok"], asked["status"], [c["tool"] for c in cards], mine.status_code, mine.json().get("verify"))
    assert got[DEPLOYER] == got[operator]
    assert got[operator][2:] == (True, "approval", ["deploy"], 200, v)
