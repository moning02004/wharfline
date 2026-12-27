"""배포 후 확인 (app/verify.py): the scripts the servers run, against a stand-in curl and docker, and how a run ends."""

import os
import shutil
import subprocess

import pytest
from fastapi import HTTPException

from app import verify
from app.agenthub import HUB  # noqa: F401 - the fake agents of test_ops_failure use it
from tests.test_ops_failure import OK, _plan, _why

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(not SH, reason="needs sh")


def _tool(folder, name: str, body: str) -> None:
    p = folder / name
    p.write_bytes(f"#!/bin/sh\n{body}\n".encode())
    p.chmod(0o755)


def _look(tmp_path, v: dict, **tools) -> tuple[int, str]:
    """Run the check with these commands in place of the real ones; waits become instant."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    _tool(bin_, "sleep", ":")
    for name, body in tools.items():
        _tool(bin_, name, body)
    script = f'PATH="$(cd "$BIN" && pwd):$PATH"; export PATH; cd "$BIN/.."\n{verify.script(v, "/srv/shop", "shop")}'
    r = subprocess.run([SH, "-s"], input=script.encode(), capture_output=True, env={**os.environ, "BIN": str(bin_).replace("\\", "/")}, timeout=50)
    return r.returncode, r.stdout.decode()


HTTP = {"kind": "http", "url": "http://127.0.0.1:8080/health", "status": 200, "timeout": 5}
HEALTH = {"kind": "health", "timeout": 5}
COUNT = 'n=$(cat n 2>/dev/null || echo 0); n=$((n+1)); echo $n > n'


@needs_sh
def test_an_address_that_comes_up_passes(tmp_path):
    rc, said = _look(tmp_path, HTTP, curl=f'{COUNT}; case $n in 1) printf 000;; 2) printf 503;; *) printf 200;; esac')
    assert rc == 0 and "아직 연결되지 않아요" in said and "응답 503" in said and "정상이에요" in said


@needs_sh
def test_an_address_that_answers_only_now_and_then_fails(tmp_path):
    rc, said = _look(tmp_path, {**HTTP, "timeout": 5}, curl=f'{COUNT}; if [ $((n % 2)) = 0 ]; then printf 200; else printf 502; fi', sleep="/bin/sleep 0.2")
    assert rc == 1 and "기대한 응답은 200" in said


@needs_sh
@pytest.mark.parametrize("state,rc,word", [
    ("shop-web-1 running healthy 0 0", 0, "1개가 정상"),
    ("shop-web-1 running - 0 0\\n/shop-migrate-1 exited - 0 0", 0, "1개가 정상"),  # a one-time container that ended well
    ("shop-web-1 running unhealthy 0 0", 1, "헬스체크가 실패"),
    ("shop-web-1 exited - 1 0", 1, "종료 코드 1"),
    ("shop-web-1 restarting - 1 7", 1, "계속 재시작"),
])
def test_containers(tmp_path, state, rc, word):
    got, said = _look(tmp_path, HEALTH, sleep="/bin/sleep 0.2", docker=f'case "$1" in inspect) printf "/{state}\\n";; ps) echo abc;; esac')
    assert got == rc and word in said


@needs_sh
def test_a_container_that_keeps_coming_back_is_not_up(tmp_path):
    rc, said = _look(tmp_path, HEALTH, sleep="/bin/sleep 0.2", docker=f'case "$1" in inspect) {COUNT}; echo "/shop running - 0 $n";; ps) echo abc;; esac')
    assert rc == 1 and "다시 시작돼요" in said


@needs_sh
def test_a_server_that_cannot_look_says_so(tmp_path):
    rc, said = _look(tmp_path, HEALTH, docker=":")
    assert rc == verify.CANT and "찾지 못해서" in said


def _after(answer):
    return lambda task: answer if verify.MARK in (task.op.get("stdin") or "") else OK


@pytest.mark.parametrize("answer,kind", [
    (OK, None),
    ({"ok": False, "rc": 1}, "change"),  # what 되돌리기 takes up
    ({"ok": False, "rc": verify.CANT}, "config"),
    ({"ok": False, "error": "에이전트가 멈췄어요"}, "unknown"),
])
def test_how_the_run_ends(answer, kind, monkeypatch):
    plan = _plan(2, verify=HTTP)
    plan.steps.append(verify.STEP)
    why = _why(plan, {"web-1": _after(answer), "web-2": OK}, monkeypatch)
    assert why == (None if kind is None else {"kind": kind, "step": verify.STEP, "hosts": ["web-1"]})


def test_a_deploy_that_failed_is_not_looked_at(monkeypatch):
    plan = _plan(1, verify=HTTP)
    plan.steps.append(verify.STEP)
    seen = []

    def answer(task):
        seen.append(task.op.get("stdin") or "")
        return {"ok": False, "rc": 1} if task.op["op"] == "exec" else OK
    assert _why(plan, {"web-1": answer}, monkeypatch)["step"] == "올리기"
    assert not any(verify.MARK in x for x in seen)


@pytest.mark.parametrize("bad", [
    {"kind": "http", "url": "127.0.0.1:8080"}, {"kind": "http", "url": "file:///etc/passwd"}, {"kind": "http", "url": "http://a b/"},
    {"kind": "http", "url": "http://user:pw@host/"}, {"kind": "http", "url": "http://a/", "status": 42}, {"kind": "health", "timeout": 3},
])
def test_what_a_form_may_not_say(bad):
    with pytest.raises(HTTPException):
        verify.check(verify.VerifyIn(**bad))


def test_the_address_is_only_ever_data():
    assert "U='http://a/$(reboot)'\"'\"''" in verify.script({**HTTP, "url": "http://a/$(reboot)'"}, "", "")
