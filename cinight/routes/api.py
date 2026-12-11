from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from cinight.auth import (
    CurrentUser,
    SESSION_COOKIE_NAME,
    create_session,
    delete_session,
    require_admin_csrf,
    require_admin_user,
    require_api_user,
    require_csrf,
    set_session_cookie,
    verify_same_origin,
)
from cinight.clients.jellyfin import JellyfinAuthError, JellyfinUnreachableError
from cinight.config import utc_now_iso
from cinight.services.chat import describe_active_model


router = APIRouter()


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=0, max_length=256)


class ManualWatchBody(BaseModel):
    media_type: str
    tmdb_id: int
    season_number: int = 0
    status: str = "completed"


class RatingBody(BaseModel):
    media_type: str
    tmdb_id: int
    season_number: int = 0
    score: int = Field(ge=1, le=10)
    status: str = "completed"
    liked_traits: list[str] = Field(default_factory=list)
    drop_reasons: list[str] = Field(default_factory=list)
    notes: str | None = None


class DismissPromptBody(BaseModel):
    media_item_id: int
    season_number: int = 0


class TasteRuleBody(BaseModel):
    rule_type: str
    label: str = Field(min_length=1, max_length=60)
    ddd_topic_id: int | None = None
    weight: int = Field(ge=-10, le=10)


class RequestBody(BaseModel):
    media_type: str
    tmdb_id: int
    season_number: int = 0
    pacing_vibe: str | None = None
    why_youll_bite: str | None = None
    user_note: str | None = None


class KillPitchBody(BaseModel):
    reason: str = Field(min_length=1, max_length=140)
    add_anti_trope: bool = True


class RejectBody(BaseModel):
    admin_note: str | None = None


class ChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@router.get("/health")
async def health(request: Request, response: Response) -> dict[str, Any]:
    db_ok = await request.app.state.db.ping()
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    llm_router = getattr(request.app.state, "llm_router", None)
    return {
        "status": "ok" if db_ok else "degraded",
        "db_ok": db_ok,
        "last_jellyfin_sync_at": request.app.state.sync_service.last_jellyfin_sync_at,
        "last_radar_sync_at": request.app.state.radar_service.last_sync_at,
        "llm_router": llm_router.status_snapshot() if llm_router else None,
    }


@router.post("/api/auth/login")
async def api_login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    verify_same_origin(request)
    limiter = request.app.state.login_limiter
    ip = request.client.host if request.client else "unknown"
    rate_key = f"{ip}:{body.username.strip().lower()}"
    if not limiter.check_allowed(rate_key):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many failed login attempts. Try again later.")

    try:
        jf_user = await request.app.state.jellyfin_client.authenticate_user(body.username.strip(), body.password)
    except JellyfinAuthError as exc:
        limiter.record_failure(rate_key)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except JellyfinUnreachableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Jellyfin server unreachable") from exc

    limiter.clear(rate_key)
    now = utc_now_iso()
    db = request.app.state.db
    async with db.connect() as conn:
        await conn.execute(
            """
            INSERT INTO users(jellyfin_user_id, username, is_admin, is_disabled, created_at, last_login_at)
            VALUES (?, ?, ?, 0, ?, ?)
            ON CONFLICT(jellyfin_user_id) DO UPDATE SET
                username = excluded.username,
                is_admin = excluded.is_admin,
                is_disabled = 0,
                last_login_at = excluded.last_login_at
            """,
            (jf_user["jellyfin_user_id"], jf_user["username"], 1 if jf_user["is_admin"] else 0, now, now),
        )
        urow = await (
            await conn.execute("SELECT id, username, is_admin FROM users WHERE jellyfin_user_id = ?", (jf_user["jellyfin_user_id"],))
        ).fetchone()
        await conn.commit()

    session_id, csrf_token = await create_session(db, int(urow["id"]))
    set_session_cookie(response, session_id, request.app.state.settings)
    return {
        "user": {"id": int(urow["id"]), "username": urow["username"], "is_admin": bool(urow["is_admin"])},
        "csrf_token": csrf_token,
    }


@router.post("/api/auth/logout", status_code=204)
async def api_logout(request: Request, response: Response, user: CurrentUser = Depends(require_csrf)) -> Response:
    await delete_session(request.app.state.db, user.session_id)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/api/me")
async def api_me(request: Request, user: CurrentUser = Depends(require_api_user)) -> dict[str, Any]:
    remaining = await request.app.state.chat_service.get_remaining_quota(user.id)
    return {
        "id": user.id,
        "username": user.username,
        "is_admin": user.is_admin,
        "daily_chat_remaining": remaining,
    }


@router.get("/api/media/search")
async def api_media_search(
    request: Request,
    q: str = Query(min_length=1, max_length=120),
    media_type: str = Query(default="movie"),
    year: int | None = None,
    _user: CurrentUser = Depends(require_api_user),
) -> dict[str, Any]:
    if media_type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'series'")
    results = await request.app.state.tmdb_client.search(q.strip(), media_type, year=year)
    return {"results": results}


@router.get("/api/vault")
async def api_vault(
    request: Request,
    q: str | None = None,
    media_type: str | None = None,
    in_library: int | None = None,
    limit: int = 50,
    offset: int = 0,
    user: CurrentUser = Depends(require_api_user),
) -> dict[str, Any]:
    items = await request.app.state.rating_service.list_vault(
        user.id, q=q, media_type=media_type, in_library=in_library, limit=limit, offset=offset
    )
    return {"items": items}


@router.post("/api/vault/manual", status_code=201)
async def api_vault_manual(
    body: ManualWatchBody,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return await request.app.state.rating_service.add_manual_watch(
            user.id, body.media_type, body.tmdb_id, body.season_number, body.status
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/ratings")
async def api_save_rating(
    body: RatingBody,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return await request.app.state.rating_service.save_rating(
            user_id=user.id,
            media_type=body.media_type,
            tmdb_id=body.tmdb_id,
            season_number=body.season_number,
            score=body.score,
            status=body.status,
            liked_traits=body.liked_traits,
            drop_reasons=body.drop_reasons,
            notes=body.notes,
            source="ui",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/ratings/{rating_id}", status_code=204)
async def api_delete_rating(
    rating_id: int,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> Response:
    deleted = await request.app.state.rating_service.delete_rating(user.id, rating_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Rating not found")
    return Response(status_code=204)


@router.post("/api/prompts/dismiss", status_code=204)
async def api_dismiss_prompt(
    body: DismissPromptBody,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> Response:
    await request.app.state.rating_service.dismiss_prompt(user.id, body.media_item_id, body.season_number)
    return Response(status_code=204)


@router.get("/api/taste/summary")
async def api_taste_summary(request: Request, user: CurrentUser = Depends(require_api_user)) -> dict[str, Any]:
    return await request.app.state.taste_service.get_taste_summary(user.id)


@router.post("/api/taste/rules")
async def api_upsert_taste_rule(
    body: TasteRuleBody,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return await request.app.state.taste_service.upsert_rule(
            user_id=user.id,
            rule_type=body.rule_type,
            label=body.label,
            ddd_topic_id=body.ddd_topic_id,
            weight=body.weight,
            source="manual",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/taste/rules/{rule_id}", status_code=204)
async def api_delete_taste_rule(
    rule_id: int,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> Response:
    ok = await request.app.state.taste_service.delete_rule(user.id, rule_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Rule not found")
    return Response(status_code=204)


@router.get("/api/discover")
async def api_discover(
    request: Request,
    media_type: str = "movie",
    user: CurrentUser = Depends(require_api_user),
) -> dict[str, Any]:
    if media_type not in ("movie", "series"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'series'")
    pitches = await request.app.state.firewall_service.discover_pitches(user.id, media_type=media_type)
    return {"pitches": pitches}


@router.get("/api/radar")
async def api_radar(request: Request, user: CurrentUser = Depends(require_api_user)) -> dict[str, Any]:
    return await request.app.state.radar_service.get_user_radar(user.id)


@router.post("/api/chat/message")
async def api_chat_message(
    body: ChatBody,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        return await request.app.state.chat_service.send_message(user, body.message)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/chat/history")
async def api_chat_history(
    request: Request,
    limit: int = 40,
    user: CurrentUser = Depends(require_api_user),
) -> dict[str, Any]:
    return {"messages": await request.app.state.chat_service.get_history(user.id, limit=limit)}


@router.get("/api/chat/status")
async def api_chat_status(
    request: Request,
    user: CurrentUser = Depends(require_api_user),
) -> dict[str, Any]:
    chat_svc = request.app.state.chat_service
    in_flight = chat_svc.get_in_flight_info(user.id)
    remaining = await chat_svc.get_remaining_quota(user.id)
    hist = await chat_svc.get_history(user.id, limit=1)
    latest = hist[-1] if hist else None
    llm_router = getattr(request.app.state, "llm_router", None)
    active_provider, active_model, _ = describe_active_model(llm_router, hist)
    return {
        "in_flight": in_flight is not None,
        "started_at": in_flight["started_at"] if in_flight else None,
        "chat_remaining": remaining,
        "latest_message": latest,
        "active_provider": active_provider,
        "active_model": active_model,
    }


@router.post("/api/chat/clear", status_code=204)
async def api_chat_clear(request: Request, user: CurrentUser = Depends(require_csrf)) -> Response:
    await request.app.state.chat_service.clear_history(user.id)
    return Response(status_code=204)


@router.get("/api/requests")
async def api_requests_list(request: Request, user: CurrentUser = Depends(require_api_user)) -> dict[str, Any]:
    return await request.app.state.request_service.list_requests_for_user(user.id)


@router.post("/api/requests", status_code=201)
async def api_requests_create(
    body: RequestBody,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        result = await request.app.state.request_service.create_request(
            user_id=user.id,
            is_admin=user.is_admin,
            media_type=body.media_type,
            tmdb_id=body.tmdb_id,
            season_number=body.season_number,
            origin="ui",
            pacing_vibe=body.pacing_vibe,
            why_youll_bite=body.why_youll_bite,
            user_note=body.user_note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if result.get("outcome") in ("already_in_library", "duplicate_request", "quota_exceeded", "unreleased"):
        raise HTTPException(status_code=409, detail=result.get("message") or result["outcome"])
    return result


@router.post("/api/pitches/{pitch_id}/kill")
async def api_kill_pitch(
    pitch_id: int,
    body: KillPitchBody,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> dict[str, Any]:
    try:
        res = await request.app.state.firewall_service.kill_pitch(
            user.id, pitch_id, body.reason, add_anti_trope=body.add_anti_trope
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res:
        raise HTTPException(status_code=404, detail="Pitch not found")
    return res


@router.post("/api/requests/{request_id}/cancel")
async def api_cancel_request(
    request_id: int,
    request: Request,
    user: CurrentUser = Depends(require_csrf),
) -> dict[str, Any]:
    ok = await request.app.state.request_service.cancel_request(user.id, request_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Request not found or cannot be cancelled")
    return {"id": request_id, "status": "cancelled"}


@router.get("/api/admin/requests")
async def api_admin_requests(
    request: Request,
    _admin: CurrentUser = Depends(require_admin_user),
) -> dict[str, Any]:
    return await request.app.state.request_service.list_all_for_admin()


@router.post("/api/admin/requests/{request_id}/approve", status_code=202)
async def api_admin_approve(
    request_id: int,
    request: Request,
    admin: CurrentUser = Depends(require_admin_csrf),
) -> dict[str, Any]:
    ok = await request.app.state.request_service.approve_request(admin.id, request_id)
    if not ok:
        raise HTTPException(status_code=409, detail="Request is not pending approval or already claimed")
    return {"id": request_id, "status": "approved_searching"}


@router.post("/api/admin/requests/{request_id}/reject")
async def api_admin_reject(
    request_id: int,
    body: RejectBody,
    request: Request,
    admin: CurrentUser = Depends(require_admin_csrf),
) -> dict[str, Any]:
    ok = await request.app.state.request_service.reject_request(admin.id, request_id, body.admin_note)
    if not ok:
        raise HTTPException(status_code=404, detail="Request not found or cannot be rejected")
    return {"id": request_id, "status": "rejected"}


@router.post("/api/admin/requests/{request_id}/retry", status_code=202)
async def api_admin_retry(
    request_id: int,
    request: Request,
    admin: CurrentUser = Depends(require_admin_csrf),
) -> dict[str, Any]:
    ok = await request.app.state.request_service.retry_request(admin.id, request_id)
    if not ok:
        raise HTTPException(status_code=409, detail="Request is not in failed state")
    return {"id": request_id, "status": "approved_searching"}


@router.post("/api/admin/sync-now", status_code=202)
async def api_admin_sync_now(
    request: Request,
    include_radar: bool = False,
    _admin: CurrentUser = Depends(require_admin_csrf),
) -> dict[str, Any]:
    async def _run() -> None:
        try:
            await request.app.state.sync_service.sync_jellyfin_once()
            if include_radar:
                await request.app.state.radar_service.refresh_ongoing_series()
        except Exception:
            pass

    asyncio.create_task(_run())
    return {"status": "sync_started", "include_radar": include_radar}
