"""Runs on one server at once keep their registry logins apart (executor.docker_dir*): one ending must not log out another."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app import executor

SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(not SH, reason="needs sh")

# Keeps logins like docker does: one line per host in $DOCKER_CONFIG (or ~/.docker)/config.json.
DOCKER = """#!/bin/sh
c="${DOCKER_CONFIG:-$HOME/.docker}/config.json"
case "$1" in
  login) cat >/dev/null; echo "$2" >> "$c";;
  logout) echo "$2" >> "$HOME/logged-out"; grep -v "^$2$" "$c" > "$c.new"; mv "$c.new" "$c";;
  pull) grep -q "^$2$" "$c" || { echo unauthorized; exit 1; };;
esac
"""


@pytest.fixture
def server(tmp_path):
    home, bin_ = tmp_path / "my home", tmp_path / "bin"  # a space: the paths must be quoted
    (home / ".docker" / "cli-plugins").mkdir(parents=True)
    (home / ".docker" / "cli-plugins" / "docker-rollout").write_text("plugin")
    (home / ".docker" / "config.json").write_text("own.example\n")
    bin_.mkdir()
    (bin_ / "docker").write_text(DOCKER, newline="\n")
    (bin_ / "docker").chmod(0o755)

    def run(command: str, stdin: str = "") -> int:
        env = {**os.environ, "HOME": home.as_posix(), "FAKE_BIN": bin_.as_posix()}
        env.pop("DOCKER_CONFIG", None)
        docker = 'docker() { sh "$FAKE_BIN/docker" "$@"; }\n'
        return subprocess.run([SH, "-c", docker + command], input=stdin, env=env, text=True, capture_output=True).returncode

    return home, run


def _in(d: str, command: str) -> str:
    return f"export DOCKER_CONFIG={d}; {command}"


def test_a_run_that_ends_leaves_the_other_runs_logged_in(server):
    home, run = server
    a, b = executor.docker_dir(1), executor.docker_dir(2)
    for d in (a, b):
        assert run(executor.docker_dir_setup(d)) == 0
        assert run(_in(d, "docker login git.example"), "token\n") == 0
    assert run(executor.docker_dir_cleanup(a, ["git.example"])) == 0
    assert run(_in(b, "docker pull git.example")) == 0  # it was unauthorized when both used ~/.docker
    assert run(_in(b, "docker pull own.example")) == 0  # the account's own logins still work
    assert run(_in(b, 'test -f "$DOCKER_CONFIG/cli-plugins/docker-rollout"')) == 0
    assert run(executor.docker_dir_cleanup(b, ["git.example"])) == 0

    left = sorted(p.name for p in (home / ".docker").iterdir())
    assert left == ["cli-plugins", "config.json"]
    assert (home / ".docker" / "config.json").read_text() == "own.example\n"  # no token stays behind
    assert (home / ".docker" / "cli-plugins" / "docker-rollout").exists()  # only the link went
    assert not (home / "logged-out").exists()


def test_a_server_without_a_docker_folder(server):
    home, run = server
    shutil.rmtree(home / ".docker")
    d = executor.docker_dir(3)
    assert run(executor.docker_dir_setup(d)) == 0
    assert run(_in(d, "docker login git.example"), "token\n") == 0
    assert run(_in(d, "docker pull git.example")) == 0


def test_logins_in_a_credential_store_are_logged_out(server):
    home, run = server
    (home / ".docker" / "config.json").write_text('{"credsStore": "pass"}\n')
    d = executor.docker_dir(4)
    assert run(executor.docker_dir_setup(d)) == 0
    run(executor.docker_dir_cleanup(d, ["git.example"]))
    assert (home / "logged-out").read_text() == "git.example\n"
    assert not list(Path(home / ".docker").glob("wharfline-run-*"))


def test_a_script_run_uses_one_folder_from_login_to_cleanup(monkeypatch):
    import asyncio

    from app import runner

    ran: list[tuple[str, str]] = []

    class Conn:
        def __init__(self, t):
            pass

        async def run(self, out, command, stdin=None, echo=True, timeout=0):
            ran.append((command, stdin or ""))
            return 0

    async def connected(plan, out):
        return plan.targets

    monkeypatch.setattr(executor, "AgentConn", Conn)
    monkeypatch.setattr(executor, "connect_agents", connected)
    monkeypatch.setattr(executor, "docker_dir", lambda no: f'"$HOME/.docker/run-{no}"')
    script = [{"name": "받기", "run": "docker compose pull"}]
    plan = executor.Plan(no=990002, kind="script", job_name="t", steps=executor.script_steps({"script": script}, False, True),
                         targets=[executor.Target(7003, "web-1", "10.0.0.5", 22, "deploy", "web", None)], run_user="deploy",
                         script=script, registries=[executor.Registry(host="git.example", user="u", password="tok")])
    runner.live[plan.no] = {"events": [], "done": False, "cancelled": False}
    try:
        assert asyncio.run(executor._run_script(plan, executor.Out(plan)))
    finally:
        runner.live.pop(plan.no)
    setup, login, step, cleanup = ran
    use = 'export DOCKER_CONFIG="$HOME/.docker/run-990002"'
    assert "mkdir" in setup[0] and login[0].startswith(f"{use}; docker login git.example") and login[1] == "tok\n"
    assert step[1].startswith(f"{use}\n") and "docker compose pull" in step[1]
    assert cleanup[0].endswith('rm -rf "$HOME/.docker/run-990002"')
