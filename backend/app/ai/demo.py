"""Stands in for the AI in a local demo without an API key (WHARFLINE_AI_DEMO=1). Its answers are made from the rules' own
explanation and real tool results, and are marked 예시 응답 on screen."""

from __future__ import annotations

import json
import re
from typing import Any

from ..ops import act
from . import usage
from .provider import Advice, Explanation, RunTool


def _used(feature: str, system: str, asked: str, said: str) -> None:
    usage.record(feature, "예시", len(system + asked) // 2, len(said) // 2, demo=True)  # about what a real one would take


class Demo:
    model = "예시"
    demo = True

    def test(self) -> None:
        return None

    def explain(self, system: str, text: str) -> Explanation:
        said = dict(re.findall(r"^(작업|버전|규칙으로 본 원인|할 수 있는 버튼): (.*)$", text, re.M))
        log = [x for x in text.partition("<log>")[2].partition("</log>")[0].splitlines() if not x.startswith("✘") and re.search(r"error|fail|denied|실패|fatal|unhealthy", x, re.I)]
        buttons = [b.strip() for b in said.get("할 수 있는 버튼", "").split(",") if b.strip() not in ("", "없음")]
        out = Explanation(what=f"{said.get('작업', '이 작업')}의 {said.get('버전', '새 버전')} 배포가 끝까지 가지 못했어요.",
                           why=said.get("규칙으로 본 원인", "") + (f" 로그의 “{log[-1].strip()[:160]}” 줄에서 알 수 있어요." if log else ""),
                           steps=[f"“{b}” 버튼을 눌러 보세요." for b in buttons[:3]] or ["담당 개발자에게 이 화면을 보여 주세요."], sure=bool(log))
        _used("explain", system, text, out.model_dump_json())
        return out

    def advise(self, system: str, text: str) -> Advice:
        said = dict(re.findall(r"^(문제|자세히|규칙으로 본 원인|규칙으로 본 할 일|되돌릴 수 있는 버전): (.*)$", text, re.M))
        back, fix = said.get("되돌릴 수 있는 버전", "없음"), said.get("규칙으로 본 할 일", "없음")
        todo = f"이전 버전 {back}{act.josa(back, '으로', '로')} 되돌리는 걸 먼저 생각해 보세요." if "배포 실패" in said.get("문제", "") and back != "없음" else fix if fix != "없음" else "담당 개발자에게 이 화면을 보여 주세요."
        out = Advice(summary=said.get("규칙으로 본 원인") or said.get("자세히") or "문제가 생겼어요.", next=todo, sure=False)
        _used("advice", system, text, out.model_dump_json())
        return out

    def chat(self, system: str, history: list[dict[str, str]], tools: list[dict[str, Any]], run: RunTool) -> str:
        said = self._chat(history, tools, run)
        _used("chat", system, "".join(x["text"] for x in history), said)
        return said

    def _chat(self, history: list[dict[str, str]], tools: list[dict[str, Any]], run: RunTool) -> str:
        ask = history[-1]["text"]
        have = {t["name"] for t in tools}

        def use(name: str, **args: Any) -> Any:
            text, bad = run(name, args)
            return {"error": text} if bad else json.loads(text) if text[:1] in "{[" else {"said": text}

        jobs = use("list_jobs").get("jobs", [])
        no = re.search(r"#(\d+)", ask)
        words = [w for w in re.split(r"[\s,?!.“”\"'()·]+", ask.lower()) if len(w) > 1]
        score = lambda j: sum(2 if w == j["name"].lower() else 1 for w in words if w in j["name"].lower() or w in j["name"].lower().split(" · "))  # noqa: E731
        job = max(jobs, key=score, default=None)
        job = job if job and score(job) else None

        if re.search(r"되돌|이전 버전|롤백", ask) and "rollback" in have:
            if not job:
                return "어느 작업을 되돌릴까요? 작업 이름을 함께 알려 주세요."
            r = use("rollback", job=job["id"])
            return r.get("error") or f"{job['name']} 작업을 이전 버전으로 되돌리는 카드를 준비했어요. 내용을 확인하고 눌러 주세요."
        if re.search(r"왜|실패|이유", ask):
            if no:
                target = {"run_no": int(no[1]), "job": ""}
            else:
                runs = use("list_runs", status="bad", limit=1, **({"job": job["name"]} if job else {})).get("runs", [])
                if not runs:
                    return f"{job['name'] if job else '최근'}에는 실패한 배포가 없어요."
                target = runs[0]
            r = use("explain_run", run_no=target["run_no"])
            if "error" in r or "note" in r:
                return r.get("error") or r["note"]
            can = "\n".join(f"- {x}" for x in r["can_do"])
            return f"#{target['run_no']}: {r['what']}\n\n{r['why']}" + (f"\n\n지금 할 수 있는 것\n{can}" if can else "") + (f"\n\n{r['now']}" if r.get("now") else "")
        if re.search(r"다시 시도|재시도", ask) and no and "retry" in have:
            r = use("retry", run_no=int(no[1]))
            return r.get("error") or "다시 시도하는 카드를 준비했어요. 내용을 확인하고 눌러 주세요."
        if re.search(r"어제|오늘|최근|뭐 배포|무엇", ask):
            runs = use("list_runs", hours=48, limit=10, **({"job": job["name"]} if job else {})).get("runs", [])
            word = {"ok": "성공", "bad": "실패", "run": "실행 중", "queued": "순서 대기", "approval": "승인 대기", "cancel": "취소", "rejected": "거절"}
            return "이틀 안에 이렇게 배포됐어요.\n" + "\n".join(f"- #{r['run_no']} {r['job']} {r['version']} · {word.get(r['status'], r['status'])}" for r in runs) if runs else "이틀 안에는 배포가 없었어요."
        if re.search(r"문제|괜찮|상태", ask):
            events = use("list_open_events").get("events", [])
            return "지금 이런 문제가 있어요.\n" + "\n".join(f"- {e['title']}" for e in events) if events else "지금 알아챈 문제는 없어요."
        if "배포" in ask and job and "deploy" in have:
            tag = next((v for v in job.get("versions", []) if v.lower() in ask.lower()), "")
            r = use("deploy", job=job["id"], tag=tag)
            return r.get("error") or "배포 카드를 준비했어요. 내용을 확인하고 눌러 주세요."
        return "예시 응답에서는 “왜 실패했어?”, “어제 뭐 배포됐어?”, “이전 버전으로 되돌려 줘” 같은 질문에 답할 수 있어요. 실제 AI를 연결하면 자유롭게 물어볼 수 있어요."
