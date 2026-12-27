"""Docker build: put the collections of ansible-collections.yml in a folder. Same file in backend/ and agent/.

    python install_collections.py ansible-collections.yml /usr/share/ansible/collections

Ansible Galaxy first. When it stays away (it was down for hours on 2026-12-27, and no release could be built), the same versions
come from their GitHub repos. A version there is a commit, so a tag that is moved later changes nothing.
"""

import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

import yaml

TRIES, PAUSE = 3, 15  # seconds, longer each time
# collection: (repo under github.com/ansible-collections, version, the commit of that version's tag). A new version in
# ansible-collections.yml needs its line here: git ls-remote --tags https://github.com/ansible-collections/<repo>.git
GITHUB = {
    "ansible.posix": ("ansible.posix", "1.6.2", "31376a3ee6bda4ff735ce43bf76e808a6593873f"),
    "community.general": ("community.general", "9.5.4", "2ffbfef2ffc932476847a3e7432fddaa919d172b"),
    "community.docker": ("community.docker", "3.13.6", "3afaf45d073a19b9206b153bc3639d844591b93e"),
    "community.library_inventory_filtering_v1": ("community.library_inventory_filtering", "1.1.5", "5f70dd8678885157cb186e8b64382a30cab3e12f"),
}


def wanted(file: Path) -> dict[str, str]:
    return {c["name"]: c["version"] for c in yaml.safe_load(file.read_text(encoding="utf8"))["collections"]}


def again(what: str, do) -> bool:
    for n in range(1, TRIES + 1):
        try:
            do()
            return True
        except (OSError, subprocess.CalledProcessError, tarfile.TarError) as e:
            print(f"{what}: try {n} of {TRIES} failed: {e}", flush=True)
            if n < TRIES:
                time.sleep(PAUSE * n)
    return False


def galaxy(target: Path, *what: str) -> None:
    subprocess.run(["ansible-galaxy", "collection", "install", *what, "-p", str(target)], check=True)


def from_galaxy(file: Path, target: Path) -> None:
    shutil.rmtree(target, ignore_errors=True)
    galaxy(target, "-r", str(file))


def from_github(name: str, version: str, target: Path) -> None:
    repo, known, commit = GITHUB.get(name, ("", "", ""))
    if known != version:
        sys.exit(f"{name} {version} has no commit in GITHUB (install_collections.py)")
    with tempfile.TemporaryDirectory() as tmp:
        with urllib.request.urlopen(f"https://codeload.github.com/ansible-collections/{repo}/tar.gz/{commit}", timeout=120) as r:
            tarfile.open(fileobj=io.BytesIO(r.read())).extractall(tmp, filter="data")
        # --no-deps: every collection is listed, so Galaxy isn't asked for anything
        galaxy(target, str(next(Path(tmp).iterdir())), "--no-deps", "--force")


def installed(target: Path) -> dict[str, str]:
    infos = [json.loads(f.read_text(encoding="utf8"))["collection_info"] for f in target.glob("ansible_collections/*/*/MANIFEST.json")]
    return {f"{i['namespace']}.{i['name']}": i["version"] for i in infos}


def main(file: Path, target: Path) -> None:
    want = wanted(file)
    if not again("Ansible Galaxy", lambda: from_galaxy(file, target)):
        print("Ansible Galaxy doesn't answer: taking the same versions from GitHub", flush=True)
        shutil.rmtree(target, ignore_errors=True)
        for name, version in want.items():
            if not again(f"{name} from GitHub", lambda name=name, version=version: from_github(name, version, target)):
                sys.exit(f"{name} {version}: neither Ansible Galaxy nor GitHub has it")
    if (got := installed(target)) != want:
        sys.exit(f"wanted {want}, got {got}")
    print("installed:", ", ".join(f"{n} {v}" for n, v in sorted(got.items())))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
