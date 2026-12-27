"""Hides secrets in text that goes to an AI, whichever way it goes (the provider, MCP, a cached answer).

Two nets: every secret value Wharfline stores (environment variables of every version, playbook secrets, tokens, keys,
webhook addresses), and shapes that look like a secret even when Wharfline has never seen it.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import githooks, notify
from .. import models as m

MASK = "••••"

SECRET_NAME = r"(?:pass(?:word|wd|phrase)?|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?key|credential|(?<![a-z])auth(?:orization)?(?![a-z])|dsn|webhook|cookie|salt|signature)"
NAMES_A_SECRET = re.compile(rf"{SECRET_NAME}|(?:^|_)key(?:$|_)", re.I)
# Not a secret whatever the variable is called (TOKEN_LIMIT=1, USE_AUTH=true); as a word they would garble every version and address.
# Written as NAME=value they are still hidden (SHAPES).
NO_SECRET = re.compile(r"^(?:.{1,2}|true|false|yes|off|none|null)$", re.I)
# Values so common that hiding them would only garble the text. Only for variables whose name doesn't say secret.
ORDINARY = re.compile(r"^(?:\d{1,5}|true|false|yes|no|on|off|none|null|production|prod|staging|development|dev|test|local|localhost|127\.0\.0\.1|0\.0\.0\.0"
                      r"|debug|info|warn(?:ing)?|error|utf-?8|asia/seoul|utc|latest|main|master|web|api|app|http|https|/)$", re.I)

SHAPES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S), MASK),
    (re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/@:]*:[^\s/@]+@", re.I), rf"\1{MASK}@"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.I), MASK),
    (re.compile(r"\b[Bb]asic\s+(?=[a-z+/]*[A-Z0-9=])[A-Za-z0-9+/=]{8,}"), MASK),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?"), MASK),
    (re.compile(r"\b(?:sk|pk|rk|wfl|npm|dop_v1|shpat|hf|xox[abeoprs]|gh[opusr]|github_pat|glpat|gldt|dckr_pat)[-_][A-Za-z0-9_-]{10,}"), MASK),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), MASK),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"), MASK),
    (re.compile(r"https://(?:hooks\.slack\.com/services|(?:\w+\.)?discord(?:app)?\.com/api/webhooks)/\S+"), MASK),
    # NAME=value, name: value, "name": "value", --name value, when the name says secret
    (re.compile(rf"""((?:^|[\s"'{{,;&?(-])[\w.-]*{SECRET_NAME}[\w.-]*["']?\s*(?:=|:)\s*)("[^"\n]*"|'[^'\n]*'|[^\s,;&"']+)""", re.I | re.M), rf"\1{MASK}"),
    (re.compile(rf"(--?[\w-]*{SECRET_NAME}[\w-]*\s+)([^\s-]\S*)", re.I), rf"\1{MASK}"),
    (re.compile(r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+_-]*[a-z])(?=[A-Za-z0-9+_-]*[A-Z])(?=[A-Za-z0-9+_-]*\d)[A-Za-z0-9+_-]{32,}={0,2}"), MASK),
]


def _forms(value: str) -> Iterable[str]:
    """The ways a value shows up: as it is, line by line, escaped in JSON or a URL, in base64."""
    yield value
    if "\n" in value:
        yield from (x.strip() for x in value.splitlines() if len(x.strip()) >= 8)
    if len(value) >= 6:
        yield json.dumps(value, ensure_ascii=False)[1:-1]
        yield json.dumps(value)[1:-1]
        yield quote(value, safe="")
        yield base64.b64encode(value.encode()).decode().rstrip("=")


class Scrubber:
    """`secrets`: hidden wherever they are. `variables`: (name, value), hidden unless the value is an ordinary word or
    `public`: a name every member sees anyway (a job, a server, an image)."""

    def __init__(self, secrets: Iterable[str] = (), variables: Iterable[tuple[str, str]] = (), public: Iterable[str] = ()):
        known = set(public)
        found = {x for x in secrets if x and len(x) >= 4}
        for name, value in variables:
            v = (value or "").strip()
            if NAMES_A_SECRET.search(name or ""):
                if v and not NO_SECRET.match(v):
                    found.add(v)
            elif len(v) >= 4 and v not in known and not ORDINARY.match(v):
                found.add(v)
        # Longest first, so a value inside another doesn't leave the rest of it readable. A very short secret only as a word of its own.
        forms = sorted({f for x in found for f in _forms(x) if f}, key=len, reverse=True)
        parts = [re.escape(f) if len(f) >= 4 else rf"(?<!\w){re.escape(f)}(?!\w)" for f in forms]
        self._known = re.compile("|".join(parts)) if parts else None

    def text(self, text: str) -> str:
        if self._known:
            text = self._known.sub(MASK, text)
        for shape, instead in SHAPES:
            text = shape.sub(instead, text)
        return text

    def data(self, value: Any) -> Any:
        """The same for every string inside a JSON value."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {k: self.data(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self.data(v) for v in value]
        return value


def for_db(db: Session) -> Scrubber:
    """Knows every secret stored now. If one can't be decrypted this raises (CryptoError): better no answer than a leak."""
    from . import provider

    variables = [(k, v) for t in (m.EnvSet, m.EnvVersion, m.JobSecretVars) for row in db.scalars(select(t)) for k, v in row.get_vars()]
    secrets = [x for t in (m.Key, m.Registry) for row in db.scalars(select(t)) if (x := row.get_secret())]
    secrets += notify.load_secrets(db).values()
    secrets += [x for x in (provider.load_key(db), githooks.load_secret(db)) if x]
    for c in db.scalars(select(m.Cluster)):  # the login of a kubeconfig, also as it stands in the file
        conn = c.connection()
        secrets += [x for x in (conn.get("token"), conn.get("key")) if x]
    jobs = db.execute(select(m.Job.name, m.Job.image, m.Job.tag_now, m.Job.extra_images)).all()
    refs = [r for j in jobs for r in (j.image, *(x.get("ref") for x in j.extra_images or [])) if r]
    public = {p for j in jobs for p in (j.name, *j.name.split(" · "), j.tag_now)} | {p for r in refs for p in (r, r.split("/")[0], r.rsplit("/", 1)[-1])}
    public |= {x for h in db.execute(select(m.Host.name, m.Host.ip, m.Host.ssh_user)) for x in h} | set(db.scalars(select(m.Inventory.name))) | set(db.scalars(select(m.Cluster.name)))
    public |= {k[x] for k in db.scalars(select(m.Job.kube).where(m.Job.deploy_kind == "kubernetes")) for x in ("namespace", "name", "container")}
    return Scrubber(secrets, variables, public)
