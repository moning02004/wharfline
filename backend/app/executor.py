"""Real deploy runner: runs a job against its servers and streams what happens.

Every server deploys through its Wharfline agent (agent/wharfline_agent.py): Wharfline keeps no SSH key.
The agent long-polls Wharfline; each task here goes on that server's queue (agenthub) sealed to the agent's
key, and the agent runs it on the server as the job's account, the way an SSH login would, streaming output.

Script and compose jobs: the job's files and .env are written into the service folder, then each step runs
in order on every server, as before. Playbook jobs: the repo is cloned (or copied) here, packed with the run's
variables and sent to each server's agent, which runs ansible-playbook against its own server (127.0.0.1) and
sends back any file the playbook fetched.

Secrets (registry token, .env values, secret variables) are decrypted when the run starts, travel only inside
sealed tasks, and are masked in every log line. The temp folder (playbook copy) is deleted when the run ends.

`runner` decides whether a run is real or simulated (tests and demos: WHARFLINE_SSH_SIMULATE=1 or
WHARFLINE_RUN_SIMULATE=1).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import secrets
import shutil
import signal
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import agentproto, bundles, composestate, composeup, registryclient
from . import verify as verifier
from . import crypto
from . import models as m
from . import playinspect
from . import store as s
from .agenthub import HUB, AgentError
from .db import SessionLocal
from .ops.failure import Tracker

Line = tuple[str, str]

AGENT_WAIT = float(os.environ.get("WHARFLINE_AGENT_WAIT", "20"))  # how long a run waits for an offline agent
STEP_TIMEOUT = 60 * 60.0  # one script step or one playbook run on one server
MAX_BUNDLE = 32 * 1024 * 1024  # a packed playbook folder
LINE_LIMIT = 1024 * 1024  # longest output line read from a process
MASK = "••••••••"
PLAYBOOK_STEPS = ["준비", "플레이북 가져오기", "서버 연결", "플레이북 실행", "마무리"]
# Shipped in the image at store.BUILTIN_URL; a checkout (local dev) uses backend/playbooks/builtin.
BUILTIN_FALLBACK = Path(__file__).resolve().parent.parent / "playbooks" / "builtin"

def simulated() -> bool:
    return os.environ.get("WHARFLINE_RUN_SIMULATE") == "1" or os.environ.get("WHARFLINE_SSH_SIMULATE") == "1"


class PlanError(Exception):
    """Something the run needs is missing (key, repo, inventory): the run fails before touching a server."""


# ---------- what a run needs, read from the database when it starts ----------

@dataclass
class Target:
    id: int
    name: str
    ip: str
    port: int
    user: str
    group: str
    fingerprint: str | None

    @property
    def addr(self) -> str:
        return f"host:{self.id}"


@dataclass
class Registry:
    host: str
    user: str
    password: str


@dataclass
class Plan:
    no: int
    kind: str  # playbook | script
    job_name: str
    steps: list[str]
    head: list[Line] = field(default_factory=list)
    error: str | None = None
    targets: list[Target] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    run_user: str = ""
    # playbook jobs
    repo: dict[str, Any] = field(default_factory=dict)
    book: str = ""
    extra_vars: dict[str, Any] = field(default_factory=dict)
    # playbook jobs from a repo (not the built-in playbook, never script jobs): the job's own -e variables
    play_vars: dict[str, str] = field(default_factory=dict)
    secret_vars: dict[str, str] = field(default_factory=dict)
    # script jobs
    script: list[dict[str, str]] = field(default_factory=list)
    files: list[dict[str, str]] = field(default_factory=list)
    service_path: str = ""
    compose_path: str = ""  # Compose jobs from a repo: the file to fetch when the run starts
    compose_tag: str = ""
    variables: dict[str, str] = field(default_factory=dict)
    # both
    env_label: str = ""
    env_vars: list[list[str]] | None = None
    env_text: str | None = None  # the set's .env as written: its comments and blank lines go into the file too
    env_path: str = ""
    registries: list[Registry] = field(default_factory=list)
    done_label: str = ""
    secrets: list[str] = field(default_factory=list)
    trigger: str = ""
    job_id: str = ""
    verify: dict[str, Any] | None = None  # 배포 후 확인 (app/verify.py): the last step, after a successful deploy
    watch: dict[str, Any] | None = None  # 올린 뒤 지켜보기, part of the same step (verify.watch_plan)
    compose: dict[str, Any] | None = None  # the job, when its steps run docker compose: its services can be looked at (app/composestate.py)
    app: str = ""  # the job's name as a folder or project name
    up_mode: str | None = None  # replace | some | down (app/composeup.py)
    down_services: list[str] | None = None  # the picked ones of "some"
    only_services: list[str] | None = None  # 배포할 서비스: the only ones started (composeup.only); None: all
    t0: float = field(default_factory=time.time)  # when the run began
    sites: list[dict[str, Any]] = field(default_factory=list)  # 도메인 (jobsites), routed after a successful deploy
    # images this run deploys, pinned to the registry's digest when the run starts: [{ref, tag, role, var, tagVar}]
    pins: list[dict[str, Any]] = field(default_factory=list)
    # 이미지마다 버전: the job's images whose image: lines are pointed at their own variable (bundles.per_image_files)
    per_image: list[dict[str, Any]] = field(default_factory=list)
    deploy: Callable[[Plan, Out], Awaitable[bool]] | None = None  # not to servers (app/deployers.py): what does it instead
    track: Tracker = field(default_factory=Tracker)  # what happened to each server, to tell the kinds of failure apart


def _registry_rows(db: Session, job: dict) -> list[m.Registry]:
    """Registries with a pull token for the job's images (main and extra), one per host.

    docker keeps one login per host, so the first image on a host picks that host's registry (s.registry_for).
    """
    refs = ([job["image"]] if job.get("image") else []) + [x["ref"] for x in job.get("extraImages") or []]
    regs = list(db.scalars(select(m.Registry).order_by(m.Registry.ord)))
    out: dict[str, m.Registry] = {}
    for ref in refs:
        host = ref.split("/")[0]
        if host in out:
            continue
        reg = s.registry_for(db, ref, regs)
        if reg and reg.has_secret:
            out[host] = reg
    return list(out.values())


def script_steps(job: dict, has_env: bool, has_registry: bool) -> list[str]:
    names = ["준비", "서버 연결"]
    if job.get("files"):
        names.append("파일 올리기")
    if has_env:
        names.append(".env 전송")
    if has_registry:
        names.append("레지스트리 로그인")
    return names + [st["name"] for st in job.get("script") or []] + ["마무리"]


def step_names(db: Session, job: dict) -> list[str]:
    after = [verifier.STEP] if job.get("verify") or verifier.watch_plan(job) else []
    if job.get("script") is None:
        return PLAYBOOK_STEPS + after
    return script_steps(job, bool(job.get("env")), bool(_registry_rows(db, job))) + after


def build_plan(db: Session, job: dict, groups: list[str], no: int, tag: str, head: list[Line]) -> Plan:
    """Everything the run needs, with secrets decrypted. Problems end up in `plan.error`."""
    from . import runner  # imported here: runner imports this module at load time

    kind = "script" if job.get("script") is not None else "playbook"
    plan = Plan(no=no, kind=kind, job_name=job["name"], steps=step_names(db, job), head=head)
    try:
        _fill(db, plan, job, groups, tag, runner)
    except PlanError as e:
        plan.error = str(e)
    except crypto.CryptoError as e:
        plan.error = f"암호화된 키나 환경 변수를 풀지 못했어요: {e}"
    # Values the run passes openly (tags like "latest", paths) are not secrets even if a .env value matches.
    public = set(plan.variables.values())
    plan.secrets = sorted({x for x in plan.secrets if x and len(x) >= 4 and x not in public}, key=len, reverse=True)
    return plan


def _fill_play_options(db: Session, plan: Plan, job: dict) -> None:
    """Variables and secret variables of a playbook job from a repo."""
    row = db.get(m.Job, job["id"])
    if row is None:
        return
    plan.play_vars = {str(k): str(v) for k, v in row.play_vars or []}
    sv = db.get(m.JobSecretVars, job["id"])
    plan.secret_vars = {str(k): str(v) for k, v in (sv.get_vars() if sv else [])}
    plan.secrets += list(plan.secret_vars.values())


def git_access(name: str, url: str, branch: str, auth: str, key: m.Key | None) -> dict[str, Any]:
    """What git needs to reach a repo; `key` is its SSH key or access token, if any."""
    out: dict[str, Any] = {"name": name, "kind": "git", "url": url, "branch": branch, "auth": auth}
    if key:
        secret = key.get_secret() or ""
        if key.kind == "ssh":
            out["ssh_key"] = secret
        else:
            user = key.fingerprint.split(" · ")[0].strip()
            out["token"], out["token_user"] = secret, (user if user and user != "-" else "git")
    return out


def _plan_repo(db: Session, plan: Plan, repo: m.Repo) -> None:
    """Read the repo a run fetches from, with its key; the token goes on the mask list."""
    if repo.kind != "git":
        plan.repo = {"name": repo.name, "kind": repo.kind, "url": repo.url, "branch": repo.branch, "auth": repo.auth}
        return
    key_name = repo.auth.split(" · ", 1)[1] if " · " in repo.auth else ""
    key = db.scalar(select(m.Key).where(m.Key.name == key_name)) if key_name else None
    if key_name and (not key or not key.has_secret):
        raise PlanError(f"레포 {repo.name}에 쓰는 키 {key_name}를 찾을 수 없어요.")
    plan.repo = git_access(repo.name, repo.url, repo.branch, repo.auth, key)
    if plan.repo.get("token"):
        plan.secrets.append(plan.repo["token"])


def _fill(db: Session, plan: Plan, job: dict, groups: list[str], tag: str, runner) -> None:
    inv = db.scalar(select(m.Inventory).where(m.Inventory.name == job["inventory"]))
    if not inv:
        raise PlanError(f"인벤토리 {job['inventory']}을(를) 찾을 수 없어요.")
    if plan.kind == "playbook" and (job.get("playbook") or {}).get("kind") != "builtin":
        _fill_play_options(db, plan, job)
    row = db.get(m.Job, job["id"])
    plan.run_user = (row.run_user if row and row.run_user else None) or inv.ssh_user
    for h in inv.hosts:
        if groups and h.grp not in groups:
            continue
        reason = agent_skip(h, plan.run_user)
        if reason:
            plan.skipped.append((h.name, reason))
        else:
            plan.targets.append(Target(h.id, h.name, h.ip, h.port, plan.run_user, h.grp, None))
    if not plan.targets:
        raise PlanError("배포할 수 있는 서버가 없어요.")

    env = db.scalar(select(m.EnvSet).where(m.EnvSet.name == job["env"])) if job.get("env") else None
    if job.get("env") and not env:
        raise PlanError(f"환경 변수 {job['env']}을(를) 찾을 수 없어요.")
    if env:
        plan.env_vars, plan.env_text = env.get_payload()
        plan.env_label = f"{env.name} v{env.ver}"
        plan.secrets += [v for _, v in plan.env_vars]

    plan.job_id = job.get("id") or ""
    row = db.get(m.Job, plan.job_id) if plan.job_id else None
    plan.sites = [dict(x) for x in (row.sites if row else None) or []]
    plan.verify, plan.watch, plan.app = job.get("verify"), verifier.watch_plan(job), s.app_slug(job["name"])
    plan.registries = [Registry(host=r.host, user=r.user, password=r.get_secret() or "") for r in _registry_rows(db, job)]
    plan.secrets += [r.password for r in plan.registries]
    plan.done_label = f"{job['image'].split('/')[-1]}:{tag}" if job.get("image") else runner.method_label(job)
    if job.get("image") and tag not in ("", "-"):
        plan.pins.append({"ref": job["image"], "tag": tag, "role": "main"})
    for x in job.get("extraImages") or []:
        if x.get("var"):
            xt = (job.get("extraTags") or {}).get(x["var"]) or x.get("defaultTag") or "latest"
            plan.pins.append({"ref": x["ref"], "tag": xt, "role": "extra", "var": x["var"], "tagVar": x.get("tagVar")})

    if plan.kind == "script":
        row = db.get(m.Job, job["id"])
        plan.script = list(job["script"] or [])
        if composeup.uses(plan.script):
            plan.compose = job
            plan.up_mode, plan.down_services = composeup.way_of(job, job.get("runMode"), job.get("runDown"))
            plan.only_services = job.get("runOnly")
        plan.per_image = [dict(x) for x in job.get("extraImages") or [] if x.get("fileVar")]
        plan.files = bundles.per_image_files([dict(f) for f in (row.files if row else None) or []], plan.per_image)
        fresh = bool(row and row.compose and row.repo)  # its compose file is read again when it runs (refresh_compose)
        known = None if fresh else service_names(plan.files)
        if bad := (composeup.problem(plan.script, plan.up_mode, plan.down_services, known)
                   or composeup.only_problem(plan.script, plan.only_services, known)):
            raise PlanError(bad)
        plan.up_mode, plan.down_services = composeup.with_only(plan.up_mode, plan.down_services, plan.only_services)
        plan.script = composeup.applied(composeup.only(plan.script, plan.only_services), plan.up_mode, plan.down_services)
        bad = bundles.image_line_problem(plan.files)
        if bad:
            raise PlanError(bad)
        plan.variables = runner.script_env(job, tag, bool(env))
        plan.service_path = plan.variables["SERVICE_PATH"]
        plan.env_path = plan.variables.get("ENV_FILE", "")
        if row and row.compose and row.repo:
            repo = db.scalar(select(m.Repo).where(m.Repo.name == row.repo))
            if not repo:
                raise PlanError(f"compose 파일이 있는 레포 {row.repo}을(를) 찾을 수 없어요.")
            _plan_repo(db, plan, repo)
            plan.compose_path, plan.compose_tag = row.book or "", compose_ref_tag(job, tag)
        return

    pb = job["playbook"]
    if not s.PLAYBOOK_PATH_RE.match(pb["path"] or ""):
        raise PlanError(f"플레이북 경로를 확인해 주세요: {pb['path']}")
    plan.book = pb["path"]
    if pb["kind"] == "upload":  # the files were uploaded with the job; _fetch writes them to the temp folder
        row = db.get(m.Job, job["id"])
        plan.files = [dict(f) for f in (row.files if row else None) or []]
        if not any(f["path"] == plan.book for f in plan.files):
            raise PlanError(f"올린 파일에 {plan.book}이(가) 없어요. 작업을 편집해서 다시 올려 주세요.")
        plan.repo = {"name": "", "kind": "upload", "url": "", "branch": "-", "auth": "-"}
    else:
        repo = db.scalar(select(m.Repo).where(m.Repo.name == pb["repo"]))
        if not repo:
            raise PlanError(f"플레이북 레포 {pb['repo']}을(를) 찾을 수 없어요.")
        _plan_repo(db, plan, repo)
    xv: dict[str, Any] = runner.extra_vars(job, tag, bool(env))
    if plan.registries:
        main = next((r for r in plan.registries if job.get("image") and job["image"].startswith(r.host + "/")), plan.registries[0])
        xv.update(registry_host=main.host, registry_user=main.user, registry_password=main.password)
    plan.extra_vars = xv
    plan.env_path = xv.get("env_file", "")
    plan.head += access_lines(plan)


# ---------- small pure helpers (unit tested) ----------

def git_host(url: str) -> tuple[str, int]:
    """(host, port) of a git URL: https://h[:p]/…, ssh://[u@]h[:p]/…, or u@h:path."""
    m_ = re.match(r"^[a-z+]+://(?:[^@/]+@)?(\[[^\]]+\]|[^:/]+)(?::(\d+))?", url)
    if m_:
        default = 443 if url.startswith("https") else 80 if url.startswith("http:") else 22
        return m_.group(1), int(m_.group(2) or default)
    m_ = re.match(r"^(?:[^@]+@)?([^:/]+):", url)
    return (m_.group(1), 22) if m_ else (url, 0)


GIT_FAILURES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"Could not resolve host|Name or service not known|Temporary failure in name resolution|nodename nor servname", re.I),
     "{host} 주소를 찾지 못했어요(DNS). 토큰이나 키 문제가 아니에요. backend 컨테이너에서 이 이름이 풀리는지 확인해 주세요: "
     "docker compose exec backend getent hosts {host}"),
    (re.compile(r"Failed to connect|Could not connect to server|Connection refused|Connection timed out|Operation timed out|"
                r"No route to host|Network is unreachable|connect to host .* port \d+", re.I),
     "{host}:{port}에 연결하지 못했어요. 토큰이나 키 문제가 아니라 네트워크 문제예요. Git 서버가 Wharfline과 같은 서버나 내부망에 있으면 "
     "컨테이너가 공인 주소로 되돌아 들어가지 못하는 경우가 많아요. backend 서비스에 extra_hosts: [\"{host}:host-gateway\"] "
     "(또는 Git 서버의 내부 IP)를 넣어 보세요."),
    (re.compile(r"SSL certificate problem|server certificate verification failed|certificate verify failed|unable to get local issuer", re.I),
     "{host}의 HTTPS 인증서를 믿을 수 없어요. 인증서가 만료됐거나 사설 인증서인지 확인해 주세요."),
    (re.compile(r"Host key verification failed", re.I),
     "{host}의 SSH 호스트 키를 확인하지 못했어요."),
    (re.compile(r"Remote branch .* not found|couldn't find remote ref|Could not find remote branch", re.I),
     "브랜치 {branch}가 저장소에 없어요. 브랜치 이름을 확인해 주세요."),
    (re.compile(r"Authentication failed|could not read Username|could not read Password|terminal prompts disabled|"
                r"HTTP Basic: Access denied|The requested URL returned error: 40[13]|Permission denied \(publickey|"
                r"Invalid username or (password|token)", re.I),
     "{host}에 로그인하지 못했어요 ({auth}). 토큰이나 키가 맞는지, 만료되거나 지워지지 않았는지 확인해 주세요. "
     "바꾸려면 플레이북 레포 화면에서 '키 바꾸기'를 쓰세요."),
    (re.compile(r"Repository not found|repository .* not found|does not appear to be a git repository|"
                r"The requested URL returned error: 404", re.I),
     "저장소를 찾지 못했어요. 주소가 맞는지, 토큰이나 키에 이 저장소 읽기 권한이 있는지 확인해 주세요 "
     "(권한이 없으면 저장소가 없다고 나오기도 해요)."),
]


def git_clone_hint(lines: list[str], url: str, branch: str, auth: str) -> str:
    """What to check after a failed git clone, read from git's own output."""
    host, port = git_host(url)
    text = "\n".join(lines)
    for pattern, hint in GIT_FAILURES:
        if pattern.search(text):
            return hint.format(host=host, port=port, branch=branch, auth=auth)
    return "주소, 브랜치, 키/토큰 권한을 확인해 주세요."


def mask(text: str, secrets: list[str]) -> str:
    for x in secrets:
        if x in text:
            text = text.replace(x, MASK)
    return text


def classify(line: str) -> str:
    """Log colour for a line of ansible-playbook output."""
    t = line.strip()
    if t.startswith(("PLAY [", "TASK [", "PLAY RECAP", "RUNNING HANDLER [")):
        return "h"
    if re.search(r"\bok=\d+", t):  # a recap row
        bad = re.search(r"\b(unreachable|failed)=([1-9]\d*)", t)
        return "r" if bad else "g"
    if t.startswith(("fatal:", "failed:", "ERROR!", "[ERROR]")) or "UNREACHABLE!" in t:
        return "r"
    if t.startswith(("changed:", "skipping:", "[WARNING]", "[DEPRECATION WARNING]", "...ignoring")):
        return "y"
    if t.startswith("ok:"):
        return "g"
    return ""


def inventory_name(name: str) -> str:
    """A host name safe for an Ansible inventory and --limit."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", name) or "host"


def inventory(targets: list[Target], play_groups: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """The run's inventory: each server in its Wharfline group. A group the playbook targets (`hosts: gitea`) that
    no chosen server is in gets all of them, so the servers picked in Wharfline are the ones the playbook runs on."""
    groups: dict[str, dict[str, Any]] = {}
    for t in targets:
        hosts = groups.setdefault(t.group, {"hosts": {}})["hosts"]
        hosts[inventory_name(t.name)] = {"ansible_host": t.ip, "ansible_port": t.port, "ansible_user": t.user}
    for g in play_groups:
        if g not in groups:
            groups[g] = {"hosts": {inventory_name(t.name): {} for t in targets}}
    return {"all": {"children": groups}}


def _repo_reader(src: Path):
    """read(path) for playinspect: a file's text inside the checked-out repo, or None (never outside it)."""
    root = src.resolve()

    def read(path: str) -> str | None:
        f = (root / path).resolve()
        if root not in f.parents or not f.is_file():
            return None
        try:
            return f.read_text(errors="replace")
        except OSError:
            return None

    return read


VAULT_HEADER = b"$ANSIBLE_VAULT"


def skip_vaulted_vars(src: Path, book: str) -> list[str]:
    """Remove whole-file Ansible Vault files under group_vars/ and host_vars/ (next to the playbook and at the repo
    root) from the run's checkout, and return their paths. Wharfline has no vault password: values like these come
    in as the job's variables and secret variables instead, and Ansible would otherwise stop at
    "Attempting to decrypt but no vault secrets found" just by loading them (group_vars/all is read for every host).
    Only the temporary checkout changes."""
    root = src.resolve()
    skipped: list[str] = []
    for base in dict.fromkeys([root, (root / Path(book).parent).resolve()]):
        if base != root and root not in base.parents:
            continue
        for d in ("group_vars", "host_vars"):
            top = base / d
            if not top.is_dir() or top.is_symlink():
                continue
            for f in sorted(top.rglob("*")):
                if not f.is_file() or f.is_symlink():
                    continue
                try:
                    with f.open("rb") as fh:
                        head = fh.read(len(VAULT_HEADER))
                except OSError:
                    continue
                if head == VAULT_HEADER:
                    f.unlink()
                    skipped.append(f.relative_to(root).as_posix())
    return skipped


def playbook_vars(plan: Plan, wharfline: dict[str, Any] | None = None) -> dict[str, Any]:
    """Everything ansible-playbook gets with -e @vars.json, in order of who wins.

    The job's variables, then its secret variables, then Wharfline's own (image, env_src, registry…).
    """
    typed = {k: typed_value(v) for k, v in plan.play_vars.items()}
    return {**typed, **plan.secret_vars, **(plan.extra_vars if wharfline is None else wharfline)}


def typed_value(v: str) -> Any:
    """A job variable as the playbook expects it. The form keeps everything as text; a role default that is
    a yes/no or a list/map ([a, b], {k: v}) has to reach Ansible as one, or `when: x` and loops misread it.
    Anything else stays text, as `-e x=…` would give it."""
    s = v.strip()
    if s in ("true", "false"):
        return s == "true"
    if s[:1] in "[{" and s[-1:] in "]}":
        try:
            parsed = yaml.safe_load(s)
        except yaml.YAMLError:
            return v
        if isinstance(parsed, (list, dict)):
            return parsed
    return v


HIDDEN_VARS = ("registry_password", "env_src")


def shown_vars(plan: Plan, wharfline: dict[str, Any] | None = None) -> str:
    """The -e list written to the log: secret variables masked, passwords and file paths left out."""
    xv = plan.extra_vars if wharfline is None else wharfline
    parts = [f"-e {k}={v}" for k, v in plan.play_vars.items() if k not in xv and k not in plan.secret_vars]
    parts += [f"-e {k}={MASK}" for k in plan.secret_vars if k not in xv]
    parts += [f"-e {k}={v}" for k, v in xv.items() if k not in HIDDEN_VARS]
    return " ".join(parts)


def access_lines(plan: Plan) -> list[Line]:
    """How a playbook run logs in, and which variables it adds (names only for secrets)."""
    lines: list[Line] = [("", f"실행: 각 서버의 에이전트 · 서버 계정 {plan.run_user}")]
    if plan.play_vars or plan.secret_vars:
        lines.append(("", f"플레이북 변수: 일반 {len(plan.play_vars)}개 · 비밀 {len(plan.secret_vars)}개"))
    return lines


PLAIN_VALUE = re.compile(r"[A-Za-z0-9_./:@%+,=-]*")


def env_file_text(vars_: list[list[str]], style: str = "compose", layout: str | None = None) -> str:
    """KEY=value lines, written so the reader gets back exactly the stored value.

    compose: docker compose reads .env with its own rules: unquoted and double-quoted values expand
      `$VAR` (a password like pa$word would lose "$word") and unquoted ones drop " #…". Anything but
      plain characters is single-quoted, which compose takes literally; a value containing ' or a
      newline is double-quoted with \\ " $ and newlines escaped.
    docker: `docker run --env-file` takes everything after = literally, quotes included, and has no
      way to write a newline. Values are written as they are.
    layout: the .env as it was written. Its comment and blank lines stay where they were; each variable
      line is written again by the rules above, so a comment never changes what a value reads as. A comment
      after a value stays on its line (compose only: docker would take it as part of the value).
    """
    def line(k: str, v: str) -> str:
        if style == "docker":
            if "\n" in v:
                raise ValueError(f"{k} 값에 줄바꿈이 있어요. docker --env-file로는 넘길 수 없어요.")
        elif not PLAIN_VALUE.fullmatch(v):
            if "'" not in v and "\n" not in v:
                v = f"'{v}'"
            else:
                v = '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("\n", "\\n") + '"'
        return f"{k}={v}"

    values = dict(map(tuple, vars_))
    out: list[str] = []
    done: set[str] = set()
    for raw in (layout or "").splitlines():
        t = raw.strip()
        kv = s.env_line(raw)
        if kv and kv[0] in values and kv[0] not in done:
            note = s.env_comment(raw) if style != "docker" else ""
            out.append(line(kv[0], values[kv[0]]) + (f"  {note}" if note else ""))
            done.add(kv[0])
        elif not t or t.startswith("#"):
            out.append(t)  # docker --env-file takes a comment only at the start of a line
    out += [line(k, v) for k, v in vars_ if k not in done]
    while out and not out[-1]:
        out.pop()
    return "\n".join(out) + "\n"


def safe_remote_path(base: str, rel: str) -> str:
    """base/rel, refusing anything that would leave base."""
    parts = PurePosixPath(rel).parts
    if not parts or PurePosixPath(rel).is_absolute() or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"올릴 수 없는 파일 경로예요: {rel}")
    return str(PurePosixPath(base, *parts))


def script_text(variables: dict[str, str], run: str) -> str:
    exports = "".join(f"export {k}={shlex.quote(v)}\n" for k, v in variables.items())
    return f"set -e\n{exports}{run}\n"


# Each run logs in to its registries in a docker config folder of its own. With the account's shared
# ~/.docker/config.json, a run that ends logs out the other runs on that server, and their pulls fail (unauthorized).

def docker_dir(no: int) -> str:
    """The run's docker config folder, as a shell word. Under ~/.docker, which the account can write."""
    return f'"$HOME/.docker/wharfline-run-{no}-{secrets.token_hex(4)}"'


def docker_dir_setup(d: str) -> str:
    """Make the folder: the account's own logins and settings are copied, the rest (cli-plugins such as docker
    rollout, contexts, buildx) is linked. Folders that cancelled runs left behind go after a day."""
    return f"""set -e
umask 077
b="$HOME/.docker"
mkdir -p "$b"
find "$b" -maxdepth 1 -type d -name 'wharfline-run-*' -mmin +1440 -exec rm -rf {{}} + 2>/dev/null || true
mkdir {d}
for f in "$b"/* "$b"/.[!.]*; do
  case "${{f##*/}}" in config.json|wharfline-run-*) continue;; esac
  if [ -e "$f" ]; then ln -s "$f" {d}/; fi
done
if [ -f "$b/config.json" ]; then cp "$b/config.json" {d}/config.json 2>/dev/null || true; fi
"""


def docker_dir_cleanup(d: str, hosts: list[str]) -> str:
    """Delete the folder and the logins in it. A server with a credential store keeps logins outside the folder, so
    there they are logged out."""
    logout = "; ".join(f"docker logout {shlex.quote(h)}" for h in hosts) or "true"
    return (f"if grep -qE '\"(credsStore|credHelpers)\"' {d}/config.json 2>/dev/null; then export DOCKER_CONFIG={d}; {logout}; fi; "
            f"rm -rf {d}")


# Runs of different jobs share a server's docker. A `docker image prune` while another run's pull is still unpacking
# a layer deletes the half-unpacked layer, and that pull fails (failed to extract layer … lchown … no such file).
# So a step that uses docker holds a lock on the server: steps that prune take it alone, every other docker step
# shares it. One lock file for all accounts, in the host's /tmp (the agent runs commands in the host's namespaces).
DOCKER_LOCK = "/tmp/wharfline-docker.lock"
DOCKER_LOCK_WAIT = 300
PRUNES = re.compile(r"\bdocker\b[^\n]*\bprune\b")


def docker_lock(run: str) -> str:
    """Shell lines that take the server's docker lock for the rest of the step, or "" for a step without docker.
    Without flock, or when the lock file can't be read, the step runs unlocked; after DOCKER_LOCK_WAIT seconds
    of waiting it runs anyway."""
    if not re.search(r"\bdocker\b", run):
        return ""
    alone = bool(PRUNES.search(run))
    mode = "-x" if alone else "-s"
    wait = ("다른 배포가 docker 이미지를 받고 있어서, 끝나면 정리할게요…" if alone
            else "다른 배포가 docker 이미지를 정리하고 있어서, 끝나면 이어 갈게요…")
    return (f"L={DOCKER_LOCK}\n"
            'if command -v flock >/dev/null 2>&1; then\n'
            '  [ -e "$L" ] || (umask 0; : >> "$L") 2>/dev/null || true\n'
            '  if [ -r "$L" ]; then\n'
            '    exec 9<"$L"\n'
            f'    if ! flock -n {mode} 9; then\n'
            f'      echo "{wait}"\n'
            f'      flock -w {DOCKER_LOCK_WAIT} {mode} 9 || echo "{DOCKER_LOCK_WAIT // 60}분을 기다려도 안 끝나서 그냥 진행해요."\n'
            '    fi\n'
            '  fi\n'
            'fi\n'
            "unset L\n") + docker_retry()


# The daemon runs one prune at a time and refuses a second ("a prune operation is already running"): a prune outside
# Wharfline (a cron `docker system prune`) knows nothing of the lock. That prune cleans up already, so the step's prune
# tries again a few times and is then left out, instead of failing a deploy that went well.
PRUNE_TRIES = 6
PRUNE_PAUSE = 10
# A pull can lose a layer it is unpacking ("failed to extract layer … lchown … no such file or directory") when a prune
# outside Wharfline runs meanwhile, or another pull unpacks the same layer. Pulling again gets it.
PULL_TRIES = 3
PULL_PAUSE = 5
PULL_LOST = "failed to extract layer"


def docker_retry() -> str:
    """A `docker` function for the step: a refused prune and a pull (or an `up` that pulls) that lost a layer try
    again. Everything else runs as it is."""
    return f"""docker() {{
  case " $* " in
    *" prune "*)
      _wl_try=1
      while :; do
        _wl_out=$(command docker "$@" 2>&1) && _wl_rc=0 || _wl_rc=$?
        [ -n "$_wl_out" ] && printf '%s\\n' "$_wl_out"
        case "$_wl_out" in *"prune operation is already running"*) ;; *) return $_wl_rc;; esac
        if [ $_wl_try -ge {PRUNE_TRIES} ]; then
          echo "다른 정리(prune)가 계속 돌고 있어서 이번 정리는 건너뛰어요. 배포에는 영향이 없어요."
          return 0
        fi
        echo "서버에서 다른 정리(prune)가 돌고 있어요. {PRUNE_PAUSE}초 뒤에 다시 해 볼게요… ($_wl_try/{PRUNE_TRIES - 1})"
        _wl_try=$((_wl_try + 1))
        sleep {PRUNE_PAUSE}
      done
      ;;
    *" pull "*|*" up "*)
      _wl_log=$(mktemp 2>/dev/null) || {{ command docker "$@"; return $?; }}
      _wl_try=1
      while :; do
        {{ command docker "$@" 2>&1; echo $? > "$_wl_log.rc"; }} | tee "$_wl_log"
        _wl_rc=$(cat "$_wl_log.rc" 2>/dev/null || echo 1)
        if [ "$_wl_rc" = 0 ] || ! grep -q "{PULL_LOST}" "$_wl_log" || [ $_wl_try -ge {PULL_TRIES} ]; then
          rm -f "$_wl_log" "$_wl_log.rc"
          return $_wl_rc
        fi
        echo "이미지를 받다가 풀던 층이 사라졌어요(서버의 다른 정리나 동시에 받는 배포 때문일 수 있어요). {PULL_PAUSE}초 뒤에 다시 받을게요… ($_wl_try/{PULL_TRIES - 1})"
        _wl_try=$((_wl_try + 1))
        sleep {PULL_PAUSE}
      done
      ;;
  esac
  command docker "$@"
}}
"""


# ---------- the run ----------

# docker pull without a terminal prints a line for every bit of progress of every layer ("3f2a… Extracting 30B"), tens of
# thousands for a big image: the log grew to megabytes and the browser stalled drawing it. A layer's progress is kept
# once every PROGRESS_EVERY seconds; its other lines (Pull complete, Already exists) all stay.
LAYER_PROGRESS = re.compile(r"^\s*(\[[^\]]+\]\s+)?([0-9a-f]{12}) (Downloading|Extracting|Waiting|Verifying Checksum)\b")
PROGRESS_EVERY = 5.0


class Out:
    """Emits events for one run, with secrets masked."""

    def __init__(self, plan: Plan):
        from . import runner

        self.plan, self.runner = plan, runner
        self.cur, self.next, self.t0 = -1, 0, time.time()
        self.failed = False
        self._progress: dict[tuple, float] = {}

    def line(self, cls: str, text: str) -> None:
        hit = LAYER_PROGRESS.match(text)
        if hit:
            key, now = (hit.group(1), hit.group(2)), time.time()
            if now - self._progress.get(key, 0.0) < PROGRESS_EVERY:
                return
            self._progress[key] = now
        self.runner._emit(self.plan.no, {"t": "line", "c": cls, "text": mask(text, self.plan.secrets), "ts": s.now_hms()})

    def start(self, name: str) -> int:
        """Steps run in order; names can repeat (two script steps called the same), so look from the last one on."""
        i = self.plan.steps.index(name, self.next)
        self.cur, self.next, self.t0 = i, i + 1, time.time()
        self.runner._emit(self.plan.no, {"t": "step", "i": i, "state": "run"})
        return i

    def end(self, name: str, ok: bool = True, skipped: bool = False) -> None:
        i = self.cur
        d = f"{time.time() - self.t0:.1f}s"
        self.runner._emit(self.plan.no, {"t": "step", "i": i, "state": "skip" if skipped else "ok" if ok else "bad", "d": "" if skipped else d})
        if not ok:
            self.plan.track.at(name)
            self.failed = True


def _base_env(tmp: Path) -> dict[str, str]:
    """A minimal environment for child processes: nothing of Wharfline's own (DB url, master key path)."""
    home = tmp / "home"
    home.mkdir(mode=0o700, exist_ok=True)
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ", "SYSTEMROOT")}
    return {**keep, "HOME": str(home), "TMPDIR": str(tmp), "PYTHONUNBUFFERED": "1", "GIT_TERMINAL_PROMPT": "0"}


def _write_secret(path: Path, text: str) -> Path:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="\n") as f:
        f.write(text if text.endswith("\n") else text + "\n")
    return path


async def _stream(argv: list[str], out: Out, cwd: Path, env: dict[str, str], colour=classify, prefix: str = "",
                  seen: list[str] | None = None) -> int:
    """Run a process, stream stdout+stderr into the log, return its exit code. Killed if the run is cancelled.

    `seen` collects the lines too, so a failure can be explained from what the process said.
    """
    kw: dict[str, Any] = {"start_new_session": True} if os.name == "posix" else {}
    proc = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                limit=LINE_LIMIT, **kw)
    try:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            text = raw.decode(errors="replace").rstrip("\r\n")
            if text.strip():
                out.line(colour(text), prefix + text)
                if seen is not None:
                    seen.append(text)
        return await proc.wait()
    finally:
        if proc.returncode is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()


async def _capture(argv: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(*argv, cwd=str(cwd), env=env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    stdout, _ = await proc.communicate()
    return proc.returncode or 0, stdout.decode(errors="replace").strip()


def _save_host(host_id: int, **values: Any) -> None:
    with SessionLocal() as db:
        h = db.get(m.Host, host_id)
        if h:
            for k, v in values.items():
                setattr(h, k, v)
            db.commit()


def agent_skip(h: m.Host, user: str) -> str:
    """Why a server can't take this run, or "" when its agent can."""
    if h.status == "pending":
        return "에이전트 등록을 기다리는 중이에요 (설치 명령을 서버에서 실행했는지 확인해 주세요)"
    if not h.agent_id:
        return "에이전트가 없어요. 서버 관리에서 '에이전트로 전환'을 눌러 주세요"
    users = ((h.agent_info or {}).get("policy") or {}).get("users") or []
    if users and user not in users:
        return f"이 서버의 에이전트가 계정 {user}을(를) 허용하지 않아요 (허용: {', '.join(users)})"
    return ""


async def connect_agents(plan: Plan, out: Out) -> list[Target]:
    """Wait (up to AGENT_WAIT) for each server's agent. Runs of different jobs may deploy to one server at once (each
    agent task runs on its own); runs of one job never overlap (runner.waits_for)."""
    results = await asyncio.gather(*(HUB.wait_online(t.id, AGENT_WAIT) for t in plan.targets))
    ok: list[Target] = []
    for t, online in zip(plan.targets, results):
        if not online:
            out.line("r", f"unreachable: [{t.name}] 에이전트가 {int(AGENT_WAIT)}초 안에 연결되지 않았어요. "
                          "서버가 켜져 있는지, 서버에서 `docker ps`로 wharfline-agent가 도는지 확인해 주세요.")
            plan.track.missing.add(t.name)
            continue
        out.line("g", f"ok: [{t.name}] 에이전트 연결됨 · 서버 계정 {t.user}")
        ok.append(t)
    for name, reason in plan.skipped:
        out.line("y", f"skipping: [{name}] {reason}")
    return ok


class StepLost(ValueError):
    """A command ended without an exit code of its own (the agent failed or refused, a signal): it may have done part of its work."""


class WriteRefused(ValueError):
    """The server wouldn't take a file: outside the allowed folders, or no permission there."""


class AgentConn:
    """One server's agent, used like an SSH connection: run a command as the job's account, write files."""

    def __init__(self, t: Target):
        self.t = t

    async def run(self, out: Out, command: str, stdin: str | None = None, echo: bool = True,
                  timeout: float = STEP_TIMEOUT) -> int:
        def on_line(text: str) -> None:
            if echo and text.strip():
                out.line("", f"  [{self.t.name}] {text}")

        r = await HUB.call(self.t.id, {"op": "exec", "user": self.t.user, "cmd": command, "stdin": stdin}, timeout, on_line)
        if r.get("error"):
            raise StepLost(r["error"])
        return int(r.get("rc", 255))

    async def output(self, command: str, stdin: str | None = None, timeout: float = 60) -> tuple[int, list[str]]:
        """Run a command for its output, which stays out of the log."""
        lines: list[str] = []
        r = await HUB.call(self.t.id, {"op": "exec", "user": self.t.user, "cmd": command, "stdin": stdin}, timeout, lines.append)
        if r.get("error"):
            raise StepLost(r["error"])
        return int(r.get("rc", 255)), lines

    async def write(self, files: list[tuple[str, str, int]]) -> None:
        """[(absolute path, text, mode)], written as the job's account inside the agent's allowed folders."""
        payload = [{"path": p, "content": agentproto.b64(c.encode()), "mode": mode} for p, c, mode in files]
        r = await HUB.call(self.t.id, {"op": "write", "user": self.t.user, "files": payload}, 300)
        if not r.get("ok"):
            raise WriteRefused(r.get("error") or "파일을 쓰지 못했어요")


def _stored_digest(ref: str, tag: str) -> str:
    with SessionLocal() as db:
        img = db.scalar(select(m.Image).where(m.Image.ref == ref))
        t = next((t for t in img.tags if t.name == tag), None) if img else None
        return t.digest if t else ""


def _save_digest(ref: str, tag: str, digest: str) -> None:
    with SessionLocal() as db:
        img = db.scalar(select(m.Image).where(m.Image.ref == ref))
        t = next((t for t in img.tags if t.name == tag), None) if img else None
        if t and not t.digest:
            t.digest = digest
            db.commit()


def pin_tag_vars(pin: dict[str, Any]) -> list[str]:
    """The tag variables apply_pin points at the digest for this image."""
    if pin["role"] == "main":
        return ["IMAGE_TAG"]
    return [f"{pin['var']}_TAG"] + ([pin["tagVar"]] if pin.get("tagVar") else [])


def tag_readers(files: list[dict]) -> dict[str, set[str]]:
    """{tag variable: images whose `image:` line reads it}: `api:${IMAGE_TAG}` and `worker:${IMAGE_TAG}` share IMAGE_TAG."""
    out: dict[str, set[str]] = {}
    for x in bundles.file_images(files):
        if x.get("tagVar"):
            out.setdefault(x["tagVar"], set()).add(x["ref"])
    return out


def apply_pin(plan: Plan, pin: dict[str, Any], digest: str, shared: frozenset[str] = frozenset()) -> None:
    """Point the run's image variables at tag@digest: compose and docker then pull exactly that image.

    A tag variable in `shared` is read by other images too (`worker:${IMAGE_TAG}`): it keeps the plain tag, since
    this image's digest is not in their repositories. *_IMAGE_REF and *_DIGEST still carry the digest.
    """
    ref, tag = pin["ref"], pin["tag"]
    pinned = f"{tag}@{digest}"

    def tag_for(name: str) -> str:
        return tag if name in shared else pinned

    if plan.kind == "script":
        v = plan.variables
        if pin["role"] == "main":
            v.update(IMAGE_TAG=tag_for("IMAGE_TAG"), IMAGE_REF=f"{ref}:{pinned}", IMAGE_VERSION=tag, IMAGE_DIGEST=digest)
        else:
            var = pin["var"]
            v.update({f"{var}_TAG": tag_for(f"{var}_TAG"), f"{var}_IMAGE_REF": f"{ref}:{pinned}", f"{var}_VERSION": tag,
                      f"{var}_DIGEST": digest})
            if pin.get("tagVar"):
                v[pin["tagVar"]] = tag_for(pin["tagVar"])
    else:
        xv = plan.extra_vars
        if pin["role"] == "main":
            xv.update(image_ref=f"{ref}:{pinned}", image_digest=digest)
        else:
            var = pin["var"].lower()
            xv.update({f"{var}_image_ref": f"{ref}:{pinned}", f"{var}_digest": digest})


async def pin_images(plan: Plan, out: Out) -> bool:
    """Ask each image's registry for the tag's digest and deploy that. False: stop the run (a re-pushed tag on
    an auto-deploy). A registry that can't be asked leaves the tag as it is, with a warning."""
    readers = tag_readers(plan.files) if plan.kind == "script" else {}
    for pin in plan.pins:
        ref, tag = pin["ref"], pin["tag"]
        reg = next((r for r in plan.registries if ref.split("/")[0] == r.host), None)
        digest = await asyncio.to_thread(registryclient.resolve, ref, tag, reg.user if reg else "", reg.password if reg else "")
        if not digest:
            out.line("y", f"⚠ {ref}:{tag}의 다이제스트를 레지스트리에서 확인하지 못해 태그로 배포해요 (레지스트리 접근이나 태그 이름을 확인해 주세요).")
            continue
        stored = await asyncio.to_thread(_stored_digest, ref, tag)
        if stored and stored != digest:
            out.line("r", f"⚠ {ref}:{tag}이(가) 다시 푸시됐어요: 처음 본 이미지 {stored[:19]}…, 지금 {digest[:19]}…")
            if plan.trigger.startswith("새 이미지"):
                out.line("r", "✘ 자동 배포는 같은 태그가 다른 이미지를 가리키면 멈춰요. 맞는 이미지면 수동으로 실행해 주세요.")
                return False
        elif not stored:
            await asyncio.to_thread(_save_digest, ref, tag, digest)
        shared = frozenset(n for n in pin_tag_vars(pin) if readers.get(n, set()) - {ref})
        apply_pin(plan, pin, digest, shared)
        out.line("", f"이미지 고정: {ref}:{tag} → {digest[:19]}…")
        for n in sorted(shared):
            others = ", ".join(r.split("/")[-1] for r in sorted(readers[n] - {ref}))
            out.line("y", f"  {n}은(는) {others}도 같이 써서 태그({tag})만 넣어요. 이 이미지만 고정하려면 파일에서 "
                          f"{'${IMAGE_REF}' if pin['role'] == 'main' else '${' + pin['var'] + '_IMAGE_REF}'}를 쓰세요.")
    return True


async def execute(plan: Plan) -> None:
    """The background task of a real run. Always ends the run (ok / bad); a cancel ends it from runner.cancel_run."""
    from . import runner

    out = Out(plan)
    tmp = Path(tempfile.mkdtemp(prefix=f"wharfline-run-{plan.no}-"))
    status = "bad"
    try:
        out.start("준비")
        for cls, text in plan.head:
            out.line(cls, text)
        if plan.error:
            out.line("r", f"✘ {plan.error}")
            plan.track.config = True
            out.end("준비", False)
        elif not await pin_images(plan, out):
            plan.track.config = True
            out.end("준비", False)
        else:
            out.end("준비")
            ok = await (plan.deploy(plan, out) if plan.deploy else _run_playbook(plan, out, tmp) if plan.kind == "playbook" else _run_script(plan, out))
            if ok and (plan.verify or plan.watch):
                ok = await verifier.run(plan, out)
            runner.live[plan.no]["services"] = await composestate.collect(plan, out, failed=not ok)
            status = "ok" if ok else "bad"
    except asyncio.CancelledError:
        status = "cancel"
    except Exception as e:  # noqa: BLE001 - any runner bug must still end the run
        out.line("r", f"✘ 실행기 오류: {type(e).__name__}: {e}")
        plan.track.broken = True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if status != "cancel":
            runner._finish(plan.no, status, plan.track.result() if status == "bad" else None)


# ---------- git ----------

def _git_env(repo: dict[str, Any], env: dict[str, str], tmp: Path) -> tuple[dict[str, str], str | None]:
    """git's environment for a private repo, and the token header value (to mask it in logs)."""
    genv, basic = dict(env), None
    if repo.get("ssh_key"):
        key = _write_secret(tmp / "git_key", repo["ssh_key"])
        genv["GIT_SSH_COMMAND"] = (f"ssh -i {shlex.quote(str(key))} -o IdentitiesOnly=yes -o BatchMode=yes "
                                   f"-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile={shlex.quote(str(tmp / 'git_known_hosts'))}")
    if repo.get("token"):
        basic = base64.b64encode(f"{repo['token_user']}:{repo['token']}".encode()).decode()
        genv.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader", GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    return genv, basic


class RepoFileError(Exception):
    """A file could not be read from a repo. The message says what to check."""


class RefNotFound(RepoFileError):
    """The repo has no such branch or tag."""


GIT_MISSING_REF = re.compile(r"Remote branch .* not found|couldn't find remote ref|Could not find remote branch", re.I)
MAX_REPO_FILE = 512 * 1024
GIT_READ_TIMEOUT = 120.0


async def read_repo_file(repo: dict[str, Any], ref: str, path: str) -> tuple[str, str]:
    """(content, short commit) of one text file at a branch or tag. Nothing is kept afterwards."""
    with tempfile.TemporaryDirectory(prefix="wharfline-repo-") as d:
        tmp = Path(d)
        env = _base_env(tmp)
        genv, _ = _git_env(repo, env, tmp)
        dest = tmp / "src"
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", "--depth", "1", "--single-branch", "--branch", ref, "--", repo["url"], str(dest),
            cwd=str(tmp), env=genv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            said, _ = await asyncio.wait_for(proc.communicate(), GIT_READ_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RepoFileError(f"{GIT_READ_TIMEOUT:.0f}초 안에 저장소를 받지 못했어요.") from None
        lines = said.decode(errors="replace").splitlines()
        if proc.returncode != 0:
            if GIT_MISSING_REF.search("\n".join(lines)):
                raise RefNotFound(f"저장소에 {ref}가 없어요. 브랜치 이름을 확인해 주세요.")
            raise RepoFileError(git_clone_hint(lines, repo["url"], ref, repo["auth"]))
        file = dest / path
        if not file.is_file() or not file.resolve().is_relative_to(dest.resolve()):
            raise RepoFileError(f"저장소의 {ref}에 {path} 파일이 없어요.")
        if file.stat().st_size > MAX_REPO_FILE:
            raise RepoFileError(f"{path}이(가) 512KB를 넘어요.")
        try:
            content = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise RepoFileError(f"{path}은(는) 텍스트 파일이 아니에요.") from None
        _, head = await _capture(["git", "rev-parse", "--short", "HEAD"], dest, env)
        return content, head


MAX_REPO_FILES = 400
# Folders of dependencies and build output: never what a deploy reads, often thousands of files.
SKIP_REPO_DIRS = {".git", "node_modules", "bower_components", ".venv", "venv", "__pycache__", ".next", ".nuxt", ".gradle", ".terraform"}


def _deploy_file(path: str) -> bool:
    """compose / Kubernetes / Ansible yaml, Dockerfiles, .env examples and templates: read before anything else."""
    name = path.rsplit("/", 1)[-1].lower()
    return name.endswith((".yml", ".yaml", ".j2", ".dockerfile")) or name.startswith((".env", "dockerfile")) or name.endswith(".env")
MAX_REPO_TOTAL = 4 * 1024 * 1024


async def read_repo_files(repo: dict[str, Any], ref: str) -> tuple[list[dict[str, str]], str]:
    """([{path, content}] of the text files, short commit) at a branch or tag: what the playbook form reads
    to find the playbooks and their variables. Binary, large and .git files are skipped. Nothing is kept."""
    with tempfile.TemporaryDirectory(prefix="wharfline-repo-") as d:
        tmp = Path(d)
        env = _base_env(tmp)
        genv, _ = _git_env(repo, env, tmp)
        dest = tmp / "src"
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", "--depth", "1", "--single-branch", "--branch", ref, "--", repo["url"], str(dest),
            cwd=str(tmp), env=genv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            said, _ = await asyncio.wait_for(proc.communicate(), GIT_READ_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise RepoFileError(f"{GIT_READ_TIMEOUT:.0f}초 안에 저장소를 받지 못했어요.") from None
        lines = said.decode(errors="replace").splitlines()
        if proc.returncode != 0:
            if GIT_MISSING_REF.search("\n".join(lines)):
                raise RefNotFound(f"저장소에 {ref}가 없어요. 브랜치 이름을 확인해 주세요.")
            raise RepoFileError(git_clone_hint(lines, repo["url"], ref, repo["auth"]))
        out: list[dict[str, str]] = []
        total = 0
        # The limits keep a big repo from filling memory; what deploying needs is read first so they never cut it.
        found = [(f, f.relative_to(dest).as_posix()) for f in dest.rglob("*")]
        found = [(f, rel) for f, rel in found if not set(rel.split("/")[:-1]) & SKIP_REPO_DIRS and rel.split("/", 1)[0] != ".git"]
        for file, rel in sorted(found, key=lambda x: (not _deploy_file(x[1]), x[1].count("/"), x[1])):
            if file.is_symlink() or not file.is_file():
                continue
            size = file.stat().st_size
            if size > MAX_REPO_FILE or total + size > MAX_REPO_TOTAL or len(out) >= MAX_REPO_FILES:
                continue
            try:
                out.append({"path": rel, "content": file.read_text(encoding="utf-8")})
            except UnicodeDecodeError:
                continue
            total += size
        _, head = await _capture(["git", "rev-parse", "--short", "HEAD"], dest, env)
        return sorted(out, key=lambda f: f["path"]), head


# ---------- playbook jobs ----------

async def _fetch(plan: Plan, out: Out, tmp: Path, env: dict[str, str]) -> Path | None:
    repo, dest = plan.repo, tmp / "src"
    if repo["kind"] == "builtin":
        src = Path(repo["url"]) if Path(repo["url"]).is_dir() else BUILTIN_FALLBACK
        out.line("", f"Wharfline 기본 플레이북 {plan.book}: 이미지를 .env와 함께 컨테이너로 띄워요")
        shutil.copytree(src, dest)
    elif repo["kind"] == "upload":
        out.line("", f"올린 파일 {len(plan.files)}개 → 작업 폴더 (실행 후 삭제)")
        dest.mkdir(mode=0o700)
        for f in plan.files:
            rel = bundles.clean_path(f["path"])
            if not rel:
                out.line("r", f"✘ 쓸 수 없는 파일 경로예요: {f['path']}")
                return None
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f["content"], encoding="utf-8")
    elif repo["kind"] == "local":
        if not Path(repo["url"]).is_dir():
            out.line("r", f"✘ 로컬 경로가 없어요: {repo['url']} (backend 컨테이너 안의 경로여야 해요)")
            return None
        out.line("", f"로컬 경로: {repo['url']} → 작업 폴더로 복사 (실행 후 삭제)")
        shutil.copytree(repo["url"], dest, symlinks=True)
    else:
        genv, basic = _git_env(repo, env, tmp)
        if basic:
            plan.secrets.append(basic)
        out.line("", f"$ git clone --depth 1 --branch {repo['branch']} {repo['url']}   # {repo['auth']}")
        said: list[str] = []
        rc = await _stream(["git", "clone", "--depth", "1", "--single-branch", "--branch", repo["branch"], "--", repo["url"], str(dest)],
                           out, tmp, genv, colour=lambda t: "r" if t.startswith(("fatal:", "error:")) else "", seen=said)
        if rc != 0:
            out.line("r", f"✘ 저장소를 받지 못했어요 (git 종료 코드 {rc}). {git_clone_hint(said, repo['url'], repo['branch'], repo['auth'])}")
            return None
        _, head = await _capture(["git", "rev-parse", "--short", "HEAD"], dest, env)
        if head:
            out.line("", f"HEAD → {head}")
            with SessionLocal() as db:
                r = db.scalar(select(m.Repo).where(m.Repo.name == repo["name"]))
                if r:
                    r.commit = head[:64]
                    db.commit()
    book = dest / plan.book
    if not book.is_file():
        out.line("r", f"✘ 저장소에 {plan.book} 파일이 없어요.")
        return None
    out.line("g", f"✓ {plan.book} 확인")
    return dest


def sudo_hint(said: list[str], targets: list[Target]) -> list[str]:
    """`become: true` on a server whose account needs a password for sudo: Ansible only says "Missing sudo
    password". Say what to change on the server, for the servers that said it."""
    failed: set[str] = set()
    host = None  # the message comes on the `fatal: [host]` line or the lines under it
    for line in said:
        m = re.match(r"\s*(?:fatal|failed): \[([^\]]+)\]", line)
        if m:
            host = m.group(1)
        if ("Missing sudo password" in line or "sudo: a password is required" in line) and host:
            failed.add(host)
    if not failed:
        return []
    hit = [t for t in targets if inventory_name(t.name) in failed] or targets
    users = ", ".join(dict.fromkeys(t.user for t in hit))
    return ["⚠ 서버 계정이 sudo 할 때 비밀번호를 물어요. 플레이북이 become: true 라서 비밀번호 없는 sudo 가 필요해요.",
            f"  인벤토리에서 서버({', '.join(t.name for t in hit)})의 '수정'을 열고 계정 {users}의 '비밀번호 없는 sudo'를 켠 뒤 다시 실행해 주세요."]


def pack(src: Path, extra: dict[str, str]) -> bytes:
    """The checked-out playbook folder (plus `extra` files) as a gzipped tar, without .git."""
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(str(src), arcname=".", filter=lambda ti: None if ti.name.split("/")[1:2] == [".git"] else ti)
        for name, text in extra.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


RUNDIR = "@@RUNDIR@@"  # the agent puts its run folder here (env_src points inside the bundle)


def save_artifacts(no: int, host: str, items: list[dict[str, Any]]) -> list[tuple[str, int]]:
    saved: list[tuple[str, int]] = []
    with SessionLocal() as db:
        for a in items[:50]:
            path, data = str(a.get("path") or "")[:512], str(a.get("data") or "")
            if not path or not data:
                continue
            row = m.RunArtifact(run_no=no, host=host, path=path, size=len(base64.b64decode(data)), created_at=time.time())
            row.set_secret(data)
            db.add(row)
            saved.append((path, row.size))
        db.commit()
    return saved


async def _run_playbook(plan: Plan, out: Out, tmp: Path) -> bool:
    env = _base_env(tmp)
    out.start("플레이북 가져오기")
    if shutil.which("git", path=env.get("PATH")) is None and plan.repo["kind"] == "git":
        out.line("r", "✘ 실행기에 git이 없어요.")
        out.end("플레이북 가져오기", False)
        return False
    src = await _fetch(plan, out, tmp, env)
    out.end("플레이북 가져오기", src is not None)
    if src is None:
        return False

    out.start("서버 연결")
    alive = await connect_agents(plan, out)
    missing = len(plan.targets) - len(alive)  # an agent that didn't answer: the deploy carries on, but fails
    out.end("서버 연결", not missing)
    if not alive:
        out.line("r", "✘ 연결할 수 있는 서버가 없어요.")
        return False

    out.start("플레이북 실행")
    xv = dict(plan.extra_vars)
    extra: dict[str, str] = {}
    if plan.env_vars is not None:
        # The built-in playbook hands the file to `docker run --env-file`; other playbooks usually to compose.
        style = "docker" if plan.repo["kind"] == "builtin" else "compose"
        try:
            extra[".wharfline/app.env"] = env_file_text(plan.env_vars, style, plan.env_text)
        except ValueError as e:
            out.line("r", f"✘ {e}")
            plan.track.config = True
            out.end("플레이북 실행", False)
            return False
        xv["env_src"] = f"{RUNDIR}/.wharfline/app.env"
    if vaulted := skip_vaulted_vars(src, plan.book):
        out.line("y", f"암호화된(vault) 변수 파일은 읽지 않아요: {', '.join(vaulted)} · 필요한 값은 작업의 변수·비밀 변수로 넣어 주세요")
    variables = playbook_vars(plan, xv)
    wanted = playinspect.host_groups(_repo_reader(src), plan.book, variables)
    if added := [g for g in wanted if g not in {t.group for t in alive}]:
        out.line("", f"플레이북 그룹 {', '.join(added)} → 고른 서버 {len(alive)}대 ({', '.join(t.name for t in alive)})")
    bundle = pack(src, extra)
    if len(bundle) > MAX_BUNDLE:
        out.line("r", f"✘ 플레이북 폴더가 너무 커요 ({len(bundle) // (1024 * 1024)}MB). 32MB 이하로 줄여 주세요.")
        plan.track.config = True
        out.end("플레이북 실행", False)
        return False
    out.line("", f"$ ansible-playbook {plan.book} -i <이 서버> {shown_vars(plan, xv)}   # 각 서버의 에이전트가 자기 서버에 실행")
    bundle64 = agentproto.b64(bundle)

    async def one(t: Target) -> tuple[Target, int, list[str]]:
        said: list[str] = []

        def on_line(text: str) -> None:
            said.append(text)
            if text.strip():
                out.line(classify(text), f"[{t.name}] {text}" if len(alive) > 1 else text)

        op = {"op": "playbook", "user": t.user, "bundle": bundle64, "book": plan.book, "vars": variables,
              "inventory": inventory([t], wanted), "limit": inventory_name(t.name)}
        plan.track.changed.add(t.name)
        try:
            r = await HUB.call(t.id, op, STEP_TIMEOUT, on_line)
        except AgentError as e:
            out.line("r", f"failed: [{t.name}] {e}")
            plan.track.lost.add(t.name)
            return t, 255, said
        if r.get("error"):
            out.line("r", f"failed: [{t.name}] {r['error']}")
            plan.track.lost.add(t.name)
            return t, 255, said
        if r.get("artifactError"):
            out.line("y", f"[{t.name}] {r['artifactError']}")
        for path, size in save_artifacts(plan.no, t.name, r.get("artifacts") or []):
            out.line("y", f"[{t.name}] 가져온 파일: {path} ({size}바이트) · 실행 기록에서 받을 수 있어요")
        return t, int(r.get("rc", 255)), said

    results = await asyncio.gather(*(one(t) for t in alive))
    failed = [t for t, rc, _ in results if rc != 0]
    # Exit code 0 with no host in the recap: every play was "skipping: no hosts matched". Nothing was deployed.
    nowhere = [t for t, rc, said in results if rc == 0 and not any(re.search(r"\bok=\d+", line) for line in said)]
    for t, rc, _ in results:
        if t.name in plan.track.lost:
            continue
        if rc < 0 or rc == 4:  # stopped by a signal, or ansible lost the server on the way
            plan.track.lost.add(t.name)
        elif rc != 0:
            plan.track.failed.add(t.name)
    for t in nowhere:
        plan.track.changed.discard(t.name)
        plan.track.refused.add(t.name)
        out.line("r", f"✘ [{t.name}] 플레이북이 실행되지 않았어요 (no hosts matched). 플레이북의 hosts: 가 고른 서버를 가리키는지 확인해 주세요.")
    for hint in sudo_hint([line for _, _, said in results for line in said], alive):
        out.line("y", hint)
    out.end("플레이북 실행", not failed and not nowhere)

    out.start("마무리")
    await link_sites(plan, out, [(t, AgentConn(t)) for t in alive if t not in failed and t not in nowhere])
    out.line("", f"잠금 해제: {', '.join(t.name for t in alive)}")
    ok = not failed and not nowhere and not missing
    if ok:
        out.line("g", done_line(plan, len(alive)))
    elif nowhere and not failed:
        out.line("r", "✘ 배포 실패 · 플레이북이 실행되지 않은 서버가 있어요")
    elif not failed:
        out.line("r", f"✘ 배포 실패 · 서버 {len(alive)}대에는 배포했지만 {missing}대에 연결하지 못했어요")
    else:
        out.line("r", f"✘ 배포 실패 · 서버 {len(failed)}대에서 ansible-playbook이 실패했어요")
    out.end("마무리", ok)
    return ok


def done_line(plan: Plan, servers: int) -> str:
    if plan.verify or plan.watch:  # not a success yet
        return f"✔ {plan.done_label} · 서버 {servers}대에 올렸어요. 이제 잘 떴는지 확인해요"
    return f"✔ 배포 성공 · {plan.done_label} · 서버 {servers}대"


# ---------- 도메인 ----------

async def link_sites(plan: Plan, out: Out, done: list[tuple[Target, Any]]) -> None:
    """Route the job's domains on the servers it just deployed to (jobsites). Never fails the run."""
    from . import jobsites

    if not plan.sites or not done:
        return
    shown = ", ".join(x["domain"] for x in jobsites.active(plan.sites)) or "뺀 도메인 정리"
    out.line("h", f"TASK [도메인 연결: {shown}] " + "*" * 10)
    body = jobsites.script(plan.job_id, plan.sites)

    async def one(t: Target, conn: Any) -> None:
        try:
            rc = await conn.run(out, SHELL, stdin=body, timeout=300)
        except (AgentError, ValueError) as e:
            out.line("y", f"[{t.name}] 도메인을 연결하지 못했어요: {e}")
            return
        if rc == 0:
            out.line("g", f"ok: [{t.name}] 도메인 연결")
        elif rc == 3:
            out.line("y", f"[{t.name}] {jobsites.NO_PROXY}")
        elif rc == 4:
            out.line("y", f"[{t.name}] {jobsites.NO_WRITE}")
        else:
            out.line("y", f"[{t.name}] 도메인 연결을 확인해 주세요 (위 내용). 배포는 성공이에요.")

    await asyncio.gather(*(one(t, c) for t, c in done))


# ---------- SSH script jobs ----------

SHELL = "sh -c 'if command -v bash >/dev/null 2>&1; then exec bash -s; else exec sh -s; fi'"


COMPOSE_FILE = "docker-compose.yml"


def compose_ref_tag(job: dict, tag: str) -> str:
    """The tag whose compose file a run should use: the main image's, else the first tracked image's. "" when none is pinned."""
    tags = job.get("extraTags") or {}
    pinned = [tag] + [tags.get(x["var"]) or x.get("defaultTag") or "" for x in job.get("extraImages") or [] if x.get("var")]
    return next((t for t in pinned if t and t not in ("latest", "-")), "")


def service_names(files: list[dict]) -> list[str] | None:
    found = bundles.compose_services(files)
    return None if found is None else [x["name"] for x in found]


async def refresh_compose(plan: Plan, out: Out) -> bool:
    """Replace the job's saved compose file with the repo's, at the deployed version when the repo has that tag."""
    repo, path = plan.repo, plan.compose_path
    for ref in ([plan.compose_tag] if plan.compose_tag else []) + [repo["branch"]]:
        try:
            content, commit = await read_repo_file(repo, ref, path)
        except RefNotFound as e:
            if ref != repo["branch"]:
                out.line("y", f"저장소에 태그 {ref}가 없어 브랜치 {repo['branch']}의 compose 파일을 써요.")
                continue
            out.line("r", f"✘ {e}")
            return False
        except RepoFileError as e:
            out.line("r", f"✘ {repo['url']}의 {path}를 받지 못했어요. {e}")
            return False
        base = path.rsplit("/", 1)[-1]
        plan.files = bundles.per_image_files([{"path": base if bundles.is_compose_name(base) else COMPOSE_FILE, "content": content}],
                                             plan.per_image)
        bad = bundles.image_line_problem(plan.files) or (
            composeup.problem(plan.compose["script"], plan.up_mode, plan.down_services, service_names(plan.files))
            or composeup.only_problem(plan.compose["script"], plan.only_services, service_names(plan.files)) if plan.compose else "")
        if bad:
            out.line("r", f"✘ {bad}")
            return False
        out.line("g", f"✓ {path} @ {ref}" + (f" ({commit})" if commit else ""))
        return True
    return False


async def _run_script(plan: Plan, out: Out) -> bool:
    tally: dict[str, dict[str, int]] = {}
    conns: dict[str, AgentConn] = {}
    alive: list[Target] = []
    failed_at: str | None = None
    docker = docker_dir(plan.no) if plan.registries else ""

    def bump(t: Target, what: str) -> None:
        tally.setdefault(t.name, {"ok": 0, "failed": 0, "skipped": 0})[what] += 1

    def header(step: str, title: str) -> None:
        """Start a step: its lines follow."""
        out.start(step)
        out.line("h", f"TASK [{title}] " + "*" * max(4, 40 - len(title)))

    async def each(name: str, fn, deploys: bool = False) -> bool:
        """Run fn(target, conn) on every live server at once; a server that fails is dropped. Ends the step.
        `deploys`: the step may change what runs there (the ones before only put files and logins in place)."""
        nonlocal alive, failed_at
        targets = list(alive)

        async def one(t: Target):
            if deploys:
                plan.track.changed.add(t.name)
            try:
                return t, await fn(t, conns[t.name]), None
            except (OSError, AgentError, ValueError) as e:
                if deploys:
                    (plan.track.lost if isinstance(e, AgentError | StepLost) else plan.track.failed).add(t.name)
                else:
                    (plan.track.refused if isinstance(e, WriteRefused) else plan.track.before).add(t.name)
                return t, False, str(e) or type(e).__name__

        results = await asyncio.gather(*(one(t) for t in targets))
        bad = False
        for t, ok, err in results:
            if ok:
                out.line("g", f"ok: [{t.name}]")
                bump(t, "ok")
            else:
                out.line("r", f"failed: [{t.name}]" + (f" {err}" if err else ""))
                bump(t, "failed")
                alive.remove(t)
                bad = True
        for t in plan.targets:
            if t.name in conns and t not in targets:
                out.line("y", f"skipping: [{t.name}] 앞 단계가 실패했어요")
                bump(t, "skipped")
        if bad:
            failed_at = failed_at or name
        out.end(name, not bad)
        return bool(alive)

    try:
        out.start("서버 연결")
        if plan.compose_path and not await refresh_compose(plan, out):  # before any server is touched
            out.end("서버 연결", False)
            out.start("마무리")
            out.line("r", "✘ 배포 실패 · compose 파일을 받지 못했어요")
            out.end("마무리", False)
            return False
        out.line("h", "TASK [에이전트 연결] " + "*" * 26)
        for t in await connect_agents(plan, out):
            conns[t.name] = AgentConn(t)
            alive.append(t)
            bump(t, "ok")
        # Services docker rollout can replace, from the compose file this run uploads (`for s in $ROLLOUT_SERVICES`).
        plan.variables["ROLLOUT_SERVICES"] = " ".join(n for n in bundles.rollout_services(plan.files)
                                                     if plan.only_services is None or n in plan.only_services)
        out.line("", "환경 변수: " + " ".join(f"{k}={v}" for k, v in plan.variables.items()))
        out.end("서버 연결", bool(alive))
        if not alive:
            out.start("마무리")
            out.line("r", "✘ 배포 실패 · 연결할 수 있는 서버가 없어요")
            out.end("마무리", False)
            return False

        if plan.files and "파일 올리기" in plan.steps:
            header("파일 올리기", f"파일 올리기 → {plan.service_path} ({len(plan.files)}개)")
            for f in plan.files[:8]:
                out.line("", f"  {f['path']}")

            async def upload_files(t, conn):
                await conn.write([(safe_remote_path(plan.service_path, f["path"]), f["content"], 0o644) for f in plan.files])
                return True

            await each("파일 올리기", upload_files)

        if plan.env_vars is not None and ".env 전송" in plan.steps and alive:
            header(".env 전송", f"Upload .env → {plan.env_path} ({plan.env_label})")
            text = env_file_text(plan.env_vars, layout=plan.env_text)
            for k, _ in plan.env_vars[:3]:
                out.line("m", f"  {k}={MASK}")

            async def upload_env(t, conn):
                await conn.write([(plan.env_path, text, 0o600)])
                return True

            await each(".env 전송", upload_env)

        if plan.registries and "레지스트리 로그인" in plan.steps and alive:
            header("레지스트리 로그인", "레지스트리 로그인 (읽기 전용 토큰, 스크립트에 노출하지 않아요)")

            async def login(t, conn):
                if await conn.run(out, docker_dir_setup(docker), timeout=60) != 0:
                    raise ValueError("레지스트리 로그인 폴더를 만들지 못했어요")
                for r in plan.registries:
                    rc = await conn.run(out, f"export DOCKER_CONFIG={docker}; docker login {shlex.quote(r.host)} -u {shlex.quote(r.user)} --password-stdin",
                                        stdin=r.password + "\n")
                    if rc != 0:
                        raise ValueError(f"docker login {r.host} 실패 (종료 코드 {rc})")
                return True

            await each("레지스트리 로그인", login)

        # docker rollout only makes sense for a service that is up: on a first deploy (or for a service that is new,
        # stopped or crashed) "처음이면 띄우기" / "나머지 교체" start it, and a rollout would only start a second copy,
        # wait for it and take down the one just started. So each server's $ROLLOUT_SERVICES keeps the services that
        # run before the steps start. When that can't be told, it stays as it is.
        rollout_all = plan.variables.get("ROLLOUT_SERVICES", "").split()
        rollout_now: dict[str, str] = {}
        if rollout_all and alive and any("ROLLOUT_SERVICES" in st["run"] for st in plan.script):
            probe = script_text(plan.variables, 'cd "$SERVICE_PATH" && docker compose ps --services --status running')

            async def up_now(t: Target) -> None:
                try:
                    rc, lines = await conns[t.name].output(SHELL, stdin=probe)
                except Exception:  # noqa: BLE001 - only a hint: the steps run either way
                    return
                if rc == 0:
                    running = {x.strip() for x in lines}
                    rollout_now[t.name] = " ".join(s for s in rollout_all if s in running)

            await asyncio.gather(*(up_now(t) for t in alive))
        told_rollout = False

        for st in plan.script:
            if not alive:
                out.start(st["name"])
                for t in plan.targets:
                    if t.name in conns:
                        out.line("y", f"skipping: [{t.name}] 앞 단계가 실패했어요")
                        bump(t, "skipped")
                out.end(st["name"], skipped=True)  # never ran: not a green check
                continue
            header(st["name"], st["name"])
            for cmd in [c for c in st.get("show", st["run"]).splitlines() if c.strip()][:6]:
                out.line("", f"$ {cmd}")
            uses_rollout = "ROLLOUT_SERVICES" in st["run"]
            if uses_rollout and rollout_now and not told_rollout:
                told_rollout = True
                for t in alive:
                    left = [s for s in rollout_all if s not in rollout_now.get(t.name, " ".join(rollout_all)).split()]
                    if left:
                        out.line("", f"  [{t.name}] 배포 전에 떠 있지 않던 서비스라 무중단 교체 없이 띄워요: {', '.join(left)}")

            def body_for(t: Target, st=st, uses_rollout=uses_rollout) -> str:
                variables = plan.variables
                if uses_rollout and t.name in rollout_now:
                    variables = {**variables, "ROLLOUT_SERVICES": rollout_now[t.name]}
                return ((f"export DOCKER_CONFIG={docker}\n" if docker else "") + docker_lock(st["run"])
                        + script_text(variables, st.get("pre", "") + st["run"]))

            async def step(t, conn, body_for=body_for):
                rc = await conn.run(out, SHELL, stdin=body_for(t))
                if rc < 0:
                    raise StepLost(f"exit {rc} · 명령이 중간에 멈췄어요")
                if rc != 0:
                    raise ValueError(f"exit {rc}")
                return True

            await each(st["name"], step, deploys=True)

        out.start("마무리")
        if plan.registries:
            out.line("h", "TASK [레지스트리 로그아웃] " + "*" * 24)
            for t in plan.targets:
                conn = conns.get(t.name)
                if conn:
                    try:
                        await conn.run(out, docker_dir_cleanup(docker, [r.host for r in plan.registries]), echo=False, timeout=60)
                    except (AgentError, ValueError):
                        pass
                    out.line("g", f"ok: [{t.name}]")
        await link_sites(plan, out, [(t, conns[t.name]) for t in alive])
        out.line("h", "PLAY RECAP " + "*" * 30)
        for t in plan.targets:
            x = tally.get(t.name)
            if x is None:
                out.line("r", f"{t.name:<14}: unreachable")
                continue
            out.line("r" if x["failed"] else "g", f"{t.name:<14}: ok={x['ok']}  failed={x['failed']}  skipped={x['skipped']}")
        for name, reason in plan.skipped:
            out.line("y", f"{name:<14}: unreachable · {reason}")
        out.line("", "잠금 해제: " + ", ".join(conns))
        bad = [n for n, x in tally.items() if x["failed"]] + [t.name for t in plan.targets if t.name not in tally]
        if bad:
            out.line("r", f"✘ 배포 실패 · {('“' + failed_at + '” 단계에서 ') if failed_at else ''}서버 {len(bad)}대 실패")
        else:
            out.line("g", done_line(plan, len(alive)))
        out.end("마무리", not bad)
        return not bad
    finally:
        conns.clear()
