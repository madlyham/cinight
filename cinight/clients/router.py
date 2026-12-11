from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import math
import time
from typing import Any, Awaitable, Callable

import httpx

from cinight.clients.bedrock import BedrockConverseClient
from cinight.clients.gemini import (
    FakeGeminiResult,
    GeminiClient,
    GeminiRateLimitError,
    GeminiTemporaryError,
    LLMProviderConfigError,
    LLMRateLimitError,
    LLMTemporaryError,
)
from cinight.clients.openai_compat import OpenAICompatClient
from cinight.config import Settings


logger = logging.getLogger("cinight.router")


@dataclass
class ProviderSlot:
    name: str
    provider: str
    model: str
    client: Any
    timeout_seconds: float | None = None
    cooldown_until: float = 0.0
    consecutive_failures: int = 0
    successes: int = 0
    failures: int = 0
    last_error: str | None = None

    @property
    def is_configured(self) -> bool:
        return bool(getattr(self.client, "is_configured", True))


class OmniRouter:
    """Priority-ordered multi-provider LLM router with per-slot cooldown circuit breakers."""

    def __init__(
        self,
        slots: list[ProviderSlot],
        clock: Callable[[], float] | None = None,
        temp_cooldown_seconds: float = 60.0,
        rate_limit_cooldown_seconds: float = 120.0,
        config_cooldown_seconds: float = 300.0,
    ) -> None:
        self.slots = slots
        self._clock = clock or time.monotonic
        self.temp_cooldown_seconds = float(temp_cooldown_seconds)
        self.rate_limit_cooldown_seconds = float(rate_limit_cooldown_seconds)
        self.config_cooldown_seconds = float(config_cooldown_seconds)

    def _now(self) -> float:
        return float(self._clock())

    def status_snapshot(self) -> dict[str, Any]:
        now = self._now()
        providers: list[dict[str, Any]] = []
        configured_count = 0
        ready_count = 0
        for slot in self.slots:
            if not slot.is_configured:
                providers.append(
                    {
                        "slot": slot.name,
                        "provider": slot.provider,
                        "model": slot.model,
                        "status": "unconfigured",
                        "cooldown_remaining_s": 0,
                        "successes": slot.successes,
                        "failures": slot.failures,
                        "last_error": slot.last_error,
                    }
                )
                continue

            configured_count += 1
            remaining = max(0.0, slot.cooldown_until - now)
            if remaining > 0:
                state = "cooling_down"
                remaining_s = int(math.ceil(remaining))
            else:
                state = "ready"
                remaining_s = 0
                ready_count += 1

            providers.append(
                {
                    "slot": slot.name,
                    "provider": slot.provider,
                    "model": slot.model,
                    "status": state,
                    "cooldown_remaining_s": remaining_s,
                    "successes": slot.successes,
                    "failures": slot.failures,
                    "last_error": slot.last_error,
                }
            )
        return {
            "configured_count": configured_count,
            "ready_count": ready_count,
            "providers": providers,
        }

    async def run_turn(
        self,
        system_prompt: str,
        messages: list[dict[str, str]],
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> FakeGeminiResult:
        configured_slots = [s for s in self.slots if s.is_configured]
        if not configured_slots:
            return FakeGeminiResult(
                text=(
                    "No AI provider is configured yet. Add `GEMINI_API_KEY` or Amazon Bedrock "
                    "credentials (`AWS_REGION`, `BEDROCK_MODEL_ID`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`) "
                    "to `.env` to enable Movie Night Partner chat."
                )
            )

        now = self._now()
        ready_slots = [s for s in configured_slots if now >= s.cooldown_until]
        if ready_slots:
            candidates = ready_slots
        else:
            # All configured slots are cooling down: probe in order of earliest-expiring cooldown
            candidates = sorted(configured_slots, key=lambda s: s.cooldown_until)

        attempted_rate_limits = 0
        attempted_total = 0
        last_exc: Exception | None = None

        for slot in candidates:
            attempted_total += 1
            try:
                coro = slot.client.run_turn(system_prompt, messages, tool_executor)
                if slot.timeout_seconds and slot.timeout_seconds > 0:
                    result = await asyncio.wait_for(coro, timeout=slot.timeout_seconds)
                else:
                    result = await coro
            except asyncio.TimeoutError as exc:
                last_exc = exc
                cd = self._mark_failure(slot, self.temp_cooldown_seconds, "timeout")
                logger.warning("OmniRouter slot %s (%s) timed out after %.1fs; cooling down %.0fs", slot.name, slot.model, slot.timeout_seconds or 0.0, cd)
                continue
            except LLMProviderConfigError as exc:
                last_exc = exc
                cd = self._mark_failure(slot, self.config_cooldown_seconds, f"config_error: {exc.__class__.__name__}")
                logger.warning("OmniRouter slot %s (%s) config/access error; cooling down %.0fs", slot.name, slot.model, cd)
                continue
            except GeminiRateLimitError as exc:
                last_exc = exc
                attempted_rate_limits += 1
                cd = self._mark_failure(slot, self.rate_limit_cooldown_seconds, "rate_limited")
                logger.warning("OmniRouter slot %s (%s) rate limited; cooling down %.0fs", slot.name, slot.model, cd)
                continue
            except GeminiTemporaryError as exc:
                last_exc = exc
                cd = self._mark_failure(slot, self.temp_cooldown_seconds, "temporary_error")
                logger.warning("OmniRouter slot %s (%s) temporary failure; cooling down %.0fs", slot.name, slot.model, cd)
                continue
            except Exception as exc:
                last_exc = exc
                cd = self._mark_failure(slot, self.temp_cooldown_seconds, f"unexpected: {exc.__class__.__name__}")
                logger.warning("OmniRouter slot %s (%s) unexpected error (%s); cooling down %.0fs", slot.name, slot.model, exc.__class__.__name__, cd)
                continue

            slot.cooldown_until = 0.0
            slot.consecutive_failures = 0
            slot.last_error = None
            slot.successes += 1
            if not result.provider:
                result.provider = slot.provider
            if not result.model:
                result.model = slot.model
            return result

        if attempted_total > 0 and attempted_rate_limits == attempted_total:
            raise LLMRateLimitError("All configured LLM providers are currently rate limited") from last_exc
        raise LLMTemporaryError("All configured LLM providers are temporarily unavailable") from last_exc

    def _mark_failure(self, slot: ProviderSlot, base_cooldown_seconds: float, reason: str) -> float:
        slot.failures += 1
        slot.consecutive_failures += 1
        slot.last_error = reason[:80]
        multiplier = 2 ** min(slot.consecutive_failures - 1, 4)
        cooldown = min(max(base_cooldown_seconds, 600.0), base_cooldown_seconds * multiplier)
        slot.cooldown_until = self._now() + cooldown
        return cooldown


def build_omni_router(cfg: Settings, http_client: httpx.AsyncClient) -> OmniRouter:
    slots: list[ProviderSlot] = []
    gemini_timeout = max(3.0, float(cfg.gemini_timeout_seconds))
    gemini_slot_timeout = max(25.0, gemini_timeout + 10.0)
    other_slot_timeout = max(10.0, float(cfg.llm_slot_timeout_seconds))

    slots.append(
        ProviderSlot(
            name="gemini_primary",
            provider="gemini",
            model=cfg.gemini_model,
            client=GeminiClient(
                cfg.gemini_api_key,
                cfg.gemini_model,
                fallback_model="",
                timeout_seconds=gemini_timeout,
                max_attempts=1,
            ),
            timeout_seconds=gemini_slot_timeout,
        )
    )

    if cfg.gemini_fallback_model and cfg.gemini_fallback_model != cfg.gemini_model:
        slots.append(
            ProviderSlot(
                name="gemini_fallback",
                provider="gemini",
                model=cfg.gemini_fallback_model,
                client=GeminiClient(
                    cfg.gemini_api_key,
                    cfg.gemini_fallback_model,
                    fallback_model="",
                    timeout_seconds=gemini_timeout,
                    max_attempts=1,
                ),
                timeout_seconds=gemini_slot_timeout,
            )
        )

    slots.append(
        ProviderSlot(
            name="bedrock_primary",
            provider="bedrock",
            model=cfg.bedrock_model_id,
            client=BedrockConverseClient(
                region=cfg.aws_region,
                model_id=cfg.bedrock_model_id,
                max_tokens=cfg.bedrock_max_tokens,
                aws_access_key_id=cfg.aws_access_key_id,
                aws_secret_access_key=cfg.aws_secret_access_key,
                aws_session_token=cfg.aws_session_token,
                use_default_credentials=cfg.bedrock_use_default_credentials,
            ),
            timeout_seconds=other_slot_timeout,
        )
    )

    if cfg.bedrock_fallback_model_id and cfg.bedrock_fallback_model_id != cfg.bedrock_model_id:
        slots.append(
            ProviderSlot(
                name="bedrock_fallback",
                provider="bedrock",
                model=cfg.bedrock_fallback_model_id,
                client=BedrockConverseClient(
                    region=cfg.aws_region,
                    model_id=cfg.bedrock_fallback_model_id,
                    max_tokens=cfg.bedrock_max_tokens,
                    aws_access_key_id=cfg.aws_access_key_id,
                    aws_secret_access_key=cfg.aws_secret_access_key,
                    aws_session_token=cfg.aws_session_token,
                    use_default_credentials=cfg.bedrock_use_default_credentials,
                ),
                timeout_seconds=other_slot_timeout,
            )
        )

    slots.append(
        ProviderSlot(
            name="openai_compat",
            provider="openai_compat",
            model=cfg.openai_compat_model,
            client=OpenAICompatClient(
                base_url=cfg.openai_compat_base_url,
                api_key=cfg.openai_compat_api_key,
                model=cfg.openai_compat_model,
                http_client=http_client,
                max_tokens=cfg.bedrock_max_tokens,
            ),
            timeout_seconds=other_slot_timeout,
        )
    )

    return OmniRouter(
        slots=slots,
        temp_cooldown_seconds=cfg.llm_temp_cooldown_seconds,
        rate_limit_cooldown_seconds=cfg.llm_rate_limit_cooldown_seconds,
    )


__all__ = [
    "LLMProviderConfigError",
    "LLMRateLimitError",
    "LLMTemporaryError",
    "OmniRouter",
    "ProviderSlot",
    "build_omni_router",
]
