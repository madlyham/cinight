from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

import httpx

from cinight.clients.bedrock import _lowercase_json_schema
from cinight.clients.gemini import (
    ALLOWED_TOOL_NAMES,
    TOOL_DECLARATIONS,
    FakeGeminiResult,
    LLMProviderConfigError,
    LLMRateLimitError,
    LLMTemporaryError,
)


def build_openai_tools(declarations: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    decls = declarations if declarations is not None else TOOL_DECLARATIONS
    return [
        {
            "type": "function",
            "function": {
                "name": decl["name"],
                "description": decl["description"],
                "parameters": _lowercase_json_schema(decl["parameters"]),
            },
        }
        for decl in decls
    ]


class OpenAICompatClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        http_client: httpx.AsyncClient,
        max_tokens: int = 1536,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self._http = http_client
        self.max_tokens = max(128, min(8192, int(max_tokens)))
        self._tools = build_openai_tools(TOOL_DECLARATIONS)

    @property
    def is_configured(self) -> bool:
        return bool(self.base_url and self.model)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            resp = await self._http.post(
                self._endpoint(),
                json=payload,
                headers=headers,
                timeout=45.0,
            )
        except httpx.HTTPError as exc:
            raise LLMTemporaryError(f"OpenAI-compatible transport error ({exc.__class__.__name__})") from exc

        if resp.status_code == 429:
            raise LLMRateLimitError("OpenAI-compatible rate limit reached (HTTP 429)")
        if resp.status_code >= 500:
            raise LLMTemporaryError(f"OpenAI-compatible temporarily unavailable (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise LLMProviderConfigError(f"OpenAI-compatible config error (HTTP {resp.status_code})")
        return resp.json()

    async def run_turn(
        self,
        system_prompt: str,
        messages: list[dict[str, str]],
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> FakeGeminiResult:
        if not self.is_configured:
            raise LLMProviderConfigError("OpenAI-compatible endpoint is not configured")

        chat_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for m in messages:
            role = "assistant" if m.get("role") == "assistant" else "user"
            chat_messages.append({"role": role, "content": str(m.get("content") or "")})

        receipts: list[dict[str, Any]] = []
        total_tool_calls = 0

        for _round in range(3):
            payload = {
                "model": self.model,
                "messages": chat_messages,
                "tools": self._tools,
                "max_tokens": self.max_tokens,
                "temperature": 0.6,
            }
            data = await self._post(payload)
            choices = data.get("choices") or []
            if not choices:
                return FakeGeminiResult(
                    text="I hit a blank response — try rephrasing that!",
                    receipts=receipts,
                    provider="openai_compat",
                    model=self.model,
                )

            assistant_msg = choices[0].get("message") or {}
            tool_calls = assistant_msg.get("tool_calls") or []
            if not tool_calls or total_tool_calls >= 6:
                final_text = str(assistant_msg.get("content") or "").strip() or "Done!"
                return FakeGeminiResult(
                    text=final_text,
                    receipts=receipts,
                    provider="openai_compat",
                    model=self.model,
                )

            chat_messages.append(
                {
                    "role": "assistant",
                    "content": assistant_msg.get("content"),
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                if total_tool_calls >= 6:
                    break
                total_tool_calls += 1
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    args = raw_args
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        parsed = json.loads(raw_args)
                        args = parsed if isinstance(parsed, dict) else {}
                    except json.JSONDecodeError:
                        args = {}
                else:
                    args = {}

                if name not in ALLOWED_TOOL_NAMES:
                    result: dict[str, Any] = {"outcome": "rejected", "error": "Unsupported command"}
                else:
                    result = await tool_executor(name, args)

                receipts.append({"tool": name, **result})
                chat_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or f"call-{total_tool_calls}"),
                        "content": json.dumps(result, default=str),
                    }
                )

        return FakeGeminiResult(
            text="Finished processing your request.",
            receipts=receipts,
            provider="openai_compat",
            model=self.model,
        )
