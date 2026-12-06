"""Reading a repo for the job form: the files deploying needs come first, so a big repo still shows its compose file."""

import asyncio
import subprocess

from app import executor, repodetect


def _repo(tmp_path, files: dict[str, str]) -> str:
    root = tmp_path / "repo"
    for path, content in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(content)
    git = ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    return str(root)


def _read(url: str) -> list[str]:
    files, _ = asyncio.run(executor.read_repo_files({"url": url, "auth": "none", "kind": "git", "key": None}, "main"))
    return [f["path"] for f in files]


def test_a_big_repo_still_shows_its_compose_file(tmp_path):
    files = {"Dockerfile": "FROM node:20\n", "docker-compose.yaml": "services:\n  web:\n    image: ghcr.io/acme/app:${APP_TAG}\n",
             ".env.example": "APP_TAG=\n", "deploy/nginx.conf": "server {}\n"}
    files |= {f"backend/src/m{i}.py": f"x = {i}\n" for i in range(600)}  # sorts before docker-compose.yaml
    files |= {f"node_modules/pkg{i}/index.js": "x\n" for i in range(50)}
    url = _repo(tmp_path, files)
    paths = _read(url)
    assert len(paths) == executor.MAX_REPO_FILES
    assert {"Dockerfile", "docker-compose.yaml", ".env.example", "deploy/nginx.conf"} <= set(paths)
    assert not any(p.startswith("node_modules/") for p in paths)
    assert paths == sorted(paths)  # still in path order for whoever reads them
    files_read, _ = asyncio.run(executor.read_repo_files({"url": url, "auth": "none", "kind": "git", "key": None}, "main"))
    assert repodetect.detect(files_read, "https://git.example/acme/app")["kind"] == "compose"


def test_yaml_deep_down_still_comes_before_other_files(tmp_path):
    files = {f"src/a{i}.ts": "x\n" for i in range(500)} | {"infra/k8s/prod/app.yaml": "kind: Deployment\n"}
    assert "infra/k8s/prod/app.yaml" in _read(_repo(tmp_path, files))
