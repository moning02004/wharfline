"""The reverse proxy a new server can get when Wharfline sets it up: nginx + Let's Encrypt in /srv/nginx,
on the docker network `proxy`.

The files next to this module are copied to the server as they are; script/add-site.sh, issue-cert.sh,
remove-site.sh and list-sites.sh manage the sites (see README.md). Setting a server up again rewrites the kit
but keeps the sites, their nginx files, the certificates and .env.
"""

from __future__ import annotations

import base64
import re
import shlex
from pathlib import Path

DIR = "/srv/nginx"
NETWORK = "proxy"  # docker network create proxy; apps may join it themselves
HERE = Path(__file__).resolve().parent
# (path in DIR, mode); conf.d/00-default.conf is ours, the other conf.d files are the sites'
FILES = [
    ("docker-compose.yml", 0o644),
    ("README.md", 0o644),
    ("env.example", 0o644),
    ("conf.d/00-default.conf", 0o644),
    ("snippets/proxy.inc", 0o644),
    ("snippets/ssl.inc", 0o644),
    ("script/lib.sh", 0o644),
    ("script/link.sh", 0o644),
    ("script/add-site.sh", 0o755),
    ("script/issue-cert.sh", 0o755),
    ("script/remove-site.sh", 0o755),
    ("script/list-sites.sh", 0o755),
]
FOLDERS = ["script", "snippets", "conf.d", "sites", "certbot/www", "certbot/conf"]
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
WARN = "@@wharfline-warn "  # serverinit.WARN


def clean_email(email: str) -> str:
    email = email.strip()
    if email and (len(email) > 254 or not EMAIL_RE.match(email)):
        raise ValueError("인증서 알림 이메일이 올바르지 않아요.")
    return email


def install_lines(email: str = "", step: str = "nginx 프록시") -> list[str]:
    """POSIX sh run as root (with $FIRST, the deploy account): write the kit, start it. Safe to run again.

    A proxy that can't start (ports 80/443 taken, images not reachable) doesn't stop the setup: the step is
    marked with a warning and says how to start it later."""
    q = shlex.quote
    d = q(DIR)
    lines = [f"mkdir -p {' '.join(q(f'{DIR}/{f}') for f in FOLDERS)}"]
    for path, mode in FILES:
        data = base64.b64encode((HERE / path).read_bytes()).decode()
        dst = q(f"{DIR}/{path}")
        lines.append(f"echo {data} | base64 -d > {dst}.tmp && chmod {mode:o} {dst}.tmp && mv {dst}.tmp {dst}")
    lines.append(f"[ -f {d}/.env ] || cp {d}/env.example {d}/.env")
    email = clean_email(email)
    if email:
        lines.append(f"sed -i {q(f's|^LETSENCRYPT_EMAIL=.*|LETSENCRYPT_EMAIL={email}|')} {d}/.env")
    owned = [DIR + "/" + p for p in ("script", "snippets", "conf.d", "sites", "certbot/www")]
    files = [DIR + "/" + p for p in ("docker-compose.yml", "README.md", "env.example", ".env")]
    lines += [
        f'chown "$FIRST:$FIRST" {d} {" ".join(q(p) for p in files)}',
        f'chown -R "$FIRST:$FIRST" {" ".join(q(p) for p in owned)}',  # certbot/conf stays root's: the keys
        # the linker runs the script it read at start; nginx reloads the new defaults without dropping connections
        f"docker network inspect {NETWORK} >/dev/null 2>&1 || docker network create {NETWORK} >/dev/null",
        f"if (cd {d} && docker compose up -d --remove-orphans && docker compose restart linker >/dev/null 2>&1 "
        f"&& docker compose exec -T nginx nginx -s reload >/dev/null 2>&1); then echo 'nginx 프록시를 띄웠어요: {DIR}'; else "
        f"echo {q(WARN + step)}; echo 'nginx 프록시를 띄우지 못했어요. 80/443 포트를 다른 프로그램이 쓰는지 확인한 뒤 "
        f"서버에서 cd {DIR} && docker compose up -d 로 띄워 주세요. 나머지 설정은 계속해요.'; fi",
    ]
    return lines
