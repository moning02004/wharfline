"""A prune on a server waits for the other runs' docker steps there (executor.docker_lock): a prune in the middle of
another run's pull deletes the layer it is unpacking (failed to extract layer … lchown … no such file)."""

import shutil
import subprocess
import time

import pytest

from app import executor


def test_which_steps_lock():
    assert executor.docker_lock("echo hi") == ""
    pull = executor.docker_lock('cd "$SERVICE_PATH"\ndocker compose pull')
    assert "flock -n -s 9" in pull
    for prune in ["docker image prune -f", "docker system prune -af", "cd x\ndocker builder prune -f\n"]:
        assert "flock -n -x 9" in executor.docker_lock(prune)
    # "prune" on another line than docker is not a prune
    assert "-s 9" in executor.docker_lock("docker compose up -d\necho prune")


SH = shutil.which("sh")
needs_flock = pytest.mark.skipif(not (SH and shutil.which("flock")), reason="needs sh and flock")


@needs_flock
def test_a_prune_waits_for_a_pull_and_pulls_share(tmp_path, monkeypatch):
    monkeypatch.setattr(executor, "DOCKER_LOCK", (tmp_path / "docker.lock").as_posix())

    def go(run: str, then: str) -> subprocess.Popen:
        p = subprocess.Popen([SH, "-s"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        p.stdin.write(executor.docker_lock(run) + then)
        p.stdin.close()
        return p

    pull = go("docker compose pull", "sleep 2\n")
    time.sleep(0.5)
    t = time.monotonic()
    other = go("docker pull x", "echo pulled\n")  # pulls share the lock
    assert other.stdout.read().strip() == "pulled"
    assert time.monotonic() - t < 1.5

    prune = go("docker image prune -f", "echo pruned\n")
    said = prune.stdout.read()
    assert "끝나면 정리할게요" in said and said.strip().endswith("pruned")
    assert time.monotonic() - t >= 1.0  # it waited for the pull
    assert pull.wait() == 0 and prune.wait() == 0


@needs_flock
def test_no_lock_file_no_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(executor, "DOCKER_LOCK", (tmp_path / "missing" / "docker.lock").as_posix())
    r = subprocess.run([SH, "-s"], input=executor.docker_lock("docker image prune -f") + "echo pruned\n",
                       capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert r.returncode == 0 and r.stdout.strip() == "pruned"
