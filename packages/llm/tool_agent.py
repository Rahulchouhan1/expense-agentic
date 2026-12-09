"""Bounded native tool-calling loop supporting Groq and Gemini with step allowlists."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import inspect
import json
import time
from typing import Any, TypeVar

from google.genai import errors as genai_errors, types as genai_types
import httpx
from pydantic import BaseModel, Field, ValidationError

from packages.llm.gemini_receipts import VisionUnavailable, open_gemini_client
from packages.llm.groq_receipts import GROQ_URL, groq_config

Result = TypeVar("Result", bound=BaseModel)
ToolExecutor = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]
EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


class ToolCallTrace(BaseModel):
    """Recorded tool call inside a bounded agent loop."""

    step: int
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    ok: bool = True
    duration_ms: float = 0.0
    error: str | None = None


class ToolAgentOutcome(BaseModel):
    """Result returned by run_tool_agent alongside execution trace."""

    output: Any
    steps_used: int
    model: str
    traces: list[ToolCallTrace] = Field(default_factory=list)


async def _emit(callback: EventCallback | None, event: dict[str, Any]) -> None:
    if callback is None:
        return
    res = callback(event)
    if inspect.isawaitable(res):
        await res


async def _invoke_tool(
    executor: ToolExecutor,
    name: str,
    arguments: dict[str, Any],
    allowed_tools: set[str],
) -> tuple[dict[str, Any], bool, str | None]:
    if name not in allowed_tools:
        return {"ok": False, "error": f"Tool '{name}' is forbidden in this step."}, False, "forbidden_tool"
    try:
        res = executor(name, arguments)
        if inspect.isawaitable(res):
            res = await res
        if isinstance(res, BaseModel):
            res = res.model_dump(mode="json")
        return res, bool(res.get("ok", True)) if isinstance(res, dict) else True, None
    except Exception as exc:
        return {"ok": False, "error": str(exc)}, False, type(exc).__name__


def _to_openai_tools(tools: list[dict[str, Any]], allowed_tools: set[str]) -> list[dict[str, Any]]:
    converted = []
    for tool in tools:
        if tool["name"] not in allowed_tools:
            continue
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description") or "",
                    "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
                },
            }
        )
    return converted


def _clean_gemini_schema(node: Any) -> Any:
    if isinstance(node, list):
        return [_clean_gemini_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    cleaned = {}
    for key, val in node.items():
        if key in {"$schema", "additionalProperties", "default", "title"}:
            continue
        cleaned[key] = _clean_gemini_schema(val)
    return cleaned


def _to_gemini_tools(tools: list[dict[str, Any]], allowed_tools: set[str]) -> list[genai_types.Tool]:
    declarations = []
    for tool in tools:
        if tool["name"] not in allowed_tools:
            continue
        params = _clean_gemini_schema(tool.get("parameters") or {"type": "object", "properties": {}})
        declarations.append(
            genai_types.FunctionDeclaration(
                name=tool["name"],
                description=tool.get("description") or "",
                parameters=params,
            )
        )
    return [genai_types.Tool(function_declarations=declarations)] if declarations else []


async def _run_groq_tool_loop(
    *,
    api_key: str,
    model: str,
    instruction: str,
    context: dict[str, Any],
    tools: list[dict[str, Any]],
    allowed_tools: set[str],
    executor: ToolExecutor,
    output_schema: type[Result],
    max_steps: int,
    on_event: EventCallback | None,
) -> ToolAgentOutcome:
    openai_tools = _to_openai_tools(tools, allowed_tools)
    schema_hint = json.dumps(output_schema.model_json_schema())
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                f"{instruction}\nWhen ready to finish, respond with valid JSON matching this schema: {schema_hint}"
            ),
        },
        {"role": "user", "content": json.dumps(context)},
    ]
    traces: list[ToolCallTrace] = []

    async with httpx.AsyncClient(timeout=45.0) as client:
        for step in range(1, max_steps + 1):
            payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "max_completion_tokens": 3000,
            }
            if openai_tools:
                payload["tools"] = openai_tools
                payload["tool_choice"] = "auto"

            try:
                resp = await client.post(
                    GROQ_URL,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=payload,
                )
            except httpx.RequestError as exc:
                raise VisionUnavailable(f"Groq tool agent unreachable: {exc}") from exc

            if not resp.is_success:
                raise VisionUnavailable(f"Groq returned HTTP {resp.status_code} during agent loop.")

            choice = resp.json()["choices"][0]
            msg = choice["message"]
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                content = (msg.get("content") or "").strip()
                if content.startswith("```"):
                    content = content.strip("`").removeprefix("json").strip()
                try:
                    parsed = output_schema.model_validate_json(content)
                except ValidationError as exc:
                    raise VisionUnavailable("Agent returned invalid structured output.") from exc
                return ToolAgentOutcome(output=parsed, steps_used=step, model=model, traces=traces)

            messages.append(msg)
            for call in tool_calls:
                fn = call["function"]
                tool_name = fn["name"]
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                await _emit(on_event, {"type": "tool_call", "tool": tool_name, "message": f"Calling {tool_name}"})
                t0 = time.perf_counter()
                result_data, ok, err_code = await _invoke_tool(executor, tool_name, args, allowed_tools)
                dur = round((time.perf_counter() - t0) * 1000.0, 2)
                traces.append(ToolCallTrace(step=step, tool_name=tool_name, arguments=args, ok=ok, duration_ms=dur, error=err_code))
                await _emit(
                    on_event,
                    {
                        "type": "tool_result",
                        "tool": tool_name,
                        "ok": ok,
                        "message": f"{tool_name} {'completed' if ok else 'returned error'} ({dur} ms)",
                    },
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(result_data),
                    }
                )

    raise VisionUnavailable(f"Agent exceeded max tool steps ({max_steps}).")


async def _run_gemini_tool_loop(
    *,
    instruction: str,
    context: dict[str, Any],
    tools: list[dict[str, Any]],
    allowed_tools: set[str],
    executor: ToolExecutor,
    output_schema: type[Result],
    max_steps: int,
    on_event: EventCallback | None,
) -> ToolAgentOutcome:
    gemini_tools = _to_gemini_tools(tools, allowed_tools)
    traces: list[ToolCallTrace] = []
    contents: list[Any] = [instruction, json.dumps(context)]

    try:
        with open_gemini_client() as (client, model):
            for step in range(1, max_steps + 1):
                config_kwargs: dict[str, Any] = {}
                if gemini_tools:
                    config_kwargs["tools"] = gemini_tools
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=genai_types.GenerateContentConfig(**config_kwargs),
                )
                fn_calls = getattr(response, "function_calls", None) or []
                if not fn_calls:
                    structured = client.models.generate_content(
                        model=model,
                        contents=[*contents, response.text or "", "Produce the final structured JSON."],
                        config=genai_types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=output_schema,
                        ),
                    )
                    parsed = output_schema.model_validate_json(structured.text or "")
                    return ToolAgentOutcome(output=parsed, steps_used=step, model=model, traces=traces)

                model_content = response.candidates[0].content
                contents.append(model_content)
                response_parts = []
                for call in fn_calls:
                    tool_name = call.name
                    args = dict(call.args or {})
                    await _emit(on_event, {"type": "tool_call", "tool": tool_name, "message": f"Calling {tool_name}"})
                    t0 = time.perf_counter()
                    result_data, ok, err_code = await _invoke_tool(executor, tool_name, args, allowed_tools)
                    dur = round((time.perf_counter() - t0) * 1000.0, 2)
                    traces.append(ToolCallTrace(step=step, tool_name=tool_name, arguments=args, ok=ok, duration_ms=dur, error=err_code))
                    await _emit(
                        on_event,
                        {
                            "type": "tool_result",
                            "tool": tool_name,
                            "ok": ok,
                            "message": f"{tool_name} {'completed' if ok else 'returned error'} ({dur} ms)",
                        },
                    )
                    response_parts.append(
                        genai_types.Part.from_function_response(name=tool_name, response={"result": result_data})
                    )
                contents.append(genai_types.Content(role="user", parts=response_parts))
    except (genai_errors.APIError, ValidationError, OSError) as exc:
        raise VisionUnavailable(f"Gemini tool agent failed: {exc}") from exc

    raise VisionUnavailable(f"Agent exceeded max tool steps ({max_steps}).")


async def run_tool_agent(
    *,
    instruction: str,
    context: dict[str, Any],
    tools: list[dict[str, Any]],
    allowed_tools: set[str],
    executor: ToolExecutor,
    output_schema: type[Result],
    max_steps: int = 8,
    on_event: EventCallback | None = None,
) -> ToolAgentOutcome:
    """Execute a bounded tool-calling agent loop with strict tool allowlisting."""
    api_key, model = groq_config()
    if api_key:
        return await _run_groq_tool_loop(
            api_key=api_key,
            model=model,
            instruction=instruction,
            context=context,
            tools=tools,
            allowed_tools=allowed_tools,
            executor=executor,
            output_schema=output_schema,
            max_steps=max_steps,
            on_event=on_event,
        )
    return await _run_gemini_tool_loop(
        instruction=instruction,
        context=context,
        tools=tools,
        allowed_tools=allowed_tools,
        executor=executor,
        output_schema=output_schema,
        max_steps=max_steps,
        on_event=on_event,
    )
