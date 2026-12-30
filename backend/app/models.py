"""Database tables.

`to_dict()` returns the same camelCase shape the API has always returned,
so the frontend does not need to know about the storage layer.
JSONB columns must be reassigned (not mutated in place) to be saved.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, Date, DateTime, Float, ForeignKey, Identity, Index, Integer, LargeBinary, Sequence, String, Table, Text, UniqueConstraint, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from . import composeup, crypto
from .db import Base
from .ops import report


class Setting(Base):
    """Key/value settings such as the workspace security policy."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB, default=dict)


ENVELOPE_COMPLETE = (
    "(kek_id IS NULL AND wrapped_dek IS NULL AND nonce IS NULL AND ciphertext IS NULL) OR "
    "(kek_id IS NOT NULL AND wrapped_dek IS NOT NULL AND nonce IS NOT NULL AND ciphertext IS NOT NULL)"
)


class EncryptedSecret:
    """An optional single secret string, sealed with envelope encryption (see app/crypto.py)."""

    __table_args__ = (CheckConstraint(ENVELOPE_COMPLETE, name="envelope_complete"),)

    kek_id: Mapped[str | None] = mapped_column(String(32))
    wrapped_dek: Mapped[bytes | None] = mapped_column(LargeBinary)
    nonce: Mapped[bytes | None] = mapped_column(LargeBinary)
    ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)

    def crypto_context(self) -> str:  # binds the ciphertext to this exact row
        raise NotImplementedError

    @property
    def has_secret(self) -> bool:
        return self.ciphertext is not None

    @property
    def envelope(self) -> crypto.Envelope:
        return crypto.Envelope(self.kek_id, self.wrapped_dek, self.nonce, self.ciphertext)  # type: ignore[arg-type]

    @envelope.setter
    def envelope(self, env: crypto.Envelope) -> None:
        self.kek_id, self.wrapped_dek, self.nonce, self.ciphertext = env.kek_id, env.wrapped_dek, env.nonce, env.ciphertext

    def set_secret(self, value: str) -> None:
        self.envelope = crypto.encrypt(value.encode(), self.crypto_context())

    def get_secret(self) -> str | None:
        return crypto.decrypt(self.envelope, self.crypto_context()).decode() if self.has_secret else None

    def check_secret(self) -> None:
        self.get_secret()


class Key(EncryptedSecret, Base):
    """SSH private key, access token or login password. The secret is envelope-encrypted and never returned by the API.

    A password key's fingerprint is "<login user> · 비밀번호"; the user is read back with fingerprint.split(" · ")[0].
    """

    __tablename__ = "keys"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    kind: Mapped[str] = mapped_column(String(16))  # ssh | token
    name: Mapped[str] = mapped_column(String(128), unique=True)
    type: Mapped[str] = mapped_column(String(32))
    fingerprint: Mapped[str] = mapped_column(String(256))
    public_key: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(String(32))
    last_used: Mapped[str] = mapped_column(String(64))
    used_count: Mapped[int] = mapped_column(Integer, default=0)

    def crypto_context(self) -> str:
        return f"key:{self.id}"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "name": self.name, "type": self.type, "fingerprint": self.fingerprint,
                "createdBy": self.created_by, "createdAt": self.created_at, "lastUsed": self.last_used, "usedCount": self.used_count,
                "hasSecret": self.has_secret}


class Inventory(Base):
    __tablename__ = "inventories"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    name: Mapped[str] = mapped_column(String(128), unique=True)
    key: Mapped[str] = mapped_column(String(128))
    # The SSH user its servers deploy as (new servers take it).
    ssh_user: Mapped[str] = mapped_column(String(32), default="deploy", server_default="deploy")
    hosts: Mapped[list[Host]] = relationship(back_populates="inventory", order_by="Host.id", cascade="all, delete-orphan")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "key": self.key, "user": self.ssh_user, "hosts": [h.to_dict() for h in self.hosts]}


class Host(Base):
    __tablename__ = "hosts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    inventory_id: Mapped[str] = mapped_column(ForeignKey("inventories.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    ip: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer, default=22)
    ssh_user: Mapped[str] = mapped_column(String(64))
    grp: Mapped[str] = mapped_column(String(64))
    host_key: Mapped[str] = mapped_column(String(16), default="ok")  # ok | changed
    # Pinned SSH host key ("SHA256:…"): checked on every deploy. None until the connection check or the first run records it.
    host_fingerprint: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default="on")  # on | off | pending (agent not enrolled yet)
    # The Wharfline agent on this server (agent.py, routers/agent.py). Deploys go through it; Wharfline keeps no SSH key.
    #   agent_id: random id the agent signs requests with; agent_key: its Ed25519 public key (base64, raw 32 bytes).
    #   agent_info: what it reports — hostname, ip, version, policy {users, paths}, sudo {user: bool}, containers [...],
    #   and the server's state with what is remembered about it (app/ops/report.py).
    agent_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    agent_key: Mapped[str | None] = mapped_column(String(64))
    agent_box: Mapped[str | None] = mapped_column(String(64))  # its X25519 public key: tasks are sealed to it
    agent_version: Mapped[str | None] = mapped_column(String(64))
    agent_seen: Mapped[float | None] = mapped_column(Float)
    agent_info: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    inventory: Mapped[Inventory] = relationship(back_populates="hosts")

    @property
    def is_agent(self) -> bool:
        return bool(self.agent_id)

    def to_dict(self) -> dict[str, Any]:
        info = self.agent_info or {}
        return {"id": self.id, "name": self.name, "ip": self.ip, "port": self.port, "user": self.ssh_user, "group": self.grp,
                "hostKey": self.host_key, "fingerprint": self.host_fingerprint, "status": self.status,
                "mode": "agent" if self.agent_id else ("pending" if self.status == "pending" else "ssh"),
                "agent": {"version": self.agent_version, "seen": self.agent_seen, "hostname": info.get("hostname"),
                          "policy": info.get("policy") or {}, "sudo": info.get("sudo") or {},
                          "containers": info.get("containers") or [], "health": report.view(info)} if self.agent_id else None}


class Cluster(EncryptedSecret, Base):
    """A Kubernetes cluster jobs deploy to (app/k8s). The secret is what a kubeconfig's one context needs to log in
    (k8s.client.read_config) as JSON; no API returns it."""

    __tablename__ = "clusters"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    name: Mapped[str] = mapped_column(String(64), unique=True)
    env: Mapped[str] = mapped_column(String(16))  # production | staging | development | other
    server: Mapped[str] = mapped_column(String(512))
    context: Mapped[str] = mapped_column(String(255))
    auth: Mapped[str] = mapped_column(String(16))  # token | cert
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[float] = mapped_column(Float, default=time.time)
    checked_at: Mapped[float | None] = mapped_column(Float)
    seen_at: Mapped[float | None] = mapped_column(Float)  # the last check that worked
    error: Mapped[str] = mapped_column(String(300), default="", server_default="")  # what the last check said; "" when it worked
    fails: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))  # checks in a row that didn't
    # What the last check that worked saw (k8s.client.probe, k8s.check): {version, nodes, nodesReady, namespaces, broad, workloads}
    info: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))

    def crypto_context(self) -> str:
        return f"cluster:{self.id}"

    def connection(self) -> dict[str, Any]:
        return json.loads(self.get_secret() or "{}")

    def to_dict(self) -> dict[str, Any]:
        info = self.info or {}
        return {"id": self.id, "name": self.name, "env": self.env, "context": self.context, "server": self.server, "auth": self.auth,
                "createdBy": self.created_by, "createdAt": self.created_at, "ok": not self.error, "error": self.error, "checkedAt": self.checked_at,
                "seenAt": self.seen_at, **{k: info.get(k) for k in ("version", "nodes", "nodesReady", "broad")}, "namespaces": info.get("namespaces") or []}


class EnrollToken(Base):
    """A one-time token an agent trades for its place on a server. Only the SHA-256 is kept; it expires in minutes."""

    __tablename__ = "agent_enroll_tokens"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    host_id: Mapped[int] = mapped_column(ForeignKey("hosts.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[float] = mapped_column(Float)
    created_by: Mapped[str | None] = mapped_column(String(255))
    used_at: Mapped[float | None] = mapped_column(Float)


class RunArtifact(EncryptedSecret, Base):
    """A file a playbook fetched to its controller (the agent) during a run, e.g. a generated key. Content is sealed."""

    __tablename__ = "run_artifacts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_no: Mapped[int] = mapped_column(Integer, index=True)
    host: Mapped[str] = mapped_column(String(128))
    path: Mapped[str] = mapped_column(String(512))
    size: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[float] = mapped_column(Float, default=time.time)

    def crypto_context(self) -> str:
        return f"run-artifact:{self.run_no}:{self.host}:{self.path}"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "host": self.host, "path": self.path, "size": self.size, "at": self.created_at}


class Repo(Base):
    __tablename__ = "repos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    kind: Mapped[str] = mapped_column(String(16))  # git | local | builtin
    url: Mapped[str] = mapped_column(Text)
    branch: Mapped[str] = mapped_column(String(128))
    auth: Mapped[str] = mapped_column(String(255))
    commit: Mapped[str] = mapped_column(String(64))

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "kind": self.kind, "url": self.url, "branch": self.branch, "auth": self.auth,
                "commit": self.commit}


class Registry(EncryptedSecret, Base):
    """Pull token is envelope-encrypted; public registries have none."""

    __tablename__ = "registries"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    name: Mapped[str] = mapped_column(String(128))
    host: Mapped[str] = mapped_column(String(255))
    namespace: Mapped[str] = mapped_column(String(128))
    auth: Mapped[str] = mapped_column(String(128))
    user: Mapped[str] = mapped_column("username", String(128))

    def crypto_context(self) -> str:
        return f"registry:{self.id}"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "host": self.host, "namespace": self.namespace, "auth": self.auth, "user": self.user,
                "hasSecret": self.has_secret}


class Image(Base):
    __tablename__ = "images"
    ref: Mapped[str] = mapped_column(String(512), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    registry_id: Mapped[str | None] = mapped_column(ForeignKey("registries.id", ondelete="SET NULL"))
    tags: Mapped[list[ImageTag]] = relationship(order_by="ImageTag.pushed_at.desc()", cascade="all, delete-orphan")

    def to_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "registry": self.registry_id, "tags": [t.to_dict() for t in self.tags]}


class ImageTag(Base):
    """Listed newest first by pushed_at (epoch seconds when the tag was seen)."""

    __tablename__ = "image_tags"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    image_ref: Mapped[str] = mapped_column(ForeignKey("images.ref", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    digest: Mapped[str] = mapped_column(String(128))
    pushed: Mapped[str] = mapped_column(String(64))
    pushed_at: Mapped[float] = mapped_column(Float, default=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "digest": self.digest, "pushed": self.pushed}


class EncryptedVars:
    """Variables sealed with envelope encryption (see app/crypto.py).

    Only the variable names are stored readable, for listings and log masking.
    Values are decrypted on demand and never cached on the row.
    """

    var_names: Mapped[list[str]] = mapped_column(JSONB, default=list)
    kek_id: Mapped[str] = mapped_column(String(32))
    wrapped_dek: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)

    def crypto_context(self) -> str:  # binds the ciphertext to this exact row
        raise NotImplementedError

    @property
    def envelope(self) -> crypto.Envelope:
        return crypto.Envelope(self.kek_id, self.wrapped_dek, self.nonce, self.ciphertext)

    @envelope.setter
    def envelope(self, env: crypto.Envelope) -> None:
        self.kek_id, self.wrapped_dek, self.nonce, self.ciphertext = env.kek_id, env.wrapped_dek, env.nonce, env.ciphertext

    def set_vars(self, vars_: list[list[str]], text: str | None = None) -> None:
        """text: the .env as it was written (comments, blank lines, order), sealed with the values.
        Without it the payload is the bare list, as rows written before text was kept."""
        self.var_names = [k for k, _ in vars_]
        payload: Any = {"vars": vars_, "text": text} if text is not None else vars_
        self.envelope = crypto.seal_json(payload, self.crypto_context())

    def get_payload(self) -> tuple[list[list[str]], str | None]:
        """(vars, text) in one decryption; text is None for rows saved as a bare list."""
        p = crypto.open_json(self.envelope, self.crypto_context())
        return (p["vars"], p.get("text")) if isinstance(p, dict) else (p, None)

    def get_vars(self) -> list[list[str]]:
        return self.get_payload()[0]

    def get_text(self) -> str | None:
        return self.get_payload()[1]

    def check_secret(self) -> None:
        self.get_vars()


class EnvSet(EncryptedVars, Base):
    __tablename__ = "env_sets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    name: Mapped[str] = mapped_column(String(255), unique=True)
    ver: Mapped[int] = mapped_column(Integer, default=1)
    updated: Mapped[str] = mapped_column(String(128))
    versions: Mapped[list[EnvVersion]] = relationship(order_by="EnvVersion.ver.desc()", cascade="all, delete-orphan")

    def crypto_context(self) -> str:
        return f"env_set:{self.id}"


class EnvVersion(EncryptedVars, Base):
    __tablename__ = "env_versions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    env_id: Mapped[str] = mapped_column(ForeignKey("env_sets.id", ondelete="CASCADE"), index=True)
    ver: Mapped[int] = mapped_column(Integer)
    updated: Mapped[str] = mapped_column(String(128))

    def crypto_context(self) -> str:
        return f"env_version:{self.env_id}:{self.ver}"


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    name: Mapped[str] = mapped_column(String(255), unique=True)
    image: Mapped[str | None] = mapped_column(String(512))  # ref without tag; None when the playbook needs no image
    tag_now: Mapped[str] = mapped_column(String(128), default="-")
    default_tag: Mapped[str] = mapped_column(String(128), default="latest")
    repo: Mapped[str | None] = mapped_column(String(255))  # Repo.name; None for an SSH script job
    book: Mapped[str | None] = mapped_column(String(255))  # playbook path inside the repo; None for an SSH script job
    script: Mapped[list[dict[str, str]] | None] = mapped_column(JSONB)  # SSH script steps [{name, run}], in order
    service_path: Mapped[str | None] = mapped_column(String(255))  # SSH script jobs: folder on the servers (SERVICE_PATH)
    files: Mapped[list[dict[str, str]] | None] = mapped_column(JSONB)  # uploaded to SERVICE_PATH before the script: [{path, content}]
    extra_images: Mapped[list[dict[str, str]] | None] = mapped_column(JSONB)  # more watched images: [{ref, var, defaultTag, tagNow}]
    files_ver: Mapped[int | None] = mapped_column(Integer)  # current JobFileVersion.ver
    hook_rule: Mapped[str] = mapped_column(String(200), default="v", server_default="v")  # which new tags auto-deploy (githooks.tag_matches)
    inventory: Mapped[str] = mapped_column(String(128))
    targets: Mapped[list[str]] = mapped_column(JSONB, default=list)
    env: Mapped[str] = mapped_column(String(255))
    hook: Mapped[bool] = mapped_column(Boolean, default=False)
    protected: Mapped[bool] = mapped_column(Boolean, default=True)
    lock: Mapped[bool] = mapped_column(Boolean, default=True)
    rollback: Mapped[bool] = mapped_column(Boolean, default=True)
    last_status: Mapped[str] = mapped_column(String(16), default="warn")
    last_time: Mapped[str] = mapped_column(String(64), default="아직 실행 안 함")
    last_duration: Mapped[str] = mapped_column(String(32), default="-")
    last_at: Mapped[float | None] = mapped_column(Float)  # when the last run ended (epoch seconds); lists show "N분 전" from it
    # Who may edit besides Owner/Admin and the creator: group ids and member emails.
    editors: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB, default=lambda: {"groups": [], "members": []}, server_default=text("""'{"groups": [], "members": []}'::jsonb"""))
    created_by: Mapped[str | None] = mapped_column(String(255))  # member email
    # Git playbook jobs only (None otherwise): plain playbook variables [[name, value], ...];
    # secret ones live encrypted in JobSecretVars.
    play_vars: Mapped[list[list[str]] | None] = mapped_column(JSONB)
    # A Docker Compose app: an SSH script job with fixed steps and one file. repo/book: where the file comes from (None when pasted).
    compose: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # The server account the job's commands and files run as (scripts, compose, playbooks). None: the inventory's user.
    run_user: Mapped[str | None] = mapped_column(String(32))
    # Which Git repo's CI builds which of the job's images, and what deploys them: [{url, repo, branch, images, on, check}]
    # (app/buildrepos.py).
    build_repos: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    links: Mapped[list[dict[str, str]] | None] = mapped_column(JSONB)  # web links of the deployed service: [{name, url}]
    # Files from a repo (app/repofiles.py): when they changed there, a deploy waits for someone to look at them.
    detect_changes: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # One tag variable read by different images (`api:${TAG}`, `web:${TAG}`): each image gets its own version
    # (deploy.derived_images gives it a variable of its own; executor.per_image_files points its image: line at it).
    # Off: one version for all of them, as jobs made before this was kept.
    tag_per_image: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("false"))
    # Seconds an auto-deploy waits after a push or a finished build for more of the same release; None: the server's
    # default (runner.AUTO_DELAY, WHARFLINE_AUTO_DELAY).
    auto_delay: Mapped[int | None] = mapped_column(Integer)
    # When what 자동 배포 follows last changed (on/off, tag rule, images): tags pushed before it were never meant to deploy.
    hook_at: Mapped[float | None] = mapped_column(Float)
    # 자동 배포 held back by the ops rules, without touching `hook` (app/ops/hold.py): {paused: {reason, at}, blocked: ["ref:tag"]}
    hook_hold: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 도메인: routed through each server's nginx proxy after a deploy (app/jobsites.py): [{domain, target}], and
    # {domain, gone: true} for ones taken off, which the next deploy removes.
    sites: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    # 배포 후 확인 (app/verify.py): {kind: http, url, status, timeout} or {kind: health, timeout}; None: off
    verify: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # 내리고 올릴지 (app/composeup.py): "down" takes everything down before `docker compose up`, "some" only down_services;
    # None: replace what changed
    up_mode: Mapped[str | None] = mapped_column(String(16))
    down_services: Mapped[list | None] = mapped_column(JSONB)
    # 자동 배포할 서비스 (app/composeup.only): auto deploys start only these services of the compose file; None: all of them
    auto_services: Mapped[list | None] = mapped_column(JSONB)
    # 올린 뒤 지켜보기 (app/composestate.py): seconds the containers are watched after a compose deploy, 0: off; None: the default
    watch: Mapped[int | None] = mapped_column(Integer)
    # 배포 방식 (app/deployers.py): compose (servers; `inventory` and `targets`) | kubernetes (`kube`)
    deploy_kind: Mapped[str] = mapped_column(String(16), default="compose", server_default="compose")
    # {cluster: id, namespace, kind: Deployment | StatefulSet, name, container, timeout: seconds}; and for a job that applies
    # the yaml of a folder in `repo`: mode "manifest", path
    kube: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    playbook_repo: Mapped[Repo | None] = relationship(primaryjoin="foreign(Job.repo) == Repo.name", viewonly=True)

    def to_dict(self) -> dict[str, Any]:
        r = self.playbook_repo
        if self.deploy_kind == "kubernetes":
            playbook = {"repo": self.repo or "", "kind": "kubernetes", "url": r.url if r else "", "branch": r.branch if r else "-",
                        "path": f"{self.kube['path']} 폴더" if self.kube.get("mode") == "manifest" else f"{self.kube['kind']} {self.kube['name']}"}
        elif self.script is not None:
            playbook = {"repo": self.repo or "", "kind": "script", "url": r.url if r else "", "branch": r.branch if r else "",
                        "path": "Docker Compose" if self.compose else f"SSH 스크립트 · {len(self.script)}단계"}
        elif self.repo is None:  # a playbook uploaded with its files (stored in `files`, run from a temp folder)
            playbook = {"repo": "", "kind": "upload", "url": "", "branch": "-", "path": self.book}
        else:
            playbook = {"repo": self.repo, "kind": r.kind if r else "git", "url": r.url if r else "",
                        "branch": r.branch if r else "-", "path": self.book}
        return {"id": self.id, "name": self.name, "deployKind": self.deploy_kind, "kube": self.kube,
                "image": self.image, "tagNow": self.tag_now, "defaultTag": self.default_tag,
                "playbook": playbook, "script": self.script, "servicePath": self.service_path,
                "compose": self.compose, "composePath": self.book if self.compose else None,
                "files": [{"path": f["path"], "size": len(f["content"].encode())} for f in self.files or []],
                "filesVer": self.files_ver, "hookRule": self.hook_rule,
                "extraImages": [dict(x) for x in self.extra_images or []],
                "inventory": self.inventory, "targets": self.targets, "env": self.env,
                "hook": self.hook, "protected": self.protected, "lock": self.lock, "rollback": self.rollback,
                "last": {"status": self.last_status, "time": self.last_time, "duration": self.last_duration, "at": self.last_at},
                "runUser": self.run_user,
                "buildRepos": [dict(x) for x in self.build_repos or []],
                "links": [dict(x) for x in self.links or []],
                # A file + script job whose files come from a repo folder (repofiles); the Compose app has composePath.
                "repoSource": {"url": r.url, "branch": r.branch, "path": self.book}
                if self.script is not None and not self.compose and self.repo and self.book and r else None,
                "detectChanges": self.detect_changes,
                "tagPerImage": self.tag_per_image,
                "autoDelay": self.auto_delay,
                "sites": [{"domain": x["domain"], "target": x["target"]} for x in self.sites or [] if not x.get("gone")],
                "editors": {"groups": list((self.editors or {}).get("groups", [])),
                            "members": list((self.editors or {}).get("members", []))},
                "createdBy": self.created_by, "hookHold": self.hook_hold, "verify": self.verify,
                # A job that runs docker compose: how it goes up, whether it can go down first, and how long it is watched (0: off).
                "usesCompose": composeup.uses(self.script), "canDown": composeup.can_down(self.script), "upMode": self.up_mode or "replace", "downServices": self.down_services or [],
                "autoServices": self.auto_services, "watch": self.watch}


def _image_refs(extras: list[dict[str, str]] | None) -> list[str]:
    return [x.get("ref", "") for x in extras or []]


@event.listens_for(Job.hook, "set", active_history=True)
@event.listens_for(Job.hook_rule, "set", active_history=True)
@event.listens_for(Job.image, "set", active_history=True)
@event.listens_for(Job.extra_images, "set", active_history=True)
def _hook_changed(job: Job, value: Any, old: Any, initiator: Any) -> None:
    if initiator.key == "extra_images" and isinstance(old, list | None) and _image_refs(value) == _image_refs(old):
        return  # a deploy writes tagNow into the same images
    if value != old:
        job.hook_at = time.time()


class JobSecretVars(EncryptedVars, Base):
    """Secret playbook variables of a Git playbook job. Only the names are readable; values never leave the server."""

    __tablename__ = "job_secret_vars"
    job_id: Mapped[str] = mapped_column(String(32), ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)

    def crypto_context(self) -> str:
        return f"job-vars:{self.job_id}"


# Run numbers continue after the sample history (#179–#184).
run_no_seq = Sequence("run_no_seq", start=185, metadata=Base.metadata)


class Run(Base):
    __tablename__ = "runs"
    no: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    job: Mapped[str] = mapped_column(String(255))
    job_id: Mapped[str] = mapped_column(String(32), index=True)
    target: Mapped[str] = mapped_column(String(255))
    tag: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    by: Mapped[str] = mapped_column(String(64))
    trigger: Mapped[str] = mapped_column(String(64))
    time: Mapped[str] = mapped_column(String(64))
    duration: Mapped[str] = mapped_column(String(32))
    steps: Mapped[list[str] | None] = mapped_column(JSONB)
    # masked events, saved when the run ends. Read only when asked for (one run's log): lists of runs leave it alone.
    log: Mapped[list[dict] | None] = mapped_column(JSONB, deferred=True)
    started_at: Mapped[float | None] = mapped_column(Float)
    # Approval of protected jobs: status "approval" until an Owner/Admin approves ("run") or rejects ("rejected").
    requested_by: Mapped[str | None] = mapped_column(String(255))  # member email; None for auto-deploy
    extra_tags: Mapped[dict[str, str] | None] = mapped_column(JSONB)  # tag of each extra image: {VAR: tag}
    files_ver: Mapped[int | None] = mapped_column(Integer)  # file bundle version this run deployed
    decided_by: Mapped[str | None] = mapped_column(String(255))  # member email of who approved or rejected
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    build_id: Mapped[int | None] = mapped_column(Integer, index=True)  # the last CI build that went into this auto-deploy (all of them: RunBuild)
    finished_at: Mapped[float | None] = mapped_column(Float)  # None while it plays, and for runs from before this was kept
    origin: Mapped[str | None] = mapped_column(String(16))  # manual | auto | retry | rollback; None for runs from before this was kept
    # Why it failed, for what may follow (app/ops/failure.py): {kind, step, hosts}
    failure: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # What it deployed besides the images (app/ops/jobconfig.py): {files, env, setup, remote}
    config: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # The yaml it applied to a cluster, for going back to it (app/k8s/apply.py): {commit, cluster, namespace, objects}. Never sent to the pages.
    manifests: Mapped[dict[str, Any] | None] = mapped_column(JSONB, deferred=True)
    # The decision (ops_actions.id) that started it. Unique: one decision never makes two runs. No foreign key: decisions are
    # tidied away after half a year, runs stay.
    ops_action_id: Mapped[int | None] = mapped_column(Integer, unique=True)
    # replace | some | down: how a docker compose job goes up in this run (app/composeup.py); None: no compose, or from before this was kept
    up_mode: Mapped[str | None] = mapped_column(String(16))
    down_services: Mapped[list | None] = mapped_column(JSONB)  # the ones "some" takes down first
    only_services: Mapped[list | None] = mapped_column(JSONB)  # 배포할 서비스: the only ones this run starts (composeup.only); None: all
    # What became of each service, with the end of its log after a failure (app/composestate.py). Logs only for members who may run.
    services: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), deferred=True)

    def to_dict(self) -> dict[str, Any]:
        d = {"no": self.no, "job": self.job, "jobId": self.job_id, "target": self.target, "tag": self.tag,
             "status": self.status, "by": self.by, "trigger": self.trigger, "time": self.time, "at": self.started_at, "duration": self.duration,
             "requestedBy": self.requested_by, "decidedBy": self.decided_by, "extraTags": self.extra_tags or {}, "filesVer": self.files_ver,
             "buildId": self.build_id, "origin": self.origin, "failure": self.failure, "opsActionId": self.ops_action_id, "upMode": self.up_mode, "downServices": self.down_services,
             "onlyServices": self.only_services, "decidedAt": self.decided_at.isoformat() if self.decided_at else None}
        if self.steps:
            d["steps"] = self.steps
        return d


class RunBuild(Base):
    """An image a build brought to a run. Builds close together share one run (runner.queue_auto)."""

    __tablename__ = "run_builds"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_no: Mapped[int] = mapped_column(ForeignKey("runs.no", ondelete="CASCADE"), index=True)
    build_id: Mapped[int] = mapped_column(ForeignKey("builds.id", ondelete="CASCADE"), index=True)
    image: Mapped[str] = mapped_column(String(512), default="", server_default="")  # ref; "" = the whole job, or not known
    # The run deployed another build's version of the image instead. replaced_by: that build, None when it isn't known.
    replaced: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    replaced_by: Mapped[int | None] = mapped_column(ForeignKey("builds.id", ondelete="SET NULL"))


class Activity(Base):
    """Newest first by id. A real build chains a hash of the previous row into each row."""

    __tablename__ = "activity"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    time: Mapped[str] = mapped_column(String(32))
    user: Mapped[str] = mapped_column("username", String(128))
    action: Mapped[str] = mapped_column(String(128))
    object: Mapped[str] = mapped_column(Text)
    ip: Mapped[str] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(16))

    def to_dict(self) -> dict[str, Any]:
        return {"time": self.time, "user": self.user, "action": self.action, "object": self.object, "ip": self.ip, "result": self.result}


class Login(Base):
    __tablename__ = "logins"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    time: Mapped[str] = mapped_column(String(32))
    user: Mapped[str] = mapped_column("username", String(255))
    method: Mapped[str] = mapped_column(String(64))
    ip: Mapped[str] = mapped_column(String(64))
    location: Mapped[str] = mapped_column(String(128))
    agent: Mapped[str] = mapped_column(String(255))
    result: Mapped[str] = mapped_column(String(16))

    def to_dict(self) -> dict[str, Any]:
        return {"time": self.time, "user": self.user, "method": self.method, "ip": self.ip, "location": self.location,
                "agent": self.agent, "result": self.result}


member_groups = Table(
    "member_groups",
    Base.metadata,
    Column("member_email", ForeignKey("members.email", ondelete="CASCADE", onupdate="CASCADE"), primary_key=True),
    Column("group_id", ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
)


class Member(EncryptedSecret, Base):
    """`role` decides what a member can do; their groups decide which menus and builds they see.

    The TOTP secret (and a not-yet-confirmed one during setup) is envelope-encrypted as JSON
    `{"secret": ..., "pending": ...}`; `tfa` is true only when a confirmed secret exists.
    Recovery codes are stored as bcrypt hashes.
    """

    __tablename__ = "members"
    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    name: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16))
    tfa: Mapped[bool] = mapped_column(Boolean, default=False)
    last: Mapped[str] = mapped_column(String(64))
    password_hash: Mapped[str | None] = mapped_column(String(255))
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    locked_until: Mapped[float | None] = mapped_column(Float)
    recovery_codes: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    tfa_last_step: Mapped[int | None] = mapped_column(BigInteger)  # last TOTP step used, so a code works only once
    groups: Mapped[list[Group]] = relationship(secondary=member_groups, back_populates="members", order_by="Group.ord")

    def crypto_context(self) -> str:
        return f"member_tfa:{self.email}"

    def tfa_state(self) -> dict[str, str | None]:
        raw = self.get_secret()
        return json.loads(raw) if raw else {}

    def set_tfa_state(self, secret: str | None, pending: str | None) -> None:
        if secret is None and pending is None:
            self.kek_id = self.wrapped_dek = self.nonce = self.ciphertext = None
        else:
            self.set_secret(json.dumps({"secret": secret, "pending": pending}))
        self.tfa = secret is not None

    def is_locked(self, now: float | None = None) -> bool:
        return bool(self.locked_until and self.locked_until > (time.time() if now is None else now))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "email": self.email, "role": self.role, "tfa": self.tfa, "last": self.last,
                "groups": [g.id for g in self.groups], "locked": self.is_locked(), "mustChangePassword": self.must_change_password}


class Group(Base):
    """A set of members who see the same menus and the builds of the same repos.

    `all_builds` grants every build repo, including ones added later; otherwise only `repos` (owner/name, lower case).
    """

    __tablename__ = "groups"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ord: Mapped[int] = mapped_column(Integer, Identity())
    name: Mapped[str] = mapped_column(String(64), unique=True)
    menus: Mapped[list[str]] = mapped_column(JSONB, default=list)
    all_builds: Mapped[bool] = mapped_column(Boolean, default=False)
    repos: Mapped[list[str]] = mapped_column(JSONB, default=list)
    members: Mapped[list[Member]] = relationship(secondary=member_groups, back_populates="groups", order_by="Member.ord")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "menus": self.menus, "allBuilds": self.all_builds, "repos": self.repos,
                "members": [x.email for x in self.members]}


class LoginSession(Base):
    """One signed-in browser. The cookie holds a random token; only its SHA-256 is stored.

    `stage` is "ok" for a full login; "totp", "password" or "tfa_setup" while a login still
    needs the second factor, a new password, or 2FA setup (required by policy).
    """

    __tablename__ = "sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    member_email: Mapped[str] = mapped_column(ForeignKey("members.email", ondelete="CASCADE", onupdate="CASCADE"), index=True)
    stage: Mapped[str] = mapped_column(String(16), default="ok")
    created_at: Mapped[float] = mapped_column(Float)
    last_seen: Mapped[float] = mapped_column(Float)
    expires_at: Mapped[float] = mapped_column(Float)
    sudo_until: Mapped[float] = mapped_column(Float, default=0.0)
    user_agent: Mapped[str] = mapped_column(String(512), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    member: Mapped[Member] = relationship()


class Build(Base):
    """A CI run reported by a Git host: Gitea/GitHub Actions workflow runs or GitLab pipelines."""

    __tablename__ = "builds"
    __table_args__ = (UniqueConstraint("host", "repo", "run_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(16), default="gitea", server_default="gitea")  # gitea | github | gitlab
    host: Mapped[str] = mapped_column(String(255), default="", server_default="")  # buildrepos.host_of; "" when no event told it
    repo: Mapped[str] = mapped_column(String(255), index=True)  # owner/name, lower case
    run_id: Mapped[int] = mapped_column(BigInteger)
    run_number: Mapped[int | None] = mapped_column(Integer)
    # GitHub's run_attempt (a Re-run keeps the run id and counts up). None: the host doesn't say (Gitea, GitLab).
    attempt: Mapped[int | None] = mapped_column(Integer)
    # Ended by hand (상태 바꾸기) while its host never said so: whatever the host reports next still counts.
    hand_ended: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    workflow: Mapped[str] = mapped_column(String(255), default="")
    title: Mapped[str] = mapped_column(String(512), default="")
    status: Mapped[str] = mapped_column(String(16))  # queued | in_progress | success | failure | cancelled | skipped
    branch: Mapped[str | None] = mapped_column(String(255))
    sha: Mapped[str | None] = mapped_column(String(64))
    url: Mapped[str | None] = mapped_column(Text)
    step: Mapped[str | None] = mapped_column(String(255))  # current job name while running
    tag: Mapped[str | None] = mapped_column(String(128))  # image tag pushed by this run
    # Registered images it pushed: [{image, tag, held}]. held: not deployed yet, the build's success deploys it.
    pushed: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    started_at: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float)

    @property
    def active(self) -> bool:
        return self.status in ("queued", "in_progress")

    @property
    def reports_end(self) -> bool:
        """The whole run was reported, not just a job inside it, so its end will be too."""
        return bool(self.run_number or self.workflow)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "provider": self.provider, "host": self.host, "repo": self.repo, "runId": self.run_id, "runNumber": self.run_number, "workflow": self.workflow,
                "title": self.title, "status": self.status, "active": self.active, "branch": self.branch, "sha": self.sha,
                "url": self.url, "step": self.step, "tag": self.tag, "startedAt": self.started_at, "updatedAt": self.updated_at}


class JobFileVersion(Base):
    """One saved version of a job's file bundle: the full files, who saved it, and what changed from the previous one."""

    __tablename__ = "job_file_versions"
    __table_args__ = (UniqueConstraint("job_id", "ver"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    ver: Mapped[int] = mapped_column(Integer)
    files: Mapped[list[dict[str, str]]] = mapped_column(JSONB)  # [{path, content}]
    changes: Mapped[dict[str, list[str]]] = mapped_column(JSONB)  # {added, changed, removed}: paths
    created_at: Mapped[float] = mapped_column(Float)
    created_by: Mapped[str] = mapped_column(String(128))

    def summary(self) -> dict[str, Any]:
        return {"ver": self.ver, "createdAt": self.created_at, "createdBy": self.created_by, "changes": self.changes,
                "count": len(self.files)}


class OpsEvent(Base):
    """One operating problem from when it is noticed until it is over (app/ops). `dedup_key` names it; only one row per
    key is open at a time, so a problem that goes on updates its row.

    watching: seen, but not for long enough yet · open · resolved
    """

    __tablename__ = "ops_events"
    __table_args__ = (Index("uq_ops_events_active", "dedup_key", unique=True, postgresql_where=text("state <> 'resolved'")),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    severity: Mapped[str] = mapped_column(String(8))  # bad | warn | info
    dedup_key: Mapped[str] = mapped_column(String(255), index=True)
    state: Mapped[str] = mapped_column(String(16))
    job_id: Mapped[str | None] = mapped_column(String(32), index=True)
    host_id: Mapped[int | None] = mapped_column(Integer)
    run_no: Mapped[int | None] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))  # {text, …}: no secrets, no log lines
    count: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    needs_eval: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))  # the rules have not looked at its last change
    first_at: Mapped[float] = mapped_column(Float)
    last_at: Mapped[float] = mapped_column(Float)
    opened_at: Mapped[float | None] = mapped_column(Float)
    resolved_at: Mapped[float | None] = mapped_column(Float)
    muted_until: Mapped[float | None] = mapped_column(Float)
    muted_by: Mapped[str | None] = mapped_column(String(255))

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "severity": self.severity, "state": self.state, "title": self.title,
                "text": (self.detail or {}).get("text", ""), "jobId": self.job_id, "hostId": self.host_id, "runNo": self.run_no,
                "count": self.count, "openedAt": self.opened_at, "resolvedAt": self.resolved_at, "lastAt": self.last_at,
                "mutedUntil": self.muted_until}


class OpsRule(Base):
    """What someone changed on a built-in rule (app/ops/rules.py); a rule without a row runs on its defaults."""

    __tablename__ = "ops_rules"
    key: Mapped[str] = mapped_column(String(48), primary_key=True)
    mode: Mapped[str] = mapped_column(String(8))  # off | observe | on
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    updated_by: Mapped[str | None] = mapped_column(String(255))
    updated_at: Mapped[float | None] = mapped_column(Float)


class OpsAction(Base):
    """What a rule did, or decided not to do, about an event. The unique key makes each decision once.

    planned → running → ok | failed | unknown, waiting_approval on the way for ones a person approves;
    skipped: a condition said no · observed: the rule only watches, this is what it would have done
    """

    __tablename__ = "ops_actions"
    __table_args__ = (UniqueConstraint("rule_key", "action", "trigger_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("ops_events.id", ondelete="CASCADE"), index=True)
    rule_key: Mapped[str] = mapped_column(String(48))
    rule_version: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    action: Mapped[str] = mapped_column(String(32))  # notify | retry | rollback | deploy | pause_hook
    trigger_key: Mapped[str] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(20), index=True)
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))  # {checks: [{label, ok, note}], …}
    job_id: Mapped[str | None] = mapped_column(String(32), index=True)
    run_no: Mapped[int | None] = mapped_column(Integer)
    not_before: Mapped[float | None] = mapped_column(Float)
    expires_at: Mapped[float | None] = mapped_column(Float)
    claimed_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[float] = mapped_column(Float)
    started_at: Mapped[float | None] = mapped_column(Float)
    finished_at: Mapped[float | None] = mapped_column(Float)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "eventId": self.event_id, "rule": self.rule_key, "action": self.action, "state": self.state,
                "reason": self.reason, "checks": (self.snapshot or {}).get("checks") or [], "jobId": self.job_id, "runNo": self.run_no,
                "expiresAt": self.expires_at, "createdAt": self.created_at, "finishedAt": self.finished_at}


class AiAnswer(Base):
    """What an AI said about a failed run (app/ai/explain.py), kept so it is asked once. Secrets are hidden before it is asked."""

    __tablename__ = "ai_answers"
    run_no: Mapped[int] = mapped_column(ForeignKey("runs.no", ondelete="CASCADE"), primary_key=True, autoincrement=False)
    answer: Mapped[dict[str, Any]] = mapped_column(JSONB)  # {what, why, steps, sure}
    model: Mapped[str] = mapped_column(String(64))
    demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[float] = mapped_column(Float)

    def to_dict(self) -> dict[str, Any]:
        return {**self.answer, "model": self.model, "demo": self.demo, "at": self.created_at}


class OpsAdvice(Base):
    """What an AI wrote on an event of 자동 대응 (app/ai/advice.py). One row per event, so it is asked once.

    new → asking → done | failed; limit: the hour's questions were used up. The last two show the rules' explanation.
    """

    __tablename__ = "ops_advice"
    event_id: Mapped[int] = mapped_column(ForeignKey("ops_events.id", ondelete="CASCADE"), primary_key=True, autoincrement=False)
    state: Mapped[str] = mapped_column(String(8))
    answer: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # {summary, next, sure}
    model: Mapped[str] = mapped_column(String(64), default="", server_default=text("''"))
    demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    job_ids: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))  # who may read it: someone who sees all of these
    tell: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))  # a second message with the answer is still to be sent
    created_at: Mapped[float] = mapped_column(Float)
    asked_at: Mapped[float | None] = mapped_column(Float, index=True)  # None: the AI wasn't asked


class AiUsage(Base):
    """How much the AI was used on a day (app/ai/usage.py). Numbers only."""

    __tablename__ = "ai_usage"
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    feature: Mapped[str] = mapped_column(String(16), primary_key=True)  # explain | advice | chat | test
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    demo: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    calls: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    failed: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    sent: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))  # tokens the AI read
    got: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))  # tokens it wrote


class ApiToken(Base):
    """Lets an outside agent use Wharfline as one member (app/ai/tokens.py). Only the SHA-256 is kept."""

    __tablename__ = "api_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(40))
    member_email: Mapped[str] = mapped_column(ForeignKey("members.email", ondelete="CASCADE", onupdate="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    hint: Mapped[str] = mapped_column(String(8))  # its last characters, to tell tokens apart
    scope: Mapped[str] = mapped_column(String(8))  # read | run
    created_at: Mapped[float] = mapped_column(Float)
    expires_at: Mapped[float] = mapped_column(Float)
    last_used_at: Mapped[float | None] = mapped_column(Float)
    revoked_at: Mapped[float | None] = mapped_column(Float)
    member: Mapped[Member] = relationship()

    def to_dict(self) -> dict[str, Any]:
        state = "revoked" if self.revoked_at else "expired" if self.expires_at <= time.time() else "ok"
        return {"id": self.id, "name": self.name, "member": self.member.name, "memberEmail": self.member_email, "hint": self.hint, "scope": self.scope, "state": state,
                "createdAt": self.created_at, "expiresAt": self.expires_at, "lastUsedAt": self.last_used_at}
