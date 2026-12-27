"""What is really sent to Claude, and how its answers and errors are read. The network is a stand-in."""

import json

import anthropic
import pytest

from app.ai import provider

httpx = pytest.importorskip("httpx2", reason="anthropic's own HTTP client")


def claude(*answers, model=provider.DEFAULT_MODEL):
    sent, left = [], list(answers)

    def handle(req):
        sent.append((req, json.loads(req.content)))
        status, body = left.pop(0)
        return httpx.Response(status, json=body)

    client = anthropic.Anthropic(api_key="sk-ant-test", max_retries=0, http_client=anthropic.DefaultHttpxClient(transport=httpx.MockTransport(handle)))
    return provider.Claude("", model, client), sent


def message(*content, stop="end_turn"):
    return 200, {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "content": list(content), "stop_reason": stop, "stop_sequence": None,
                 "usage": {"input_tokens": 1, "output_tokens": 1}}


def text(t):
    return {"type": "text", "text": t}


def test_a_connection_test_is_one_small_question():
    ai, sent = claude(message(text("네")))
    ai.test()
    req, body = sent[0]
    assert req.headers["authorization"] == "Bearer sk-ant-test" and body["model"] == "claude-opus-5-6" and body["output_config"] == {"effort": "low"}
    assert body["fallbacks"] == "default" and provider.FALLBACK_BETA in req.headers["anthropic-beta"]
    assert not {"temperature", "top_p", "thinking", "tool_choice"} & set(body)


def test_every_request_is_counted_also_one_that_fails():
    said, seen = {"what": "a", "why": "b", "steps": ["c"], "sure": True}, []
    body = message(text(json.dumps(said)))
    body[1]["usage"] = {"input_tokens": 10, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 30, "output_tokens": 7}
    ai, _ = claude(body, message(text("not json")), (529, {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}))
    ai.used = lambda *a, **kw: seen.append((a, kw))
    ai.explain("s", "q")
    for ask in (lambda: ai.explain("s", "q"), ai.test):
        with pytest.raises(provider.AiError):
            ask()
    assert seen == [(("explain", "claude-opus-5-6", 240, 7), {}), (("explain", "claude-opus-5-6"), {"failed": True}), (("test", "claude-opus-5-6"), {"failed": True})]


def test_haiku_has_no_fallback():
    ai, sent = claude(message(text("네")), model="claude-haiku-5-5")
    ai.test()
    assert "fallbacks" not in sent[0][1]


def test_an_explanation_comes_back_in_its_shape():
    said = {"what": "a", "why": "b", "steps": ["c"], "sure": True}
    ai, sent = claude(message(text(json.dumps(said))))
    assert ai.explain("sys", "question").model_dump() == said
    out = sent[0][1]["output_config"]
    assert out["effort"] == "medium" and out["format"]["type"] == "json_schema" and sent[0][1]["system"] == "sys"


def test_advice_is_one_quick_question():
    said = {"summary": "a", "next": "b", "sure": False}
    ai, sent = claude(message(text(json.dumps(said))))
    assert ai.advise("sys", "question").model_dump() == said
    assert sent[0][1]["output_config"]["effort"] == "low" and sent[0][0].extensions["timeout"]["read"] == provider.ADVICE_TIMEOUT


@pytest.mark.parametrize("answer", [message(stop="refusal"), message(text('{"what": "a'), stop="max_tokens"), message(text("not json")), message(text("{}"), stop="schema_enforcement_failed")])
def test_an_answer_that_is_no_answer_is_said_plainly(answer):
    with pytest.raises(provider.AiError):
        claude(answer)[0].explain("s", "q")


@pytest.mark.parametrize("status,kind,said", [(401, "authentication_error", "API 키"), (403, "permission_error", "모델"), (404, "not_found_error", "모델"), (429, "rate_limit_error", "한도"),
                                              (529, "overloaded_error", "바빠요"), (400, "invalid_request_error", "400")])
def test_errors_are_told_in_plain_words(status, kind, said):
    with pytest.raises(provider.AiError, match=said):
        claude((status, {"type": "error", "error": {"type": kind, "message": "x"}}))[0].test()


def test_the_tool_loop_sends_everything_back_unchanged():
    think = {"type": "thinking", "thinking": "", "signature": "sig"}
    ai, sent = claude(message(think, {"type": "tool_use", "id": "t1", "name": "a", "input": {"x": 1}}, {"type": "tool_use", "id": "t2", "name": "b", "input": {}}, stop="tool_use"),
                      message(text("끝났어요")))
    used = []

    def run(name, args):
        used.append((name, args))
        return f"{name} said", name == "b"

    tools = [{"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}} for n in "ab"]
    assert ai.chat("s", [{"role": "user", "text": "hi"}], tools, run) == "끝났어요"
    assert used == [("a", {"x": 1}), ("b", {})]
    again = sent[1][1]["messages"]
    assert [x["role"] for x in again] == ["user", "assistant", "user"] and again[1]["content"][0]["signature"] == "sig"
    assert [(r["tool_use_id"], r.get("is_error", False)) for r in again[2]["content"]] == [("t1", False), ("t2", True)]


def test_tools_of_a_cut_off_answer_are_not_run():
    ai, _ = claude(message({"type": "tool_use", "id": "t1", "name": "a", "input": {}}, stop="max_tokens"))
    with pytest.raises(provider.AiError):
        ai.chat("s", [{"role": "user", "text": "hi"}], [], lambda *a: pytest.fail("ran"))
