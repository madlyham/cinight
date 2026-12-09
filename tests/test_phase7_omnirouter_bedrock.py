from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError
import httpx
import pytest
import respx

from cinight.clients.bedrock import (
    BedrockConverseClient,
    build_bedrock_tool_config,
)
from cinight.clients.gemini import (
    TOOL_DECLARATIONS,
    FakeGeminiResult,
    GeminiRateLimitError,
    GeminiTemporaryError,
)
from cinight.clients.openai_compat import OpenAICompatClient
from cinight.clients.router import (
    LLMProviderConfigError,
    LLMRateLimitError,
    LLMTemporaryError,
    OmniRouter,
    ProviderSlot,
)
from cinight.config import Settings
from cinight.main import create_app


TEST_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _client_error(code: str, message: str = "boom", http_status: int = 400) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": http_status},
        },
        "Converse",
    )


def test_bedrock_tool_config_converts_all_4_safe_commands_and_blocks_user_id():
    cfg = build_bedrock_tool_config(TOOL_DECLARATIONS)
    specs = [t["toolSpec"] for t in cfg["tools"]]
    names = [s["name"] for s in specs]
    assert names == ["save_rating", "log_watched", "update_taste_rule", "create_download_request"]

    for spec in specs:
        schema = spec["inputSchema"]["json"]
        assert schema["type"] == "object"
        props = schema["properties"]
        assert "user_id" not in props
        for pdef in props.values():
            assert pdef["type"] == pdef["type"].lower()
            if pdef["type"] == "array":
                assert pdef["items"]["type"] == pdef["items"]["type"].lower()


async def test_bedrock_converse_sets_explicit_max_tokens_and_executes_tool_loop():
    converse_calls: list[dict[str, Any]] = []

    class FakeBedrockRuntime:
        def converse(self, **kwargs):
            converse_calls.append(kwargs)
            if len(converse_calls) == 1:
                return {
                    "stopReason": "tool_use",
                    "output": {
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"reasoningContent": {"reasoningText": {"text": "internal thought"}}},
                                {
                                    "toolUse": {
                                        "toolUseId": "tu-1",
                                        "name": "log_watched",
                                        "input": {
                                            "title": "Dune",
                                            "media_type": "movie",
                                            "season_number": 0,
                                            "sentiment": "liked",
                                        },
                                    }
                                },
                                {
                                    "toolUse": {
                                        "toolUseId": "tu-bad",
                                        "name": "delete_everything",
                                        "input": {},
                                    }
                                },
                            ],
                        }
                    },
                }
            return {
                "stopReason": "end_turn",
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"reasoningContent": {"reasoningText": {"text": "hidden chain"}}},
                            {"text": "Logged **Dune** to your Vault!"},
                        ],
                    }
                },
            }

    client = BedrockConverseClient(
        region="ap-southeast-2",
        model_id="au.anthropic.claude-sonnet-4-6",
        max_tokens=1536,
        runtime_client=FakeBedrockRuntime(),
    )

    executed: list[tuple[str, dict[str, Any]]] = []

    async def tool_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
        executed.append((name, args))
        return {"outcome": "logged", "title": args["title"], "score": 8, "sentiment": "liked"}

    result = await client.run_turn(
        system_prompt="You are Cinight.",
        messages=[
            {"role": "assistant", "content": "leading assistant msg should be normalized"},
            {"role": "user", "content": "I watched Dune and liked it"},
        ],
        tool_executor=tool_exec,
    )

    assert len(converse_calls) == 2
    # Mandatory Bedrock skill invariant: explicit maxTokens on EVERY call
    for call in converse_calls:
        assert call["modelId"] == "au.anthropic.claude-sonnet-4-6"
        assert call["inferenceConfig"]["maxTokens"] == 1536
        assert call["system"] == [{"text": "You are Cinight."}]
        assert len(call["toolConfig"]["tools"]) == 4

    # First message sent to Converse must be role="user"
    assert converse_calls[0]["messages"][0]["role"] == "user"

    # Second call includes assistant toolUse + user toolResult blocks
    second_msgs = converse_calls[1]["messages"]
    assert second_msgs[-1]["role"] == "user"
    tool_results = [b["toolResult"] for b in second_msgs[-1]["content"] if "toolResult" in b]
    assert {tr["toolUseId"] for tr in tool_results} == {"tu-1", "tu-bad"}

    # Disallowed tool never reached tool_executor
    assert executed == [
        ("log_watched", {"title": "Dune", "media_type": "movie", "season_number": 0, "sentiment": "liked"})
    ]
    assert "internal thought" not in result.text
    assert "hidden chain" not in result.text
    assert result.text == "Logged **Dune** to your Vault!"
    assert result.provider == "bedrock"
    assert result.model == "au.anthropic.claude-sonnet-4-6"
    assert len(result.receipts) == 2
    assert result.receipts[0]["outcome"] == "logged"
    assert result.receipts[1]["outcome"] == "rejected"


async def test_bedrock_client_config_and_error_mapping():
    captured_boto: dict[str, Any] = {}

    class FakeSession:
        def __init__(self, **kwargs):
            captured_boto["session_kwargs"] = kwargs

        def client(self, service_name: str, **kwargs):
            captured_boto["service_name"] = service_name
            captured_boto["client_kwargs"] = kwargs
            return object()

    bc = BedrockConverseClient(
        region="ap-southeast-2",
        model_id="apac.amazon.nova-pro-v1:0",
        max_tokens=1024,
        aws_access_key_id="AKIAFAKEACCESSKEYID1",
        aws_secret_access_key="fake-secret-key",
        session_factory=FakeSession,
    )
    assert bc.is_configured is True
    bc._get_runtime_client()
    assert captured_boto["service_name"] == "bedrock-runtime"
    cfg = captured_boto["client_kwargs"]["config"]
    assert cfg.retries["mode"] == "adaptive"
    assert cfg.retries["max_attempts"] == 5

    # Error classification
    async def noop_exec(name, args):
        return {}

    for code, expected_exc in [
        ("ThrottlingException", LLMRateLimitError),
        ("ServiceUnavailableException", LLMTemporaryError),
        ("ModelTimeoutException", LLMTemporaryError),
        ("InternalServerException", LLMTemporaryError),
        ("AccessDeniedException", LLMProviderConfigError),
        ("ValidationException", LLMProviderConfigError),
        ("ResourceNotFoundException", LLMProviderConfigError),
    ]:
        class ErrRuntime:
            def converse(self, **kwargs):
                raise _client_error(code)

        err_client = BedrockConverseClient(
            region="ap-southeast-2",
            model_id="au.anthropic.claude-sonnet-4-6",
            max_tokens=512,
            runtime_client=ErrRuntime(),
        )
        with pytest.raises(expected_exc):
            await err_client.run_turn("sys", [{"role": "user", "content": "hi"}], noop_exec)

    # LLMRateLimitError / LLMTemporaryError stay backward-compatible with Gemini error catches
    assert issubclass(LLMRateLimitError, GeminiRateLimitError)
    assert issubclass(LLMTemporaryError, GeminiTemporaryError)


@respx.mock
async def test_openai_compat_client_tool_loop_and_error_codes():
    req_bodies: list[dict[str, Any]] = []
    turn = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        req_bodies.append(json.loads(request.content.decode("utf-8")))
        if turn["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "update_taste_rule",
                                            "arguments": json.dumps(
                                                {"rule_type": "anti_trope", "label": "slow pacing", "weight": -8}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Blocked slow pacing!"}}]},
        )

    respx.post("http://compat.test/v1/chat/completions").mock(side_effect=handler)

    async with httpx.AsyncClient() as hc:
        client = OpenAICompatClient(
            base_url="http://compat.test/v1",
            api_key="compat-key",
            model="meta-llama/llama-3.3-70b",
            http_client=hc,
            max_tokens=1024,
        )
        assert client.is_configured is True

        async def tool_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
            return {"outcome": "rule_saved", "rule": {"label": args["label"], "weight": args["weight"]}}

        res = await client.run_turn("sys", [{"role": "user", "content": "block slow pacing"}], tool_exec)
        assert res.text == "Blocked slow pacing!"
        assert res.provider == "openai_compat"
        assert res.model == "meta-llama/llama-3.3-70b"
        assert res.receipts[0]["outcome"] == "rule_saved"
        assert req_bodies[0]["max_tokens"] == 1024
        assert len(req_bodies[0]["tools"]) == 4

        # Error mapping: 429 -> LLMRateLimitError, 503 -> LLMTemporaryError, 401 -> LLMProviderConfigError
        respx.post("http://compat.test/v1/chat/completions").mock(return_value=httpx.Response(429, text="rate"))
        with pytest.raises(LLMRateLimitError):
            await client.run_turn("sys", [{"role": "user", "content": "hi"}], tool_exec)

        respx.post("http://compat.test/v1/chat/completions").mock(return_value=httpx.Response(503, text="busy"))
        with pytest.raises(LLMTemporaryError):
            await client.run_turn("sys", [{"role": "user", "content": "hi"}], tool_exec)

        respx.post("http://compat.test/v1/chat/completions").mock(return_value=httpx.Response(401, text="bad key"))
        with pytest.raises(LLMProviderConfigError):
            await client.run_turn("sys", [{"role": "user", "content": "hi"}], tool_exec)


async def test_omnirouter_failover_circuit_breaker_cooldown_and_recovery():
    now = [1000.0]
    calls = {"g1": 0, "g2": 0, "b1": 0}
    g1_mode = {"fail": True}
    b1_mode = {"fail": False}

    class StubProvider:
        def __init__(self, key: str, provider: str, model: str, configured: bool = True):
            self.key = key
            self.provider = provider
            self.model = model
            self.is_configured = configured

        async def run_turn(self, system_prompt, messages, tool_executor):
            calls[self.key] += 1
            if self.key == "g1" and g1_mode["fail"]:
                raise GeminiTemporaryError("503 overloaded")
            if self.key == "g2":
                raise GeminiRateLimitError("429 quota")
            if self.key == "b1" and b1_mode["fail"]:
                raise LLMRateLimitError("throttled")
            return FakeGeminiResult(text=f"reply from {self.key}", provider=self.provider, model=self.model)

    router = OmniRouter(
        slots=[
            ProviderSlot("gemini_primary", "gemini", "gemini-4-hydrogen", StubProvider("g1", "gemini", "gemini-4-hydrogen")),
            ProviderSlot("gemini_fallback", "gemini", "gemini-2.5-flash", StubProvider("g2", "gemini", "gemini-2.5-flash")),
            ProviderSlot("bedrock_primary", "bedrock", "au.anthropic.claude-sonnet-4-6", StubProvider("b1", "bedrock", "au.anthropic.claude-sonnet-4-6")),
            ProviderSlot("openai_compat", "openai_compat", "", StubProvider("o1", "openai_compat", "", configured=False)),
        ],
        clock=lambda: now[0],
        temp_cooldown_seconds=60.0,
        rate_limit_cooldown_seconds=120.0,
        config_cooldown_seconds=300.0,
    )

    async def noop_exec(name, args):
        return {}

    # Turn 1: g1 fails (503 -> 60s cooldown), g2 fails (429 -> 120s cooldown), b1 succeeds
    r1 = await router.run_turn("sys", [{"role": "user", "content": "hi"}], noop_exec)
    assert r1.text == "reply from b1"
    assert r1.provider == "bedrock"
    assert r1.model == "au.anthropic.claude-sonnet-4-6"
    assert calls == {"g1": 1, "g2": 1, "b1": 1}

    # Turn 2 at t+10s: g1 and g2 MUST be skipped while cooling down -> straight to b1
    now[0] += 10.0
    r2 = await router.run_turn("sys", [{"role": "user", "content": "hi2"}], noop_exec)
    assert r2.text == "reply from b1"
    assert calls == {"g1": 1, "g2": 1, "b1": 2}

    snap = router.status_snapshot()
    assert snap["configured_count"] == 3
    assert snap["ready_count"] == 1
    by_slot = {p["slot"]: p for p in snap["providers"]}
    assert by_slot["gemini_primary"]["status"] == "cooling_down"
    assert by_slot["gemini_primary"]["cooldown_remaining_s"] == 50
    assert by_slot["gemini_fallback"]["status"] == "cooling_down"
    assert by_slot["gemini_fallback"]["cooldown_remaining_s"] == 110
    assert by_slot["bedrock_primary"]["status"] == "ready"
    assert by_slot["bedrock_primary"]["successes"] == 2
    assert by_slot["openai_compat"]["status"] == "unconfigured"

    # Turn 3 at t+65s: g1 cooldown expired & recovers -> back to primary!
    now[0] += 55.0
    g1_mode["fail"] = False
    r3 = await router.run_turn("sys", [{"role": "user", "content": "hi3"}], noop_exec)
    assert r3.text == "reply from g1"
    assert r3.provider == "gemini"
    assert calls["g1"] == 2
    assert router.status_snapshot()["providers"][0]["status"] == "ready"

    # If ALL configured slots are cooling down, half-open probe picks earliest-expiring slot
    g1_mode["fail"] = True
    b1_mode["fail"] = True
    with pytest.raises(LLMTemporaryError):
        await router.run_turn("sys", [{"role": "user", "content": "all fail"}], noop_exec)
    # Now all 3 are cooling down; b1 failed with rate-limit (120s), g1 failed with temp (60s)
    # Next call at t+1s should half-open probe g1 (earliest expiring) rather than refusing without trying
    now[0] += 1.0
    g1_mode["fail"] = False
    r_probe = await router.run_turn("sys", [{"role": "user", "content": "probe"}], noop_exec)
    assert r_probe.text == "reply from g1"


@respx.mock
async def test_chat_endpoint_fails_over_to_bedrock_and_health_exposes_safe_router_status(tmp_path: Path):
    cfg = Settings(
        cinight_db_path=str(tmp_path / "cinight.db"),
        backup_dir=str(tmp_path / "backups"),
        session_secret=TEST_SECRET,
        cookie_secure=False,
        tz="Asia/Bangkok",
        gemini_api_key="SECRET-GEMINI-TOKEN-XYZ",
        gemini_model="gemini-4-hydrogen",
        gemini_fallback_model="gemini-2.5-flash",
        aws_region="ap-southeast-2",
        aws_access_key_id="AKIASECRETACCESSKEY99",
        aws_secret_access_key="SUPER-SECRET-AWS-VALUE-999",
        bedrock_model_id="au.anthropic.claude-sonnet-4-6",
        bedrock_fallback_model_id="apac.amazon.nova-pro-v1:0",
        bedrock_max_tokens=1536,
        tmdb_api_read_token="test-tmdb-token",
        dtdd_api_key="test-dtdd-key",
        jellyfin_url="http://jellyfin.test:8096",
        jellyfin_api_key="test-jf-key",
        radarr_url="http://radarr.test:7878",
        radarr_api_key="test-radarr-key",
        sonarr_url="http://sonarr.test:8989",
        sonarr_api_key="test-sonarr-key",
        enable_background_tasks=False,
    )

    respx.post("http://jellyfin.test:8096/Users/AuthenticateByName").mock(
        return_value=httpx.Response(
            200,
            json={
                "User": {"Id": "jf-root", "Name": "root", "Policy": {"IsAdministrator": True}},
                "AccessToken": "tok-root",
            },
        )
    )
    respx.post("http://jellyfin.test:8096/Sessions/Logout").mock(return_value=httpx.Response(204))

    application = create_app(cfg)
    async with application.router.lifespan_context(application):
        # Replace slot clients with controlled stubs inside the live OmniRouter
        router: OmniRouter = application.state.llm_router
        slots_by_name = {s.name: s for s in router.slots}
        assert set(slots_by_name.keys()) >= {
            "gemini_primary",
            "gemini_fallback",
            "bedrock_primary",
            "bedrock_fallback",
        }

        async def fail_503(system_prompt, messages, tool_executor):
            raise GeminiTemporaryError("503 UNAVAILABLE")

        async def bedrock_ok(system_prompt, messages, tool_executor):
            receipt = await tool_executor(
                "update_taste_rule",
                {"rule_type": "green_flag", "label": "tight pacing", "weight": 8},
            )
            return FakeGeminiResult(
                text="Saved **tight pacing** via Bedrock! <script>alert(1)</script>",
                receipts=[receipt],
                provider="bedrock",
                model="au.anthropic.claude-sonnet-4-6",
            )

        slots_by_name["gemini_primary"].client.run_turn = fail_503
        slots_by_name["gemini_fallback"].client.run_turn = fail_503
        slots_by_name["bedrock_primary"].client.run_turn = bedrock_ok

        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://lacave:8088") as ac:
            r_login = await ac.post(
                "/api/auth/login",
                json={"username": "root", "password": "pw"},
                headers={"Origin": "http://lacave:8088"},
            )
            hdr = {"X-CSRF-Token": r_login.json()["csrf_token"], "Origin": "http://lacave:8088"}

            r_chat = await ac.post(
                "/api/chat/message",
                json={"message": "I love tight pacing"},
                headers=hdr,
            )
            assert r_chat.status_code == 200
            body = r_chat.json()
            assert "<script>" not in body["reply_html"]
            assert "<strong>tight pacing</strong>" in body["reply_html"]
            assert body["provider"] == "bedrock"
            assert body["model"] == "au.anthropic.claude-sonnet-4-6"
            assert body["receipts"][0]["outcome"] == "rule_saved"
            assert body["chat_remaining"] == 24

            # /health shows live provider states and leaks ZERO secrets
            r_health = await ac.get("/health")
            assert r_health.status_code == 200
            raw_health = r_health.text
            for secret in (
                "SECRET-GEMINI-TOKEN-XYZ",
                "AKIASECRETACCESSKEY99",
                "SUPER-SECRET-AWS-VALUE-999",
                TEST_SECRET,
            ):
                assert secret not in raw_health

            h_json = r_health.json()
            assert h_json["db_ok"] is True
            h_slots = {p["slot"]: p for p in h_json["llm_router"]["providers"]}
            assert h_slots["gemini_primary"]["status"] == "cooling_down"
            assert h_slots["gemini_fallback"]["status"] == "cooling_down"
            assert h_slots["bedrock_primary"]["status"] == "ready"
            assert h_slots["bedrock_primary"]["successes"] == 1

            # If ALL configured providers fail, chat returns 200 friendly text and refunds quota
            slots_by_name["bedrock_primary"].client.run_turn = fail_503
            slots_by_name["bedrock_fallback"].client.run_turn = fail_503
            r_all_down = await ac.post(
                "/api/chat/message",
                json={"message": "recommend a sci-fi movie"},
                headers=hdr,
            )
            assert r_all_down.status_code == 200
            assert r_all_down.json()["chat_remaining"] == 24
            assert "busy" in r_all_down.json()["reply_html"].lower() or "unavailable" in r_all_down.json()["reply_html"].lower()


async def test_bedrock_converse_retries_without_temperature_when_model_forbids_it():
    seen_inf_configs: list[dict[str, Any]] = []

    class KimiLikeRuntime:
        def converse(self, **kwargs):
            inf = dict(kwargs["inferenceConfig"])
            seen_inf_configs.append(inf)
            if "temperature" in inf:
                raise _client_error(
                    "ValidationException",
                    "This model doesn't support the temperature field. Remove temperature and try again.",
                )
            return {
                "stopReason": "end_turn",
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"reasoningContent": {"reasoningText": {"text": "thinking"}}},
                            {"text": "Xin chao! Thu xem Burning (2018)."},
                        ],
                    }
                },
            }

    client = BedrockConverseClient(
        region="ap-southeast-2",
        model_id="global.moonshotai.kimi-k3",
        max_tokens=1536,
        runtime_client=KimiLikeRuntime(),
    )

    async def noop_exec(name, args):
        return {}

    r1 = await client.run_turn("sys", [{"role": "user", "content": "hi"}], noop_exec)
    assert r1.text == "Xin chao! Thu xem Burning (2018)."
    assert len(seen_inf_configs) == 2
    assert "temperature" in seen_inf_configs[0]
    assert "temperature" not in seen_inf_configs[1]
    assert seen_inf_configs[1]["maxTokens"] == 1536

    # Subsequent calls remember temperature is unsupported and omit it on the first try
    r2 = await client.run_turn("sys", [{"role": "user", "content": "hi again"}], noop_exec)
    assert r2.text == "Xin chao! Thu xem Burning (2018)."
    assert len(seen_inf_configs) == 3
    assert "temperature" not in seen_inf_configs[2]

