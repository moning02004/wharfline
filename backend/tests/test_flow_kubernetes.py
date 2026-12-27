"""Jobs that deploy to a cluster, through the real API and a pretend Kubernetes server (tests/kube_kit.py)."""

import time

import pytest

from tests import ops_kit
from tests.conftest import DEPLOYER, OWNER, VIEWER, builtin_job, log_text, wait_run
from tests.kube_kit import TOKEN, FakeKube


@pytest.fixture(scope="module")
def kube(tmp_path_factory):
    k = FakeKube(tmp_path_factory.mktemp("kube"))
    yield k
    k.down()


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    from app.k8s import rollout

    monkeypatch.setattr(rollout, "TICK", 0.02)
    monkeypatch.setattr(rollout, "LOST_AFTER", 0.3)
    monkeypatch.setattr(rollout, "GONE_FOR", 0.2)
    monkeypatch.setattr("app.routers.kubernetes.MIN_TIMEOUT", 1)


@pytest.fixture
def cluster(client, login, kube):
    login(OWNER, sudo=True)
    if not kube.server:
        kube.up()
    kube.denied.clear()
    kube.token = TOKEN
    kube.gone.clear()
    found = next((c for c in client.get("/api/clusters").json() if c["name"] == "fake"), None)
    if not found:
        r = client.post("/api/clusters", json={"name": "fake", "env": "staging", "kubeconfig": kube.config()})
        assert r.status_code == 200, r.text
        found = r.json()
    elif not found["ok"]:
        assert client.post(f"/api/clusters/{found['id']}/test").json()["ok"]
    return found


def body(cluster: dict, name: str, kind: str = "Deployment", **extra) -> dict:
    return {"name": name, "protected": False, "kube": {"cluster": cluster["id"], "namespace": "shop", "kind": kind, "name": name, "container": "app", "timeout": 1}, **extra}


def make(client, kube, cluster, name: str, kind: str = "Deployment", **extra) -> dict:
    kube.add(name, f"registry.test/{name}:1.0", kind)
    r = client.post("/api/kube-jobs", json=body(cluster, name, kind, **extra))
    assert r.status_code == 200, r.text
    return r.json()


def deploy(client, job: dict, tag: str, **kw) -> dict:
    r = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": tag, **kw})
    assert r.status_code == 200, r.text
    return wait_run(client, r.json()["no"])


def image(kube, name: str, kind: str = "Deployment") -> str:
    return kube.works[("shop", kind, name)]["image"].partition("@")[0]


# ---------- clusters ----------

def test_a_cluster_is_tried_saved_and_its_login_never_shown(client, login, kube, cluster):
    t = client.post("/api/clusters/test", json={"kubeconfig": kube.config()}).json()
    assert (t["version"], t["nodes"], t["nodesReady"], t["broad"]) == ("v1.31.0", 3, 2, False)
    assert t["namespaces"] == [{"name": "default", "deploy": False}, {"name": "shop", "deploy": True}]
    for path in ("/api/clusters", "/api/activity", "/api/dashboard"):
        assert TOKEN not in client.get(path).text
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        c = db.get(m.Cluster, cluster["id"])
        assert TOKEN not in str({k: v for k, v in vars(c).items()}) and c.connection()["token"] == TOKEN


def test_a_cluster_that_does_not_answer_or_refuses_the_login_is_not_saved(client, kube, cluster):
    n = len(client.get("/api/clusters").json())
    for text, says in ((kube.config(user={"token": "old"}), "로그인을 거부했어요"), (kube.config(cluster={"server": "https://127.0.0.1:1"}), "연결"),
                       (kube.config(cluster={"certificate-authority-data": ""}), "CA와 맞지 않아요")):
        r = client.post("/api/clusters", json={"name": "nope", "env": "staging", "kubeconfig": text})
        assert r.status_code == 400 and says in r.json()["detail"], r.text
    assert client.post("/api/clusters", json={"name": "fake", "env": "staging", "kubeconfig": kube.config()}).status_code == 400  # the name is taken
    assert len(client.get("/api/clusters").json()) == n


def test_only_those_who_manage_resources_register_clusters(client, login, kube, cluster):
    for who in (DEPLOYER, VIEWER):
        login(who, sudo=True)
        assert client.post("/api/clusters", json={"name": "x", "env": "staging", "kubeconfig": kube.config()}).status_code == 403
        assert client.post("/api/clusters/test", json={"kubeconfig": kube.config()}).status_code == 403
        assert client.put(f"/api/clusters/{cluster['id']}", json={"name": "x", "env": "staging"}).status_code == 403
        assert client.delete(f"/api/clusters/{cluster['id']}").status_code == 403
        assert client.get("/api/clusters/access-example").status_code == 403
        assert "server" not in client.get("/api/clusters").json()[0]
    login(OWNER)  # without the password again
    assert client.post("/api/clusters", json={"name": "x", "env": "staging", "kubeconfig": kube.config()}).status_code in (401, 403)


def test_editing_keeps_the_saved_login_unless_a_new_one_is_pasted(client, kube, cluster):
    r = client.put(f"/api/clusters/{cluster['id']}", json={"name": "fake", "env": "production"})
    assert r.status_code == 200 and r.json()["env"] == "production"
    assert client.post(f"/api/clusters/{cluster['id']}/test").json()["ok"]
    kube.token = "rotated"
    t = client.post(f"/api/clusters/{cluster['id']}/test").json()
    assert not t["ok"] and "로그인을 거부했어요" in t["error"]
    r = client.put(f"/api/clusters/{cluster['id']}", json={"name": "fake", "env": "staging", "kubeconfig": kube.config()})
    assert r.status_code == 200 and r.json()["ok"]
    kube.token = TOKEN
    client.put(f"/api/clusters/{cluster['id']}", json={"name": "fake", "env": "staging", "kubeconfig": kube.config()})


def test_a_login_that_may_not_list_nodes_or_namespaces_still_works(client, kube, cluster):
    kube.denied |= {"/nodes", "/api/v1/namespaces"}
    t = client.post("/api/clusters/test", json={"kubeconfig": kube.config()}).json()
    assert t["nodes"] is None and t["listed"] is False and t["namespaces"] == [{"name": "shop", "deploy": True}]


# ---------- jobs and deploys ----------

def test_a_job_takes_its_image_and_version_from_the_workload(client, kube, cluster):
    job = make(client, kube, cluster, "web")
    assert (job["deployKind"], job["image"], job["tagNow"], job["inventory"], job["targetLabel"]) == ("kubernetes", "registry.test/web", "1.0", "fake", "shop · web")
    host = job["targetHosts"][0]
    assert (host["mode"], host["ready"], host["want"], host["status"]) == ("cluster", 2, 2, "on")
    assert {"kind": "Deployment", "name": "web", "want": 2, "ready": 2, "containers": [{"name": "app", "image": "registry.test/web:1.0"}]} in \
        client.get(f"/api/clusters/{cluster['id']}/workloads", params={"namespace": "shop"}).json()
    again = client.post("/api/kube-jobs", json={**body(cluster, "web"), "name": "web two"})
    assert again.status_code == 400 and "이미 배포하고 있어요" in again.json()["detail"]
    for change, says in (({"name": "none"}, "없어요"), ({"container": "side"}, "컨테이너 side"), ({"namespace": "../x"}, "골라 주세요"), ({"timeout": 9999}, "제한 시간")):
        b = body(cluster, "web")
        r = client.post("/api/kube-jobs", json={**b, "name": "x", "kube": {**b["kube"], **change}})
        assert r.status_code == 400 and says in r.json()["detail"], r.text
    r = client.delete(f"/api/clusters/{cluster['id']}")
    assert r.status_code == 400 and "web" in r.json()["detail"]


def test_deploy_fail_and_go_back(client, kube, cluster):
    job = make(client, kube, cluster, "api")
    run = deploy(client, job, "1.1")
    assert run["status"] == "ok" and image(kube, "api") == "registry.test/api:1.1", log_text(run)
    assert "준비된 파드 2/2" in log_text(run) and TOKEN not in str(run) and run["steps"][0] == "준비"
    for tag, says in (("bad1", "레지스트리에 이 태그가 없어요"), ("crash1", "계속 죽어요"), ("big1", "자원이 부족해서")):
        run = deploy(client, job, tag)
        assert run["status"] == "bad" and run["failure"]["kind"] == "change", run["failure"]
        assert says in log_text(run)
        assert ("안에 새 파드가 모두 준비되지 않았어요" if tag == "big1" else "제한 시간 전에 끝냈어요") in log_text(run)  # room may still turn up
    now = client.get(f"/api/jobs/{job['id']}/pods").json()
    assert now["ok"] and now["tag"] == "big1" and now["pods"][0]["state"] == "resources"  # what is wrong comes first
    j = next(x for x in client.get("/api/jobs").json() if x["id"] == job["id"])
    assert j["tagNow"] == "1.1" and j["last"]["status"] == "bad"
    run = deploy(client, job, "1.1", rollback=True)
    assert run["status"] == "ok" and run["trigger"] == "되돌리기" and image(kube, "api").endswith(":1.1")


def test_a_broken_pod_that_blocks_a_statefulset_is_removed_when_going_back(client, kube, cluster, monkeypatch):
    job = make(client, kube, cluster, "db", "StatefulSet")
    assert deploy(client, job, "bad1")["status"] == "bad"
    w, was = kube.works[("shop", "StatefulSet", "db")], FakeKube.pods

    def stuck(self, kind, name, x):  # the broken pod stays until someone deletes it
        good = was(self, kind, name, x)
        return good if "db-1" in self.gone or x is not w else [good[0], was(self, kind, name, {**x, "image": "registry.test/db:bad1"})[-1] | {"metadata": {"name": "db-1", "labels": {"controller-revision-hash": "db-old"}}}]

    def view(self, *key):
        v = seen(self, *key)
        if key[2] == "db" and "db-1" not in self.gone:
            v["status"] |= {"updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1, "currentRevision": "db-old"}
        return v

    seen = FakeKube.view
    monkeypatch.setattr(FakeKube, "pods", stuck)
    monkeypatch.setattr(FakeKube, "view", view)
    run = deploy(client, job, "1.0", rollback=True)
    assert run["status"] == "ok" and kube.gone == ["db-1"] and "치웠어요" in log_text(run), log_text(run)


def test_a_cluster_that_is_away_changes_nothing(client, kube, cluster):
    job = make(client, kube, cluster, "away")
    kube.down()
    run = deploy(client, job, "1.1")  # nobody noticed yet
    assert run["status"] == "bad" and run["failure"]["kind"] == "before_change" and "연결" in log_text(run)
    assert not client.post(f"/api/clusters/{cluster['id']}/test").json()["ok"]
    r = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "1.1"})  # now it is known
    assert r.status_code == 400 and "클러스터에 연결할 수 없어요" in r.json()["detail"]
    host = next(x for x in client.get("/api/jobs").json() if x["id"] == job["id"])["targetHosts"][0]
    assert host["status"] == "off" and "연결" in host["skip"]
    # what doesn't concern the target can still be edited
    b = body(cluster, "away")
    r = client.put(f"/api/kube-jobs/{job['id']}", json={**b, "name": "away 2", "kube": {**b["kube"], "timeout": 60}})
    assert r.status_code == 200 and r.json()["name"] == "away 2" and r.json()["tagNow"] == "1.0"
    kube.up()
    assert image(kube, "away").endswith(":1.0")


def test_a_right_taken_away_is_said_before_anything_changes(client, kube, cluster):
    job = make(client, kube, cluster, "locked")
    kube.denied.add("/deployments/locked")
    run = deploy(client, job, "1.1")
    assert run["status"] == "bad" and run["failure"]["kind"] == "config" and "권한이 없어요" in log_text(run)


def test_jobs_of_each_kind_are_edited_on_their_own_page(client, kube, cluster):
    job = make(client, kube, cluster, "own")
    inv = client.get("/api/inventory").json()[0]["name"]
    assert client.put(f"/api/jobs/{job['id']}", json=builtin_job("own", inv, "registry.test/own")).status_code == 400
    server = next(j for j in client.get("/api/jobs").json() if j["deployKind"] == "compose")
    assert server["kube"] is None
    assert client.put(f"/api/kube-jobs/{server['id']}", json=body(cluster, "own")).status_code == 400
    assert client.get(f"/api/jobs/{server['id']}/pods").status_code == 400


def test_a_deployers_job_is_protected(client, login, kube, cluster):
    login(DEPLOYER)
    job = make(client, kube, cluster, "mine", hook=True)
    assert job["protected"] and not job["hook"]
    login(VIEWER)
    assert client.post("/api/kube-jobs", json=body(cluster, "mine")).status_code == 403
    assert client.get(f"/api/clusters/{cluster['id']}/workloads", params={"namespace": "shop"}).status_code == 403


def test_the_log_of_the_jobs_own_pods(client, login, kube, cluster):
    job, other = make(client, kube, cluster, "talk"), make(client, kube, cluster, "quiet")
    url = f"/api/jobs/{job['id']}/pods"
    r = client.get(f"{url}/talk-0/log").json()
    assert r["container"] == "app" and "started" in r["text"]
    assert not [x for x in ("hunter22", "pw123", "plain-env-secret") if x in r["text"]]
    assert "남아 있지 않아요" in client.get(f"{url}/talk-0/log", params={"previous": True}).json()["note"]
    assert client.get(f"{url}/quiet-0/log").status_code == 400  # another workload's
    assert client.get(f"{url}/talk-0/log", params={"container": "x"}).status_code == 400
    kube.denied.add("/log")
    assert "pods/log" in client.get(f"{url}/talk-0/log").json()["detail"]
    login(VIEWER)
    assert client.get(f"{url}/talk-0/log").status_code == 403
    assert other


# ---------- 자동 대응 ----------

def test_a_failed_deploy_goes_back_by_itself(client, kube, cluster):
    job = make(client, kube, cluster, "auto")
    assert deploy(client, job, "1.1")["status"] == "ok"
    ops_kit.wipe()
    ops_kit.set_mode("rollback_on_failure", "on")
    run = deploy(client, job, "bad1")
    assert run["failure"]["kind"] == "change"
    ops_kit.go(client)
    a = ops_kit.last_action("rollback")
    labels = {c["label"]: c["ok"] for c in a.snapshot["checks"]}
    assert labels["클러스터에 연결돼 있어요"] is True and a.run_no, (a.state, a.reason, labels)
    back = wait_run(client, a.run_no)
    assert back["status"] == "ok" and back["origin"] == "rollback" and back["tag"] == "1.1" and image(kube, "auto").endswith(":1.1")


def test_a_cluster_out_of_reach_is_a_problem_until_it_is_back(client, kube, cluster, notify_sent):
    make(client, kube, cluster, "watched")
    ops_kit.wipe()
    notify_sent.clear()
    kube.down()
    now = time.time() + 120
    for i in range(3):
        assert not ops_kit.rows("OpsEvent", kind="cluster.offline")
        ops_kit.tick(now + i * 15)
    e = ops_kit.rows("OpsEvent", kind="cluster.offline")[0]
    assert e.state == "open" and e.title == "fake 클러스터 연결 끊김"
    assert any(a["kind"] == "cluster.offline" and a["to"] == "/clusters" for a in client.get("/api/dashboard").json()["alerts"])
    kube.up()
    ops_kit.tick(now + 60)
    assert ops_kit.rows("OpsEvent", kind="cluster.offline")[0].state == "resolved"
    assert client.get("/api/clusters").json()[0]["ok"]
