"""AnthropicProvider request/response handling against a fake HTTP transport.

No network and no API key: this checks the request we send (model, effort,
caching, fallbacks, tools) and how responses and failures are mapped. It does
not prove live model behaviour.
"""

import json

import anthropic
import httpx2
import pytest

from clinic_agent.agent.llm import AnthropicProvider, LLMUnavailable

pytestmark = pytest.mark.anyio

TOOLS = [{"name": "list_providers", "description": "d", "input_schema": {"type": "object", "properties": {}}}]


def provider_with(handler) -> AnthropicProvider:
    client = anthropic.AsyncAnthropic(
        api_key="test-key-not-real",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicProvider(client=client)


def message(content, stop_reason="end_turn"):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3},
    }


async def test_request_shape_and_tool_use_parsing():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        seen["beta"] = request.headers.get("anthropic-beta")
        return httpx2.Response(200, json=message(
            [{"type": "tool_use", "id": "toolu_1", "name": "list_providers", "input": {}}], "tool_use"))

    turn = await provider_with(handler).complete("SYS", [{"role": "user", "content": "hi"}], TOOLS)
    body = seen["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["output_config"] == {"effort": "low"}
    assert body["cache_control"] == {"type": "ephemeral"}  # conversation tail, per session
    # Explicit breakpoint after tools + system, shared by every conversation (found in live cost data).
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in seen["beta"]
    assert "thinking" not in body  # adaptive by default on this model
    assert turn.stop_reason == "tool_use"
    assert turn.tool_calls[0].name == "list_providers"
    assert turn.usage == {"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 3, "cache_write_tokens": 0}


async def test_text_reply():
    turn = await provider_with(lambda r: httpx2.Response(200, json=message([{"type": "text", "text": "Hello"}]))).complete(
        "SYS", [{"role": "user", "content": "hi"}], TOOLS)
    assert turn.text == "Hello" and not turn.tool_calls


async def test_a_model_that_declined_first_is_counted():
    body = message([{"type": "text", "text": "Hello"}])
    body["model"] = "claude-opus-4-8"
    tokens = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    body["usage"]["iterations"] = [
        {"type": "message", "model": "claude-opus-5-5", **tokens}, {"type": "fallback_message", "model": "claude-opus-4-8", **tokens},
    ]
    turn = await provider_with(lambda r: httpx2.Response(200, json=body)).complete("SYS", [{"role": "user", "content": "hi"}], TOOLS)
    assert turn.usage["declined_attempts"] == 1 and turn.usage["served_by"] == "claude-opus-4-8"
    body["usage"]["iterations"] = [{"type": "message", "model": "claude-opus-5-5", **tokens}]  # nobody declined
    turn = await provider_with(lambda r: httpx2.Response(200, json=body)).complete("SYS", [{"role": "user", "content": "hi"}], TOOLS)
    assert "declined_attempts" not in turn.usage


@pytest.mark.parametrize(("status", "kind"), [(429, "rate_limited"), (529, "http_529"), (401, "auth"), (500, "http_500")])
async def test_api_errors_map_to_llm_unavailable(status, kind):
    def handler(request):
        return httpx2.Response(status, json={"type": "error", "error": {"type": "x", "message": "x"}})

    with pytest.raises(LLMUnavailable) as exc:
        await provider_with(handler).complete("SYS", [{"role": "user", "content": "hi"}], TOOLS)
    assert exc.value.kind == kind


async def test_connection_error():
    def handler(request):
        raise httpx2.ConnectError("down", request=request)

    with pytest.raises(LLMUnavailable) as exc:
        await provider_with(handler).complete("SYS", [{"role": "user", "content": "hi"}], TOOLS)
    assert exc.value.kind == "connection"
