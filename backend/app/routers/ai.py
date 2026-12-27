"""AI: its settings, why a run failed, API tokens for outside agents, and the assistant (app/ai)."""

import re
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import authn
from .. import models as m
from .. import store as s
from ..ai import advice, chat, explain, limit, provider, scrub, tokens, tools, usage
from ..ai.provider import DEFAULT_MODEL, PER_HOUR_MAX
from ..db import get_db
from ..deps import require, require_login, require_sudo, viewer
from .deploy import seen_run
from .ops import visible

router = APIRouter(prefix="/api/ai", tags=["ai"], dependencies=[Depends(require_login)])

OFF = "AI가 꺼져 있어요. 관리 › AI에서 켤 수 있어요."
BUSY = "너무 자주 물어봤어요. 잠시 뒤 다시 시도해 주세요."


# ---------- settings ----------

@router.get("/status")
def status(db: Session = Depends(get_db)):
    ai = provider.current(db)
    return {"on": ai is not None, "demo": bool(ai and ai.demo), "mcp": provider.config(db)["mcp"]}


def _view(db: Session) -> dict:
    return {**provider.config(db), "hasKey": provider.secret_envelope(db) is not None, "demo": provider.demo_mode(),
            "models": provider.MODELS, "providers": [{"id": k, "label": v} for k, v in provider.PROVIDERS.items()]}


@router.get("/settings", dependencies=[Depends(require("admin"))])
def get_settings(db: Session = Depends(get_db)):
    return _view(db)


class SettingsIn(BaseModel):
    on: bool = False
    provider: Literal["anthropic"] = "anthropic"
    model: str = DEFAULT_MODEL
    mcp: bool = False
    events: bool | None = None  # None keeps what is set
    eventsNotify: bool | None = None
    perHour: int | None = Field(None, ge=1, le=PER_HOUR_MAX)
    key: str | None = Field(None, max_length=400)  # None keeps the saved one, "" takes it away


def _model(text: str) -> str:
    model = text.strip()
    if not provider.MODEL_RE.match(model):
        raise HTTPException(400, "모델 이름을 확인해 주세요. 예: claude-opus-5-6")
    return model


def _key(text: str) -> str:
    key = text.strip()
    if key and not re.fullmatch(r"[\x21-\x7e]{20,}", key):
        raise HTTPException(400, "API 키를 다시 확인해 주세요. sk-ant- 로 시작하는 긴 글자예요.")
    return key


@router.put("/settings", dependencies=[Depends(require("admin"))])
def save_settings(body: SettingsIn, db: Session = Depends(get_db)):
    model, key = _model(body.model), None if body.key is None else _key(body.key)
    before = provider.config(db)
    # A new key, and letting outside agents in, need a recent password check.
    if (key is not None or (body.mcp and not before["mcp"])) and not s.sudo_active(db):
        raise HTTPException(403, "sudo_required")
    has = bool(key) if key is not None else provider.secret_envelope(db) is not None
    if body.on and not has and not provider.demo_mode():
        raise HTTPException(400, "켜려면 API 키를 넣어 주세요.")
    if key is not None:
        provider.save_key(db, key)
    s.set_setting(db, provider.SETTING, on=body.on, provider=body.provider, model=model, mcp=body.mcp)
    events = before["events"] if body.events is None else body.events
    if events and not before["events"]:
        s.set_setting(db, provider.SETTING, eventsSince=time.time())  # older problems are left alone
    s.set_setting(db, provider.SETTING, events=events, eventsNotify=before["eventsNotify"] if body.eventsNotify is None else body.eventsNotify, perHour=body.perHour or before["perHour"])
    what = [f"AI {'켬' if body.on else '끔'}", model, f"외부 AI 연결 {'켬' if body.mcp else '끔'}", f"문제 분석 {'켬' if events else '끔'}"] + (["API 키 변경" if key else "API 키 지움"] if key is not None else [])
    s.log_act(db, "AI 설정", " · ".join(what), "warn" if key is not None else "ok")
    db.commit()
    return _view(db)


class TestIn(BaseModel):
    model: str = DEFAULT_MODEL
    key: str | None = Field(None, max_length=400)  # as typed in the form, not saved yet


@router.post("/test", dependencies=[Depends(require("admin"))])
def test(body: TestIn, db: Session = Depends(get_db)):
    model, key = _model(body.model), _key(body.key or "") or provider.load_key(db)
    if not key:
        if provider.demo_mode():
            return {"ok": True, "demo": True}
        raise HTTPException(400, "API 키를 먼저 넣어 주세요.")
    db.commit()
    try:
        provider.Claude(key, model, used=usage.record).test()
    except provider.AiError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "demo": False}


@router.get("/usage", dependencies=[Depends(require("admin"))])
def used(days: Literal["7", "30", "90"] = "30", db: Session = Depends(get_db)):
    """How often the AI was asked and how many tokens that took, by feature."""
    ai = provider.current(db)
    return usage.view(db, int(days), bool(ai and ai.demo))


# ---------- why it failed ----------

@router.get("/runs/{no}/explain")
def explain_run(no: int, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The rules' card at once, with what an AI said earlier. null for a run that didn't fail."""
    rec = seen_run(db, no, who)
    if rec.status != "bad":
        return None
    ai, said = provider.current(db), explain.saved(db, no)
    if said and said["demo"] and not (ai and ai.demo):
        said = None  # a made-up answer is never shown outside the demo
    return {**explain.run_card(db, rec, who, scrub.for_db(db)), "ai": {"on": ai is not None, "demo": bool(ai and ai.demo), "answer": said},
            "advice": advice.view(db, advice.of_run(db, no), who)}


class AskIn(BaseModel):
    again: bool = False


@router.post("/runs/{no}/ask")
def ask_run(no: int, body: AskIn, db: Session = Depends(get_db)):
    me = s.current_member(db)
    rec = seen_run(db, no, me)
    if rec.status != "bad":
        raise HTTPException(400, "실패한 실행만 물어볼 수 있어요.")
    ai = provider.current(db)
    if ai is None:
        raise HTTPException(400, OFF)
    said = explain.saved(db, no)
    if said and not body.again and said["demo"] == ai.demo:
        return said
    if not limit.allow(f"ask:{me.email}", 20, 600):
        raise HTTPException(429, BUSY)
    hide = scrub.for_db(db)
    s.log_act(db, "AI에게 실패 이유 묻기", f"{rec.job} #{no}" + (" · 예시 응답" if ai.demo else f" · {ai.model}"))
    try:
        return explain.ask(db, rec, explain.run_card(db, rec, me, hide), hide, ai)
    except provider.AiError as e:
        raise HTTPException(502, str(e)) from e


@router.get("/events/{event_id}/explain")
def explain_event(event_id: int, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    e = db.get(m.OpsEvent, event_id)
    if not e or not visible(db, who, e):
        raise HTTPException(404, "이벤트가 없어요.")
    if e.run_no:  # the card may say more than the event did
        try:
            seen_run(db, e.run_no, who)
        except HTTPException:
            return None
    card = explain.event_card(db, e, who, scrub.for_db(db))
    return {**card, "advice": advice.view(db, e, who)} if card else None


# ---------- API tokens ----------

@router.get("/tokens")
def token_list(db: Session = Depends(get_db)):
    """My own; an Owner sees everyone's."""
    me = s.current_member(db)
    q = select(m.ApiToken).order_by(m.ApiToken.id.desc())
    if not s.can(me, "admin"):
        q = q.where(m.ApiToken.member_email == me.email)
    return [t.to_dict() for t in db.scalars(q.limit(200))]


class TokenIn(BaseModel):
    name: str = Field(max_length=40)
    scope: Literal["read", "run"] = "read"
    days: Literal[30, 90, 365] = 90


@router.post("/tokens", dependencies=[Depends(require_sudo)])
def token_add(body: TokenIn, db: Session = Depends(get_db)):
    me, name = s.current_member(db), " ".join(body.name.split())
    if not provider.config(db)["mcp"]:
        raise HTTPException(400, "외부 AI 연결이 꺼져 있어요. Owner가 먼저 켜야 해요.")
    if not name or not name.isprintable():
        raise HTTPException(400, "토큰 이름을 넣어 주세요. 예: 내 노트북 Claude")
    if body.scope == "run" and not s.can(me, "run"):
        raise HTTPException(403, "내 역할로는 배포할 수 없어서 읽기 전용 토큰만 만들 수 있어요.")
    if tokens.live(db, me.email) >= tokens.MAX_EACH:
        raise HTTPException(400, f"토큰은 한 사람이 {tokens.MAX_EACH}개까지 만들 수 있어요. 안 쓰는 토큰을 폐기해 주세요.")
    row, text = tokens.create(db, me, name, body.scope, body.days)
    s.log_act(db, "API 토큰 만들기", f"{name} · {'배포 요청까지' if body.scope == 'run' else '읽기 전용'} · {body.days}일", "warn")
    db.commit()
    return {**row.to_dict(), "token": text}


@router.delete("/tokens/{token_id}")
def token_revoke(token_id: int, db: Session = Depends(get_db)):
    me, row = s.current_member(db), db.get(m.ApiToken, token_id)
    if not row or (row.member_email != me.email and not s.can(me, "admin")):
        raise HTTPException(404, "토큰이 없어요.")
    if not row.revoked_at:
        row.revoked_at = time.time()
        s.log_act(db, "API 토큰 폐기", f"{row.name} · {row.member.name}", "warn")
        db.commit()
    return row.to_dict()


# ---------- the assistant ----------

def as_assistant(db: Session) -> None:
    """From here on this request is the assistant's, on behalf of the signed-in member."""
    authn.current().ai = f"AI 도우미({s.current_member(db).name[:40]})"


class Said(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=8000)


class ChatIn(BaseModel):
    messages: list[Said] = Field(min_length=1, max_length=40)


@router.post("/chat")
def chat_say(body: ChatIn, db: Session = Depends(get_db)):
    me, ai = s.current_member(db), provider.current(db)
    if ai is None:
        raise HTTPException(400, OFF)
    history = [x.model_dump() for x in body.messages]
    while history and history[0]["role"] != "user":
        history.pop(0)
    if not history or history[-1]["role"] != "user":
        raise HTTPException(400, "물어볼 말을 써 주세요.")
    if not limit.allow(f"chat:{me.email}", 30, 600):
        raise HTTPException(429, BUSY)
    as_assistant(db)
    try:
        return {**chat.reply(db, ai, history), "demo": ai.demo}
    except provider.AiError as e:
        raise HTTPException(502, str(e)) from e


class ActIn(BaseModel):
    tool: str
    args: dict = {}
    title: str  # what the card said it would do


@router.post("/act")
async def act(body: ActIn, db: Session = Depends(get_db)):  # async: a deploy starts a task on the event loop
    """Someone confirmed a card. It is checked again: if it would now do something else than the card said, it doesn't."""
    if provider.current(db) is None:
        raise HTTPException(400, OFF)
    tool = tools.TOOLS.get(body.tool)
    if tool is None or not tool.changes:
        raise HTTPException(400, "할 수 없는 일이에요.")
    as_assistant(db)
    try:
        if tools.propose(db, tool, body.args).title != body.title:
            raise HTTPException(409, "그사이 상황이 바뀌었어요. 도우미에게 다시 부탁해 주세요.")
        return await tools.change(db, tool, body.args)
    except tools.ToolError as e:
        raise HTTPException(400, str(e)) from e
