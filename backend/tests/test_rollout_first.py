"""A first deploy skips docker rollout: a service that isn't up before the steps is started, not rolled out."""

import asyncio

from app import executor, runner

COMPOSE = """services:
  web:
    image: ghcr.io/acme/web:${APP_TAG}
    healthcheck: {test: ["CMD", "true"]}
  api:
    image: ghcr.io/acme/api:${APP_TAG}
    healthcheck: {test: ["CMD", "true"]}
"""
ROLLOUT = {"name": "무중단 교체", "run": 'cd "$SERVICE_PATH"\nfor s in $ROLLOUT_SERVICES; do docker rollout "$s"; done'}


def _run(monkeypatch, up: dict[str, list[str] | None]):
    """up: each server's services running before the deploy (None: the check fails)."""
    ran: dict[str, list[str]] = {}

    class Conn:
        def __init__(self, t):
            self.name = t.name

        async def output(self, command, stdin=None, timeout=0):
            assert "docker compose ps --services --status running" in stdin
            return (0, list(up[self.name])) if up[self.name] is not None else (1, [])

        async def run(self, out, command, stdin=None, echo=True, timeout=0):
            ran.setdefault(self.name, []).append(stdin or command)
            return 0

        async def write(self, files):
            pass

    async def connected(plan, out):
        return plan.targets

    monkeypatch.setattr(executor, "AgentConn", Conn)
    monkeypatch.setattr(executor, "connect_agents", connected)
    steps = [{"name": "처음이면 띄우기", "run": "docker compose up -d --no-recreate"}, ROLLOUT]
    targets = [executor.Target(7100 + i, name, f"10.0.0.{i}", 22, "deploy", "web", None) for i, name in enumerate(up)]
    plan = executor.Plan(no=990021, kind="script", job_name="t", steps=executor.script_steps({"script": steps}, False, False),
                         targets=targets, run_user="deploy", script=steps, job_id="j9",
                         files=[{"path": "docker-compose.yml", "content": COMPOSE}])
    runner.live[plan.no] = {"events": [], "done": False, "cancelled": False}
    try:
        ok = asyncio.run(executor._run_script(plan, executor.Out(plan)))
    finally:
        texts = [e.get("text", "") for e in runner.live.pop(plan.no)["events"]]
    rollout = {name: next(b for b in bodies if "docker rollout" in b) for name, bodies in ran.items()}
    return ok, rollout, texts


def test_each_server_rolls_out_only_what_was_up(monkeypatch):
    ok, rollout, texts = _run(monkeypatch, {"new-1": [], "old-1": ["web", "api"], "half-1": ["api"]})
    assert ok
    assert "export ROLLOUT_SERVICES=''" in rollout["new-1"]
    assert "export ROLLOUT_SERVICES='web api'" in rollout["old-1"]
    assert "export ROLLOUT_SERVICES=api" in rollout["half-1"]
    assert any("[new-1] 배포 전에 떠 있지 않던 서비스라 무중단 교체 없이 띄워요: web, api" in t for t in texts)
    assert any("[half-1]" in t and ": web" in t for t in texts) and not any("[old-1] 배포 전에" in t for t in texts)


def test_when_the_check_fails_every_service_is_rolled_out_as_before(monkeypatch):
    ok, rollout, _ = _run(monkeypatch, {"web-1": None})
    assert ok and "export ROLLOUT_SERVICES='web api'" in rollout["web-1"]
