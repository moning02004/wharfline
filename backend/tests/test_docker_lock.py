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


# A docker that refuses a prune while "another" runs: busy N times, then it prunes.
FAKE_DOCKER = """#!/bin/sh
n=$(cat "$STATE" 2>/dev/null || echo 0)
case "$*" in
  *prune*)
    if [ "$n" -lt "$BUSY" ]; then echo $((n + 1)) > "$STATE"
      echo "Error response from daemon: a prune operation is already running" >&2; exit 1; fi
    echo "Total reclaimed space: 0B";;
  *) echo "ran: $*";;
esac
"""


@pytest.mark.skipif(not SH, reason="needs sh")
@pytest.mark.parametrize("busy, says", [(2, "Total reclaimed space"), (99, "이번 정리는 건너뛰어요")])
def test_a_prune_refused_by_another_prune_tries_again_then_lets_the_deploy_through(tmp_path, monkeypatch, busy, says):
    monkeypatch.setattr(executor, "DOCKER_LOCK", (tmp_path / "docker.lock").as_posix())
    monkeypatch.setattr(executor, "PRUNE_PAUSE", 0)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text(FAKE_DOCKER, newline="\n")
    (bin_ / "docker").chmod(0o755)
    step = "docker image prune -f\necho after\n"
    script = executor.docker_lock(step) + executor.script_text({}, step)
    env = {"PATH": f"{bin_.as_posix()}:/usr/bin:/bin", "STATE": (tmp_path / "n").as_posix(), "BUSY": str(busy)}
    r = subprocess.run([SH, "-s"], input=script, capture_output=True, text=True, encoding="utf-8", env=env, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    assert says in r.stdout and r.stdout.strip().endswith("after")


@pytest.mark.skipif(not SH, reason="needs sh")
def test_other_docker_failures_still_fail_the_step(tmp_path, monkeypatch):
    monkeypatch.setattr(executor, "DOCKER_LOCK", (tmp_path / "docker.lock").as_posix())
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text('#!/bin/sh\necho "Cannot connect to the Docker daemon" >&2\nexit 1\n', newline="\n")
    (bin_ / "docker").chmod(0o755)
    step = "docker image prune -f\necho after\n"
    r = subprocess.run([SH, "-s"], input=executor.docker_lock(step) + executor.script_text({}, step), capture_output=True,
                       text=True, encoding="utf-8", env={"PATH": f"{bin_.as_posix()}:/usr/bin:/bin"}, timeout=30)
    assert r.returncode == 1 and "after" not in r.stdout


# A docker whose pull loses a layer the first LOST times (a prune outside Wharfline removed it while unpacking).
FAKE_PULL = """#!/bin/sh
n=$(cat "$STATE" 2>/dev/null || echo 0)
case "$*" in
  *pull*)
    echo "922c0822c8dd Extracting 7B"
    if [ "$n" -lt "$LOST" ]; then echo $((n + 1)) > "$STATE"
      echo "failed to extract layer (application/vnd.oci.image.layer.v1.tar+gzip sha256:922c) to overlayfs: failed to Lchown: no such file or directory" >&2; exit 1; fi
    echo "Pulled";;
  *) echo "ran: $*";;
esac
"""


def _pull(tmp_path, monkeypatch, lost: int, docker: str = FAKE_PULL):
    monkeypatch.setattr(executor, "DOCKER_LOCK", (tmp_path / "docker.lock").as_posix())
    monkeypatch.setattr(executor, "PULL_PAUSE", 0)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text(docker, newline="\n")
    (bin_ / "docker").chmod(0o755)
    step = "docker compose pull\necho after\n"
    env = {"PATH": f"{bin_.as_posix()}:/usr/bin:/bin", "STATE": (tmp_path / "n").as_posix(), "LOST": str(lost)}
    return subprocess.run([SH, "-s"], input=executor.docker_lock(step) + executor.script_text({}, step), capture_output=True,
                          text=True, encoding="utf-8", env=env, timeout=30)


@pytest.mark.skipif(not SH, reason="needs sh")
def test_a_pull_that_lost_a_layer_pulls_again(tmp_path, monkeypatch):
    r = _pull(tmp_path, monkeypatch, lost=2)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("다시 받을게요") == 2 and "Pulled" in r.stdout and r.stdout.strip().endswith("after")


@pytest.mark.skipif(not SH, reason="needs sh")
def test_a_pull_that_keeps_losing_layers_fails_after_three_tries(tmp_path, monkeypatch):
    r = _pull(tmp_path, monkeypatch, lost=99)
    assert r.returncode == 1 and "after" not in r.stdout
    assert r.stdout.count("Extracting") == executor.PULL_TRIES


@pytest.mark.skipif(not SH, reason="needs sh")
def test_a_pull_that_fails_otherwise_is_not_tried_again(tmp_path, monkeypatch):
    r = _pull(tmp_path, monkeypatch, lost=0, docker='#!/bin/sh\necho "pull access denied, repository does not exist"\nexit 1\n')
    assert r.returncode == 1 and "다시 받을게요" not in r.stdout and "after" not in r.stdout


def test_a_layers_progress_is_logged_once_every_few_seconds(monkeypatch):
    """docker pull without a terminal prints every bit of progress; the log keeps a little of it and every other line."""
    got: list[str] = []
    monkeypatch.setattr(executor.Out, "__init__", lambda self, plan: None)
    out = executor.Out(None)
    out.plan, out._progress = type("P", (), {"no": 1, "secrets": []})(), {}
    out.runner = type("R", (), {"_emit": staticmethod(lambda no, ev: got.append(ev["text"]))})
    clock = iter([100.0, 101.0, 102.0, 106.0, 106.5])
    monkeypatch.setattr(executor.time, "time", lambda: next(clock))
    for text in ["  [prod3]  73eca59bd887 Extracting 30B"] * 3 + ["  [prod3]  73eca59bd887 Extracting 31B", "  [prod3]  aaaaaaaaaaaa Downloading 1MB"]:
        out.line("out", text)
    for text in ["  [prod3]  73eca59bd887 Pull complete", "  [prod3] failed to extract layer"]:
        out.line("err", text)
    assert got == ["  [prod3]  73eca59bd887 Extracting 30B", "  [prod3]  73eca59bd887 Extracting 31B", "  [prod3]  aaaaaaaaaaaa Downloading 1MB",
                   "  [prod3]  73eca59bd887 Pull complete", "  [prod3] failed to extract layer"]
