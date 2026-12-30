"""이미지마다 버전: one tag variable read by different images gives each image a version of its own (new jobs);
jobs made before keep one version per variable."""

from app import bundles
from tests.conftest import log_text, wait_run
from tests.test_flow_bundles import script_job


def _job(client, job_id: str) -> dict:
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job_id)

COMPOSE = ("name: photobook\n"
           "services:\n"
           "  api:\n    image: ghcr.io/acme/pb-api:${PHOTOBOOK_TAG:-latest}\n"
           "  scheduler:\n    image: \"ghcr.io/acme/pb-api:${PHOTOBOOK_TAG:-latest}\"\n"
           "  web:\n    image: ghcr.io/acme/pb-web:${PHOTOBOOK_TAG:-latest}  # the web\n"
           "    environment:\n      VERSION: ${PHOTOBOOK_TAG:-latest}\n"
           "  db:\n    image: postgres:16-alpine\n")


def test_image_lines_point_at_each_images_own_variable():
    extras = [{"ref": "ghcr.io/acme/pb-api", "var": "PB_API", "fileVar": "PHOTOBOOK_TAG"},
              {"ref": "ghcr.io/acme/pb-web", "var": "PB_WEB", "fileVar": "PHOTOBOOK_TAG"}]
    out = bundles.per_image_files([{"path": "docker-compose.yml", "content": COMPOSE}], extras)[0]["content"]
    assert "  api:\n    image: ghcr.io/acme/pb-api:${PB_API_TAG}\n" in out
    assert "  scheduler:\n    image: \"ghcr.io/acme/pb-api:${PB_API_TAG}\"\n" in out
    assert "  web:\n    image: ghcr.io/acme/pb-web:${PB_WEB_TAG}  # the web\n" in out
    assert "VERSION: ${PHOTOBOOK_TAG:-latest}" in out and "postgres:16-alpine" in out  # only image: lines of those images
    assert bundles.per_image_files([{"path": "a.yml", "content": COMPOSE}], [])[0]["content"] == COMPOSE


def test_a_new_job_gives_each_image_its_own_version(client, login):
    r = client.post("/api/jobs", json=script_job("per image · new") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}]})
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["tagPerImage"] is True and job["image"] in ("", None)
    tracked = {x["ref"]: x for x in job["extraImages"]}
    api, web = tracked["ghcr.io/acme/pb-api"], tracked["ghcr.io/acme/pb-web"]
    assert api["var"] != web["var"] and api["fileVar"] == web["fileVar"] == "PHOTOBOOK_TAG"
    assert len([x for x in job["extraImages"] if x["ref"] == "ghcr.io/acme/pb-api"]) == 1  # api and scheduler: one image, one version

    page = next(j for j in client.get("/api/jobs").json() if j["id"] == job["id"])
    assert page["imageServices"][f"ghcr.io/acme/pb-api|{api['var']}"] == ["api", "scheduler"]  # rows named by their services
    assert page["imageServices"][f"ghcr.io/acme/pb-web|{web['var']}"] == ["web"]

    tags = {api["var"]: "v8", web["var"]: "v7"}
    run = wait_run(client, client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "-", "groups": [], "extraTags": tags}).json()["no"])
    assert run["extraTags"] == tags
    text = log_text(run)
    assert f"{api['var']}_TAG=v8" in text and f"{web['var']}_TAG=v7" in text

    # saved again (files unchanged): the same variables, and what runs now carries on
    body = script_job("per image · new") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}]}
    assert client.put(f"/api/jobs/{job['id']}", json=body).status_code == 200
    again = {x["ref"]: x["var"] for x in _job(client, job["id"])["extraImages"] if x["var"]}
    assert again == {"ghcr.io/acme/pb-api": api["var"], "ghcr.io/acme/pb-web": web["var"]}


def test_the_run_uploads_image_lines_pointed_at_each_version(client, login, monkeypatch):
    from app import executor, models as m
    from app.db import SessionLocal

    job = client.post("/api/jobs", json=script_job("per image · upload") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}]}).json()
    v = {x["ref"]: x["var"] for x in job["extraImages"]}
    monkeypatch.setattr(executor, "agent_skip", lambda h, user: None)  # every server counts as reachable
    with SessionLocal() as db:
        jd = db.get(m.Job, job["id"]).to_dict()
        plan = executor.build_plan(db, {**jd, "extraTags": {v["ghcr.io/acme/pb-api"]: "v8", v["ghcr.io/acme/pb-web"]: "v7"}}, [], 990777, "-", [])
    assert not plan.error, plan.error
    content = plan.files[0]["content"]
    assert f"pb-api:${{{v['ghcr.io/acme/pb-api']}_TAG}}" in content and f"pb-web:${{{v['ghcr.io/acme/pb-web']}_TAG}}" in content
    assert plan.variables[f"{v['ghcr.io/acme/pb-api']}_TAG"] == "v8" and plan.variables[f"{v['ghcr.io/acme/pb-web']}_TAG"] == "v7"
    with SessionLocal() as db:
        assert db.get(m.Job, job["id"]).files[0]["content"] == COMPOSE  # the job's own file stays as written


def test_turned_off_one_version_for_all_as_before(client, login):
    r = client.post("/api/jobs", json=script_job("per image · off") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}], "tagPerImage": False})
    job = r.json()
    assert job["tagPerImage"] is False
    named = [x for x in job["extraImages"] if x["literal"] is None]  # (postgres:16-alpine is watched, its file decides)
    assert {x["var"] for x in named} == {"PHOTOBOOK"} and not any(x.get("fileVar") for x in named)

    # turning it on later splits them, each keeping the version it had
    body = script_job("per image · off") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}], "tagPerImage": True}
    r = client.put(f"/api/jobs/{job['id']}", json=body)
    assert r.status_code == 200, r.text
    split = [x for x in _job(client, job["id"])["extraImages"] if x["literal"] is None]
    assert len({x["var"] for x in split}) == 2 and all(x["fileVar"] == "PHOTOBOOK_TAG" for x in split)


def test_jobs_made_before_keep_one_version(client, login):
    """The migration leaves existing jobs off: editing one without saying keeps it off."""
    from app import models as m
    from app.db import SessionLocal

    job = client.post("/api/jobs", json=script_job("per image · old") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}]}).json()
    with SessionLocal() as db:  # as the migration leaves a job made before
        row = db.get(m.Job, job["id"])
        row.tag_per_image = False
        db.commit()
    body = script_job("per image · old") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE.replace("16-alpine", "17-alpine")}]}
    assert client.put(f"/api/jobs/{job['id']}", json=body).status_code == 200
    after = _job(client, job["id"])
    assert after["tagPerImage"] is False and {x["var"] for x in after["extraImages"] if x["literal"] is None} == {"PHOTOBOOK"}
