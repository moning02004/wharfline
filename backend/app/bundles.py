"""File bundles for SSH script jobs: a docker-compose.yaml, or a zip of files (a Kubernetes yaml set, a Makefile...).

The files are stored with the job and uploaded to SERVICE_PATH before the script runs. Only text files
are kept. A `.env` file is never stored: its variables move to the job's environment variables instead.
"""

from __future__ import annotations

import io
import re
import stat
import zipfile

from fastapi import HTTPException

from . import store as s

MAX_FILES = 200
MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # the zip itself
PART_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")
SKIP_PARTS = {"__MACOSX", ".git"}
SKIP_NAMES = {".DS_Store", "Thumbs.db"}
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# The file names docker compose finds on its own, in its order of preference.
COMPOSE_NAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
DEFAULT_COMPOSE = "docker-compose.yml"


def is_compose_name(path: str) -> bool:
    return path.replace("\\", "/").rsplit("/", 1)[-1].lower() in COMPOSE_NAMES


def project_name(text: str) -> str:
    """How docker compose turns a name into a project name: lowercase, only a-z 0-9 _ -, starting with a letter or digit."""
    name = re.sub(r"[^a-z0-9_-]", "", text.lower())
    return name.lstrip("_-") or "app"


# Services that keep data: replacing them with a second copy side by side is not what docker rollout is for.
DATA_SERVICES = {"db", "database", "postgres", "postgresql", "mysql", "mariadb", "mongo", "mongodb", "redis", "valkey",
                 "rabbitmq", "kafka", "zookeeper", "elasticsearch", "opensearch", "minio", "etcd", "memcached"}
ROLLOUT_LABEL = "wharfline.rollout"


def _labels(svc: dict) -> dict[str, str]:
    raw = svc.get("labels") or {}
    if isinstance(raw, list):
        return dict(str(x).split("=", 1) if "=" in str(x) else (str(x), "") for x in raw)
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _fixed_host_port(p) -> bool:
    """A port mapping that pins a host port: "8080:80", "127.0.0.1:8080:80", {published: 8080}. "80" alone does not."""
    if isinstance(p, dict):
        return bool(p.get("published"))
    text = str(p).split("/", 1)[0]
    return ":" in text


def rollout_choice(name: str, svc: dict) -> tuple[bool, str | None]:
    """(replace with docker rollout, why not). The label wharfline.rollout: "true"/"false" decides when present."""
    label = _labels(svc).get(ROLLOUT_LABEL, "").strip().lower()
    if label in ("true", "1", "yes"):
        return True, None
    if label in ("false", "0", "no"):
        return False, f"라벨 {ROLLOUT_LABEL}: false"
    if svc.get("profiles"):
        return False, "프로필이 붙은 서비스"
    if svc.get("container_name"):
        return False, "container_name이 있어요"
    if any(_fixed_host_port(p) for p in svc.get("ports") or []):
        return False, "호스트 포트를 고정했어요"
    if not svc.get("image") and not svc.get("build"):
        return False, "image도 build도 없어요"
    image = str(svc.get("image") or "").rsplit("/", 1)[-1].split(":", 1)[0].split("@", 1)[0].lower()
    if name.lower() in DATA_SERVICES or image in DATA_SERVICES:
        return False, "데이터를 가진 서비스로 보여요"
    return True, None


def rollout_services(files: list[dict]) -> list[str]:
    """$ROLLOUT_SERVICES: the services of the top-level compose file docker rollout can replace, in file order.
    Its override file (compose.override.yaml next to compose.yaml …), which docker compose reads with it, counts too."""
    import yaml

    def load(path: str) -> dict | None:
        f = next((x for x in files if x.get("path", "").lower() == path), None)
        if not f:
            return None
        try:
            doc = yaml.safe_load(f.get("content") or "") or {}
        except yaml.YAMLError:
            return {}
        return doc if isinstance(doc, dict) else {}

    for name in COMPOSE_NAMES:  # docker compose's own order of preference
        doc = load(name)
        if doc is None:
            continue
        services = doc.get("services")
        if not isinstance(services, dict):
            return []
        stem, ext = name.rsplit(".", 1)
        override = next((d for d in (load(f"{stem}.override.yaml"), load(f"{stem}.override.yml")) if d), {}) if ext else {}
        extra = override.get("services") if isinstance(override.get("services"), dict) else {}
        merged = {n: {**(svc if isinstance(svc, dict) else {}), **(extra.get(n) if isinstance(extra.get(n), dict) else {})}
                  for n, svc in services.items()}
        return [str(n) for n, svc in merged.items() if rollout_choice(str(n), svc)[0]]
    return []


def compose_preview(content: str, default_project: str) -> dict:
    """What `docker compose up` would start: each service with its image, container names, replicas, ports.

    Container names follow compose: container_name if set, else <project>-<service>-<n>. The project is the file's
    top-level `name:`, else the folder it runs in. Values with ${VARS} are shown as written (filled at deploy time).
    """
    import yaml

    try:
        doc = yaml.safe_load(content) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" ({mark.line + 1}번째 줄)" if mark else ""
        return {"ok": False, "error": f"YAML을 읽지 못했어요{where}: {getattr(e, 'problem', None) or e}", "project": "", "services": []}
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) or not doc["services"]:
        return {"ok": False, "error": "services: 아래에 서비스가 없어요.", "project": "", "services": []}
    named = doc.get("name")
    project = project_name(str(named)) if isinstance(named, str) and "${" not in named else project_name(default_project)
    services = []
    for name, svc in doc["services"].items():
        svc = svc if isinstance(svc, dict) else {}
        deploy = svc.get("deploy") if isinstance(svc.get("deploy"), dict) else {}
        replicas = deploy.get("replicas", svc.get("scale", 1))
        replicas = replicas if isinstance(replicas, int) and 0 <= replicas <= 50 else 1
        fixed = svc.get("container_name")
        if fixed:
            containers = [str(fixed)]
        else:
            containers = [f"{project}-{name}-{i}" for i in range(1, replicas + 1)]
        ports = []
        for p in svc.get("ports") or []:
            if isinstance(p, dict):
                ports.append(f"{p.get('published', '')}:{p.get('target', '')}".strip(":"))
            else:
                ports.append(str(p))
        deps = svc.get("depends_on") or []
        build = svc.get("build")
        rollout, why = rollout_choice(str(name), svc)
        services.append({
            "name": str(name),
            "image": str(svc.get("image") or ""),
            "build": bool(build),
            "containers": containers,
            "replicas": 1 if fixed else replicas,
            "ports": ports,
            "dependsOn": list(deps.keys()) if isinstance(deps, dict) else [str(d) for d in deps],
            "profiles": [str(p) for p in svc.get("profiles") or []],
            "rollout": rollout,
            "rolloutWhy": why,
            "warning": "container_name이 있어서 1개만 띄울 수 있어요" if fixed and replicas > 1 else
                       ("image도 build도 없어요" if not svc.get("image") and not build else None),
        })
    return {"ok": True, "error": None, "project": project, "services": services,
            "rollout": [x["name"] for x in services if x["rollout"]]}


def compose_services(files: list[dict] | None) -> list[dict] | None:
    """[{name, needs: the services it depends on, optional: only started with a profile}] of a job's compose files, in file order.
    None when they can't be told from here: no compose file among them, one that can't be read, or one that takes in others."""
    import yaml

    out: dict[str, dict] = {}
    for f in files or []:
        if not f["path"].lower().endswith((".yml", ".yaml")):
            continue
        try:
            doc = yaml.safe_load(f["content"])
        except yaml.YAMLError:
            return None
        if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
            if isinstance(doc, dict) and "include" in doc:
                return None
            continue
        if "include" in doc:
            return None
        for name, svc in doc["services"].items():
            svc = svc if isinstance(svc, dict) else {}
            got = out.setdefault(str(name), {"name": str(name), "needs": [], "optional": False})
            deps = svc.get("depends_on") or []
            needs = [str(d) for d in deps] if isinstance(deps, (list, dict)) else []
            needs += [str(x).partition(":")[0] for x in svc.get("links") or [] if isinstance(svc.get("links"), list)]
            if str(svc.get("network_mode") or "").startswith("service:"):
                needs.append(str(svc["network_mode"])[8:])
            got["needs"] += [n for n in dict.fromkeys(needs) if n not in got["needs"]]
            got["optional"] = got["optional"] or bool(svc.get("profiles"))
    return list(out.values()) or None


# Settings that hand a container (or pod) control of the server. Shown as warnings: they can be on purpose.
RISKY: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"privileged:\s*true"), "privileged: true (컨테이너가 서버 전체 권한을 가져요)"),
    (re.compile(r"docker\.sock"), "docker.sock 마운트 (서버의 Docker를 마음대로 쓸 수 있어요)"),
    (re.compile(r"network_mode:\s*[\"']?host"), "network_mode: host"),
    (re.compile(r"pid:\s*[\"']?host"), "pid: host"),
    (re.compile(r"cap_add:"), "cap_add (추가 권한)"),
    (re.compile(r"hostPath:"), "hostPath (서버 디스크를 직접 마운트해요)"),
    (re.compile(r"hostNetwork:\s*true"), "hostNetwork: true"),
    (re.compile(r"hostPID:\s*true"), "hostPID: true"),
]


def clean_path(raw: str) -> str | None:
    """A safe relative path inside SERVICE_PATH, or None if the path can't be used."""
    p = raw.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    if not p or p.startswith("/") or "\x00" in p:
        return None
    parts = [x for x in p.split("/") if x]
    if not parts or any(x in (".", "..") or not PART_RE.match(x) for x in parts):
        return None
    return "/".join(parts)


def is_env_file(path: str) -> bool:
    return path.rsplit("/", 1)[-1] == ".env"


def parse_env(text: str) -> list[list[str]]:
    """KEY=VALUE lines (comments, `export`, quotes allowed): store.env_line, with only lines whose key is a valid name."""
    out: list[list[str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        kv = s.env_line(line)
        if kv and ENV_KEY_RE.match(kv[0]):
            out.append(list(kv))
    return out


def risky_warnings(path: str, content: str) -> list[dict[str, str]]:
    return [{"path": path, "message": msg} for rx, msg in RISKY if rx.search(content)]


def _strip_common_root(entries: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    """A zip of a folder ("k8s/01_ns.yaml", "k8s/02_...") keeps the files, not the folder."""
    roots = {p.split("/", 1)[0] for p, _ in entries}
    if len(roots) == 1 and all("/" in p for p, _ in entries):
        return [(p.split("/", 1)[1], b) for p, b in entries]
    return entries


def parse_upload(name: str, data: bytes, playbook: bool = False) -> dict:
    """Read an uploaded file or zip. Returns files to keep, .env variables, dropped entries and warnings.

    playbook: an Ansible playbook set. A .env is left out instead of becoming environment variables,
    and so is anything that looks like a private key (a zip or folder of a repo can carry one).
    """
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "파일이 너무 커요. 5MB까지 올릴 수 있어요.")
    entries: list[tuple[str, bytes]] = []
    dropped: list[dict[str, str]] = []
    if name.lower().endswith(".zip"):
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as e:
            raise HTTPException(400, "zip 파일을 열 수 없어요.") from e
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_FILES * 2:
            raise HTTPException(400, f"zip 안의 파일이 너무 많아요. {MAX_FILES}개까지 올릴 수 있어요.")
        for info in infos:
            parts = info.filename.replace("\\", "/").split("/")
            if SKIP_PARTS & set(parts) or parts[-1] in SKIP_NAMES:
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                dropped.append({"path": info.filename, "reason": "링크 파일은 올릴 수 없어요"})
                continue
            if info.file_size > MAX_FILE_BYTES:
                dropped.append({"path": info.filename, "reason": "512KB가 넘는 파일이에요"})
                continue
            # Windows zip tools (PowerShell Compress-Archive) write "folder\file": use / so the folder is stripped
            entries.append((info.filename.replace("\\", "/"), zf.read(info)))
        entries = _strip_common_root(entries)
    else:
        entries = [(name.replace("\\", "/").rsplit("/", 1)[-1], data)]
    return _keep(entries, dropped, playbook)


def parse_folder(entries: list[tuple[str, bytes]], playbook: bool = False) -> dict:
    """A folder picked in the browser: (relative path, bytes) per file, each path starting with the folder name."""
    if len(entries) > MAX_FILES * 2:
        raise HTTPException(400, f"폴더 안의 파일이 너무 많아요. {MAX_FILES}개까지 올릴 수 있어요.")
    if sum(len(b) for _, b in entries) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "폴더가 너무 커요. 모두 합쳐 5MB까지 올릴 수 있어요.")
    kept: list[tuple[str, bytes]] = []
    dropped: list[dict[str, str]] = []
    for raw, blob in entries:
        parts = raw.replace("\\", "/").split("/")
        if SKIP_PARTS & set(parts) or parts[-1] in SKIP_NAMES:
            continue
        if len(blob) > MAX_FILE_BYTES:
            dropped.append({"path": raw, "reason": "512KB가 넘는 파일이에요"})
            continue
        kept.append((raw.replace("\\", "/"), blob))
    return _keep(_strip_common_root(kept), dropped, playbook)


PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


def _keep(entries: list[tuple[str, bytes]], dropped: list[dict[str, str]], playbook: bool) -> dict:
    """The text files to keep from an upload, and what was left out and why."""
    files: list[dict] = []
    env: list[list[str]] = []
    warnings: list[dict[str, str]] = []
    total = 0
    for raw, blob in entries:
        path = clean_path(raw)
        if not path:
            dropped.append({"path": raw, "reason": "쓸 수 없는 경로예요"})
            continue
        try:
            text = blob.decode("utf-8")
        except UnicodeDecodeError:
            dropped.append({"path": path, "reason": "텍스트 파일만 올릴 수 있어요"})
            continue
        if playbook and PRIVATE_KEY.search(text):
            dropped.append({"path": path, "reason": "개인키로 보여서 올리지 않았어요"})
            continue
        if is_env_file(path):
            if playbook:
                dropped.append({"path": path, "reason": ".env는 올리지 않아요 (비밀 값은 비밀 변수에 넣어요)"})
                continue
            env += parse_env(text)
            dropped.append({"path": path, "reason": "환경 변수로 옮겼어요"})
            continue
        if len(blob) > MAX_FILE_BYTES:
            dropped.append({"path": path, "reason": "512KB가 넘는 파일이에요"})
            continue
        total += len(blob)
        if total > MAX_TOTAL_BYTES or len(files) >= MAX_FILES:
            raise HTTPException(400, f"파일이 너무 많거나 커요. {MAX_FILES}개, 모두 합쳐 2MB까지예요.")
        files.append({"path": path, "size": len(blob), "content": text})
        warnings += risky_warnings(path, text)
    files.sort(key=lambda f: f["path"])
    return {"files": files, "env": env, "dropped": dropped, "warnings": warnings}


def check_files(files: list[dict]) -> list[dict[str, str]]:
    """Validate files sent with a job save. Returns [{path, content}] sorted by path."""
    if len(files) > MAX_FILES:
        raise HTTPException(400, f"파일은 {MAX_FILES}개까지 올릴 수 있어요.")
    out: dict[str, str] = {}
    total = 0
    for f in files:
        path = clean_path(str(f.get("path", "")))
        content = str(f.get("content", ""))
        if not path:
            raise HTTPException(400, f"쓸 수 없는 파일 경로예요: {f.get('path')}")
        if is_env_file(path):
            raise HTTPException(400, ".env는 파일로 올리지 않아요. 환경 변수 단계에 넣어 주세요.")
        size = len(content.encode())
        if size > MAX_FILE_BYTES:
            raise HTTPException(400, f"{path}이(가) 512KB를 넘어요.")
        total += size
        if path in out:
            raise HTTPException(400, f"{path}이(가) 두 번 들어 있어요.")
        out[path] = content
    if total > MAX_TOTAL_BYTES:
        raise HTTPException(400, "파일은 모두 합쳐 2MB까지 올릴 수 있어요.")
    bad = image_line_problem([{"path": p, "content": c} for p, c in out.items()])
    if bad:
        raise HTTPException(400, bad)
    for path, content in out.items():
        for value in IMAGE_LINE.findall(content):
            host = value.split("/", 1)[0].lower() if "/" in value else ""
            if host in REGISTRY_TYPOS:
                raise HTTPException(400, f"{path}의 {value}: {host}는 {REGISTRY_TYPOS[host]}의 오타 같아요. 이 주소로는 이미지를 받을 수 없어요.")
    return [{"path": p, "content": out[p]} for p in sorted(out)]


def image_line_problem(files: list[dict]) -> str | None:
    """An `image:` line with something after its value (not a comment), e.g. a leftover
    ` WHARFLINE_VERSION in .env}` — docker compose would fail with "invalid reference format"."""
    for f in files:
        for n, line in enumerate(str(f.get("content", "")).splitlines(), 1):
            m = IMAGE_LINE.match(line)
            if not m:
                continue
            rest = line[m.end():]
            quote = re.match(r"""^\s*-?\s*image:\s*(["'])""", line)
            if quote and rest.startswith(quote.group(1)):
                rest = rest[1:]
            rest = rest.strip()
            if rest and not rest.startswith("#"):
                return f"{f.get('path')} {n}번째 줄의 이미지 뒤에 \"{rest}\"가 붙어 있어요. 지우거나 이미지 이름을 고쳐 주세요."
    return None


# Registry hosts that are easy to mistype; pulls from them fail on every server.
REGISTRY_TYPOS = {"ghrc.io": "ghcr.io", "gchr.io": "ghcr.io", "ghcr.com": "ghcr.io", "gcr.com": "gcr.io", "docker.com": "docker.io"}


# The value of an `image:` line; a ${...} may hold spaces (`${V:?set V in .env}`).
IMAGE_LINE = re.compile(r"""^\s*-?\s*image:\s*["']?((?:\$\{[^}\n]*\}|[^\s"'#])+)""", re.M)
# A tag that is one variable: ${V}, ${V:-default}, ${V-default}, ${V:?message}, ${V?message}.
TAG_VAR = re.compile(r"^\$\{([A-Z_][A-Z0-9_]*)(?::?[-?][^}]*)?\}$")


def split_image(value: str) -> tuple[str, str | None]:
    """(ref, tag) of an image value; colons and slashes inside ${...} don't count."""
    plain = re.sub(r"\$\{[^}]*\}", lambda m: "x" * len(m.group(0)), value)
    colon = plain.find(":", plain.rfind("/") + 1)
    return (value[:colon], value[colon + 1:]) if colon >= 0 else (value, None)


def per_image_files(files: list[dict], extras: list[dict] | None) -> list[dict]:
    """이미지마다 버전: the image: lines of an image whose file variable other images read too (`web:${TAG}`) are
    pointed at the image's own variable (`web:${WEB_TAG}`, which the run exports), so each image gets its own version.
    Only the copy a run uploads changes; the job's files and the repo stay as written."""
    moves = {(x["ref"], x["fileVar"]): x["var"] for x in extras or [] if x.get("fileVar") and x.get("var")}
    if not moves:
        return files
    from .store import parse_image

    def fix(m: re.Match) -> str:
        value = m.group(1)
        ref, tag = split_image(value)
        tv = TAG_VAR.match(tag or "")
        if not tv or "${" in ref:
            return m.group(0)
        try:
            var = moves.get((parse_image(ref)[0], tv.group(1)))
        except Exception:  # noqa: BLE001 - not an image name Wharfline tracks
            return m.group(0)
        if not var:
            return m.group(0)
        start = m.start(1) - m.start(0)
        return m.group(0)[:start] + f"{ref}:${{{var}_TAG}}" + m.group(0)[start + len(value):]

    return [{**f, "content": IMAGE_LINE.sub(fix, f.get("content") or "")} for f in files]


def image_services(files: list[dict]) -> dict[str, list[str]]:
    """The services of compose / Kubernetes files that run each image whose version is picked at deploy time, by
    "<ref>|<variable>" (file_images: "" for ${IMAGE_TAG}, else the variable without _TAG). Compose services by name,
    Kubernetes ones by the workload's metadata.name; each once, in file order. The deploy dialog names versions so."""
    import yaml

    out: dict[str, list[str]] = {}

    def add(value: object, service: str) -> None:
        if not isinstance(value, str) or "@" in value:
            return
        ref, tag = split_image(value.strip())
        m = TAG_VAR.match(tag or "")
        if "${" in ref or not m:
            return
        try:
            from .store import parse_image

            ref = parse_image(ref)[0]
        except Exception:  # noqa: BLE001 - not an image name Wharfline can track
            return
        var = "" if m.group(1) == "IMAGE_TAG" else re.sub(r"_TAG$", "", m.group(1))
        names = out.setdefault(f"{ref}|{var}", [])
        if service and service not in names:
            names.append(service)

    def containers(node: object) -> list:
        """Containers anywhere under a workload's spec (Deployment, StatefulSet, Job, CronJob …)."""
        if isinstance(node, dict):
            found = node.get("containers") if isinstance(node.get("containers"), list) else []
            return found + [c for k, v in node.items() if k != "containers" for c in containers(v)]
        return [c for v in node for c in containers(v)] if isinstance(node, list) else []

    for f in files:
        if not str(f.get("path", "")).lower().endswith((".yml", ".yaml")):
            continue
        try:
            docs = list(yaml.safe_load_all(f.get("content") or ""))
        except yaml.YAMLError:
            continue
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if isinstance(doc.get("services"), dict):
                for name, svc in doc["services"].items():
                    if isinstance(svc, dict):
                        add(svc.get("image"), str(name))
            elif isinstance(doc.get("spec"), dict):
                name = str((doc.get("metadata") or {}).get("name") or "") if isinstance(doc.get("metadata"), dict) else ""
                for c in containers(doc["spec"]):
                    if isinstance(c, dict):
                        add(c.get("image"), name or str(c.get("name") or ""))
    return {k: v for k, v in out.items() if v}


def file_images(files: list[dict]) -> list[dict]:
    """Images named on `image:` lines of compose / Kubernetes files.

    Returns [{ref, var, literal, tagVar}]: `ghcr.io/x/api:${API_TAG}` -> var "API" (IMAGE_TAG -> var "" = the main image);
    a written tag (or none) -> var None and literal = that tag ("latest" when none). Names built from variables are skipped.
    tagVar is the variable the file reads, as written: `${APP_VERSION}` -> var "APP_VERSION", tagVar "APP_VERSION".
    """
    out: list[dict] = []
    seen: set[tuple] = set()
    for f in files:
        for value in IMAGE_LINE.findall(f.get("content", "")):
            if "@" in value:
                continue
            ref, tag = split_image(value)
            if "${" in ref:
                continue
            m = TAG_VAR.match(tag or "")
            item = {"ref": ref, "var": ("" if m.group(1) == "IMAGE_TAG" else re.sub(r"_TAG$", "", m.group(1))) if m else None,
                    "literal": None if m else (tag or "latest"), "tagVar": m.group(1) if m else None}
            key = (item["ref"], item["var"], item["literal"])
            if key not in seen:
                seen.add(key)
                out.append(item)
    return out


def job_image_services(files: list[dict] | None, extras: list[dict] | None) -> dict[str, list[str]]:
    """image_services, with each image of 이미지마다 버전 under its own variable too."""
    out = image_services(files or [])
    for x in extras or []:
        if x.get("fileVar"):
            key = "" if x["fileVar"] == "IMAGE_TAG" else re.sub(r"_TAG$", "", x["fileVar"])
            out[f"{x['ref']}|{x['var']}"] = out.get(f"{x['ref']}|{key}", [])
    return out


def outside(files: list[dict] | None, extras: list[dict] | None, image: str | None, services: list[str]) -> set[str]:
    """The variables ("" for the main image) whose images only services other than `services` run: 자동 배포할 서비스 leaves them be."""
    by = job_image_services(files, extras)
    pairs = ([(image, "")] if image else []) + [(x["ref"], x["var"]) for x in extras or [] if x.get("var")]
    return {v for ref, v in pairs if (names := by.get(f"{ref}|{v}")) and not set(names) & set(services)}
