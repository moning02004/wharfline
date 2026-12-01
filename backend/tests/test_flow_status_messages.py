"""The messages of GET /api/hooks/status, which a local Claude app shows step by step, and how it waits."""

import threading
import time

import pytest

from app import gitauth, runner
from tests.conftest import OWNER, builtin_job, send_hook, set_session_cookie
from tests.test_flow_build_repo import _on, _pkg, secret  # noqa: F401

PUSHER = "Basic pusher"


@pytest.fixture
def pusher(client, login, monkeypatch):
    """A terminal with no Wharfline session, whose Git login may push."""
    monkeypatch.setattr(gitauth, "can_push", lambda url, auth: auth == PUSHER)
    set_session_cookie(client, None)
    yield
    login(OWNER)


def _ask(client, repo: str, auth: str = PUSHER, **q):
    return client.get("/api/hooks/status", params={"repo": repo, **q}, headers={"Authorization": auth})


def _job(client, login, n: str, **extra) -> None:
    login(OWNER)
    inv = client.get("/api/inventory").json()[0]["name"]
    r = client.post("/api/jobs", json=builtin_job(f"gh · {n}", inv, f"ghcr.io/acme/gh-{n}:v1.0.0", hook=True,
                                                  buildRepos=[{"url": f"https://github.com/acme/gh-{n}"}], **extra))
    assert r.status_code == 200, r.text
    set_session_cookie(client, None)


def _hook(client, secret, n: str, run_id: int, status: str, conclusion: str | None = None):
    return send_hook(client, secret, "workflow_run", _on("github.com", f"acme/gh-{n}", run_id, status, conclusion), provider="github")


def test_an_unreachable_git_server_is_not_a_wrong_login(client, login, pusher, monkeypatch):
    def down(url, auth):
        raise gitauth.Unreachable("timeout")

    _job(client, login, "down")
    monkeypatch.setattr(gitauth, "can_push", down)
    assert _ask(client, "https://github.com/acme/gh-down").status_code == 502


def test_messages_from_push_to_deployed(client, login, secret, pusher, monkeypatch):
    monkeypatch.setattr(runner, "AUTO_DELAY", 1.0)
    _job(client, login, "steps", links=[{"name": "서비스", "url": "https://steps.domain.com"}])
    url, sha = "https://github.com/acme/gh-steps", "c0ffee1234"
    _hook(client, secret, "steps", 9701, "in_progress")
    st = _ask(client, url, sha=sha).json()
    assert (st["state"], st["message"]) == ("building", "서버에 적용할 수 있게 빌드중이에요.")

    pkg = _pkg("gh-steps", "v2", "acme/gh-steps")
    pkg["repository"]["html_url"] = url
    send_hook(client, secret, "package", pkg)
    _hook(client, secret, "steps", 9701, "completed", "success")
    seen, after = [], "building"
    while not st["done"]:
        st = _ask(client, url, sha=sha, wait=10, after=after).json()
        after = st["state"]
        if st["message"] not in seen:
            seen.append(st["message"])
    assert seen == ["빌드가 완료되어 배포를 시작합니다.", "배포가 완료되었습니다. https://steps.domain.com 에 접속해서 확인해보세요."]
    assert st["ok"]


def test_messages_when_the_build_fails_or_there_is_no_link(client, login, secret, pusher):
    _job(client, login, "nolink")
    url = "https://github.com/acme/gh-nolink"
    _hook(client, secret, "nolink", 9801, "in_progress")
    _hook(client, secret, "nolink", 9801, "completed", "failure")
    st = _ask(client, url).json()
    assert (st["state"], st["done"], st["ok"]) == ("build_failed", True, False)
    assert st["message"] == f"빌드에 실패해서 배포하지 않았어요. {st['build']['url']} 에서 확인해보세요."

    _hook(client, secret, "nolink", 9802, "in_progress")
    _hook(client, secret, "nolink", 9802, "completed", "success")
    while not st["ok"]:
        st = _ask(client, url, wait=5, after=st["state"]).json()
    assert st["message"] == "배포가 완료되었습니다."


def test_after_answers_at_once_when_the_state_is_new_and_waits_when_it_is_not(client, login, secret, pusher):
    _job(client, login, "after")
    url = "https://github.com/acme/gh-after"
    _hook(client, secret, "after", 9901, "in_progress")
    for last in ("", "no_build"):  # already building: the first line must not wait for the build to end
        t = time.monotonic()
        assert _ask(client, url, wait=8, after=last).json()["state"] == "building"
        assert time.monotonic() - t < 2

    # Another step of the same build isn't news; its end is.
    def later():
        time.sleep(0.5)
        step = {"repository": {"full_name": "acme/gh-after", "html_url": url},
                "workflow_job": {"run_id": 9901, "name": "build", "status": "in_progress", "steps": [{"name": "Push", "status": "in_progress"}]}}
        send_hook(client, secret, "workflow_job", step, provider="github")
        time.sleep(3.5)
        _hook(client, secret, "after", 9901, "completed", "failure")

    t = threading.Thread(target=later)
    t.start()
    st = _ask(client, url, wait=12, after="building").json()
    t.join()
    assert st["state"] == "build_failed"
