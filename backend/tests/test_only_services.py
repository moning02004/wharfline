"""배포할 서비스: a run, or a job's auto deploys, starts only some services of the compose file; the others stay as they are."""

from app import bundles, composeup
from tests.conftest import last_run_no, log_text, send_hook, wait_auto_run, wait_run
from tests.test_flow_bundles import script_job
from tests.test_per_image_versions import COMPOSE

STEPS = [{"name": "올리기", "run": 'cd "$SERVICE_PATH"\ndocker compose pull\ndocker compose up -d --remove-orphans 2>&1\n'
                                  'docker compose up -d web\ndocker compose exec api up'}]


def _job(client, job_id: str) -> dict:
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job_id)


def test_steps_start_and_pull_only_the_picked_services():
    run = composeup.only(STEPS, ["api", "scheduler"])[0]["run"]
    assert run.splitlines() == ['cd "$SERVICE_PATH"', "docker compose pull api scheduler",
                                "docker compose up -d --no-deps api scheduler 2>&1",  # no --remove-orphans: the others stay
                                "docker compose up -d web", "docker compose exec api up"]  # written for some, or not an up: as is
    assert composeup.only(STEPS, None) == STEPS
    assert composeup.only_of(["web", "api", "web"], ["api", "web", "db"]) == ["api", "web"]  # once each, in the file's order
    assert composeup.only_of(["db", "web", "api"], ["api", "web", "db"]) is None  # all of them
    assert composeup.only_problem(STEPS, ["nope"], ["api"]).startswith("compose 파일에 없는 서비스예요: nope")
    assert composeup.only_problem([{"name": "a", "run": "docker compose up -d web"}], ["web"], None) == composeup.CANNOT_ONLY
    assert composeup.with_only("down", None, ["api"]) == ("some", ["api"])  # 전부 내렸다가: only what is deployed
    assert composeup.with_only("some", ["web", "api"], ["api"]) == ("some", ["api"])
    assert composeup.with_only("some", ["web"], ["api"]) == ("replace", None)  # web would stay down


def test_a_run_of_some_services(client, login, monkeypatch):
    from app import executor, models as m
    from app.db import SessionLocal

    body = script_job("only · run") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}], "script": STEPS}
    job = client.post("/api/jobs", json=body).json()
    r = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "-", "groups": [], "services": ["nope"]})
    assert r.status_code == 400 and "nope" in r.json()["detail"]

    run = wait_run(client, client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "-", "groups": [], "services": ["scheduler", "api"]}).json()["no"])
    assert run["onlyServices"] == ["api", "scheduler"]
    assert "배포할 서비스: api, scheduler (나머지는 그대로)" in log_text(run)
    every = wait_run(client, client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "-", "groups": [], "services": ["web", "api", "db", "scheduler"]}).json()["no"])
    assert every["onlyServices"] is None  # every one: as before

    monkeypatch.setattr(executor, "agent_skip", lambda h, user: None)
    with SessionLocal() as db:
        jd = db.get(m.Job, job["id"]).to_dict()
        plan = executor.build_plan(db, {**jd, "runOnly": ["api"], "runMode": "down"}, [], 990778, "-", [])
    assert not plan.error, plan.error
    assert (plan.up_mode, plan.down_services) == ("some", ["api"])  # 전부 내렸다가 takes down only what it deploys
    assert "up -d --no-deps api" in plan.script[0]["run"] and "pull api" in plan.script[0]["run"]


def test_auto_deploys_only_the_services_picked_for_it(client, login):
    from app import githooks
    from app.db import SessionLocal

    body = script_job("only · auto", hook=True, hookRule="any") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}]}
    r = client.post("/api/jobs", json=body | {"autoServices": ["nope"]})
    assert r.status_code == 400 and "자동 배포할 서비스" in r.json()["detail"]
    job = client.post("/api/jobs", json=body | {"autoServices": ["scheduler", "api"]}).json()
    assert job["autoServices"] == ["api", "scheduler"]
    assert client.put(f"/api/jobs/{job['id']}", json=body).status_code == 200  # not sent: kept
    assert _job(client, job["id"])["autoServices"] == ["api", "scheduler"]
    v = {x["ref"]: x["var"] for x in job["extraImages"]}

    with SessionLocal() as db:
        secret = githooks.new_secret(db)
        db.commit()

    def push(name: str, tag: str):
        pkg = {"action": "published", "repository": {"full_name": "acme/pb"},
               "registry_package": {"name": name, "package_type": "CONTAINER", "owner": {"login": "acme"},
                                    "package_version": {"version": f"sha256:{tag}", "container_metadata": {"tag": {"name": tag}}}}}
        return send_hook(client, secret, "registry_package", pkg, provider="github").json()

    before = last_run_no(client)
    push("pb-api", "v9")
    run = wait_run(client, wait_auto_run(client, "only · auto", before)["no"])
    assert run["onlyServices"] == ["api", "scheduler"] and run["extraTags"].get(v["ghcr.io/acme/pb-api"]) == "v9"

    # web is run by none of them: its new version waits for a deploy by hand
    before = last_run_no(client)
    push("pb-web", "v9")
    import time
    time.sleep(1.5)
    assert not [r for r in client.get("/api/runs").json() if r["job"] == "only · auto" and r["no"] > before]

    assert client.put(f"/api/jobs/{job['id']}", json=body | {"autoServices": []}).status_code == 200  # all again
    assert _job(client, job["id"])["autoServices"] is None


def test_outside_names_the_images_only_the_others_run():
    files = [{"path": "docker-compose.yml", "content": COMPOSE}]
    extras = [{"ref": "ghcr.io/acme/pb-api", "var": "PB_API", "fileVar": "PHOTOBOOK_TAG"},
              {"ref": "ghcr.io/acme/pb-web", "var": "PB_WEB", "fileVar": "PHOTOBOOK_TAG"}]
    assert bundles.outside(files, extras, None, ["api"]) == {"PB_WEB"}
    assert bundles.outside(files, extras, None, ["web", "scheduler"]) == set()
