"""배포 방식 (app/composeup.py): which steps can take everything down first, and what the servers then really run."""

import os
import shutil
import subprocess

import pytest

from app import composeup

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(not SH, reason="needs sh")


def _steps(*runs: str) -> list[dict]:
    return [{"name": f"s{i}", "run": r} for i, r in enumerate(runs)]


@pytest.mark.parametrize("run,down", [
    ("docker compose up -d --remove-orphans", True),
    ("cd /srv/app && docker compose -f app.yml --env-file .env up -d", True),
    ("sudo docker-compose up -d >/dev/null 2>&1", True),
    ("TAG=v1 docker compose \\\n  -p shop \\\n  up -d", True),
    ("docker compose up -d api", False),  # what else is down would stay down
    ("docker compose up -d --scale api=2 -t 5", True),
    ("docker compose up -d db\ndocker compose up -d", True),
])
def test_which_steps_can(run, down):
    script = _steps("docker compose pull", run)
    assert composeup.uses(script) and composeup.can_down(script) is down


@pytest.mark.parametrize("run", ["docker compose exec app up", "# docker compose up -d", "docker run nginx", "docker compose upgrade", "echo hi"])
def test_steps_without_compose(run):
    assert not composeup.can_down(_steps(run))


def test_the_way_of_a_run():
    script = _steps("docker compose up -d")
    assert composeup.mode_of({"script": script}) == "replace"
    assert composeup.mode_of({"script": script, "upMode": "down"}) == "down"
    assert composeup.mode_of({"script": script, "upMode": "down"}, "replace") == "replace"
    assert composeup.mode_of({"script": _steps("echo hi")}, "down") is None


def test_only_the_step_with_up_changes():
    script = _steps("docker compose pull", "docker compose up -d --remove-orphans", "docker image prune -f")
    out = composeup.with_down(script)
    assert [out[0], out[2]] == [script[0], script[2]]
    assert out[1]["show"] == "docker compose down --remove-orphans && docker compose up -d --remove-orphans"
    assert out[1]["run"].endswith("&& docker compose up -d --remove-orphans")


def _run(tmp_path, up: str = "docker compose up -d", **answers) -> tuple[int, str, list[str]]:
    """Run the changed step against a docker that writes down what it was asked."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    a = {"image": "0", "pull": "0", "mounts": "web shop_data", "config": "0", "down": "0"} | answers
    (bin_ / "docker").write_bytes(f"""#!/bin/sh
echo "$*" >> calls
case "$*" in
  *"config -q") exit {a['config']} ;;
  *"config --images") echo shop/web:v2 ;;
  "image inspect"*) exit {a['image']} ;;
  *"pull -q") exit {a['pull']} ;;
  *"ps -aq") echo abc ;;
  inspect*) echo "{a['mounts']}" ;;
  *down*) exit {a['down']} ;;
esac
""".encode())
    (bin_ / "docker").chmod(0o755)
    st = composeup.with_down(_steps(up))[0]
    r = subprocess.run([SH, "-e", "-s"], input=f'PATH="$(cd "$BIN" && pwd):$PATH"; export PATH; cd "$BIN/.."\n{st["pre"]}{st["run"]}\n'.encode(), capture_output=True,
                       env={**os.environ, "BIN": str(bin_).replace("\\", "/")}, timeout=50)
    return r.returncode, r.stdout.decode(), (tmp_path / "calls").read_text().splitlines()


def _acts(calls: list[str]) -> list[str]:
    return [c for c in calls if any(w in c.split() for w in ("down", "stop", "up", "pull", "rm"))]


@needs_sh
def test_down_then_up_and_never_the_volumes(tmp_path):
    rc, said, calls = _run(tmp_path, "docker compose -f app.yml up -d --remove-orphans")
    assert rc == 0 and _acts(calls) == ["compose -f app.yml down --remove-orphans", "compose -f app.yml up -d --remove-orphans"]
    assert "지우지 않아요" in said


@pytest.mark.parametrize("up", ["docker compose up -d", "docker compose up -d -V", "sudo docker-compose up -d --remove-orphans"])
def test_no_script_ever_deletes_a_volume(up):
    st = composeup.with_down(_steps(up))[0]
    added = st["pre"] + st["run"].replace(up, "")
    for word in (" -v", "--volumes", "volume rm", "volume prune", "--rmi", " rm "):
        assert word not in added


@needs_sh
def test_nothing_goes_down_without_the_new_image(tmp_path):
    rc, said, calls = _run(tmp_path, image="1", pull="1")
    assert rc == 1 and _acts(calls) == ["compose pull -q"] and "아무것도 내리지 않았어요" in said


@needs_sh
def test_nothing_goes_down_with_a_file_that_cannot_be_read(tmp_path):
    rc, _, calls = _run(tmp_path, config="1")
    assert rc == 1 and _acts(calls) == []


@needs_sh
def test_a_volume_without_a_name_is_carried_over(tmp_path):
    rc, said, calls = _run(tmp_path, mounts="db " + "0a" * 32)
    assert rc == 0 and _acts(calls) == ["compose stop", "compose up -d --force-recreate", "compose up -d"] and ": db" in said


@needs_sh
def test_what_is_down_comes_back_even_when_down_had_trouble(tmp_path):
    rc, _, calls = _run(tmp_path, down="1")
    assert rc == 0 and _acts(calls)[-1] == "compose up -d"
