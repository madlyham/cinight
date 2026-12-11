from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

import httpx
import respx

from cinight.clients.gemini import (
    FakeGeminiResult,
    GeminiClient,
    GeminiTemporaryError,
)
from cinight.clients.router import (
    LLMTemporaryError,
    OmniRouter,
    ProviderSlot,
)


def _mock_root_login():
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


async def test_gemini_client_sets_explicit_timeout_reuses_client_and_respects_max_attempts():
    created_clients: list[dict[str, Any]] = []
    generate_calls: list[str] = []

    class FakeGenaiClient:
        def __init__(self, *, api_key: str, http_options: Any = None):
            created_clients.append({"api_key": api_key, "http_options": http_options})
            self.models = self

        def generate_content(self, *, model: str, contents: Any, config: Any):
            generate_calls.append(model)
            if len(generate_calls) == 1:
                class FakePart:
                    text = "First reply"
                    function_call = None

                class FakeContent:
                    parts = [FakePart()]

                class FakeCand:
                    content = FakeContent()

                class FakeResp:
                    candidates = [FakeCand()]

                return FakeResp()

            from google.genai import errors as genai_errors

            raise genai_errors.APIError(
                503,
                {"error": {"code": 503, "message": "high demand"}},
                None,
            )

    gc = GeminiClient(
        api_key="test-key",
        model="gemini-4-hydrogen",
        fallback_model="",
        timeout_seconds=18.0,
        max_attempts=1,
        client_factory=FakeGenaiClient,
    )

    async def noop_exec(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {}

    r1 = await gc.run_turn("sys", [{"role": "user", "content": "hi"}], noop_exec)
    assert r1.text == "First reply"
    assert len(created_clients) == 1
    assert getattr(created_clients[0]["http_options"], "timeout", None) == 18000

    # Second call reuses the exact same underlying client and fails in 1 attempt (no redundant double-retry)
    try:
        await gc.run_turn("sys", [{"role": "user", "content": "hi 2"}], noop_exec)
        assert False, "Expected LLMTemporaryError"
    except LLMTemporaryError:
        pass

    assert len(created_clients) == 1
    assert generate_calls == ["gemini-4-hydrogen", "gemini-4-hydrogen"]


async def test_omnirouter_escalating_cooldown_and_slot_timeout_failover():
    now = [1000.0]

    class SlowProvider:
        is_configured = True

        async def run_turn(self, system_prompt, messages, tool_executor):
            await asyncio.sleep(0.5)
            return FakeGeminiResult(text="too late", provider="gemini", model="gemini-4-hydrogen")

    class FastProvider:
        is_configured = True

        async def run_turn(self, system_prompt, messages, tool_executor):
            return FakeGeminiResult(text="fast kimi reply", provider="bedrock", model="global.moonshotai.kimi-k3")

    router = OmniRouter(
        slots=[
            ProviderSlot(
                "gemini_primary",
                "gemini",
                "gemini-4-hydrogen",
                SlowProvider(),
                timeout_seconds=0.05,
            ),
            ProviderSlot(
                "bedrock_primary",
                "bedrock",
                "global.moonshotai.kimi-k3",
                FastProvider(),
                timeout_seconds=5.0,
            ),
        ],
        clock=lambda: now[0],
        temp_cooldown_seconds=60.0,
    )

    async def noop_exec(name, args):
        return {}

    t0 = time.monotonic()
    res = await router.run_turn("sys", [{"role": "user", "content": "hi"}], noop_exec)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.35
    assert res.text == "fast kimi reply"
    assert res.provider == "bedrock"
    snap = router.status_snapshot()
    assert snap["providers"][0]["status"] == "cooling_down"
    assert snap["providers"][0]["last_error"] == "timeout"

    # Escalating cooldown test: 60s -> 120s -> 240s -> 480s -> 600s cap, then reset on success
    mode = {"fail": True}

    class FlakyProvider:
        is_configured = True

        async def run_turn(self, system_prompt, messages, tool_executor):
            if mode["fail"]:
                raise LLMTemporaryError("503 overloaded")
            return FakeGeminiResult(text="recovered", provider="gemini", model="gemini-4-hydrogen")

    esc_router = OmniRouter(
        slots=[ProviderSlot("gemini_primary", "gemini", "gemini-4-hydrogen", FlakyProvider())],
        clock=lambda: now[0],
        temp_cooldown_seconds=60.0,
    )

    for expected_cooldown in (60, 120, 240, 480, 600):
        try:
            await esc_router.run_turn("sys", [{"role": "user", "content": "hi"}], noop_exec)
            assert False, "Expected failure"
        except LLMTemporaryError:
            pass
        rem = esc_router.status_snapshot()["providers"][0]["cooldown_remaining_s"]
        assert rem == expected_cooldown
        now[0] += expected_cooldown + 1.0

    # Recovery resets consecutive_failures back to 0 so next failure starts at 60s again
    mode["fail"] = False
    ok = await esc_router.run_turn("sys", [{"role": "user", "content": "ok"}], noop_exec)
    assert ok.text == "recovered"

    mode["fail"] = True
    try:
        await esc_router.run_turn("sys", [{"role": "user", "content": "fail again"}], noop_exec)
        assert False, "Expected failure"
    except LLMTemporaryError:
        pass
    assert esc_router.status_snapshot()["providers"][0]["cooldown_remaining_s"] == 60


@respx.mock
async def test_chat_persists_user_message_immediately_shows_in_flight_on_refresh_and_recovers_via_status_api(
    client, app
):
    _mock_root_login()
    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    assert r_l.status_code == 200
    hdr = {"X-CSRF-Token": r_l.json()["csrf_token"], "Origin": "http://lacave:8088"}

    me = (await client.get("/api/me")).json()
    user_id = me["id"]

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_kimi(system_prompt, messages, tool_executor):
        entered.set()
        await release.wait()
        return FakeGeminiResult(
            text="Try **Memories of Murder**!",
            receipts=[],
            provider="bedrock",
            model="global.moonshotai.kimi-k3",
        )

    app.state.gemini_client.run_turn = slow_kimi

    post_task = asyncio.create_task(
        client.post("/api/chat/message", json={"message": "Recommend a Korean thriller"}, headers=hdr)
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    for _ in range(40):
        if app.state.chat_service.is_in_flight(user_id):
            break
        await asyncio.sleep(0.02)
    assert app.state.chat_service.is_in_flight(user_id) is True

    # Page refresh while in flight MUST already show the submitted user message + in-flight bubble
    r_hub_mid = await client.get("/")
    assert r_hub_mid.status_code == 200
    assert '<div class="msg msg-user">Recommend a Korean thriller</div>' in r_hub_mid.text
    assert 'id="chat-in-flight-bubble"' in r_hub_mid.text
    assert "msg-thinking" in r_hub_mid.text

    r_status_mid = await client.get("/api/chat/status")
    assert r_status_mid.status_code == 200
    assert r_status_mid.json()["in_flight"] is True

    # Release LLM call -> POST finishes -> status & refresh show finished assistant reply cleanly
    release.set()
    r_post = await asyncio.wait_for(post_task, timeout=3.0)
    assert r_post.status_code == 200

    r_status_done = await client.get("/api/chat/status")
    assert r_status_done.status_code == 200
    done_data = r_status_done.json()
    assert done_data["in_flight"] is False
    latest = done_data["latest_message"]
    assert latest is not None
    assert latest["role"] == "assistant"
    assert "Memories of Murder" in latest["html"]
    assert latest["provider"] == "bedrock"
    assert latest["model"] == "global.moonshotai.kimi-k3"

    r_hub_done = await client.get("/")
    assert r_hub_done.status_code == 200
    assert 'id="chat-in-flight-bubble"' not in r_hub_done.text
    assert r_hub_done.text.count("Recommend a Korean thriller") == 1
    assert "Memories of Murder" in r_hub_done.text


@respx.mock
async def test_chat_persists_error_reply_and_excludes_system_errors_from_llm_history(client, app):
    _mock_root_login()
    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    hdr = {"X-CSRF-Token": r_l.json()["csrf_token"], "Origin": "http://lacave:8088"}

    async def fail_temp(system_prompt, messages, tool_executor):
        raise GeminiTemporaryError("busy")

    app.state.gemini_client.run_turn = fail_temp
    r1 = await client.post("/api/chat/message", json={"message": "First try"}, headers=hdr)
    assert r1.status_code == 200
    assert r1.json()["chat_remaining"] == 25

    hub_html = (await client.get("/")).text
    assert "First try" in hub_html
    assert "msg-error" in hub_html
    assert '<span id="chat-model-label">error</span>' not in hub_html

    seen_messages: list[list[dict[str, str]]] = []

    async def capture_ok(system_prompt, messages, tool_executor):
        seen_messages.append(messages)
        return FakeGeminiResult(text="All good!", provider="gemini", model="gemini-2.5-flash")

    app.state.gemini_client.run_turn = capture_ok
    r2 = await client.post("/api/chat/message", json={"message": "Second try"}, headers=hdr)
    assert r2.status_code == 200
    assert len(seen_messages) == 1
    contents_passed = [m["content"] for m in seen_messages[0]]
    assert "First try" in contents_passed
    assert "Second try" in contents_passed
    assert not any("temporarily busy" in c.lower() for c in contents_passed)


async def test_frontend_assets_include_fetch_timeout_and_in_flight_status_recovery(client):
    app_js = (await client.get("/static/app.js")).text
    ui_js = (await client.get("/static/ui.js")).text
    app_css = (await client.get("/static/app.css")).text

    assert "AbortController" in app_js
    assert "/api/chat/status" in ui_js
    assert "chat-in-flight-bubble" in ui_js
    assert ".msg-error" in app_css
