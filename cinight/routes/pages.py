from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from cinight.auth import CurrentUser, resolve_session_user


router = APIRouter()


async def _page_auth_or_redirect(request: Request) -> CurrentUser | Response:
    user = await resolve_session_user(request)
    if user:
        return user
    if request.headers.get("hx-request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": "/login"})
    nxt = quote(str(request.url.path), safe="/")
    return RedirectResponse(url=f"/login?next={nxt}", status_code=302)


@router.get("/login", response_class=HTMLResponse)
async def page_login(request: Request, next: str = "/") -> Response:
    user = await resolve_session_user(request)
    if user:
        return RedirectResponse(url="/", status_code=302)
    return request.app.state.templates.TemplateResponse(
        request, "login.html", {"next_url": next if next.startswith("/") else "/"}
    )


@router.get("/", response_class=HTMLResponse)
async def page_hub(request: Request) -> Response:
    auth = await _page_auth_or_redirect(request)
    if isinstance(auth, Response):
        return auth
    user = auth
    prompts = await request.app.state.rating_service.get_pending_prompts(user.id, limit=3)
    messages = await request.app.state.chat_service.get_history(user.id, limit=30)
    remaining = await request.app.state.chat_service.get_remaining_quota(user.id)
    radar = await request.app.state.radar_service.get_user_radar(user.id)

    async with request.app.state.db.connect() as conn:
        whats_new = [
            dict(r)
            for r in await (
                await conn.execute(
                    """
                    SELECT id, media_type, tmdb_id, title, release_year, poster_path, jellyfin_added_at
                    FROM media_items
                    WHERE in_jellyfin_library = 1
                    ORDER BY COALESCE(jellyfin_added_at, metadata_updated_at) DESC
                    LIMIT 8
                    """
                )
            ).fetchall()
        ]

    llm_router = getattr(request.app.state, "llm_router", None)
    router_snap = llm_router.status_snapshot() if llm_router else {"providers": []}
    configured_slots = [p for p in router_snap.get("providers", []) if p.get("status") != "unconfigured"]
    ready_slots = [p for p in configured_slots if p.get("status") == "ready"]

    active_provider = ""
    active_model = ""
    for msg in reversed(messages):
        if msg["role"] == "assistant" and msg.get("model"):
            active_provider = msg.get("provider") or ""
            active_model = msg["model"]
            break
    if not active_model:
        pick = ready_slots[0] if ready_slots else (configured_slots[0] if configured_slots else None)
        if pick:
            active_provider = pick.get("provider") or ""
            active_model = pick.get("model") or ""

    chain_models = [p["model"] for p in configured_slots if p.get("model")]
    router_chain_title = (
        "Failover chain: " + " -> ".join(chain_models)
        if chain_models
        else "No AI provider configured"
    )

    return request.app.state.templates.TemplateResponse(
        request,
        "hub.html",
        {
            "user": user,
            "active_nav": "hub",
            "prompts": prompts,
            "messages": messages,
            "chat_remaining": remaining,
            "active_provider": active_provider,
            "active_model": active_model,
            "router_chain_title": router_chain_title,
            "whats_new": whats_new,
            "mid_watch": radar["mid_watch"][:4],
            "ready_to_binge": radar["ready_to_binge"][:4],
        },
    )


@router.get("/vault", response_class=HTMLResponse)
async def page_vault(request: Request, q: str | None = None, media_type: str | None = None) -> Response:
    auth = await _page_auth_or_redirect(request)
    if isinstance(auth, Response):
        return auth
    user = auth
    items = await request.app.state.rating_service.list_vault(user.id, q=q, media_type=media_type, limit=80)
    return request.app.state.templates.TemplateResponse(
        request,
        "vault.html",
        {"user": user, "active_nav": "vault", "items": items, "q": q or "", "media_type": media_type or ""},
    )


@router.get("/taste", response_class=HTMLResponse)
async def page_taste(request: Request) -> Response:
    auth = await _page_auth_or_redirect(request)
    if isinstance(auth, Response):
        return auth
    user = auth
    summary = await request.app.state.taste_service.get_taste_summary(user.id)
    return request.app.state.templates.TemplateResponse(
        request,
        "taste.html",
        {
            "user": user,
            "active_nav": "taste",
            "summary": summary,
            "chart_json": json.dumps({"genres": summary["genres"], "histogram": summary["histogram"]}),
        },
    )


@router.get("/discover", response_class=HTMLResponse)
async def page_discover(request: Request, media_type: str = "movie") -> Response:
    auth = await _page_auth_or_redirect(request)
    if isinstance(auth, Response):
        return auth
    user = auth
    mtype = media_type if media_type in ("movie", "series") else "movie"
    return request.app.state.templates.TemplateResponse(
        request,
        "discover.html",
        {"user": user, "active_nav": "discover", "media_type": mtype},
    )


@router.get("/radar", response_class=HTMLResponse)
async def page_radar(request: Request) -> Response:
    auth = await _page_auth_or_redirect(request)
    if isinstance(auth, Response):
        return auth
    user = auth
    radar = await request.app.state.radar_service.get_user_radar(user.id)
    return request.app.state.templates.TemplateResponse(
        request, "radar.html", {"user": user, "active_nav": "radar", "radar": radar}
    )


@router.get("/requests", response_class=HTMLResponse)
async def page_requests(request: Request) -> Response:
    auth = await _page_auth_or_redirect(request)
    if isinstance(auth, Response):
        return auth
    user = auth
    user_reqs = await request.app.state.request_service.list_requests_for_user(user.id)
    admin_data = await request.app.state.request_service.list_all_for_admin() if user.is_admin else None
    return request.app.state.templates.TemplateResponse(
        request,
        "requests.html",
        {"user": user, "active_nav": "requests", "user_reqs": user_reqs, "admin_data": admin_data},
    )
