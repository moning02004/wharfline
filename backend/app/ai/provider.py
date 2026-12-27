"""The AI service, behind one thin interface, and its settings (관리 › AI).

  ai          {on, provider, model, mcp: outside agents may connect (routers/mcp.py),
               events: look at every problem 자동 대응 notices (app/ai/advice.py), eventsSince, perHour,
               eventsNotify: send the answer as a second message}
  ai_secret   the API key, envelope-encrypted; it never leaves the server again

No key, or switched off: `current()` is None and everything works from rules alone. WHARFLINE_AI_DEMO=1 (a local demo
only) stands in made-up answers while there is no key; they are marked as examples everywhere.
"""

from __future__ import annotations

import base64
import logging
import os
import re
from collections.abc import Callable
from typing import Any, Protocol

import anthropic
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from .. import crypto
from .. import store as s
from . import usage

log = logging.getLogger("wharfline.ai")

SETTING, SECRET_SETTING, CONTEXT = "ai", "ai_secret", "setting:ai_secret"
DEFAULT_MODEL = "claude-opus-5-6"
MODELS = [
    {"id": "claude-opus-5-6", "label": "Claude Opus 5.6", "note": "가장 꼼꼼해요 (기본)"},
    {"id": "claude-sonnet-5-6", "label": "Claude Sonnet 5.6", "note": "절반 값에 충분히 좋아요"},
    {"id": "claude-haiku-5-5", "label": "Claude Haiku 5.5", "note": "가장 싸고 빨라요"},
]
MODEL_RE = re.compile(r"^claude-[a-z0-9][a-z0-9.-]{1,60}$")
PROVIDERS = {"anthropic": "Anthropic Claude"}
FALLBACK_BETA = "server-side-fallback-2026-07-01"
TIMEOUT = 90.0
MAX_TOKENS = 8000
MAX_TURNS = 8
ADVICE_TIMEOUT = 40.0
PER_HOUR, PER_HOUR_MAX = 20, 200  # questions about events (app/ai/advice.py)


class AiError(Exception):
    """What to tell the person."""


class Explanation(BaseModel):
    """What an AI says about a failed run."""

    what: str = Field(description="무슨 일이 있었나. 비개발자가 읽을 한두 문장.")
    why: str = Field(description="왜 그런가. 로그의 어느 줄에서 알 수 있는지 포함해 두세 문장. 확실하지 않으면 그렇다고 말한다.")
    steps: list[str] = Field(description="지금 할 수 있는 것. 가장 먼저 할 일부터 1~4개, 각각 한 문장.")
    sure: bool = Field(description="로그만으로 원인이 분명하면 true")


class Advice(BaseModel):
    """What an AI says about a problem that was just noticed (app/ai/advice.py)."""

    summary: str = Field(description="무슨 일이고 왜 그런 것 같은지. 비개발자가 읽을 한두 문장.")
    next: str = Field(description="지금 사람이 할 일 하나. 한 문장.")
    sure: bool = Field(description="기록만으로 원인이 분명하면 true")


RunTool = Callable[[str, dict[str, Any]], tuple[str, bool]]  # (name, arguments) -> (what the AI reads, is it an error)


class Provider(Protocol):
    model: str
    demo: bool

    def test(self) -> None: ...
    def explain(self, system: str, text: str) -> Explanation: ...
    def advise(self, system: str, text: str) -> Advice: ...
    def chat(self, system: str, history: list[dict[str, str]], tools: list[dict[str, Any]], run: RunTool) -> str: ...


# ---------- settings ----------

def config(db: Session) -> dict[str, Any]:
    v = s.get_setting(db, SETTING)
    return {"on": bool(v.get("on")), "provider": v.get("provider") or "anthropic", "model": v.get("model") or DEFAULT_MODEL, "mcp": bool(v.get("mcp")),
            "events": bool(v.get("events")), "eventsNotify": bool(v.get("eventsNotify")), "eventsSince": float(v.get("eventsSince") or 0), "perHour": int(v.get("perHour") or PER_HOUR)}


def secret_envelope(db: Session) -> crypto.Envelope | None:
    v = s.get_setting(db, SECRET_SETTING)
    if not v.get("ciphertext"):
        return None
    return crypto.Envelope(v["kek_id"], *(base64.b64decode(v[k]) for k in ("wrapped_dek", "nonce", "ciphertext")))


def load_key(db: Session) -> str:
    env = secret_envelope(db)
    return crypto.open_json(env, CONTEXT)["key"] if env else ""


def save_key(db: Session, key: str) -> None:
    """"" takes the key away."""
    if not key:
        s.set_setting(db, SECRET_SETTING, kek_id=None, wrapped_dek=None, nonce=None, ciphertext=None)
        return
    env = crypto.seal_json({"key": key}, CONTEXT)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    s.set_setting(db, SECRET_SETTING, kek_id=env.kek_id, wrapped_dek=b64(env.wrapped_dek), nonce=b64(env.nonce), ciphertext=b64(env.ciphertext))


def demo_mode() -> bool:
    return os.environ.get("WHARFLINE_AI_DEMO") == "1"


def current(db: Session) -> Provider | None:
    """The AI to ask, or None when AI is off."""
    cfg = config(db)
    if not cfg["on"]:
        return None
    if secret_envelope(db):
        return Claude(load_key(db), cfg["model"], used=usage.record)
    if demo_mode():
        from .demo import Demo

        return Demo()
    return None


# ---------- Claude ----------

# Which models take an effort level, and which can hand a declined request to another model.
EFFORT = re.compile(r"^claude-(?:opus|sonnet|fable)-5|^claude-haiku-5-5")
FALLBACK = re.compile(r"^claude-(?:opus-5|sonnet-5-[56]|fable-5)")


class Claude:
    demo = False

    def __init__(self, key: str, model: str, client: Any = None, used: Callable[..., None] | None = None):
        self.model, self.used = model, used or (lambda *a, **kw: None)  # `used`: told about every request (app/ai/usage.py)
        self.client = client or anthropic.Anthropic(api_key=key, timeout=TIMEOUT, max_retries=1)

    def _ask(self, feature: str, call: Callable[..., Any], effort: str = "medium", **kw: Any) -> Any:
        try:
            res = self._send(call, effort, **kw)
        except Exception:
            self.used(feature, self.model, failed=True)
            raise
        self.used(feature, getattr(res, "model", None) or self.model, *usage.tokens(res.usage))
        return res

    def _send(self, call: Callable[..., Any], effort: str, **kw: Any) -> Any:
        if EFFORT.match(self.model):
            kw["output_config"] = {"effort": effort}
        if FALLBACK.match(self.model):  # a harmless question a safety check turned down is answered by another Claude
            kw |= {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        try:
            return call(model=self.model, **kw)
        except anthropic.AuthenticationError as e:
            raise AiError("API 키가 맞지 않아요. 키를 다시 확인해 주세요.") from e
        except anthropic.PermissionDeniedError as e:
            raise AiError("이 API 키로는 이 모델을 쓸 수 없어요. 키의 권한이나 모델을 확인해 주세요.") from e
        except anthropic.NotFoundError as e:
            raise AiError(f"{self.model} 모델을 찾을 수 없어요. 모델 이름을 확인해 주세요.") from e
        except anthropic.RateLimitError as e:
            raise AiError("AI 사용량 한도에 닿았어요. 잠시 뒤 다시 시도하거나 Claude Console에서 한도를 확인해 주세요.") from e
        except anthropic.APIStatusError as e:
            log.warning("AI request failed: %s %s", e.status_code, e.type)
            if e.status_code == 402 or "credit balance" in str(e.message).lower():
                raise AiError("Claude 계정의 크레딧이 부족해요. Claude Console에서 충전해 주세요.") from e
            if e.status_code >= 500:
                raise AiError("AI 서비스가 지금 바빠요. 잠시 뒤 다시 시도해 주세요.") from e
            raise AiError(f"AI가 요청을 받지 않았어요 (오류 {e.status_code}). 모델 설정을 확인해 주세요.") from e
        except anthropic.APIConnectionError as e:
            raise AiError("AI 서비스에 연결하지 못했어요. 이 서버에서 api.anthropic.com에 나갈 수 있는지 확인해 주세요.") from e

    def test(self) -> None:
        self._ask("test", self.client.beta.messages.create, "low", max_tokens=256, messages=[{"role": "user", "content": "연결 확인이에요. '네'라고만 답해 주세요."}])

    def explain(self, system: str, text: str) -> Explanation:
        return self._read("explain", self.client, Explanation, system, text)

    def advise(self, system: str, text: str) -> Advice:
        return self._read("advice", self.client.with_options(timeout=ADVICE_TIMEOUT, max_retries=0), Advice, system, text, "low")

    def _read(self, feature: str, client: Any, shape: Any, system: str, text: str, effort: str = "medium") -> Any:
        try:
            res = self._ask(feature, client.beta.messages.parse, effort, max_tokens=MAX_TOKENS, system=system, output_format=shape,
                            messages=[{"role": "user", "content": text}])
        except (ValidationError, ValueError) as e:  # cut off, or not the shape asked for
            raise AiError("AI의 답을 읽지 못했어요. 다시 시도해 주세요.") from e
        if res.stop_reason == "refusal":
            raise AiError("AI가 이 로그에는 답하지 않았어요. 위의 기본 설명을 참고해 주세요.")
        if res.stop_reason != "end_turn" or res.parsed_output is None:
            raise AiError("AI가 답을 끝내지 못했어요. 다시 시도해 주세요.")
        return res.parsed_output

    def chat(self, system: str, history: list[dict[str, str]], tools: list[dict[str, Any]], run: RunTool) -> str:
        messages: list[dict[str, Any]] = [{"role": x["role"], "content": x["text"]} for x in history]
        for _ in range(MAX_TURNS):
            res = self._ask("chat", self.client.beta.messages.create, max_tokens=MAX_TOKENS, system=system, tools=tools, messages=messages,
                            cache_control={"type": "ephemeral"})
            if res.stop_reason == "tool_use":
                messages.append({"role": "assistant", "content": res.content})  # unchanged, thinking included
                results = []
                for b in res.content:
                    if b.type == "tool_use":
                        said, bad = run(b.name, dict(b.input or {}))
                        results.append({"type": "tool_result", "tool_use_id": b.id, "content": said, **({"is_error": True} if bad else {})})
                messages.append({"role": "user", "content": results})
                continue
            if res.stop_reason == "refusal":
                return "이 질문에는 답할 수 없어요. 배포나 서버에 대해 다르게 물어봐 주세요."
            text = "\n".join(b.text for b in res.content if b.type == "text").strip()
            if res.stop_reason != "end_turn" or not text:
                raise AiError("AI가 답을 끝내지 못했어요. 다시 물어봐 주세요.")
            return text
        raise AiError("확인할 것이 너무 많아서 답을 끝내지 못했어요. 조금 더 좁혀서 물어봐 주세요.")
