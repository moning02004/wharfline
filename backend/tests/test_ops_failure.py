"""Why a deploy failed (app/ops/failure.py), through the real runner and a fake agent whose answers each test writes."""

import asyncio

import pytest

from app import executor, runner
from app.agenthub import HUB
from app.ops import failure, jobconfig

OK = {"ok": True, "rc": 0}


def _plan(hosts: int = 1, kind: str = "script", **kw) -> executor.Plan:
    script = [{"name": "올리기", "run": "up"}, {"name": "확인", "run": "check"}]
    job = {"script": script, "files": [{"path": "compose.yml"}]}
    base = dict(no=990100, kind=kind, job_name="t", steps=["준비", *executor.script_steps(job, True, False)] if kind == "script" else
                ["준비", "플레이북 가져오기", "서버 연결", "플레이북 실행", "마무리"],
                targets=[executor.Target(7100 + n, f"web-{n}", "10.0.0.5", 22, "deploy", "web", None) for n in range(1, hosts + 1)],
                run_user="deploy", script=script, files=[{"path": "compose.yml", "content": "services: {}\n"}], service_path="/srv/t",
                variables={}, env_vars=[["A", "b"]], env_path="/srv/t/.env", env_label="t v1", done_label="t")
    return executor.Plan(**{**base, **kw})


def _why(plan: executor.Plan, answers: dict[str, object], monkeypatch) -> dict | None:
    """Run it; answers: {server: its answer to a task, or a function of the op}; a server left out is offline."""
    ended: dict = {}
    monkeypatch.setattr(executor, "AGENT_WAIT", 0.1)
    monkeypatch.setattr(runner, "_finish", lambda no, status, why=None: ended.update(status=status, why=why))

    async def serve(t: executor.Target) -> None:
        while True:
            task = await HUB.next_task(t.id, 5)
            if task is None or task.op["op"] == "cancel":
                continue
            a = answers[t.name]
            HUB.finish(task.id, a(task) if callable(a) else a)

    async def go() -> None:
        runner.live[plan.no] = {"events": [], "done": False, "cancelled": False}
        agents = [asyncio.create_task(serve(t)) for t in plan.targets if t.name in answers]
        await asyncio.sleep(0)
        await executor.execute(plan)
        for a in agents:
            a.cancel()

    try:
        asyncio.run(go())
    finally:
        runner.live.pop(plan.no, None)
        HUB.seen.clear(), HUB.queues.clear(), HUB.polling.clear(), HUB.wakers.clear()
    assert ended["status"] == ("ok" if ended["why"] is None else "bad")
    return ended["why"]


def _on(op: str, answer: dict, nth: int = 1):
    """`answer` to the nth task of that kind, OK to the rest."""
    seen = {"n": 0}

    def reply(task):
        if task.op["op"] == op:
            seen["n"] += 1
            if seen["n"] == nth:
                return answer
        return OK
    return reply


def test_a_success_has_no_reason(monkeypatch):
    assert _why(_plan(2), {"web-1": OK, "web-2": OK}, monkeypatch) is None


def test_no_server_reached_is_before_the_change(monkeypatch):
    why = _why(_plan(2), {}, monkeypatch)
    assert why == {"kind": "before_change", "step": "서버 연결", "hosts": ["web-1", "web-2"]}


def test_a_failed_step_is_during_the_change(monkeypatch):
    why = _why(_plan(2), {"web-1": _on("exec", {"ok": False, "rc": 1}, 2), "web-2": OK}, monkeypatch)
    assert why == {"kind": "change", "step": "확인", "hosts": ["web-1"]}
    assert failure.text(why) == "배포 단계에서 실패했어요 · “확인” 단계 · web-1"


def test_one_server_away_and_the_others_done_is_partial(monkeypatch):
    why = _why(_plan(2), {"web-1": OK}, monkeypatch)
    assert (why["kind"], why["hosts"]) == ("partial", ["web-2"])


@pytest.mark.parametrize("answer", [{"ok": False, "error": "에이전트가 명령을 끝내지 못했어요"}, {"ok": False, "rc": -9}])
def test_contact_lost_while_it_worked_is_unknown(answer, monkeypatch):
    why = _why(_plan(2), {"web-1": _on("exec", answer), "web-2": _on("exec", {"ok": False, "rc": 1})}, monkeypatch)
    assert (why["kind"], why["hosts"]) == ("unknown", ["web-1"])  # also when another server failed plainly


def test_a_timeout_is_unknown(monkeypatch):
    monkeypatch.setattr(executor.AgentConn.run, "__defaults__", (None, True, 0.1))  # instead of an hour

    def silent(task):
        if task.op["op"] == "exec":
            HUB.tasks.pop(task.id)
        return OK
    assert _why(_plan(), {"web-1": silent}, monkeypatch)["kind"] == "unknown"


def test_settings_that_cannot_work_are_config(monkeypatch):
    assert _why(_plan(error="환경 변수 세트가 없어요"), {}, monkeypatch)["kind"] == "config"
    refused = {"ok": False, "error": "/srv/t/compose.yml 은(는) 이 서버의 에이전트가 허용한 경로 밖이에요"}
    assert _why(_plan(), {"web-1": _on("write", refused)}, monkeypatch) == {"kind": "config", "step": "파일 올리기", "hosts": ["web-1"]}

    async def moved(plan, out):
        return False
    monkeypatch.setattr(executor, "pin_images", moved)
    assert _why(_plan(), {}, monkeypatch)["kind"] == "config"


def test_the_runners_own_fault_is_unknown(monkeypatch):
    async def boom(plan, out):
        raise RuntimeError("boom")
    monkeypatch.setattr(executor, "_run_script", boom)
    assert _why(_plan(), {}, monkeypatch)["kind"] == "unknown"


@pytest.mark.parametrize("answer,kind", [
    ({"rc": 2}, "change"),
    ({"rc": 4}, "unknown"),  # ansible lost the server on the way
    ({"rc": -15}, "unknown"),
    ({"error": "timeout"}, "unknown"),
    ({"rc": 0}, "config"),  # no hosts matched: nothing ran
])
def test_playbooks(answer, kind, monkeypatch, tmp_path):
    async def fetched(plan, out, tmp, env):
        return tmp_path
    (tmp_path / "site.yml").write_text("- hosts: all\n  tasks: []\n")
    monkeypatch.setattr(executor, "_fetch", fetched)
    plan = _plan(kind="playbook", repo={"kind": "builtin", "url": "", "branch": ""}, book="site.yml", extra_vars={})
    assert _why(plan, {"web-1": answer}, monkeypatch)["kind"] == kind


def test_a_playbook_that_could_not_be_fetched_is_before_the_change(monkeypatch):
    async def unreachable(plan, out, tmp, env):
        return None
    monkeypatch.setattr(executor, "_fetch", unreachable)
    plan = _plan(kind="playbook", repo={"kind": "builtin", "url": "", "branch": ""}, book="site.yml", extra_vars={})
    assert _why(plan, {"web-1": OK}, monkeypatch)["kind"] == "before_change"


def test_differences_say_what_changed():
    a = {"files": 1, "env": "x v1", "setup": "s", "remote": False}
    assert jobconfig.differences(a, dict(a)) == []
    assert jobconfig.differences(a, {**a, "env": "x v2"}) == [".env가 바뀌었어요"]
    assert len(jobconfig.differences(a, {"files": 2, "env": "y v1", "setup": "t", "remote": True})) == 4
    assert jobconfig.differences(None, a)
