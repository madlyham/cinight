from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import threading
from typing import Any, Awaitable, Callable

from markdown_it import MarkdownIt
import nh3


class GeminiRateLimitError(RuntimeError):
    pass


class GeminiTemporaryError(RuntimeError):
    pass


class LLMRateLimitError(GeminiRateLimitError):
    pass


class LLMTemporaryError(GeminiTemporaryError):
    pass


class LLMProviderConfigError(LLMTemporaryError):
    pass


@dataclass
class FakeGeminiResult:
    text: str
    receipts: list[dict[str, Any]] = field(default_factory=list)
    provider: str = ""
    model: str = ""


# Strictly 4 user-scoped safe commands — ZERO user_id param, ZERO delete/shell/Arr commands.
ALLOWED_TOOL_NAMES = {"save_rating", "log_watched", "update_taste_rule", "create_download_request"}

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "save_rating",
        "description": (
            "Save or update an explicit 1-10 rating, positive traits, and drop reasons for a movie installment "
            "or a specific TV season for the currently logged-in user."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING", "description": "Movie or TV series title"},
                "year": {"type": "INTEGER", "description": "Optional release year to disambiguate remakes"},
                "tmdb_id": {"type": "INTEGER", "description": "Optional exact TMDB ID when already known"},
                "media_type": {"type": "STRING", "enum": ["movie", "series"]},
                "season_number": {
                    "type": "INTEGER",
                    "description": "0 for movies; >= 1 for a specific TV season",
                },
                "score": {"type": "INTEGER", "description": "Integer rating from 1 to 10"},
                "status": {"type": "STRING", "enum": ["completed", "dropped", "watching"]},
                "liked_traits": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Up to 4 short positive traits (e.g. 'strict game rules', 'high momentum')",
                },
                "drop_reasons": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Up to 4 short negative traits or drop reasons (e.g. 'cheating subplot', 'snail pacing')",
                },
                "notes": {"type": "STRING", "description": "Short 1-line note (max 280 chars)"},
            },
            "required": ["title", "media_type", "season_number", "score"],
        },
    },
    {
        "name": "log_watched",
        "description": (
            "Log a movie or TV season(s) that the user watched outside of Jellyfin (theater, Netflix, etc.), "
            "recording whether they liked, disliked, felt neutral, or dropped it — with optional 1-10 score, "
            "season range, liked traits, and drop reasons."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING", "description": "Movie or TV series title"},
                "year": {"type": "INTEGER", "description": "Optional release year"},
                "tmdb_id": {"type": "INTEGER", "description": "Optional exact TMDB ID when already known"},
                "media_type": {"type": "STRING", "enum": ["movie", "series"]},
                "season_number": {
                    "type": "INTEGER",
                    "description": "0 for movies; starting season number (>= 1) for TV series",
                },
                "season_end": {
                    "type": "INTEGER",
                    "description": "Optional ending season number for logging a watched TV season range (e.g. 1 to 3)",
                },
                "sentiment": {
                    "type": "STRING",
                    "enum": ["liked", "disliked", "neutral", "dropped"],
                    "description": "Whether the user liked, disliked, felt neutral about, or dropped it",
                },
                "score": {
                    "type": "INTEGER",
                    "description": "Optional explicit 1-10 score; if omitted, derived from sentiment (liked=8, neutral=6, disliked=3, dropped=2)",
                },
                "liked_traits": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Up to 4 positive traits they liked",
                },
                "drop_reasons": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Up to 4 reasons they disliked or dropped it",
                },
                "notes": {"type": "STRING", "description": "Short 1-line note (max 280 chars)"},
            },
            "required": ["title", "media_type", "season_number", "sentiment"],
        },
    },
    {
        "name": "update_taste_rule",
        "description": (
            "Add or strengthen a personal preference rule in the user's Taste Rubric or Trope Firewall "
            "(e.g. green_flag='strict game rules', anti_trope='snail pacing', ddd_trigger='cheating subplot')."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "rule_type": {"type": "STRING", "enum": ["green_flag", "anti_trope", "ddd_trigger"]},
                "label": {"type": "STRING", "description": "Short lowercase trait or trope label (max 60 chars)"},
                "weight": {
                    "type": "INTEGER",
                    "description": "Positive 1..10 for green_flag; negative -10..-1 for anti_trope or ddd_trigger",
                },
                "ddd_topic_id": {"type": "INTEGER", "description": "Optional DoesTheDogDie topic ID"},
            },
            "required": ["rule_type", "label", "weight"],
        },
    },
    {
        "name": "create_download_request",
        "description": (
            "Create a guarded Pitch Card / download request for a movie or a specific TV season. "
            "Runs the Trope Firewall and Season-Complete Airing Gate. Never downloads directly — "
            "requires Admin 1-click approval."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "title": {"type": "STRING", "description": "Movie or TV series title"},
                "year": {"type": "INTEGER", "description": "Optional release year"},
                "tmdb_id": {"type": "INTEGER", "description": "Optional exact TMDB ID when already known"},
                "media_type": {"type": "STRING", "enum": ["movie", "series"]},
                "season_number": {
                    "type": "INTEGER",
                    "description": "0 for movies; >= 1 for a specific TV season",
                },
                "pacing_vibe": {"type": "STRING", "description": "Short pacing/vibe tag (max 80 chars)"},
                "why_youll_bite": {
                    "type": "STRING",
                    "description": "1-2 sentences citing user's favorites and taste rubric (max 240 chars)",
                },
                "user_note": {"type": "STRING", "description": "Short note visible to Admin (max 200 chars)"},
            },
            "required": ["title", "media_type", "season_number"],
        },
    },
]

_MD = MarkdownIt("commonmark", {"html": True, "linkify": False})
_ALLOWED_TAGS = {"p", "strong", "em", "ul", "ol", "li", "code", "pre", "br", "blockquote"}


def sanitize_markdown_to_html(text: str) -> str:
    rendered = _MD.render(text or "")
    return nh3.clean(rendered, tags=_ALLOWED_TAGS, attributes={})


class GeminiClient:
    def __init__(
        self,
        api_key: str,
        model: str,
        fallback_model: str = "gemini-2.5-flash-lite",
        timeout_seconds: float = 18.0,
        max_attempts: int = 2,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = (model or "").strip()
        self.fallback_model = (fallback_model or "").strip()
        self.timeout_seconds = max(3.0, float(timeout_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self._client_factory = client_factory
        self._client: Any | None = None
        self._client_lock = threading.Lock()

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.model)

    def _get_client(self, genai: Any, types: Any) -> Any:
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            timeout_ms = int(self.timeout_seconds * 1000)
            http_options = types.HttpOptions(timeout=timeout_ms)
            factory = self._client_factory or genai.Client
            self._client = factory(api_key=self.api_key, http_options=http_options)
            return self._client

    async def run_turn(
        self,
        system_prompt: str,
        messages: list[dict[str, str]],
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> FakeGeminiResult:
        if not self.is_configured:
            return FakeGeminiResult(
                text="Gemini API key is not configured yet. Add `GEMINI_API_KEY` to `.env` to enable Movie Night Partner chat."
            )

        from google import genai
        from google.genai import errors as genai_errors
        from google.genai import types

        client = self._get_client(genai, types)
        tool_spec = types.Tool(
            function_declarations=[types.FunctionDeclaration(**decl) for decl in TOOL_DECLARATIONS]
        )
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[tool_spec],
            temperature=0.6,
        )

        contents: list[types.Content] = []
        for m in messages:
            role = "model" if m["role"] == "assistant" else "user"
            contents.append(types.Content(role=role, parts=[types.Part.from_text(text=m["content"])]))

        receipts: list[dict[str, Any]] = []
        total_tool_calls = 0

        for _round in range(3):
            response = await self._call_with_retry_and_fallback(client, contents, config, genai_errors)
            cand = (response.candidates or [None])[0]
            if not cand or not cand.content or not cand.content.parts:
                return FakeGeminiResult(
                    text="I hit a blank response — try rephrasing that!",
                    receipts=receipts,
                    provider="gemini",
                    model=self.model,
                )

            fn_calls = [p.function_call for p in cand.content.parts if getattr(p, "function_call", None)]
            if not fn_calls or total_tool_calls >= 6:
                text_parts = [p.text for p in cand.content.parts if getattr(p, "text", None)]
                final_text = "\n".join(text_parts).strip() or "Done!"
                return FakeGeminiResult(
                    text=final_text,
                    receipts=receipts,
                    provider="gemini",
                    model=self.model,
                )

            contents.append(cand.content)
            response_parts: list[types.Part] = []
            for fc in fn_calls:
                if total_tool_calls >= 6:
                    break
                total_tool_calls += 1
                name = fc.name
                args = dict(fc.args or {})
                if name not in ALLOWED_TOOL_NAMES:
                    result = {"outcome": "rejected", "error": "Unsupported command"}
                else:
                    result = await tool_executor(name, args)
                receipts.append({"tool": name, **result})
                response_parts.append(types.Part.from_function_response(name=name, response=result))
            contents.append(types.Content(role="user", parts=response_parts))

        return FakeGeminiResult(
            text="Finished processing your request.",
            receipts=receipts,
            provider="gemini",
            model=self.model,
        )

    async def _call_with_retry_and_fallback(self, client: Any, contents: Any, config: Any, genai_errors: Any) -> Any:
        models_to_try = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models_to_try.append(self.fallback_model)

        last_code: int | None = None
        last_exc: Exception | None = None
        for idx, model_name in enumerate(models_to_try):
            max_attempts = self.max_attempts if idx == 0 else 1
            for attempt in range(max_attempts):
                try:
                    return await asyncio.to_thread(
                        client.models.generate_content,
                        model=model_name,
                        contents=contents,
                        config=config,
                    )
                except genai_errors.APIError as exc:
                    code = getattr(exc, "code", None)
                    last_code = code
                    last_exc = exc
                    if code in (429, 500, 502, 503, 504):
                        if attempt + 1 < max_attempts:
                            await asyncio.sleep(1.5)
                            continue
                        break
                    if code in (400, 401, 403, 404):
                        raise LLMProviderConfigError(f"Gemini config/model error (HTTP {code})") from exc
                    raise LLMTemporaryError(f"Gemini error (HTTP {code})") from exc
                except Exception as exc:
                    raise LLMTemporaryError(f"Gemini transport error: {exc.__class__.__name__}") from exc

        if last_code == 429:
            raise LLMRateLimitError("Gemini free-tier rate limit reached") from last_exc
        raise LLMTemporaryError(f"Gemini temporarily unavailable (HTTP {last_code})") from last_exc
