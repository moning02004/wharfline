"""A job's 도메인: after each successful deploy, every server it went to routes the domain to the job's app through
the nginx proxy Wharfline installs in /srv/nginx (app/proxykit), the same as running there

    /srv/nginx/script/add-site.sh test.domain.com app:3000

Stored on the job as [{domain, target}] plus {domain, gone: True} for domains taken off it, so the next deploy
removes them. Each site file the job makes on a server says so (WHARFLINE_JOB=<job id>): a domain another job
(or someone by hand with another target) routes is never taken over, and only the job's own sites are removed.
A site added by hand with the same target is adopted. A domain that can't be linked or certified doesn't fail the
deploy: the run log says what to check.
"""

from __future__ import annotations

import re
import shlex
from typing import Any

from . import proxykit

MAX_SITES = 10
DOMAIN_RE = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")  # script/lib.sh valid_domain
TARGET_RE = re.compile(r"^(?:([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?):)?(\d{1,5})$")  # lib.sh parse_target


def clean_domain(text: str) -> str:
    d = text.strip().lower().rstrip(".")
    d = re.sub(r"^https?://", "", d).split("/")[0]
    if not DOMAIN_RE.match(d) or len(d) > 253:
        raise ValueError(f"도메인이 올바르지 않아요: {text.strip() or '(빈 칸)'} · 예: test.domain.com")
    return d


def clean_target(text: str) -> str:
    t = text.strip()
    found = TARGET_RE.match(t)
    if not found or not 1 <= int(found.group(2)) <= 65535:
        raise ValueError(f"연결할 대상이 올바르지 않아요: {t or '(빈 칸)'} · 예: app:3000 (서비스 이름:포트) 또는 3000 (서버의 포트)")
    return t


def active(sites: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    return [{"domain": x["domain"], "target": x["target"]} for x in sites or [] if not x.get("gone")]


def merge(before: list[dict[str, Any]] | None, now: list[dict[str, str]]) -> list[dict[str, Any]] | None:
    """The new list, with every domain the job routed before and no longer does marked gone."""
    keep = {x["domain"] for x in now}
    gone = [{"domain": x["domain"], "gone": True} for x in before or [] if x["domain"] not in keep]
    out = now + list({x["domain"]: x for x in gone}.values())
    return out or None


def script(job_id: str, sites: list[dict[str, Any]]) -> str:
    """POSIX sh the deploy account runs on a server (stdin) after the job deployed there. Exit 0: all fine, 3: no
    proxy here (nothing done), 4: the account can't change it, else some domain needs a look (said on stdout)."""
    q = shlex.quote
    want = active(sites)
    lines = [
        f"K={q(proxykit.DIR)}; JOB={q(job_id)}; rc=0",
        'if [ ! -f "$K/script/add-site.sh" ]; then exit 3; fi',
        'cd "$K" || exit 4',
        'if [ ! -w sites ] || [ ! -w conf.d ]; then exit 4; fi',
        "owner() { sed -n 's/^WHARFLINE_JOB=//p' \"sites/$1\" 2>/dev/null | head -n 1; }",
        "target() { sed -n 's/^TARGET=//p' \"sites/$1\" 2>/dev/null | head -n 1; }",
        'mine() { [ -f "sites/$1" ] && ! grep -q "^WHARFLINE_JOB=" "sites/$1" && echo "WHARFLINE_JOB=$JOB" >> "sites/$1"; return 0; }',
        "site() {",
        '  D=$1; T=$2; o=$(owner "$D"); t=$(target "$D")',
        '  if [ -n "$o" ] && [ "$o" != "$JOB" ]; then echo "! $D 은(는) 다른 배포 작업이 연결한 도메인이라 건너뛰었어요."; rc=1; return; fi',
        '  if [ -z "$o" ] && [ -n "$t" ] && [ "$t" != "$T" ]; then',
        '    echo "! $D 은(는) 이 서버에서 이미 $t (으)로 연결돼 있어서 건너뛰었어요. 바꾸려면 서버에서 ./script/remove-site.sh $D 를 먼저 실행해 주세요."; rc=1; return',
        "  fi",
        '  if [ "$t" = "$T" ] && [ -f "conf.d/$D.conf" ]; then',
        "    mine \"$D\"",
        '    if grep -q "listen 443" "conf.d/$D.conf"; then echo "✔ https://$D → $T"; else',
        '      echo "! http://$D → $T · 인증서가 없어요. DNS를 이 서버로 연결한 뒤 서버에서 ./script/issue-cert.sh $D 를 실행해 주세요."; rc=1; fi',
        "    return",
        "  fi",
        '  if ! ./script/add-site.sh "$D" "$T" 2>&1; then rc=1; fi',
        "  mine \"$D\"",
        "}",
    ]
    lines += [f"site {q(x['domain'])} {q(x['target'])}" for x in want]
    keep = " ".join(q(x["domain"]) for x in want)
    lines += [
        # sites this job made here before and no longer routes
        'for f in sites/*; do',
        '  [ -f "$f" ] || continue; D=${f#sites/}',
        '  [ "$(owner "$D")" = "$JOB" ] || continue',
        f'  case " {keep} " in *" $D "*) continue ;; esac',
        '  if ./script/remove-site.sh "$D" 2>&1; then :; else rc=1; fi',
        "done",
        "exit $rc",
    ]
    return "\n".join(lines) + "\n"


NO_PROXY = (f"이 서버에는 Wharfline nginx 프록시({proxykit.DIR})가 없어서 도메인을 연결하지 않았어요. "
            "인벤토리 → 서버 메뉴의 \"nginx 프록시 설치\"를 한 뒤 다시 배포해 주세요.")
NO_WRITE = (f"이 작업의 실행 계정은 {proxykit.DIR}을(를) 바꿀 수 없어서 도메인을 연결하지 않았어요. "
            "프록시를 설치한 계정으로 실행 계정을 맞추거나, 서버에서 폴더 권한을 확인해 주세요.")
