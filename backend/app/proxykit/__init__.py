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


MARKER = ".wharfline"  # in DIR: Wharfline made this folder, so a reinstall may rewrite the kit in it
FOREIGN = (f"이미 {DIR}가 있는데 Wharfline이 설치한 폴더가 아니라서 건드리지 않았어요. "
           f"직접 만든 설정이면 그대로 쓰시고, 이 프록시를 쓰려면 {DIR}를 다른 이름으로 옮긴 뒤 다시 설치해 주세요.")


def install_lines(email: str = "", step: str = "nginx 프록시", as_root: bool = True) -> list[str]:
    """POSIX sh with $FIRST (the deploy account): write the kit, start it. Safe to run again.

    as_root: server setup; else it runs as $FIRST itself (an agent on a registered server), which needs a
    writable /srv and the docker group. A DIR that Wharfline didn't make (no MARKER, not empty) is left alone.
    A proxy that can't start (ports 80/443 taken, images not reachable), or a foreign DIR, doesn't fail the
    setup: the step is marked with a warning (WARN line, then the reason)."""
    q = shlex.quote
    d = q(DIR)
    body = [f"mkdir -p {' '.join(q(f'{DIR}/{f}') for f in FOLDERS)}"]
    for path, mode in FILES:
        data = base64.b64encode((HERE / path).read_bytes()).decode()
        dst = q(f"{DIR}/{path}")
        body.append(f"echo {data} | base64 -d > {dst}.tmp && chmod {mode:o} {dst}.tmp && mv {dst}.tmp {dst}")
    body.append(f"[ -f {d}/.env ] || cp {d}/env.example {d}/.env")
    email = clean_email(email)
    if email:
        body.append(f"sed -i {q(f's|^LETSENCRYPT_EMAIL=.*|LETSENCRYPT_EMAIL={email}|')} {d}/.env")
    body.append(f"echo 'Installed by Wharfline. A reinstall rewrites docker-compose.yml, script/, snippets/ and "
                f"conf.d/00-default.conf; sites/, conf.d/<domain>.conf, certbot/ and .env are kept.' > {d}/{MARKER}")
    if as_root:
        owned = [DIR + "/" + p for p in ("script", "snippets", "conf.d", "sites", "certbot/www")]
        files = [DIR + "/" + p for p in ("docker-compose.yml", "README.md", "env.example", ".env", MARKER)]
        body += [
            f'chown "$FIRST:$FIRST" {d} {" ".join(q(p) for p in files)}',
            f'chown -R "$FIRST:$FIRST" {" ".join(q(p) for p in owned)}',  # certbot/conf stays root's: the keys
        ]
    body += [
        # the linker runs the script it read at start; nginx reloads the new defaults without dropping connections
        f"if (cd {d} && {{ docker network inspect {NETWORK} >/dev/null 2>&1 || docker network create {NETWORK} >/dev/null; }} "
        f"&& docker compose up -d --remove-orphans && docker compose restart linker >/dev/null 2>&1 "
        f"&& docker compose exec -T nginx nginx -s reload >/dev/null 2>&1); then echo 'nginx 프록시를 띄웠어요: {DIR}'; else "
        f"echo {q(WARN + step)}; echo 'nginx 프록시를 띄우지 못했어요. 80/443 포트를 다른 프로그램이 쓰는지 확인한 뒤 "
        f"서버에서 cd {DIR} && docker compose up -d 로 띄워 주세요.'; fi",
    ]
    return [
        f'if [ -e {d} ] && [ ! -f {d}/{MARKER} ] && [ -n "$(ls -A {d} 2>/dev/null)" ]; then',
        f"  echo {q(WARN + step)}",
        f"  echo {q(FOREIGN)}",
        "else",
        *("  " + line for line in body),
        "fi",
    ]


def agent_script(user: str, email: str = "") -> str:
    """What an agent runs (as the deploy account, script on stdin) to install or update the proxy on a registered server."""
    return "\n".join(["set -eu", f"FIRST={shlex.quote(user)}", *install_lines(email, as_root=False)]) + "\n"
