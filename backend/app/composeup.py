"""배포 방식 of a job that deploys with docker compose: replace what changed (as always), or take some or all of it down first.

  replace   `docker compose up -d` as the job's steps say: only what changed starts again
  some      right before the first `up`, the picked services are stopped and their containers removed; the rest as in replace
  down      right before the first `up`, everything is taken down; then the same steps go on

Neither ever deletes data. It has no `-v`, and Docker's own trap is looked for: a volume without a name (an image's
VOLUME nobody mounted) belongs to its container, so after a plain `down` the new container would start empty. When a
service has one, everything is stopped and made anew instead, which keeps those volumes.
Nothing is taken down before the new images are there: a tag that doesn't exist must not cost the running service.

What Compose does with the services that depend on a picked one (looked at with 2.31): nothing. They keep running, lose their
connection while it is away, and are not started again when it is back, not even with `restart: true`.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

MODES = ("replace", "some", "down")
LABELS = {"replace": "그대로 교체", "some": "고른 서비스만 내렸다가 올리기", "down": "전부 내렸다가 다시 올리기"}
CANNOT = ("이 작업은 서비스를 내렸다가 올리는 방식을 쓸 수 없어요. 단계 안에 모든 서비스를 올리는 docker compose up이 있어야 해요 "
          "(예: docker compose up -d --remove-orphans).")
NONE_PICKED = "내릴 서비스를 하나 이상 골라 주세요."
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")  # what Compose takes as a name; also keeps it a plain word in a shell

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


# Shared by both ways: nothing goes down while the file can't be read or an image is missing.
READY = r"""wharfline_docker() { @SUDO@docker "$@"; }
wharfline_ready() {
  "$@" config -q || { echo "compose 파일을 읽을 수 없어서 아무것도 내리지 않았어요."; exit 1; }
  wl_need() { for wl_i in $("$@" config --images 2>/dev/null); do wharfline_docker image inspect "$wl_i" >/dev/null 2>&1 || return 0; done; return 1; }
  if wl_need "$@"; then
    "$@" pull -q || { if wl_need "$@"; then echo "새 이미지를 받지 못해서 아무것도 내리지 않았어요. 떠 있던 서비스는 그대로예요."; exit 1; fi; }
  fi
}
wharfline_nameless() {
  wl_keep=
  if [ -n "$wl_ids" ]; then
    wl_keep=$(wharfline_docker inspect -f '{{$s := index .Config.Labels "com.docker.compose.service"}}{{range .Mounts}}{{if eq (print .Type) "volume"}}{{$s}} {{.Name}}{{println}}{{end}}{{end}}' $wl_ids 2>/dev/null | awk 'length($2) == 64 && $2 !~ /[^0-9a-f]/ {print $1}' | sort -u | tr '\n' ' ')
  fi
}
"""

DOWN = READY + r"""wharfline_down() {
  wharfline_ready "$@"
  wl_ids=$("$@" ps -aq 2>/dev/null) || wl_ids=
  wharfline_nameless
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


SOME = READY + r"""wharfline_down() {
  wharfline_ready "$@"
  wl_all=$("$@" config --services 2>/dev/null)
  for wl_s in @PICKED@; do
    printf '%s\n' "$wl_all" | grep -qxF -- "$wl_s" || { echo "$wl_s 서비스가 compose 파일에 없어서 아무것도 내리지 않았어요."; exit 1; }
  done
  wl_ids=
  for wl_s in @PICKED@; do wl_ids="$wl_ids $("$@" ps -aq "$wl_s" 2>/dev/null)" || true; done
  wl_ids=$(echo $wl_ids)
  wharfline_nameless
  wl_gone=
  for wl_s in @PICKED@; do case " $wl_keep " in *" $wl_s "*) ;; *) wl_gone="$wl_gone $wl_s" ;; esac; done
  echo "고른 서비스만 내려요: @PICKED@. 볼륨의 데이터는 지우지 않아요."
  if [ -n "$wl_gone" ]; then
    "$@" rm -s -f $wl_gone || echo "내리는 중에 문제가 있었어요. 이어서 올려 볼게요."
  fi
  if [ -n "$wl_keep" ]; then
    echo "이름 없는 볼륨에 데이터를 둔 서비스가 있어요: $wl_keep"
    echo "컨테이너를 지우면 그 데이터를 잃을 수 있어서, 멈췄다가 볼륨을 이어받아 새로 만들어요."
    "$@" stop $wl_keep || true
    "$@" up -d --no-deps --force-recreate $wl_keep || true
  fi
}
"""


def with_down(script: list[dict[str, str]], picked: list[str] | None = None) -> list[dict[str, str]]:
    """The steps with everything, or only the `picked` services, taken down right before the first `up`. `show` is what the log says is run."""
    u = ups(script)[0]
    if picked is not None:
        if not picked or not all(SERVICE.fullmatch(n) for n in picked):
            raise ValueError("service names")
        names = " ".join(picked)
        st = script[u.step]
        before, after = st["run"][:u.at], st["run"][u.at:]
        return [*script[:u.step], {**st, "run": f"{before}{u.vars}wharfline_down {u.cmd} && {after}", "show": f"{before}{u.vars}{u.cmd} rm -s -f {names} && {after}",
                                   "pre": SOME.replace("@SUDO@", u.sudo).replace("@PICKED@", names)}, *script[u.step + 1:]]
    st, orphans = script[u.step], " --remove-orphans" if u.orphans else ""
    before, after = st["run"][:u.at], st["run"][u.at:]
    return [*script[:u.step], {**st, "run": f"{before}{u.vars}wharfline_down {u.cmd} && {after}", "show": f"{before}{u.vars}{u.cmd} down{orphans} && {after}",
                               "pre": DOWN.replace("@SUDO@", u.sudo).replace("@ORPHANS@", orphans)}, *script[u.step + 1:]]


def way_of(job: dict[str, Any], asked: str | None = None, picked: list[str] | None = None) -> tuple[str | None, list[str] | None]:
    """(how a run of this job goes, the services it takes down first): what was picked for this one run, else what the job says.
    (None, None): a job without compose."""
    if not uses(job.get("script")):
        return None, None
    mode = asked or job.get("upMode") or "replace"
    if mode != "some":
        return mode, None
    return mode, list((picked if asked and picked is not None else job.get("downServices")) or [])


def applied(script: list[dict[str, str]], mode: str | None, picked: list[str] | None) -> list[dict[str, str]]:
    return with_down(script, picked if mode == "some" else None) if mode in ("some", "down") else script


def text(mode: str | None, picked: list[str] | None = None) -> str:
    """"고른 서비스만 내렸다가 올리기 (be, cron)" """
    return LABELS.get(mode or "", "") + (f" ({', '.join(picked)})" if mode == "some" and picked else "")


def problem(script: list[dict[str, str]] | None, mode: str | None, picked: list[str] | None, known: list[str] | None) -> str:
    """Why this way can't be used; "" when it can. `known`: the services of the job's compose file, None when it isn't at hand
    (then the server's own file decides, before anything is taken down)."""
    if mode not in ("some", "down"):
        return ""
    if not can_down(script):
        return CANNOT
    if mode == "down":
        return ""
    if not picked:
        return NONE_PICKED
    odd = [n for n in picked if not SERVICE.fullmatch(n) or (known is not None and n not in known)]
    return f"compose 파일에 없는 서비스예요: {', '.join(n[:60] for n in odd[:5])}. 내릴 서비스를 다시 골라 주세요." if odd else ""


# ---------- 배포할 서비스: a run (or a job's auto deploys) that starts only some services ----------
#
# Every `docker compose … up` and `pull` of the steps that is for all services gets the picked ones named instead, `up` with
# --no-deps: Compose would otherwise make a dependency that changed anew too, and "the others stay as they are" is the point.
# --remove-orphans goes as well, for the same reason. A command that already names services is left as written.

PULL = re.compile(UP.pattern.replace(r"[ \t]+up(?![\w-])", r"[ \t]+pull(?![\w-])"), re.M | re.X)
NONE_TO_DEPLOY = "배포할 서비스를 하나 이상 골라 주세요."
CANNOT_ONLY = ("이 작업은 서비스를 골라 배포할 수 없어요. 단계 안에 모든 서비스를 올리는 docker compose up이 있어야 해요 "
               "(예: docker compose up -d).")
ORPHANS = re.compile(r"[ \t]+--remove-orphans(?=[ \t]|$)")


def _named(run: str, rx: re.Pattern[str], names: str, up: bool) -> str:
    flat = run.replace("\\\n", "  ")  # same positions as `run`
    for x in reversed(list(rx.finditer(flat))):
        end = x.end() - 1 if flat[x.end():x.end() + 1] == ">" and x["rest"][-1:].isdigit() else x.end()  # 2>&1
        opts, rest = _words(x["opts"]), _words(flat[x.start("rest"):end])
        if opts is None or rest is None or _bare(opts, WITH_VALUE) or _bare(rest, UP_WITH_VALUE if up else WITH_VALUE):
            continue
        tail = ORPHANS.sub("", run[x.start("rest"):end]) if up else run[x.start("rest"):end]
        gap = tail[len(tail.rstrip(" \t")):]  # before a redirect: `up -d 2>&1`
        run = run[:x.start("rest")] + tail.rstrip(" \t") + (" --no-deps " if up else " ") + names + gap + run[end:]
    return run


def only(script: list[dict[str, str]], services: list[str] | None) -> list[dict[str, str]]:
    """The steps, starting (and pulling) only `services`; all of them when None."""
    if services is None:
        return script
    if not services or not all(SERVICE.fullmatch(n) for n in services):
        raise ValueError("service names")
    names = " ".join(services)
    return [{**st, "run": _named(_named(st["run"], UP, names, True), PULL, names, False)} for st in script]


def only_problem(script: list[dict[str, str]] | None, services: list[str] | None, known: list[str] | None) -> str:
    """Why these services can't be deployed alone; "" when they can (or when it is all of them: None)."""
    if services is None:
        return ""
    if not any(u.whole for u in ups(script)):
        return CANNOT_ONLY
    if not services:
        return NONE_TO_DEPLOY
    odd = [n for n in services if not SERVICE.fullmatch(n) or (known is not None and n not in known)]
    return f"compose 파일에 없는 서비스예요: {', '.join(n[:60] for n in odd[:5])}. 배포할 서비스를 다시 골라 주세요." if odd else ""


def only_of(services: list[str] | None, known: list[str] | None) -> list[str] | None:
    """What is kept for 배포할 서비스: None for all of them, else the picked ones once each, in the file's order when known."""
    if services is None:
        return None
    picked = list(dict.fromkeys(services))
    if known and set(known) <= set(picked):
        return None
    return sorted(picked, key=lambda n: known.index(n) if n in known else len(known)) if known else picked


def with_only(mode: str | None, down: list[str] | None, services: list[str] | None) -> tuple[str | None, list[str] | None]:
    """배포 방식 within the services deployed: "down" takes down only those, "some" only the picked ones among them
    (one not deployed would stay down)."""
    if services is None or mode not in ("some", "down"):
        return mode, down
    if mode == "down":
        return "some", list(services)
    kept = [n for n in down or [] if n in services]
    return ("some", kept) if kept else ("replace", None)


def only_text(services: list[str] | None) -> str:
    return f"배포할 서비스: {', '.join(services)} (나머지는 그대로)" if services else ""
