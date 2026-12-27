"""자동 대응, stage 3: what agents report about their servers, what is noticed in it, and agents too old to report it."""

import time

import pytest
from sqlalchemy import select

from tests.conftest import OWNER, builtin_job
from tests.ops_kit import add_run, change, member, rows, tick, titles, wipe
from tests.test_flow_agent import FakeAgent, _pending, agent_mod  # noqa: F401 - the fixture

GB = 2**30


def box(name="shop", **kw) -> dict:
    return {"name": name, "image": "shop:1", "digests": [], "state": "running", "project": "", "dir": "", "started": "", "id": f"{name}-1", "service": "",
            "restarts": 0, "health": "", "exitCode": 0, "oom": False, "policy": "unless-stopped", **kw}


def full(**kw) -> dict:
    return {"version": "new", "caps": ["health"], "containers": [], "stopped": [], "cut": 0, "disk": [{"path": "/", "total": 100 * GB, "free": 50 * GB}],
            "mem": {"total": 8 * GB, "free": 4 * GB}, "certs": [], "hostKeys": {"ssh-ed25519": "SHA256:a"}, **kw}


class Server:
    """An enrolled agent whose reports come a minute apart."""

    def __init__(self, client, name: str):
        self.client, self.agent, self.now = client, FakeAgent(), time.time()
        _, token = _pending(client, name)
        assert self.agent.enroll(client, token).status_code == 200
        from app import models as m
        from app.db import SessionLocal

        with SessionLocal() as db:
            self.id = db.scalar(select(m.Host.id).where(m.Host.agent_id == self.agent.id))

    def poll(self, info: dict) -> None:
        r = self.agent.post(self.client, "/api/agent/poll", {"info": info, "wait": 0.05})
        assert r.status_code == 200, r.text

    def info(self) -> dict:
        from app import models as m
        from app.db import SessionLocal

        with SessionLocal() as db:
            return db.get(m.Host, self.id).agent_info

    def report(self, after: float = 60, **kw) -> None:
        """One full report `after` seconds later, and a look at it. The clock is moved by hand, not the server's."""
        from app import models as m
        from app.db import SessionLocal
        from app.ops import report as r

        self.now += after
        with SessionLocal() as db:
            h = db.get(m.Host, self.id)
            h.agent_info, h.agent_seen = r.merge(h.agent_info or {}, r.clean(full(**kw)), self.now), self.now
            db.commit()
        tick(self.now)

    def open(self, kind: str) -> list:
        return [e for e in rows("OpsEvent", kind=kind, host_id=self.id) if e.state == "open"]


@pytest.fixture
def ops(client, login, notify_sent):
    wipe()
    login(OWNER, sudo=True)
    del notify_sent[:]
    yield notify_sent
    wipe()
    from app import models as m
    from app import notify
    from app import store as s
    from app.db import SessionLocal

    with SessionLocal() as db:
        for h in db.scalars(select(m.Host).where(m.Host.name.like("hl-%"))):
            db.delete(h)
        s.set_setting(db, notify.SETTING, ntfy={"on": False, "server": "https://ntfy.sh", "topic": ""})
        db.commit()


@pytest.fixture
def server(client, ops):
    return Server(client, "hl-1")


@pytest.fixture
def job(client, ops):
    name = "ops · health"
    found = next((j for j in client.get("/api/jobs").json() if j["name"] == name), None)
    if not found:
        r = client.post("/api/jobs", json=builtin_job(name, "staging", "nginx:1.27"))
        assert r.status_code == 200, r.text
        found = r.json()
    return found


# ---------- reports ----------

def test_an_old_agent_keeps_working_and_its_server_is_unknown_not_fine(client, ops, server):
    old = {"version": "old", "hostname": "srv", "ip": "10.1.2.3", "policy": {"users": ["deploy"], "paths": ["/srv"]},
           "containers": [{"name": "a", "image": "a:1", "digests": ["a@sha256:1"], "state": "running", "project": "", "dir": "", "started": ""}]}
    server.poll(old)
    host = next(h for i in client.get("/api/inventory").json() for h in i["hosts"] if h["name"] == "hl-1")
    assert host["agent"]["health"] == {"known": False} and host["agent"]["containers"][0]["digests"] == ["a@sha256:1"]
    tick()
    assert not rows("OpsEvent", host_id=server.id)

    server.poll({**old, **full(containers=[box()])})
    assert server.info()["caps"] == ["health"] and server.info()["trend"]["services"]["shop"]["up"] == 1
    server.poll({k: v for k, v in old.items() if k != "containers"})  # the short poll in between
    assert server.info()["caps"] == ["health"] and server.info()["disk"]
    server.poll(old)  # put back to an older version: what the newer one said is not true any more
    assert not {"caps", "disk", "mem", "trend", "healthAt"} & server.info().keys()


def test_a_report_that_is_too_long_loses_containers_not_everything(client, ops, server):
    server.poll(full(containers=[box(f"c{i:03}" + "x" * 80, image="i" * 250, dir="/" + "d" * 250) for i in range(150)], version="long"))
    info = server.info()
    assert info["version"] == "long" and info["disk"] and 0 < len(info["containers"]) < 150
    assert info["cut"] == 150 - len(info["containers"])


def test_nonsense_from_an_agent_is_dropped(client, ops, server):
    server.poll({"version": "x", "caps": ["health", 3], "containers": [None, 3, {"name": 5}, box("ok\x00", restarts=-4, exitCode="no")], "stopped": "x", "disk": [{"path": "/", "total": 0}, 7],
                 "mem": [], "certs": {"a": 1}, "hostKeys": {"ssh-rsa": 4}, "trend": {"containers": 1}, "hostKeysOk": {"a": "b"}, "healthAt": 9e18})
    info = server.info()
    assert [c["name"] for c in info["containers"]] == ["ok"] and info["containers"][0]["restarts"] == 0
    assert info["disk"] == [] and info["mem"] == {} and info["certs"] == [] and "hostKeysOk" not in info
    tick()


# ---------- containers ----------

def test_unhealthy_twice_is_told_and_healthy_again_too(ops, server):
    server.report(containers=[box(health="unhealthy")])
    assert not server.open("container.unhealthy")
    server.report(containers=[box(health="unhealthy")])
    assert len(server.open("container.unhealthy")) == 1
    server.report(containers=[box(health="starting")])
    assert len(server.open("container.unhealthy")) == 1
    server.report(containers=[box(health="healthy")])
    assert not server.open("container.unhealthy")
    assert titles(ops) == ["🚨 shop 헬스체크가 계속 실패해요", "✅ shop 헬스체크가 다시 통과해요"]


def test_three_restarts_in_ten_minutes(ops, server):
    server.report(containers=[box(restarts=40)])  # what it had before says nothing
    server.report(containers=[box(restarts=42, exitCode=1)])
    assert not server.open("container.restarting")
    server.report(containers=[box(restarts=43)])
    e, = server.open("container.restarting")
    assert "10분 동안 3번" in e.detail["text"] and "종료 코드 1" in e.detail["text"]
    for _ in range(11):
        server.report(containers=[box(restarts=43)])
    assert not server.open("container.restarting")

    server.report(containers=[box(restarts=0, id="another")])  # a new container starts from nothing
    server.report(containers=[box(restarts=2, id="another")])
    assert not server.open("container.restarting")


def test_a_stopped_container_is_told_but_a_finished_task_is_not(ops, server):
    up, task = box(project="shop", service="web", name="shop-web-1"), box("shop-migrate-1", project="shop", service="migrate", policy="no")
    server.report(containers=[up, task])
    off = {**up, "state": "exited", "exitCode": 137, "oom": True}
    for _ in range(3):
        server.report(stopped=[off, {**task, "state": "exited"}])
    e, = server.open("container.down")
    assert "shop-web-1" in e.title and "메모리" in e.detail["text"]
    server.report(containers=[{**up, "name": "shop-web-2", "id": "n"}])  # another container of the same service
    assert not server.open("container.down")
    assert titles(ops) == ["🚨 shop-web-1 컨테이너가 꺼졌어요", "✅ shop-web-1 컨테이너가 다시 떴어요"]


def test_what_was_off_before_is_left_alone(ops, server):
    for _ in range(3):
        server.report(stopped=[box("old", state="exited", exitCode=1)])
    assert not server.open("container.down")


def test_a_removed_container_matters_only_for_a_job_and_not_after_its_deploy(ops, server, job):
    name = job["name"].replace(" · ", "-")
    assert name == "ops-health"
    mine, other = box(name), box("by-hand")
    server.report(containers=[mine, other])
    server.report(containers=[mine, other])
    server.report()
    assert not server.open("container.down")
    server.report()
    e, = server.open("container.down")  # by-hand isn't anybody's deploy
    assert e.job_id == job["id"] and "없어졌어요" in e.detail["text"]

    add_run(job, "ok", started_at=server.now, finished_at=server.now + 5)
    before = len(titles(ops))
    server.report(after=400)
    assert not server.open("container.down") and len(titles(ops)) == before  # over, but nothing came back


def test_a_shortened_list_is_no_proof_that_something_is_gone(ops, server, job):
    for _ in range(2):
        server.report(containers=[box("ops-health")])
    for _ in range(3):
        server.report(cut=5)
    assert not server.open("container.down")


def test_containers_of_a_job_being_deployed_wait_until_it_settled(ops, server, job):
    server.report(containers=[box("ops-health")])
    no = add_run(job, "run", started_at=server.now)
    for _ in range(4):
        server.report(containers=[box("ops-health", health="unhealthy")])
    assert not server.open("container.unhealthy")
    change("Run", no, status="ok", finished_at=server.now)
    server.report(containers=[box("ops-health", health="unhealthy")])
    assert not server.open("container.unhealthy")
    server.report(after=300, containers=[box("ops-health", health="unhealthy")])
    assert len(server.open("container.unhealthy")) == 1


# ---------- the server ----------

def disk(pct: int) -> list[dict]:
    return [{"path": "/", "total": 100 * GB, "free": (100 - pct) * GB}]


def test_disk_warns_at_85_gets_serious_at_95_and_is_over_below_80(ops, server):
    server.report(disk=disk(84))
    assert not server.open("host.disk")
    server.report(disk=disk(86))
    server.report(disk=disk(82))
    server.report(disk=disk(86))  # around the line: still the same problem
    e, = server.open("host.disk")
    assert e.severity == "warn"
    server.report(disk=disk(96))
    assert server.open("host.disk")[0].severity == "bad"
    server.report(disk=disk(70))
    assert not server.open("host.disk")
    assert [t.split(" ", 1)[1] for t in titles(ops)] == ["hl-1 디스크가 부족해요", "hl-1 디스크가 부족해요", "hl-1 디스크에 여유가 생겼어요"]

    server.report(disk=disk(90))  # back within six hours: listed, told later
    assert server.open("host.disk") and len(titles(ops)) == 3
    for _ in range(3):
        server.report(after=7200, disk=disk(90))
    assert len(titles(ops)) == 4


def test_memory_has_to_stay_low_for_five_minutes(ops, server):
    low, soso = {"total": 8 * GB, "free": GB // 2}, {"total": 8 * GB, "free": GB}
    for _ in range(4):
        server.report(mem=low)
    server.report(mem=soso)  # 12.5%: starts over
    for _ in range(5):
        server.report(mem=low)
    assert not server.open("host.memory")
    server.report(mem=low)
    assert server.open("host.memory")
    server.report(mem=soso)
    assert server.open("host.memory")
    server.report()
    assert not server.open("host.memory")
    assert len(titles(ops)) == 2


def test_a_certificate_past_a_quarter_of_its_life(ops, server):
    day = 86400

    def cert(domain: str, life: int, left: float) -> dict:
        return {"domain": domain, "from": int(server.now + (left - life) * day), "until": int(server.now + left * day)}

    server.report(certs=[cert("a.kr", 90, 29), cert("b.kr", 90, 20), cert("c.kr", 90, 5), cert("short.kr", 6, 3), cert("over.kr", 6, -1)])
    assert {e.title.split()[0]: e.severity for e in server.open("cert.expiring")} == {"b.kr": "warn", "c.kr": "bad", "over.kr": "bad"}
    n = len(titles(ops))
    server.report(certs=[cert("b.kr", 90, 89)])  # one renewed; the other sites were removed
    assert not server.open("cert.expiring")
    assert titles(ops)[n:] == ["✅ b.kr 인증서가 갱신됐어요"]


def test_new_host_keys_stay_a_problem_until_someone_accepts_them(client, login, ops, server):
    server.report()
    server.report(hostKeys={"ssh-ed25519": "SHA256:a", "ssh-rsa": "SHA256:r"})  # a type it didn't have
    assert not server.open("host.key_changed")
    for _ in range(3):
        server.report(hostKeys={"ssh-ed25519": "SHA256:b", "ssh-rsa": "SHA256:r"})
    assert len(server.open("host.key_changed")) == 1

    inv = next(i for i in client.get("/api/inventory").json() if any(h["name"] == "hl-1" for h in i["hosts"]))
    ix = [h["name"] for h in inv["hosts"]].index("hl-1")
    assert inv["hosts"][ix]["agent"]["health"]["keysChanged"] is True and inv["hosts"][ix]["hostKey"] == "ok"  # deploys go on
    member("hl-admin@acme.kr", "Viewer")
    login("hl-admin@acme.kr")
    assert client.post(f"/api/inventory/{inv['id']}/hosts/{ix}/accept-key").status_code == 403
    login(OWNER, sudo=True)
    r = client.post(f"/api/inventory/{inv['id']}/hosts/{ix}/accept-key")
    assert r.status_code == 200 and r.json()["agent"]["health"]["keysChanged"] is False
    server.report(hostKeys={"ssh-ed25519": "SHA256:b", "ssh-rsa": "SHA256:r"})
    assert not server.open("host.key_changed") and len(titles(ops)) == 1


def test_no_news_is_neither_good_nor_bad(ops, server):
    server.report(disk=disk(90), containers=[box(health="unhealthy")])
    server.report(disk=disk(90), containers=[box(health="unhealthy")])
    change("Host", server.id, agent_seen=server.now + 1000)
    tick(server.now + 1000)  # polls, but no full report for long
    assert server.open("host.disk") and server.open("container.unhealthy")
    from app import models as m
    from app.db import SessionLocal
    from app.ops import report

    server.now += 1000
    with SessionLocal() as db:  # Docker doesn't answer: the report comes without containers
        h = db.get(m.Host, server.id)
        info = full(disk=disk(50))
        del info["containers"], info["stopped"], info["cut"]
        h.agent_info, h.agent_seen = report.merge(h.agent_info, report.clean(info), server.now), server.now
        db.commit()
    tick(server.now)
    assert not server.open("host.disk") and server.open("container.unhealthy")


# ---------- the agent's side ----------

def test_the_agent_reads_its_server(agent_mod, tmp_path, monkeypatch):  # noqa: F811
    import base64
    import datetime as dt
    import hashlib
    import json
    import subprocess

    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.x509.oid import NameOID

    key, name = Ed25519PrivateKey.generate(), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "shop.acme.kr")])
    start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    pem = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
           .not_valid_before(start).not_valid_after(start + dt.timedelta(days=90)).sign(key, None)).public_bytes(serialization.Encoding.PEM)
    live = tmp_path / "srv/nginx/certbot/conf/live"
    for d in ("shop.acme.kr", "not-a-site.kr"):
        (live / d).mkdir(parents=True)
        (live / d / "fullchain.pem").write_bytes(pem)
    (tmp_path / "srv/nginx/sites").mkdir()
    for d in ("shop.acme.kr", "waiting.kr"):
        (tmp_path / "srv/nginx/sites" / d).write_text("TARGET=app:3000\n")
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc/meminfo").write_text("MemTotal:  1000 kB\nMemFree: 1 kB\nMemAvailable:  250 kB\n")
    (tmp_path / "etc/ssh").mkdir(parents=True)
    blob = base64.b64encode(b"public").decode()
    (tmp_path / "etc/ssh/ssh_host_ed25519_key.pub").write_text(f"ssh-ed25519 {blob} root@srv\n")
    monkeypatch.setattr(agent_mod, "HOST_ROOT", tmp_path)

    row = lambda i, labels, policy, **state: {"Id": i * 64, "Name": f"/{i}", "Image": "", "RestartCount": 4, "Config": {"Image": "a:1", "Labels": labels},  # noqa: E731
                                              "HostConfig": {"RestartPolicy": {"Name": policy}}, "State": {"Status": "exited", "ExitCode": 3, **state}}
    compose = {"com.docker.compose.project": "p", "com.docker.compose.service": "web"}
    all_rows = {r["Id"]: r for r in (row("a", compose, "always", Status="running", ExitCode=0, Health={"Status": "unhealthy", "Log": ["secret"]}),
                                     row("b", compose, "no"), row("c", {}, "no"), row("d", {**compose, "com.docker.compose.oneoff": "True"}, "no"),
                                     row("e", {}, "always", OOMKilled=True))}
    down = []

    def docker(cmd, **kw):
        if down:
            return subprocess.CompletedProcess(cmd, 1, "", "Cannot connect to the Docker daemon")
        if cmd[1] == "ps":
            return subprocess.CompletedProcess(cmd, 0, "\n".join(k for k in all_rows if "-a" in cmd or k[0] == "a"), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps([all_rows[i] for i in cmd if i in all_rows]), "")

    monkeypatch.setattr(agent_mod.subprocess, "run", docker)
    info = agent_mod.health_info()
    assert info["caps"] == ["health"] and info["mem"] == {"total": 1024000, "free": 256000}
    assert [c["name"] for c in info["containers"]] == ["a"] and [c["name"] for c in info["stopped"]] == ["b", "e"]
    a, e = info["containers"][0], info["stopped"][1]
    assert (a["service"], a["restarts"], a["health"], a["id"]) == ("web", 4, "unhealthy", "a" * 12) and e["oom"] and e["exitCode"] == 3
    assert "secret" not in json.dumps(info)
    assert info["certs"] == [{"domain": "shop.acme.kr", "from": int(start.timestamp()), "until": int(start.timestamp()) + 90 * 86400}]
    assert info["hostKeys"] == {"ssh-ed25519": "SHA256:" + base64.b64encode(hashlib.sha256(b"public").digest()).decode().rstrip("=")}
    from app.ops import report

    assert report.clean(info)["containers"][0]["health"] == "unhealthy"  # both ends agree on the names

    down.append(1)
    info = agent_mod.health_info()
    assert "containers" not in info and info["mem"]  # not "no containers"
    monkeypatch.setattr(agent_mod, "memory", lambda: 1 / 0)
    assert "mem" not in agent_mod.health_info()  # one part failing never stops the poll
