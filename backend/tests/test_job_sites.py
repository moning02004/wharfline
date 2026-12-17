"""A job's 도메인 (app/jobsites.py): saved on the job, routed on the servers after a deploy, removed when taken off."""

import shutil
import subprocess

import pytest

from app import jobsites, proxykit
from tests.conftest import DEPLOYER, OWNER, builtin_job

SH = shutil.which("sh")

# add-site.sh / remove-site.sh as the kit keeps sites: sites/<domain> holds TARGET=, conf.d/<domain>.conf the nginx file.
ADD = """#!/bin/sh
case "$1" in fail.example.com) echo "✘ 인증서를 받지 못했어요"; printf 'TARGET=%s\\n' "$2" > "sites/$1"; echo "listen 80;" > "conf.d/$1.conf"; exit 1;; esac
printf 'TARGET=%s\\n' "$2" > "sites/$1"; echo "listen 443 ssl;" > "conf.d/$1.conf"; echo "✔ https://$1 → $2"
"""
REMOVE = """#!/bin/sh
rm -f "sites/$1" "conf.d/$1.conf"; echo "• $1 라우팅을 지웠어요."
"""


@pytest.fixture
def kit(tmp_path, monkeypatch):
    if not SH:
        pytest.skip("needs sh")
    d = tmp_path / "nginx"
    for sub in ("script", "sites", "conf.d"):
        (d / sub).mkdir(parents=True)
    for name, text in (("add-site.sh", ADD), ("remove-site.sh", REMOVE)):
        (d / "script" / name).write_text(text, encoding="utf-8", newline="\n")
        (d / "script" / name).chmod(0o755)
    monkeypatch.setattr(proxykit, "DIR", d.as_posix())

    def run(job: str, sites: list[dict]) -> tuple[int, str]:
        r = subprocess.run([SH, "-s"], input=jobsites.script(job, sites), text=True, encoding="utf-8", capture_output=True)
        return r.returncode, r.stdout + r.stderr

    return d, run


def _site(d, domain: str) -> str:
    return (d / "sites" / domain).read_text(encoding="utf-8")


def test_domains_are_routed_once_and_kept(kit):
    d, run = kit
    rc, said = run("j1", [{"domain": "a.example.com", "target": "app:3000"}])
    assert rc == 0, said
    assert _site(d, "a.example.com") == "TARGET=app:3000\nWHARFLINE_JOB=j1\n"
    rc, said = run("j1", [{"domain": "a.example.com", "target": "app:3000"}])
    assert rc == 0 and "✔ https://a.example.com → app:3000" in said
    assert _site(d, "a.example.com").count("WHARFLINE_JOB") == 1

    rc, said = run("j1", [{"domain": "a.example.com", "target": "web:8080"}])  # a new target
    assert rc == 0 and _site(d, "a.example.com") == "TARGET=web:8080\nWHARFLINE_JOB=j1\n"


def test_a_site_added_by_hand_is_adopted_or_left_alone(kit):
    d, run = kit
    (d / "sites" / "hand.example.com").write_text("TARGET=app:3000\n")
    (d / "conf.d" / "hand.example.com.conf").write_text("listen 443 ssl;")
    (d / "sites" / "other.example.com").write_text("TARGET=svc:80\n")
    rc, said = run("j2", [{"domain": "hand.example.com", "target": "app:3000"}, {"domain": "other.example.com", "target": "app:3000"}])
    assert rc == 1 and "이미 svc:80" in said
    assert _site(d, "hand.example.com") == "TARGET=app:3000\nWHARFLINE_JOB=j2\n"  # same target: now the job's
    assert _site(d, "other.example.com") == "TARGET=svc:80\n"  # untouched


def test_another_jobs_domain_is_never_taken(kit):
    d, run = kit
    run("j3", [{"domain": "mine.example.com", "target": "app:3000"}])
    rc, said = run("j4", [{"domain": "mine.example.com", "target": "evil:80"}])
    assert rc == 1 and "다른 배포 작업" in said
    assert _site(d, "mine.example.com").startswith("TARGET=app:3000\n")
    rc, _ = run("j4", [{"domain": "mine.example.com", "gone": True}])  # nor removed by it
    assert rc == 0 and (d / "sites" / "mine.example.com").exists()


def test_domains_taken_off_the_job_are_removed(kit):
    d, run = kit
    run("j5", [{"domain": "x.example.com", "target": "app:1"}, {"domain": "y.example.com", "target": "app:2"}])
    rc, said = run("j5", jobsites.merge([{"domain": "x.example.com", "target": "app:1"}, {"domain": "y.example.com", "target": "app:2"}],
                                       [{"domain": "x.example.com", "target": "app:1"}]))
    assert rc == 0, said
    assert (d / "sites" / "x.example.com").exists() and not (d / "sites" / "y.example.com").exists()
    rc, _ = run("j5", [{"domain": "x.example.com", "gone": True}])
    assert rc == 0 and not (d / "sites" / "x.example.com").exists()


def test_a_certificate_failure_and_a_missing_proxy_are_reported(kit, monkeypatch, tmp_path):
    d, run = kit
    rc, said = run("j6", [{"domain": "fail.example.com", "target": "app:3000"}])
    assert rc == 1 and "인증서" in said and _site(d, "fail.example.com").endswith("WHARFLINE_JOB=j6\n")
    rc, said = run("j6", [{"domain": "fail.example.com", "target": "app:3000"}])
    assert rc == 1 and "issue-cert.sh fail.example.com" in said  # not asked again on every deploy
    monkeypatch.setattr(proxykit, "DIR", (tmp_path / "none").as_posix())
    assert run("j6", [{"domain": "a.example.com", "target": "app:3000"}])[0] == 3


def test_domain_and_target_checks():
    assert jobsites.clean_domain(" https://Test.Domain.com/path ") == "test.domain.com"
    assert jobsites.clean_target("app:3000") == "app:3000" and jobsites.clean_target("3000") == "3000"
    for bad in ("", "localhost", "a..b.com", "x y.com", "test.domain.com;rm"):
        with pytest.raises(ValueError):
            jobsites.clean_domain(bad)
    for bad in ("", "app", "app:0", "app:70000", "a b:80", "app:3000;id", "-x:80"):
        with pytest.raises(ValueError):
            jobsites.clean_target(bad)


# ---------- saving ----------

def _body(client, name: str, **extra) -> dict:
    inv = client.get("/api/inventory").json()[0]["name"]
    return builtin_job(name, inv, "ghcr.io/acme/site-app:v1", **extra)


def test_a_job_saves_its_domains_and_links_them(client, login):
    r = client.post("/api/jobs", json=_body(client, "sites · save", sites=[{"domain": "Shop.Example.com", "target": "app:3000"}]))
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["sites"] == [{"domain": "shop.example.com", "target": "app:3000"}]
    assert job["links"] == [{"name": "shop.example.com", "url": "https://shop.example.com"}]

    body = _body(client, "sites · save", sites=[{"domain": "new.example.com", "target": "3000"}], links=job["links"], envMode="keep")
    r = client.put(f"/api/jobs/{job['id']}", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["sites"] == [{"domain": "new.example.com", "target": "3000"}]
    from app.db import SessionLocal
    from app import models as m
    with SessionLocal() as db:
        assert db.get(m.Job, job["id"]).sites == [{"domain": "new.example.com", "target": "3000"}, {"domain": "shop.example.com", "gone": True}]
    acts = client.get("/api/activity").json()["items"]
    assert any("도메인" in a["object"] for a in acts[:3] if a["action"] == "배포 작업 수정")

    other = client.post("/api/jobs", json=_body(client, "sites · other", sites=[{"domain": "new.example.com", "target": "web:80"}]))
    assert other.status_code == 400 and "sites · save" in other.json()["detail"]
    for bad in ([{"domain": "nope", "target": "app:1"}], [{"domain": "a.example.com", "target": "app"}],
                [{"domain": "a.example.com", "target": "app:1"}, {"domain": "A.example.com", "target": "app:2"}]):
        assert client.post("/api/jobs", json=_body(client, "sites · bad", sites=bad)).status_code == 400, bad


def test_a_deployer_cannot_change_the_domains(client, login):
    job = client.post("/api/jobs", json=_body(client, "sites · locked", sites=[{"domain": "lock.example.com", "target": "app:1"}],
                                              editors={"groups": [], "members": [DEPLOYER]})).json()
    login(DEPLOYER)
    body = _body(client, "sites · locked", sites=[{"domain": "lock.example.com", "target": "evil:80"}], links=job["links"],
                 editors={"groups": [], "members": [DEPLOYER]}, envMode="keep")
    r = client.put(f"/api/jobs/{job['id']}", json=body)
    login(OWNER)
    assert r.status_code == 200, r.text
    assert r.json()["sites"] == [{"domain": "lock.example.com", "target": "app:1"}]


# ---------- in a run ----------

def _script_run(monkeypatch, steps: list[dict], rcs: dict[str, int]) -> tuple[bool, list[str], list[str]]:
    import asyncio

    from app import executor, runner

    ran: list[str] = []

    class Conn:
        def __init__(self, t):
            pass

        async def run(self, out, command, stdin=None, echo=True, timeout=0):
            body = stdin or command
            ran.append(body)
            return next((rc for key, rc in rcs.items() if key in body), 0)

    async def connected(plan, out):
        return plan.targets

    monkeypatch.setattr(executor, "AgentConn", Conn)
    monkeypatch.setattr(executor, "connect_agents", connected)
    plan = executor.Plan(no=990011, kind="script", job_name="t", steps=executor.script_steps({"script": steps}, False, False),
                         targets=[executor.Target(7011, "web-1", "10.0.0.5", 22, "deploy", "web", None)], run_user="deploy",
                         script=steps, job_id="j9", sites=[{"domain": "run.example.com", "target": "app:3000"}])
    runner.live[plan.no] = {"events": [], "done": False, "cancelled": False}
    try:
        ok = asyncio.run(executor._run_script(plan, executor.Out(plan)))
    finally:
        texts = [e.get("text", "") for e in runner.live.pop(plan.no)["events"]]
    return ok, ran, texts


def test_a_deploy_routes_its_domains_after_the_steps(monkeypatch):
    ok, ran, texts = _script_run(monkeypatch, [{"name": "올리기", "run": "docker compose up -d"}], {})
    assert ok and len(ran) == 2 and "docker compose up -d" in ran[0] and "site run.example.com app:3000" in ran[1]
    assert any("도메인 연결: run.example.com" in t for t in texts) and any("ok: [web-1] 도메인 연결" in t for t in texts)


def test_a_domain_problem_does_not_fail_the_deploy(monkeypatch):
    ok, _, texts = _script_run(monkeypatch, [{"name": "올리기", "run": "true"}], {"site run.example.com": 3})
    assert ok and any("nginx 프록시" in t for t in texts) and any("✔ 배포 성공" in t for t in texts)


def test_a_failed_deploy_routes_nothing(monkeypatch):
    ok, ran, _ = _script_run(monkeypatch, [{"name": "올리기", "run": "exit 1"}], {"exit 1": 1})
    assert not ok and len(ran) == 1
