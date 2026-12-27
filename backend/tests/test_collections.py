"""The Ansible collections baked into the images (install_collections.py)."""
import importlib.util
import subprocess
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
AGENT = BACKEND.parent / "agent"
spec = importlib.util.spec_from_file_location("install_collections", BACKEND / "install_collections.py")
ic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ic)
FILE = BACKEND / "ansible-collections.yml"


def test_every_pinned_version_can_come_from_github():
    assert ic.wanted(FILE) == {name: version for name, (_, version, _) in ic.GITHUB.items()}


@pytest.mark.skipif(not AGENT.exists(), reason="only the backend is here")
def test_the_agent_gets_the_same():
    assert (AGENT / "install_collections.py").read_text(encoding="utf8") == (BACKEND / "install_collections.py").read_text(encoding="utf8")
    assert ic.wanted(AGENT / "ansible-collections.yml") == ic.wanted(FILE)


def play(monkeypatch, up: int, got: dict | None = None):
    """Galaxy answers from the `up`th try on. Returns what was called."""
    calls: list = []

    def galaxy(*_):
        calls.append("galaxy")
        if len(calls) < up:
            raise subprocess.CalledProcessError(1, "ansible-galaxy")

    monkeypatch.setattr(ic, "from_galaxy", galaxy)
    monkeypatch.setattr(ic, "from_github", lambda name, *_: calls.append(name))
    monkeypatch.setattr(ic.time, "sleep", lambda _: None)
    monkeypatch.setattr(ic, "installed", lambda _: ic.wanted(FILE) if got is None else got)
    return calls


def test_galaxy_is_tried_again_before_github(monkeypatch, tmp_path):
    calls = play(monkeypatch, up=3)
    ic.main(FILE, tmp_path / "c")
    assert calls == ["galaxy"] * 3


def test_github_stands_in_when_galaxy_stays_away(monkeypatch, tmp_path):
    calls = play(monkeypatch, up=99)
    ic.main(FILE, tmp_path / "c")
    assert calls == ["galaxy"] * 3 + list(ic.GITHUB)


def test_another_version_fails_the_build(monkeypatch, tmp_path):
    play(monkeypatch, up=1, got={**ic.wanted(FILE), "ansible.posix": "1.6.3"})
    with pytest.raises(SystemExit):
        ic.main(FILE, tmp_path / "c")


def test_a_version_without_a_commit_is_not_guessed(tmp_path):
    with pytest.raises(SystemExit):
        ic.from_github("ansible.posix", "9.9.9", tmp_path)
