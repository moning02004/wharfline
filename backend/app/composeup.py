"""배포 방식 of a job that deploys with docker compose: replace what changed (as always), or take everything down first.

  replace   `docker compose up -d` as the job's steps say: only what changed starts again
  down      right before the first `up`, everything is taken down; then the same steps go on

"down" never deletes data. It has no `-v`, and Docker's own trap is looked for: a volume without a name (an image's
VOLUME nobody mounted) belongs to its container, so after a plain `down` the new container would start empty. When a
service has one, everything is stopped and made anew instead, which keeps those volumes.
Nothing is taken down before the new images are there: a tag that doesn't exist must not cost the running service.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

MODES = ("replace", "down")
LABELS = {"replace": "그대로 교체", "down": "전부 내렸다가 다시 올리기"}
CANNOT = ("이 작업은 ‘전부 내렸다가 다시 올리기’를 쓸 수 없어요. 단계 안에 모든 서비스를 올리는 docker compose up이 있어야 해요 "
          "(예: docker compose up -d --remove-orphans).")

UP = re.compile(r"""(?P<pre>^[ \t]*|&&[ \t]*|;[ \t]*)(?P<vars>(?:[A-Za-z_]\w*=[^\s;&|]*[ \t]+)*)
                    (?P<cmd>(?P<sudo>sudo[ \t]+(?:-[A-Za-z]+[ \t]+)*)?docker(?:-|[ \t]+)compose(?P<opts>[^\n;&|#]*?))[ \t]+up(?![\w-])(?P<rest>[^\n;&|#>]*)""", re.M | re.X)
ANY_UP = re.compile(r"^[^#\n]*\bdocker(?:-|[ \t]+)compose\b[^\n#]*[ \t]up(?![\w-])", re.M)
CD = re.compile(r"(?:^|&&|;)[ \t]*cd[ \t]+(?P<to>\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|]+)", re.M)
WITH_VALUE = {"-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory", "--parallel", "--progress", "--ansi"}
UP_WITH_VALUE = {"-t", "--timeout", "--wait-timeout", "--pull", "--scale", "--exit-code-from", "--attach", "--no-attach"}


@dataclass(frozen=True)
class Up:
    """One `docker compose … up` in a job's steps."""

    step: int
    at: int  # where the command starts in the step's text, with what is set for it
    vars: str  # "TAG=v1 " set for the command
    cmd: str  # "docker compose -f app.yml", with sudo when the step uses it
    sudo: str
    cd: str  # the folder the step went to before it, as the shell reads it; "" when it didn't
    whole: bool  # every service, not a few named ones
    orphans: bool


def _words(text: str) -> list[str] | None:
    try:
        return shlex.split(text)
    except ValueError:
        return None


def _bare(words: list[str], with_value: set[str]) -> list[str]:
    """The words that are neither options nor their values."""
    out, skip = [], False
    for w in words:
        if skip:
            skip = False
        elif w.startswith("-"):
            skip = w in with_value
        else:
            out.append(w)
    return out


def ups(script: list[dict[str, str]] | None) -> list[Up]:
    found = []
    for i, st in enumerate(script or []):
        run = st["run"].replace("\\\n", "  ")  # a command over several lines; positions stay the same
        for x in UP.finditer(run):
            tail = x["rest"][:-1] if run[x.end():x.end() + 1] == ">" and x["rest"][-1:].isdigit() else x["rest"]  # 2>&1
            opts, rest = _words(x["opts"]), _words(tail)
            if opts is None or rest is None or _bare(opts, WITH_VALUE):
                continue  # `docker compose exec app up`
            cd = [c["to"] for c in CD.finditer(run, 0, x.start("vars") or 0)]
            found.append(Up(i, x.start("vars"), x["vars"], x["cmd"], x["sudo"] or "", cd[-1] if cd else "", not _bare(rest, UP_WITH_VALUE), "--remove-orphans" in rest))
    return found


def uses(script: list[dict[str, str]] | None) -> bool:
    """Whether the job's steps start containers with docker compose, however they are written."""
    return any(ANY_UP.search(st["run"].replace("\\\n", "  ")) for st in script or [])


def can_down(script: list[dict[str, str]] | None) -> bool:
    """Whether everything taken down before the first `up` comes back: some `up` of the same project starts every service."""
    found = ups(script)
    return bool(found) and any(u.whole and u.cmd == found[0].cmd for u in found)


DOWN = r"""wharfline_docker() { @SUDO@docker "$@"; }
wharfline_down() {
  "$@" config -q || { echo "compose 파일을 읽을 수 없어서 아무것도 내리지 않았어요."; exit 1; }
  wl_need() { for wl_i in $("$@" config --images 2>/dev/null); do wharfline_docker image inspect "$wl_i" >/dev/null 2>&1 || return 0; done; return 1; }
  if wl_need "$@"; then
    "$@" pull -q || { if wl_need "$@"; then echo "새 이미지를 받지 못해서 아무것도 내리지 않았어요. 떠 있던 서비스는 그대로예요."; exit 1; fi; }
  fi
  wl_ids=$("$@" ps -aq 2>/dev/null) || wl_ids=
  wl_keep=
  if [ -n "$wl_ids" ]; then
    wl_keep=$(wharfline_docker inspect -f '{{$s := index .Config.Labels "com.docker.compose.service"}}{{range .Mounts}}{{if eq (print .Type) "volume"}}{{$s}} {{.Name}}{{println}}{{end}}{{end}}' $wl_ids 2>/dev/null | awk 'length($2) == 64 && $2 !~ /[^0-9a-f]/ {print $1}' | sort -u | tr '\n' ' ')
  fi
  if [ -n "$wl_keep" ]; then
    echo "이름 없는 볼륨에 데이터를 둔 서비스가 있어요: $wl_keep"
    echo "컨테이너를 지우면 그 데이터를 잃을 수 있어서, 모두 멈췄다가 볼륨을 이어받아 새로 만들어요."
    "$@" stop || true
    "$@" up -d --force-recreate@ORPHANS@ || true
  else
    echo "떠 있던 서비스를 전부 내려요. 볼륨의 데이터는 지우지 않아요."
    "$@" down@ORPHANS@ || echo "내리는 중에 문제가 있었어요. 이어서 올려 볼게요."
  fi
}
"""


def with_down(script: list[dict[str, str]]) -> list[dict[str, str]]:
    """The steps with everything taken down right before the first `up`. `show` is what the log says is run."""
    u = ups(script)[0]
    st, orphans = script[u.step], " --remove-orphans" if u.orphans else ""
    before, after = st["run"][:u.at], st["run"][u.at:]
    return [*script[:u.step], {**st, "run": f"{before}{u.vars}wharfline_down {u.cmd} && {after}", "show": f"{before}{u.vars}{u.cmd} down{orphans} && {after}",
                               "pre": DOWN.replace("@SUDO@", u.sudo).replace("@ORPHANS@", orphans)}, *script[u.step + 1:]]


def mode_of(job: dict[str, Any], asked: str | None = None) -> str | None:
    """How a run of this job goes: what was picked for this one run, else what the job says. None: a job without compose."""
    if not uses(job.get("script")):
        return None
    return asked or job.get("upMode") or "replace"
