"""What an agent reports about its server, cleaned and remembered: the small part of the past the detectors need
(app/ops/health.py) is kept next to it, in Host.agent_info.

An agent says what it can report in `caps`. One without "health" is older than this: deploys go on as before, and
nothing is known about its server's state, which is not the same as "all is well".
"""

from __future__ import annotations

import json
from typing import Any

MAX = 64 * 1024
NAME = 100  # names end up in ops_events.dedup_key (255)
BASIC = ("version", "hostname", "ip", "policy", "sudo", "docker", "rollout", "sshPort")
HEALTH = ("caps", "stopped", "disk", "mem", "certs", "hostKeys", "cut")  # come with a full report only
KEPT = ("healthAt", "containersAt", "trend", "hostKeysOk")  # Wharfline's own notes; never taken from an agent
WINDOW = 600.0  # restarts are counted over this long
FORGET = 7 * 86400.0  # a service that has been gone for this long
UP = ("running", "restarting", "paused")


def clean(info: Any) -> dict[str, Any]:
    """Only known keys, in the shapes the rest relies on. A report that is too big loses containers, not everything."""
    if not isinstance(info, dict):
        return {}
    out = {k: info[k] for k in BASIC if k in info}
    if isinstance(info.get("containers"), list):
        out["containers"] = [c for c in map(container, info["containers"]) if c]
    if isinstance(info.get("caps"), list) and "health" in info["caps"]:
        out["caps"] = ["health"]
        if "containers" in out:
            out["stopped"] = [c for c in map(container, info["stopped"] if isinstance(info.get("stopped"), list) else []) if c]
            out["cut"] = number(info.get("cut"))
        for key, fn in (("disk", clean_disk), ("mem", clean_mem), ("certs", clean_certs), ("hostKeys", clean_keys)):
            if key in info:
                out[key] = fn(info[key])
    return shrink(out)


def shrink(out: dict[str, Any]) -> dict[str, Any]:
    size = len(json.dumps(out))
    while size > MAX:
        rows = out.get("stopped") or out.get("containers")
        if not rows:
            return {}
        n = max(1, len(rows) // 4)
        del rows[-n:]
        out["cut"] = out.get("cut", 0) + n
        size = len(json.dumps(out))
    return out


def number(v: Any, top: int = 2**62) -> int:
    return min(top, max(0, int(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) < 2**62 else 0


def words(v: Any, n: int = 255) -> str:
    return v.replace("\x00", "")[:n] if isinstance(v, str) else ""


def container(c: Any) -> dict[str, Any] | None:
    if not isinstance(c, dict) or not words(c.get("name")):
        return None
    out: dict[str, Any] = {k: words(c.get(k), n) for k, n in (("name", NAME), ("image", 255), ("state", 32), ("project", NAME), ("dir", 255), ("started", 64))}
    out["digests"] = [words(d) for d in c["digests"][:3] if isinstance(d, str)] if isinstance(c.get("digests"), list) else []
    if "restarts" in c:
        out.update({k: words(c.get(k), NAME) for k in ("id", "service", "health", "policy")})
        out.update(restarts=number(c.get("restarts")), exitCode=number(c.get("exitCode")), oom=c.get("oom") is True)
        if c.get("oneoff") is True:
            out["oneoff"] = True
    return out


def clean_disk(v: Any) -> list[dict[str, Any]]:
    rows = [{"path": words(d.get("path"), 2 * NAME), "total": number(d.get("total")), "free": number(d.get("free"))} for d in v[:10] if isinstance(d, dict)] if isinstance(v, list) else []
    return [d for d in rows if d["path"] and d["total"]]


def clean_mem(v: Any) -> dict[str, int]:
    return {"total": number(v.get("total")), "free": number(v.get("free"))} if isinstance(v, dict) and number(v.get("total")) else {}


def clean_certs(v: Any) -> list[dict[str, Any]]:
    rows = [{"domain": words(c.get("domain"), 2 * NAME), "from": number(c.get("from")), "until": number(c.get("until"))} for c in v[:200] if isinstance(c, dict)] if isinstance(v, list) else []
    return [c for c in rows if c["domain"] and c["until"]]


def clean_keys(v: Any) -> dict[str, str]:
    return {k[:64]: x[:128] for k, x in list(v.items())[:10] if isinstance(x, str)} if isinstance(v, dict) else {}


# ---------- remembering ----------

def merge(old: dict[str, Any], new: dict[str, Any], now: float) -> dict[str, Any]:
    """Host.agent_info after a report. Short polls carry only the basics and leave the rest as it was."""
    out = {**old, **new}
    if "caps" not in new:
        if "containers" in new:  # a full report from an agent that can't tell: what a newer one said is out of date
            for k in (*HEALTH, *(k for k in KEPT if k != "hostKeysOk")):
                out.pop(k, None)
        return out
    out["healthAt"] = now
    if "containers" in new:
        out["containersAt"] = now
        out["trend"] = trend(old.get("trend") or {}, new, now)
    if keys := new.get("hostKeys"):
        known = old.get("hostKeysOk")
        if not known:
            out["hostKeysOk"] = keys
        elif not keys_changed(known, keys):
            out["hostKeysOk"] = {**known, **keys}  # a type it didn't have before
    return out


def keys_changed(known: dict[str, str], keys: dict[str, str]) -> bool:
    both = known.keys() & keys.keys()
    return any(known[k] != keys[k] for k in both) if both else bool(known and keys)


def service_key(c: dict[str, Any]) -> str:
    """What stays the same when a deploy replaces the container: its compose service, else its name."""
    return f"{c['project']}/{c['service']}" if c.get("project") and c.get("service") else c["name"]


def trend(old: dict[str, Any], info: dict[str, Any], now: float) -> dict[str, Any]:
    """{containers: {name: {id, seen: [[at, restarts]], bad, exit, oom}},  each container that is up
        services: {key: {name, dir, up, seen, off, how}}}

    bad: reports in a row that said unhealthy. up: how often the service was seen running, off: reports in a row
    without it, seen: when it last ran, how: "gone" or why it stopped."""
    was, boxes = old.get("containers") or {}, {}
    rows, stopped = [c for c in info["containers"] if "restarts" in c and not c.get("oneoff")], [c for c in info.get("stopped") or [] if "restarts" in c]
    for c in rows:
        p = was.get(c["name"])
        if not p or p["id"] != c["id"]:
            p = {"id": c["id"], "seen": [], "bad": 0, "exit": 0, "oom": False}  # a new container starts from nothing
        seen = [x for x in p["seen"] if now - x[0] <= WINDOW and x[1] <= c["restarts"]] + [[now, c["restarts"]]]
        bad = p["bad"] + 1 if c["health"] == "unhealthy" else p["bad"] if c["health"] == "starting" else 0
        boxes[c["name"]] = {"id": c["id"], "seen": seen[-40:], "bad": bad, "exit": c["exitCode"] or p["exit"], "oom": c["oom"] or p["oom"]}

    services = {k: dict(v) for k, v in (old.get("services") or {}).items()}
    up = {service_key(c): c for c in rows if c["state"] in UP}
    for k, c in up.items():
        services[k] = {"name": c["name"], "dir": c["dir"], "up": min(1000, (services.get(k) or {}).get("up", 0) + 1), "seen": now, "off": 0, "how": ""}
    off: dict[str, dict[str, Any]] = {}
    for c in stopped:
        off.setdefault(service_key(c), c)  # newest first
    for k, c in off.items():
        if k in up:
            continue  # another container of it runs
        if c["exitCode"] == 0 and c["policy"] in ("", "no"):
            services.pop(k, None)  # did its work and ended, like a migration
            continue
        v = services.get(k) or {"up": 0, "seen": 0.0, "off": 0}
        services[k] = {**v, "name": c["name"], "dir": c["dir"], "off": v["off"] + 1, "how": "oom" if c["oom"] else f"exit:{c['exitCode']}" if c["state"] == "exited" else c["state"]}
    for k, v in list(services.items()):
        if k in up or k in off:
            continue
        if now - v["seen"] > FORGET:
            del services[k]
        elif not info.get("cut"):  # with a shortened list, missing says nothing
            services[k] = {**v, "off": v["off"] + 1, "how": "gone"}
    return {"containers": boxes, "services": dict(sorted(services.items(), key=lambda x: -x[1]["seen"])[:300])}


def view(info: dict[str, Any]) -> dict[str, Any]:
    """The server's state for the inventory page. `known` is False for an agent that can't report it."""
    if "health" not in (info.get("caps") or []):
        return {"known": False}
    return {"known": True, "at": info.get("healthAt"), "disk": info.get("disk") or [], "mem": info.get("mem") or None, "certs": info.get("certs") or [],
            "stopped": info.get("stopped") or [], "cut": info.get("cut") or 0, "hostKeys": info.get("hostKeys") or {}, "hostKeysOk": info.get("hostKeysOk") or {},
            "keysChanged": keys_changed(info.get("hostKeysOk") or {}, info.get("hostKeys") or {})}
