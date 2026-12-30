"""Shared constants and DB-backed helpers.

Helpers return plain dicts in the API's shape so the deploy runner and the
routers can stay storage-agnostic.
"""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import authn
from . import models as m

CLIENT_IP = "211.234.10.8"

BUILTIN_REPO = "wharfline-builtin"
BUILTIN_URL = "/var/lib/wharfline/playbooks/builtin"
BUILTIN_BOOK = "container.yml"

IMAGE_RE = re.compile(r"^[a-z0-9.-]+(:\d+)?(/[a-z0-9._-]+)+$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
PLAYBOOK_PATH_RE = re.compile(r"^(?!/)(?!.*\.\.)[A-Za-z0-9_./-]+\.ya?ml$")

ROLES = ["Owner", "Admin", "Operator", "Deployer", "Viewer"]

# Menus a group can be given. The dashboard is always visible; Owners see everything.
MENUS = ["jobs", "runs", "registries", "repos", "inventory", "keys", "envs", "activity", "members", "security", "notes"]


def now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def new_id(prefix: str) -> str:
    return f"{prefix}{int(time.time() * 1000)}"


# ---------- settings ----------

def get_setting(db: Session, key: str) -> dict[str, Any]:
    row = db.get(m.Setting, key)
    return dict(row.value) if row else {}


DEFAULT_SERVICE_NAME = "wharfline"
SERVICE_NAME_MAX = 30


def service_name(db: Session) -> str:
    """The name in the top left and the browser tab (관리 → 보안 → 서비스 이름); "wharfline" until someone changes it."""
    return get_setting(db, "brand").get("name") or DEFAULT_SERVICE_NAME


def set_setting(db: Session, key: str, **changes: Any) -> dict[str, Any]:
    row = db.get(m.Setting, key)
    if not row:
        row = m.Setting(key=key, value={})
        db.add(row)
    row.value = {**row.value, **changes}  # reassign so the JSONB change is saved
    return dict(row.value)


def sudo_minutes(db: Session) -> int:
    return int(get_setting(db, "policy").get("sudoMinutes", 5))


def log_act(db: Session, action: str, obj: str, result: str = "ok") -> None:
    db.add(m.Activity(time=now_hms(), user=actor_name(db), action=action, object=obj, ip=client_ip(), result=result))


def client_ip() -> str:
    return authn.current().ip or CLIENT_IP


# ---------- sessions: one per browser, found by the cookie's token ----------

def session_expired(db: Session, row: m.LoginSession, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if now >= row.expires_at:
        return True
    if row.stage != "ok":
        return now - row.created_at > authn.PENDING_SECONDS
    _, idle = authn.session_limits(get_setting(db, "policy"))
    return now - row.last_seen > idle


def current_session(db: Session) -> m.LoginSession | None:
    """This request's session row (any stage), or None when there is no valid cookie."""
    ra = authn.current()
    if not ra.token:
        return None
    # Asked several times a request (login check, viewer, permission): read once per token. Holding the row also keeps
    # it in the session's identity map, which only holds rows weakly.
    known = db.info.get("wharfline_session")
    if known and known[0] == ra.token:
        return known[1]
    row = db.get(m.LoginSession, authn.token_hash(ra.token))
    if row and session_expired(db, row):
        row = None
    db.info["wharfline_session"] = (ra.token, row)
    if not row:
        return None
    if not ra.touched and row.stage == "ok" and time.time() - row.last_seen > authn.TOUCH_SECONDS:
        ra.touched = True
        _touch(row.token_hash)
    return row


def _touch(token_hash: str) -> None:
    """Record activity in its own transaction, so a read-only request does not need to commit.

    SKIP LOCKED: if this request's own transaction already changed the row, skip instead of waiting on ourselves.
    """
    from .db import SessionLocal

    mine = select(m.LoginSession.token_hash).where(m.LoginSession.token_hash == token_hash).with_for_update(skip_locked=True)
    with SessionLocal() as other:
        other.execute(update(m.LoginSession).where(m.LoginSession.token_hash.in_(mine)).values(last_seen=time.time()))
        other.commit()


def session_list(db: Session) -> list[dict[str, Any]]:
    """The signed-in member's live sessions, most recent first. `id` is a prefix of the token hash."""
    row = current_session(db)
    if not row or row.stage != "ok":
        return []
    rows = db.scalars(select(m.LoginSession).where(m.LoginSession.member_email == row.member_email, m.LoginSession.stage == "ok")
                      .order_by(m.LoginSession.last_seen.desc()))
    return [{"id": x.token_hash[:16], "agent": authn.describe_agent(x.user_agent), "ip": x.ip or "-",
             "createdAt": x.created_at * 1000, "lastSeen": x.last_seen * 1000, "current": x.token_hash == row.token_hash}
            for x in rows if not session_expired(db, x)]


def sudo_active(db: Session) -> bool:
    row = current_session(db)
    return bool(row and row.stage == "ok" and time.time() < row.sudo_until)


# ---------- who is signed in, and what they can see ----------

def current_member(db: Session) -> m.Member | None:
    """The signed-in member, from this request's session cookie. None when signed out, mid-login, or removed."""
    if email := authn.current().member_email:
        return db.get(m.Member, email)
    row = current_session(db)
    return row.member if row and row.stage == "ok" else None


def actor_name(db: Session) -> str:
    if ai := authn.current().ai:
        return ai
    me = current_member(db)
    return me.name if me else "시스템"


def me_dict(member: m.Member) -> dict[str, Any]:
    return {"name": member.name, "role": member.role, "email": member.email, "groups": [g.name for g in member.groups]}


def visible_menus(member: m.Member | None) -> list[str] | None:
    """Menus from all of the member's groups. None means every menu (Owner)."""
    if member is None:
        return []
    if member.role == "Owner":
        return None
    return [x for x in MENUS if any(x in g.menus for g in member.groups)]


def build_scope(member: m.Member | None) -> set[str] | None:
    """Build repos (owner/name) the member may see. None means every repo."""
    if member is None:
        return set()
    if member.role == "Owner" or any(g.all_builds for g in member.groups):
        return None
    return {r for g in member.groups for r in g.repos}


def repo_allowed(scope: set[str] | None, repo: str | None) -> bool:
    return scope is None or (repo or "").lower() in scope


# What each role may do (docs/security-hardening.md, B). Seeing lists, runs and logs needs only a login.
#   run          start a deploy job (a protected one needs an approval for Operators and Deployers), cancel a run
#   run_protected start a protected job without an approval
#   job_create   make a deploy job (Operators and Deployers: protected on, auto-deploy off)
#   job_edit     edit a deploy job; can_edit() decides which ones
#   approve      approve or reject a run waiting for approval
#   env          see environment variable values, and change a set as a whole
#   env_write    put new values in without ever seeing the saved ones; can_edit_env() decides in which sets
#   resources    keys, inventory, servers, registries, images, Git integration settings
#   admin        members, groups, security policy, the 자동 대응 rules
#   ops          see 자동 대응 (rules, what they did) and stop it all; changing a rule or starting it again is admin
PERMS: dict[str, set[str]] = {
    "run": {"Owner", "Admin", "Operator", "Deployer"},
    "run_protected": {"Owner", "Admin"},
    "job_create": {"Owner", "Admin", "Operator", "Deployer"},
    "job_edit": {"Owner", "Admin", "Operator", "Deployer"},
    "approve": {"Owner", "Admin"},
    "env": {"Owner", "Admin"},
    "env_write": {"Owner", "Admin", "Operator"},
    "resources": {"Owner", "Admin"},
    "ops": {"Owner", "Admin"},
    "admin": {"Owner"},
}

NO_PERM = "이 작업을 할 권한이 없어요."


def can(member: m.Member | None, action: str) -> bool:
    """Whether `member` (always the signed-in member, never an X-View-As preview) may do `action`."""
    if action in ("run_protected", "approve") and authn.current().ai:
        return False  # an AI may ask, a person decides
    return member is not None and member.role in PERMS[action]


def can_edit(member: m.Member | None, job: m.Job) -> bool:
    """Owner/Admin always; Viewer never; others if they made the job or are listed as an editor (directly or by group)."""
    return can(member, "job_edit") and can_see_job(member, job)


def can_edit_env(db: Session, member: m.Member | None, env: m.EnvSet) -> bool:
    """Whether `member` may change this .env set. Owner/Admin: any set. An Operator: not one that a job hidden from
    them also uses, since the change would reach that job's next deploy."""
    if can(member, "env"):
        return True
    return can(member, "env_write") and all(can_see_job(member, j) for j in db.scalars(select(m.Job).where(m.Job.env == env.name)))


def can_attach_env(db: Session, member: m.Member | None, env: m.EnvSet) -> bool:
    """Whether `member` may put this .env set on a job that doesn't use it yet. A job's script can send its values
    anywhere, so attaching a set is as good as reading it. Besides those who may change the set: only a set in use,
    and only by jobs the member sees."""
    if can_edit_env(db, member, env):
        return True
    users = list(db.scalars(select(m.Job).where(m.Job.env == env.name)))
    return can(member, "job_edit") and bool(users) and all(can_see_job(member, j) for j in users)


def can_copy_env(db: Session, member: m.Member | None, env: m.EnvSet) -> bool:
    """복제 copies the values of a job's set: also fine when a hidden job shares it, as long as a job the member sees uses it."""
    return can_attach_env(db, member, env) or (
        can(member, "job_edit") and any(can_see_job(member, j) for j in db.scalars(select(m.Job).where(m.Job.env == env.name))))


def can_see_job(member: m.Member | None, job: m.Job) -> bool:
    """Owner/Admin see every job; anyone else only jobs they made or are listed on as an editor (directly or by
    group), whatever their role. Hidden jobs and their runs are left out of lists and answer 404 when asked by id."""
    if member is None:
        return False
    if member.role in ("Owner", "Admin"):
        return True
    if job.created_by and job.created_by == member.email:
        return True
    editors = job.editors or {}
    if member.email in (editors.get("members") or []):
        return True
    groups = set(editors.get("groups") or [])
    return any(g.id in groups for g in member.groups)


def visible_job_ids(db: Session, member: m.Member | None) -> set[str] | None:
    """Ids of the jobs `member` may see; None means every job (Owner/Admin, who also see runs of deleted jobs)."""
    if member is not None and member.role in ("Owner", "Admin"):
        return None
    return {j.id for j in db.scalars(select(m.Job)) if can_see_job(member, j)}


# ---------- lookups (dict-shaped) ----------

def inv_of(db: Session, job: dict) -> dict | None:
    inv = db.scalar(select(m.Inventory).where(m.Inventory.name == job["inventory"]))
    return inv.to_dict() if inv else None


def image_of(db: Session, job: dict) -> dict:
    img = db.get(m.Image, job["image"]) if job.get("image") else None
    return img.to_dict() if img else {"ref": job.get("image"), "tags": [], "registry": None}


def env_by_name(db: Session, name: str) -> dict | None:
    e = db.scalar(select(m.EnvSet).where(m.EnvSet.name == name))
    return {"name": e.name, "ver": e.ver, "keys": e.var_names} if e else None


def repo_by_name(db: Session, name: str | None) -> dict | None:
    r = db.scalar(select(m.Repo).where(m.Repo.name == name)) if name else None
    return r.to_dict() if r else None


def registry_for(db: Session, ref: str, registries: list[m.Registry] | None = None) -> m.Registry | None:
    """The registry whose token pulls `ref`, read from the image address itself.

    The host decides (ghcr.io, registry.gitlab.com, git.example.com …). Among several registries on one
    host, the one whose namespace starts the image path wins (ghcr.io/acme/api -> namespace "acme"),
    then one without a namespace, then the first added. No match: a public image.
    """
    host, _, path = ref.partition("/")
    regs = registries if registries is not None else list(db.scalars(select(m.Registry).order_by(m.Registry.ord)))
    same = [r for r in regs if r.host.strip().lower() == host]
    owned = [r for r in same if r.namespace and (path + "/").startswith(r.namespace.strip("/") + "/")]
    if owned:
        return max(owned, key=lambda r: len(r.namespace))
    return next((r for r in same if not r.namespace), same[0] if same else None)


def registry_of(db: Session, job: dict) -> dict:
    """The registry that pulls the job's image (see registry_for)."""
    if not job.get("image"):
        return {"host": "", "user": "", "public": True}
    r = registry_for(db, job["image"])
    return r.to_dict() if r else {"host": job["image"].split("/")[0], "user": "", "public": True}


def groups_of(inv: dict | None) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for h in (inv or {}).get("hosts", []):
        out.setdefault(h["group"], []).append(h)
    return out


def target_hosts(inv: dict | None, groups: list[str]) -> list[dict]:
    if not inv:
        return []
    return [h for h in inv["hosts"] if not groups or h["group"] in groups]


def target_label(groups: list[str], inv: dict | None) -> str:
    all_groups = list(groups_of(inv).keys())
    return "전체" if not groups or len(groups) == len(all_groups) else ", ".join(groups)


def host_skip(h: dict) -> str:
    if h["hostKey"] != "ok":
        return "호스트 키 확인 필요"
    if h["status"] != "on":
        return "응답 없음"
    return ""


def resolve_tag(img: dict, tag: str) -> str:
    if tag != "latest":
        return tag
    return img["tags"][0]["name"] if img["tags"] else "latest"


def tag_info(img: dict, tag: str) -> dict:
    t = next((t for t in img["tags"] if t["name"] == tag), {"name": tag, "digest": "", "pushed": "-"})
    if not t["digest"]:
        # Simulated: a real runner resolves the tag in the registry and pins this digest.
        t = {**t, "digest": hashlib.sha256(f"{img['ref']}:{tag}".encode()).hexdigest()[:8]}
    return t


def last_ok_tags(db: Session, ids: list[str]) -> dict[str, str]:
    """For each job id: the tag of its last successful run with a tag other than the job's tag now. One query for
    a whole list (prev_tag asks per job). By id, not name: a renamed job keeps its runs."""
    if not ids:
        return {}
    q = (select(m.Run.job_id, m.Run.tag).join(m.Job, m.Job.id == m.Run.job_id)
         .where(m.Run.job_id.in_(ids), m.Run.status == "ok", m.Run.tag != m.Job.tag_now)
         .order_by(m.Run.job_id, m.Run.no.desc()).distinct(m.Run.job_id))
    return {jid: tag for jid, tag in db.execute(q)}


def last_run_nos(db: Session, ids: list[str]) -> dict[str, int]:
    """For each job id: the number of its newest run, whatever its status. One query for a whole list."""
    if not ids:
        return {}
    q = select(m.Run.job_id, m.Run.no).where(m.Run.job_id.in_(ids)).order_by(m.Run.job_id, m.Run.no.desc()).distinct(m.Run.job_id)
    return {jid: no for jid, no in db.execute(q)}


_ASK = object()


def prev_tag(db: Session, job: dict, img: dict, last_ok: Any = _ASK) -> str | None:
    """Last successful different tag, else the release tag one step below the current one. `last_ok`: that run's tag
    (or None) when already read for a list (last_ok_tags)."""
    if not job.get("image"):
        return None
    if last_ok is _ASK:
        r = db.scalar(
            select(m.Run.tag)
            .where(m.Run.job_id == job["id"], m.Run.status == "ok", m.Run.tag != job["tagNow"])
            .order_by(m.Run.no.desc())
            .limit(1)
        )
        last_ok = r
    if last_ok:
        return last_ok
    tags = [t["name"] for t in img["tags"] if not t["name"].startswith("sha-")]
    if job["tagNow"] in tags:
        i = tags.index(job["tagNow"])
        if i + 1 < len(tags):
            return tags[i + 1]
    return None


# ---------- validation ----------

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ENV_MAX_VARS = 500
ENV_MAX_VALUE = 32 * 1024
ENV_MAX_TEXT = 512 * 1024


INLINE_COMMENT = re.compile(r"\s#")


def env_value(raw: str) -> tuple[str, str]:
    """(value, comment) of what follows "=" on a .env line, the way docker compose reads it: a value in quotes ends at
    its closing quote (a \\" inside double quotes doesn't end it), and outside quotes " #" starts a comment.
    Quotes that don't make one such pair are taken off only when they open and close the value, as before."""
    v = raw.strip()
    if v.startswith("#") and raw[:1].isspace():
        return "", v  # `A= # note`: nothing but a comment
    if v[:1] in ("'", '"'):
        q, i = v[0], 1
        while i < len(v) and v[i] != q:
            i += 2 if q == '"' and v[i] == "\\" else 1
        rest = v[i + 1:].strip()
        if i < len(v) and (not rest or rest.startswith("#")):
            return v[1:i], rest
        if len(v) >= 2 and v[-1] == q:
            return v[1:-1], ""
    found = INLINE_COMMENT.search(v)
    return (v[:found.start()].rstrip(), v[found.start():].strip()) if found else (v, "")


def env_line(line: str) -> tuple[str, str] | None:
    """(KEY, value) of one .env line, or None for a comment, a blank line or anything without "=".
    Same rules as envLine in the web app (lib/api.ts): `export ` is dropped, then env_value."""
    t = line.strip()
    if not t or t.startswith("#") or "=" not in t:
        return None
    k, _, v = t.partition("=")
    return re.sub(r"^export\s+", "", k).strip(), env_value(v)[0]


def env_comment(line: str) -> str:
    """The comment after the value on a variable's line ("# …"), or ""."""
    return env_value(line.partition("=")[2])[1] if env_line(line) else ""


def parse_env_text(text: str) -> list[list[str]]:
    """The variables of a pasted .env, in order. Comments and blank lines stay in the text only."""
    from fastapi import HTTPException

    if len(text) > ENV_MAX_TEXT:
        raise HTTPException(400, f".env 텍스트가 너무 길어요 (최대 {ENV_MAX_TEXT // 1024}KB).")
    return [list(kv) for line in text.splitlines() if (kv := env_line(line))]


def env_write_line(k: str, v: str, comment: str = "") -> str:
    """KEY=value as env_line reads it back, quoted only when it has to be."""
    from fastapi import HTTPException

    tail = f" {comment}" if comment else ""
    for raw in (v, f'"{v}"', f"'{v}'"):
        line = f"{k}={raw}{tail}"
        if len(line.splitlines()) == 1 and env_line(line) == (k, v) and env_comment(line) == comment:
            return line
    raise HTTPException(400, f"{k} 값은 .env 한 줄로 적을 수 없어요. 줄바꿈이나 따옴표를 확인해 주세요.")


def patch_env(vars_: list[list[str]], text: str | None, put: list[list[str]], remove: list[str]) -> tuple[list[list[str]], str | None]:
    """The set with some variables put in or removed. Every other value, comment and line stays exactly as it was."""
    new, gone = dict(map(tuple, put)), set(remove)
    out = [[k, new.get(k, v)] for k, v in vars_ if k not in gone]
    have = {k for k, _ in vars_}
    out += [[k, v] for k, v in put if k not in have]
    if text is None:
        return out, None
    lines, done = [], set()
    for line in text.splitlines(keepends=True):
        kv = env_line(line)
        if kv and kv[0] in gone:
            continue
        if kv and kv[0] in new:
            end = line[len(line.rstrip("\r\n")):]
            line = env_write_line(kv[0], new[kv[0]], env_comment(line)) + end
            done.add(kv[0])
        lines.append(line)
    joined = "".join(lines)
    rest = [env_write_line(k, v) + "\n" for k, v in put if k not in done]
    if rest and joined and not joined.endswith("\n"):
        joined += "\n"
    return out, joined + "".join(rest)


def validate_vars(vars_: list[list[str]]) -> None:
    from fastapi import HTTPException

    if len(vars_) > ENV_MAX_VARS:
        raise HTTPException(400, f"변수는 {ENV_MAX_VARS}개까지 넣을 수 있어요.")
    seen: set[str] = set()
    for pair in vars_:
        if len(pair) != 2:
            raise HTTPException(400, "변수는 [이름, 값] 형식이어야 해요.")
        k, v = pair
        if not ENV_KEY_RE.match(k):
            raise HTTPException(400, f'"{k or "(빈 이름)"}"은(는) 변수 이름으로 쓸 수 없어요.')
        if len(v) > ENV_MAX_VALUE:
            raise HTTPException(400, f"{k} 값이 너무 길어요 (최대 32KB).")
        if k in seen:
            raise HTTPException(400, f"{k}이(가) 두 번 들어 있어요.")
        seen.add(k)


def diff_vars(a: list[list[str]], b: list[list[str]]) -> dict[str, list[str]]:
    A, B = dict(map(tuple, a)), dict(map(tuple, b))
    return {
        "add": [k for k in B if k not in A],
        "chg": [k for k in B if k in A and A[k] != B[k]],
        "del": [k for k in A if k not in B],
    }


# ---------- images ----------

def parse_image(text: str) -> tuple[str, str]:
    """`postgres:15` -> ("docker.io/library/postgres", "15"). The tag defaults to latest."""
    from fastapi import HTTPException

    raw = text.strip().removeprefix("https://")
    if not raw:
        raise HTTPException(400, "이미지를 넣어 주세요. 예: postgres:15")
    if "@" in raw:
        raise HTTPException(400, "digest(@sha256:…)는 넣을 수 없어요. 이미지:버전으로 넣어 주세요. digest는 배포할 때 고정돼요.")
    ref, tag = raw, "latest"
    if ":" in raw.rsplit("/", 1)[-1]:
        ref, tag = raw.rsplit(":", 1)
    ref = ref.lower()
    parts = ref.split("/")
    first = parts[0]
    if "." not in first and ":" not in first and first != "localhost":
        ref = "docker.io/" + ("library/" + ref if len(parts) == 1 else ref)
    elif first == "docker.io" and len(parts) == 2:
        ref = "docker.io/library/" + parts[1]
    if not IMAGE_RE.match(ref):
        raise HTTPException(400, "이미지 이름을 확인해 주세요. 예: postgres:15, ghcr.io/acme/api:v1.2")
    if not TAG_RE.match(tag):
        raise HTTPException(400, "태그는 영문, 숫자, . _ - 만 쓸 수 있어요. 예: v1.2.0")
    return ref, tag


def ensure_image(db: Session, ref: str, tag: str = "latest", pushed: str = "방금 등록") -> tuple[m.Image, bool, list[str]]:
    """Find or create the image row and record the tag. Returns (image, created, added tags).

    The registry is matched by host; no match means a public image. "latest" is never stored.
    """
    img = db.get(m.Image, ref)
    created = img is None
    if not img:
        reg = registry_for(db, ref)
        img = m.Image(ref=ref, registry_id=reg.id if reg else None)
        db.add(img)
    added: list[str] = []
    if tag != "latest" and tag not in {t.name for t in img.tags}:
        img.tags.insert(0, m.ImageTag(name=tag, digest="", pushed=pushed, pushed_at=time.time()))
        added.append(tag)
    return img, created, added


# ---------- playbook repos ----------

def app_slug(name: str) -> str:
    """Job name as a path-safe slug: "api-server · production" -> "api-server-production"."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "app"


def builtin_repo(db: Session) -> m.Repo:
    r = db.scalar(select(m.Repo).where(m.Repo.name == BUILTIN_REPO))
    if not r:
        r = m.Repo(name=BUILTIN_REPO, kind="builtin", url=BUILTIN_URL, branch="-", auth="-", commit="-")
        db.add(r)
        db.flush()
    return r


GIT_URL_RE = re.compile(r"^(git@|ssh://|https://)")
BRANCH_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9._/-]{1,128}$")


def repo_key_for(db: Session, url: str, key_name: str) -> tuple[m.Key | None, str]:
    """The key a repo at `url` would use, and its auth label. SSH urls need an SSH key; HTTPS urls take an optional token."""
    from fastapi import HTTPException

    is_ssh = bool(re.match(r"^(git@|ssh://)", url))
    if not key_name:
        if is_ssh:
            raise HTTPException(400, "SSH 주소는 SSH 키가 있어야 해요.")
        return None, "공개 저장소"
    key = db.scalar(select(m.Key).where(m.Key.name == key_name))
    if not key:
        raise HTTPException(400, "고른 키를 찾을 수 없어요.")
    if key.kind != ("ssh" if is_ssh else "token"):
        raise HTTPException(400, "SSH 주소에는 SSH 키를, HTTPS 주소에는 액세스 토큰을 골라 주세요.")
    return key, ("SSH 키 · " if is_ssh else "토큰 · ") + key.name


def repo_key(db: Session, repo: m.Repo) -> m.Key | None:
    """The key a repo uses now ("토큰 · name" / "SSH 키 · name"), if any."""
    name = repo.auth.split(" · ", 1)[1] if " · " in (repo.auth or "") else ""
    return db.scalar(select(m.Key).where(m.Key.name == name)) if name else None


def ensure_git_repo(db: Session, url: str, branch: str, key_name: str) -> m.Repo:
    """Reuse the repo with the same url+branch (the key is then ignored), or create one.

    SSH urls need an SSH key; HTTPS urls take an optional access token.
    """
    from fastapi import HTTPException

    u = url.strip()
    found = re.search(r"[:/]([^/:]+/[^/]+?)(\.git)?$", u)
    if not found or not GIT_URL_RE.match(u):
        raise HTTPException(400, "저장소 주소를 확인해 주세요. 예: git@github.com:org/ansible.git 또는 https://github.com/org/ansible.git")
    br = branch.strip() or "main"
    if not BRANCH_RE.match(br):
        raise HTTPException(400, "브랜치 이름을 확인해 주세요. 예: main")
    existing = db.scalar(select(m.Repo).where(m.Repo.url == u, m.Repo.branch == br))
    if existing:
        return existing
    key, auth = repo_key_for(db, u, key_name)
    base = found.group(1)
    taken = set(db.scalars(select(m.Repo.name).where(m.Repo.name.startswith(base, autoescape=True))))
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    commit = hashlib.sha1(f"{u}#{br}".encode()).hexdigest()[:7]  # simulated: a real runner reads HEAD
    repo = m.Repo(name=name, kind="git", url=u, branch=br, auth=auth, commit=commit)
    if key:
        key.used_count += 1
    db.add(repo)
    db.flush()
    log_act(db, "플레이북 레포 연결", name)
    return repo
