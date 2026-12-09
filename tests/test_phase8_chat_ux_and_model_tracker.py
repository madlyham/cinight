from __future__ import annotations

import re

import httpx
import respx

from cinight.clients.gemini import FakeGeminiResult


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


@respx.mock
async def test_chat_hub_modern_composer_no_placeholder_and_model_tracker(client):
    _mock_root_login()
    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    assert r_l.status_code == 200

    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # No grey outer card box around chat section; borderless modern hub-main
    assert not re.search(r'<section[^>]*class="[^"]*\bcard\b[^"]*\bhub-main\b', html)
    assert not re.search(r'<section[^>]*class="[^"]*\bhub-main\b[^"]*\bcard\b', html)
    assert 'class="hub-main"' in html

    # Modern composer with multiline textarea and ZERO placeholder words
    m_ta = re.search(r'<textarea[^>]*id="chat-input"[^>]*>', html)
    assert m_ta is not None, "Expected #chat-input to be a <textarea>"
    assert "placeholder=" not in m_ta.group(0).lower()
    assert 'class="chat-composer"' in html
    assert "thin-scroll" in html

    # Live model tracker visible in header showing configured active model
    assert 'id="chat-model-badge"' in html
    assert "gemini-2.5-flash" in html

    # Cache-busted static assets so browsers pick up UI updates immediately
    assert "/static/app.css?v=" in html
    assert "/static/ui.js?v=" in html


async def test_chat_css_and_js_have_hover_scrollbar_5_line_autogrow_and_model_update(client):
    css = (await client.get("/static/app.css")).text
    js = (await client.get("/static/ui.js")).text

    # Themed transparent hover-only scrollbars
    assert ".thin-scroll" in css
    assert "::-webkit-scrollbar-track" in css
    assert "background: transparent" in css
    assert ":hover::-webkit-scrollbar-thumb" in css
    assert "scrollbar-color: transparent transparent" in css

    # Modern borderless chat window & unified composer
    assert ".chat-composer" in css
    assert ".chat-textarea" in css
    assert "resize: none" in css

    # Auto-grow up to 5 lines, then internal scroll + Enter/Shift+Enter + live model badge update
    assert "autoResizeChatInput" in js
    assert "* 5" in js
    assert "overflowY" in js
    assert "isComposing" in js
    assert "chat-model-badge" in js


@respx.mock
async def test_chat_persists_provider_and_model_in_history_and_renders_after_reload(client, app):
    _mock_root_login()
    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    hdr = {"X-CSRF-Token": r_l.json()["csrf_token"], "Origin": "http://lacave:8088"}

    async def fake_kimi(system_prompt, messages, tool_executor):
        return FakeGeminiResult(
            text="Try **Burning (2018)** tonight!",
            receipts=[],
            provider="bedrock",
            model="global.moonshotai.kimi-k3",
        )

    app.state.gemini_client.run_turn = fake_kimi

    r_post = await client.post(
        "/api/chat/message",
        json={"message": "Pitch me a thriller"},
        headers=hdr,
    )
    assert r_post.status_code == 200
    post_body = r_post.json()
    assert post_body["provider"] == "bedrock"
    assert post_body["model"] == "global.moonshotai.kimi-k3"

    # History API persists provider & model
    r_hist = await client.get("/api/chat/history")
    assert r_hist.status_code == 200
    assistant_msgs = [m for m in r_hist.json()["messages"] if m["role"] == "assistant"]
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0]["provider"] == "bedrock"
    assert assistant_msgs[0]["model"] == "global.moonshotai.kimi-k3"

    # Page reload keeps model tracker & per-message badge visible
    r_hub = await client.get("/")
    assert r_hub.status_code == 200
    assert "global.moonshotai.kimi-k3" in r_hub.text
    assert "msg-model-meta" in r_hub.text


@respx.mock
async def test_user_bubble_no_extra_whitespace_sharp_composer_and_scroll_past_5_lines(client, app):
    _mock_root_login()
    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    hdr = {"X-CSRF-Token": r_l.json()["csrf_token"], "Origin": "http://lacave:8088"}

    async def fake_reply(system_prompt, messages, tool_executor):
        return FakeGeminiResult(text="Noted.", receipts=[], provider="gemini", model="gemini-4-hydrogen")

    app.state.gemini_client.run_turn = fake_reply
    r_post = await client.post("/api/chat/message", json={"message": "Hello Cinight"}, headers=hdr)
    assert r_post.status_code == 200

    # Reloaded user bubble must have ZERO leading/trailing Jinja whitespace inside div
    html = (await client.get("/")).text
    assert '<div class="msg msg-user">Hello Cinight</div>' in html

    # Sharp corners (border-radius: 0) on textarea and Send button, beside each other (not rounded capsule)
    css = (await client.get("/static/app.css")).text
    assert "border-radius: 0;" in css
    m_comp = re.search(r"\.chat-composer\s*\{([^}]*)\}", css)
    assert m_comp is not None
    assert "background: transparent" in m_comp.group(1)
    assert "border: none" in m_comp.group(1)

    m_ta = re.search(r"\.chat-textarea\s*\{([^}]*)\}", css)
    assert m_ta is not None
    assert "border-radius: 0" in m_ta.group(1)

    m_btn = re.search(r"\.chat-send-btn\s*\{([^}]*)\}", css)
    assert m_btn is not None
    assert "border-radius: 0" in m_btn.group(1)

    # Auto-resize preserves/tracks scrollTop when content exceeds 5 lines so typing never gets stuck/hidden
    js = (await client.get("/static/ui.js")).text
    assert "scrollTop" in js
    assert "prevScrollTop" in js

