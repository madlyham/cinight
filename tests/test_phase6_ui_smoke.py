from __future__ import annotations

import httpx
import respx


@respx.mock
async def test_all_html_pages_render_cleanly_with_csp_and_no_inline_js(client):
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
    respx.get("http://radarr.test:7878/api/v3/rootfolder").mock(
        return_value=httpx.Response(200, json=[{"path": "/data/movies", "freeSpace": 680 * 1024**3}])
    )

    r_l = await client.post(
        "/api/auth/login",
        json={"username": "root", "password": "pw"},
        headers={"Origin": "http://lacave:8088"},
    )
    assert r_l.status_code == 200

    for route in ["/", "/vault", "/taste", "/discover", "/radar", "/requests"]:
        resp = await client.get(route)
        assert resp.status_code == 200, f"{route} failed with {resp.status_code}"
        html = resp.text
        assert "onclick=" not in html.lower()
        assert "onerror=" not in html.lower()
        csp = resp.headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        if route == "/":
            assert "hub-layout" in html
            assert "hub-sidebar" in html


async def test_chat_queue_and_thinking_dots_assets(client):
    css = await client.get("/static/app.css")
    js = await client.get("/static/ui.js")
    assert css.status_code == 200
    assert js.status_code == 200
    assert "typing-dots" in css.text
    assert "cinightDotBounce" in css.text
    assert "chatQueue" in js.text
    assert "msg-thinking" in js.text
    assert "typing-dots" in js.text
