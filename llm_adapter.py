"""Pluggable OpenAI-compatible / AgentGateway `/v1` streaming LLM adapter.

Enables GlassReef Control Plane to route LLM turns through:
- AgentGateway (`/v1` -> Gemini, OpenAI, Anthropic, Bedrock, Azure OpenAI, Ollama)
- Direct OpenAI / OpenRouter / LiteLLM / vLLM / Ollama OpenAI-compatible endpoints

Activated automatically when `GLASSREEF_LLM_BASE_URL` is configured; otherwise
`langgraph_engine.py` uses the direct Google GenAI SDK (`GOOGLE_API_KEY`).
"""

from __future__ import annotations

import json
import os
from typing import Any, Awaitable, Callable

import httpx


def get_llm_base_url() -> str:
    return (os.getenv("GLASSREEF_LLM_BASE_URL") or "").strip().rstrip("/")


def is_openai_compatible_enabled() -> bool:
    return bool(get_llm_base_url())


def get_llm_api_key() -> str:
    return (
        os.getenv("GLASSREEF_LLM_API_KEY", "").strip()
        or os.getenv("OPENAI_API_KEY", "").strip()
        or os.getenv("GOOGLE_API_KEY", "").strip()
        or os.getenv("GEMINI_API_KEY", "").strip()
        or "gateway-managed"
    )


def _schema_to_json_dict(schema: Any) -> dict[str, Any]:
    """Convert a google-genai Schema object or plain dict into JSON Schema."""
    if schema is None:
        return {"type": "object", "properties": {}}
    if isinstance(schema, dict):
        return schema
    if hasattr(schema, "model_dump"):
        raw = schema.model_dump(mode="json", exclude_none=True)
    else:
        return {"type": "object", "properties": {}}

    def _normalize(node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if k == "type" and isinstance(v, str):
                    out[k] = v.lower()
                else:
                    out[k] = _normalize(v)
            return out
        if isinstance(node, list):
            return [_normalize(x) for x in node]
        return node

    return _normalize(raw)


def genai_tools_to_openai(profile_tools: list[Any] | None) -> list[dict[str, Any]]:
    """Convert google-genai Tool(function_declarations=[...]) list to OpenAI `tools` format."""
    out: list[dict[str, Any]] = []
    for tool in profile_tools or []:
        decls = getattr(tool, "function_declarations", None) or []
        for fd in decls:
            name = getattr(fd, "name", None)
            if not name:
                continue
            desc = getattr(fd, "description", "") or ""
            params = _schema_to_json_dict(getattr(fd, "parameters", None))
            if "type" not in params:
                params["type"] = "object"
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": desc,
                        "parameters": params,
                    },
                }
            )
    return out


def genai_contents_to_openai_messages(
    system_prompt: str,
    contents: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Translate GlassReef's internal `contents` history into OpenAI `messages`."""
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})

    call_id_seq = 0
    pending_call_ids: dict[str, list[str]] = {}

    for item in contents:
        role = item.get("role", "user")
        parts = item.get("parts") or []
        if role == "model":
            text_chunks: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if p.get("text") and not p.get("thought"):
                    text_chunks.append(str(p["text"]))
                elif p.get("function_call"):
                    fc = p["function_call"]
                    call_id_seq += 1
                    cid = str(fc.get("id") or f"call_{call_id_seq}")
                    fname = str(fc.get("name") or "")
                    pending_call_ids.setdefault(fname, []).append(cid)
                    tool_calls.append(
                        {
                            "id": cid,
                            "type": "function",
                            "function": {
                                "name": fname,
                                "arguments": json.dumps(fc.get("args") or {}),
                            },
                        }
                    )
            msg: dict[str, Any] = {"role": "assistant", "content": "".join(text_chunks) or None}
            if tool_calls:
                msg["tool_calls"] = tool_calls
            if msg["content"] or tool_calls:
                messages.append(msg)
        else:
            user_texts: list[str] = []
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if p.get("function_response"):
                    fr = p["function_response"]
                    fname = str(fr.get("name") or "")
                    q = pending_call_ids.get(fname) or []
                    cid = q.pop(0) if q else f"call_{call_id_seq + 1}"
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": cid,
                            "name": fname,
                            "content": json.dumps(fr.get("response") or {}),
                        }
                    )
                elif p.get("text"):
                    user_texts.append(str(p["text"]))
            if user_texts:
                messages.append({"role": "user", "content": "\n".join(user_texts)})

    return messages


async def stream_openai_compatible_chat(
    *,
    model: str,
    system_prompt: str,
    contents: list[dict[str, Any]],
    profile_tools: list[Any] | None,
    on_text_delta: Callable[[str], Awaitable[None]],
    temperature: float = 0.3,
    traceparent: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Stream `/chat/completions` from AgentGateway or any OpenAI-compatible provider.

    Returns `(accumulated_text, fn_calls, model_parts)` matching `langgraph_engine.py`.
    """
    eff_base = (base_url or get_llm_base_url()).rstrip("/")
    if not eff_base:
        raise RuntimeError("GLASSREEF_LLM_BASE_URL is not configured")
    endpoint = eff_base if eff_base.endswith("/chat/completions") else f"{eff_base}/chat/completions"

    payload: dict[str, Any] = {
        "model": model,
        "messages": genai_contents_to_openai_messages(system_prompt, contents),
        "temperature": temperature,
        "stream": True,
    }
    oai_tools = genai_tools_to_openai(profile_tools)
    if oai_tools:
        payload["tools"] = oai_tools
        payload["tool_choice"] = "auto"

    headers: dict[str, str] = {
        "Authorization": f"Bearer {api_key or get_llm_api_key()}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    if traceparent:
        headers["traceparent"] = traceparent

    accumulated = ""
    tool_buffers: dict[int, dict[str, str]] = {}

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
        async with client.stream("POST", endpoint, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:500]
                raise RuntimeError(f"LLM gateway HTTP {resp.status_code} from {endpoint}: {body}")

            async for line in resp.aiter_lines():
                s = line.strip()
                if not s or not s.startswith("data:"):
                    continue
                data_str = s[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text_delta = delta.get("content")
                if isinstance(text_delta, str) and text_delta:
                    accumulated += text_delta
                    await on_text_delta(text_delta)

                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index", 0))
                    buf = tool_buffers.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        buf["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        buf["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        buf["arguments"] += str(fn["arguments"])

    model_parts: list[dict[str, Any]] = []
    if accumulated:
        model_parts.append({"text": accumulated})

    fn_calls: list[dict[str, Any]] = []
    for idx in sorted(tool_buffers.keys()):
        buf = tool_buffers[idx]
        if not buf["name"]:
            continue
        try:
            parsed_args = json.loads(buf["arguments"]) if buf["arguments"].strip() else {}
            if not isinstance(parsed_args, dict):
                parsed_args = {"value": parsed_args}
        except json.JSONDecodeError:
            parsed_args = {}
        fn_calls.append({"name": buf["name"], "args": parsed_args})
        model_parts.append({"function_call": {"name": buf["name"], "args": parsed_args}})

    return accumulated, fn_calls, model_parts
