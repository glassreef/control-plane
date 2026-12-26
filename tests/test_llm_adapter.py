"""Unit tests for the OpenAI-compatible / AgentGateway `/v1` LLM adapter."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

from google.genai import types as genai_types

import llm_adapter


class _FakeStreamResponse:
    def __init__(self, lines: list[str], status_code: int = 200):
        self.status_code = status_code
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return b"upstream error"


def test_is_openai_compatible_enabled(monkeypatch):
    monkeypatch.delenv("GLASSREEF_LLM_BASE_URL", raising=False)
    assert llm_adapter.is_openai_compatible_enabled() is False
    monkeypatch.setenv("GLASSREEF_LLM_BASE_URL", "http://agentgateway:8080/v1")
    assert llm_adapter.is_openai_compatible_enabled() is True


def test_genai_tools_to_openai_schema():
    decl = genai_types.FunctionDeclaration(
        name="list_tasks",
        description="List Kanban tasks",
        parameters=genai_types.Schema(
            type="OBJECT",
            properties={"board": genai_types.Schema(type="STRING", description="Board slug")},
            required=["board"],
        ),
    )
    oai = llm_adapter.genai_tools_to_openai([genai_types.Tool(function_declarations=[decl])])
    assert len(oai) == 1
    assert oai[0]["type"] == "function"
    assert oai[0]["function"]["name"] == "list_tasks"
    assert oai[0]["function"]["parameters"]["type"] == "object"
    assert oai[0]["function"]["parameters"]["properties"]["board"]["type"] == "string"


def test_stream_openai_compatible_text_and_tool_calls():
    sse_lines = [
        'data: {"choices":[{"delta":{"content":"Checking "}}]}',
        'data: {"choices":[{"delta":{"content":"board..."}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"list_tasks","arguments":"{\\"board\\":"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"glassreef\\"}"}}]}}]}',
        "data: [DONE]",
    ]
    fake_client = MagicMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = False
    fake_client.stream.return_value = _FakeStreamResponse(sse_lines)

    deltas: list[str] = []

    async def _on_delta(d: str) -> None:
        deltas.append(d)

    async def _run():
        with patch.object(llm_adapter.httpx, "AsyncClient", return_value=fake_client):
            return await llm_adapter.stream_openai_compatible_chat(
                model="gemini-4-neon",
                system_prompt="You are GlassReef.",
                contents=[{"role": "user", "parts": [{"text": "Status?"}]}],
                profile_tools=None,
                on_text_delta=_on_delta,
                base_url="http://agentgateway:8080/v1",
                api_key="test-key",
            )

    text, fn_calls, model_parts = asyncio.run(_run())
    assert text == "Checking board..."
    assert deltas == ["Checking ", "board..."]
    assert fn_calls == [{"name": "list_tasks", "args": {"board": "glassreef"}}]
    assert len(model_parts) == 2
