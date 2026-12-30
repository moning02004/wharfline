"""파일 고치기 on the job page: only the files are saved, with the same checks as saving the whole job."""

from tests.test_flow_bundles import script_job
from tests.test_per_image_versions import COMPOSE


def _job(client, job_id: str) -> dict:
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job_id)


def test_files_saved_from_the_job_page(client, login):
    job = client.post("/api/jobs", json=script_job("files · page", hook=True) | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}]}).json()
    ver = job["filesVer"]
    changed = COMPOSE.replace("ghcr.io/acme/pb-web", "ghcr.io/acme/pb-front")
    r = client.put(f"/api/jobs/{job['id']}/files", json={"files": [{"path": "docker-compose.yml", "content": changed}], "filesVer": ver})
    assert r.status_code == 200, r.text
    after = _job(client, job["id"])
    assert after["filesVer"] == ver + 1
    assert {x["ref"] for x in after["extraImages"]} >= {"ghcr.io/acme/pb-api", "ghcr.io/acme/pb-front"}  # images read again
    assert "ghcr.io/acme/pb-web" not in {x["ref"] for x in after["extraImages"]}
    assert after["hook"] is True and after["name"] == "files · page"  # the rest as it was
    files = client.get(f"/api/jobs/{job['id']}/files").json()
    assert files[0]["content"] == changed

    # opened before that save: someone else's change is not overwritten
    r = client.put(f"/api/jobs/{job['id']}/files", json={"files": [{"path": "docker-compose.yml", "content": COMPOSE}], "filesVer": ver})
    assert r.status_code == 409
    # the same files again: no new version
    assert client.put(f"/api/jobs/{job['id']}/files", json={"files": [{"path": "docker-compose.yml", "content": changed}], "filesVer": ver + 1}).status_code == 200
    assert _job(client, job["id"])["filesVer"] == ver + 1
    assert any("files · page · 파일" in str(a) for a in client.get("/api/activity").json()["items"][:5])


def test_bad_files_and_saved_choices_still_checked(client, login):
    body = script_job("files · check") | {"files": [{"path": "docker-compose.yml", "content": COMPOSE}], "upMode": "some", "downServices": ["web"]}
    job = client.post("/api/jobs", json=body).json()
    r = client.put(f"/api/jobs/{job['id']}/files", json={"files": [{"path": "../x.yml", "content": "a"}]})
    assert r.status_code == 400
    no_web = COMPOSE.split("  web:")[0] + "  db:\n    image: postgres:16-alpine\n"
    r = client.put(f"/api/jobs/{job['id']}/files", json={"files": [{"path": "docker-compose.yml", "content": no_web}]})
    assert r.status_code == 400 and "배포 방식" in r.json()["detail"]  # 배포 방식 takes down web, which would be gone
