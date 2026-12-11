from __future__ import annotations

import asyncio
from collections import defaultdict
import json
import logging
import time
from typing import Any

from cinight.auth import CurrentUser
from cinight.clients.dtdd import STARTER_DDD_PRESETS
from cinight.clients.gemini import (
    GeminiClient,
    GeminiRateLimitError,
    GeminiTemporaryError,
    sanitize_markdown_to_html,
)
from cinight.clients.tmdb import TMDBClient
from cinight.config import Settings, utc_now_iso
from cinight.db import Database
from cinight.services.ratings import RatingService
from cinight.services.requests import RequestService
from cinight.services.taste import TasteService


logger = logging.getLogger("cinight.chat")

SENTIMENT_DEFAULT_SCORES = {
    "liked": 8,
    "neutral": 6,
    "disliked": 3,
    "dropped": 2,
}


def describe_active_model(llm_router: Any, messages: list[dict[str, Any]]) -> tuple[str, str, str]:
    """Return (active_provider, active_model, router_chain_title), ignoring system error banners."""
    router_snap = llm_router.status_snapshot() if llm_router else {"providers": []}
    configured_slots = [p for p in router_snap.get("providers", []) if p.get("status") != "unconfigured"]
    ready_slots = [p for p in configured_slots if p.get("status") == "ready"]

    active_provider = ""
    active_model = ""
    for msg in reversed(messages):
        if msg["role"] == "assistant" and msg.get("model"):
            if msg.get("provider") == "system" or msg.get("model") == "error":
                continue
            active_provider = msg.get("provider") or ""
            active_model = msg["model"]
            break
    if not active_model:
        pick = ready_slots[0] if ready_slots else (configured_slots[0] if configured_slots else None)
        if pick:
            active_provider = pick.get("provider") or ""
            active_model = pick.get("model") or ""

    chain_models = [p["model"] for p in configured_slots if p.get("model")]
    chain_title = (
        "Failover chain: " + " -> ".join(chain_models)
        if chain_models
        else "No AI provider configured"
    )
    return active_provider, active_model, chain_title


class ChatService:
    def __init__(
        self,
        db: Database,
        gemini: GeminiClient,
        tmdb: TMDBClient,
        ratings: RatingService,
        taste: TasteService,
        requests: RequestService,
        settings: Settings,
    ) -> None:
        self.db = db
        self.gemini = gemini
        self.tmdb = tmdb
        self.ratings = ratings
        self.taste = taste
        self.requests = requests
        self.settings = settings
        self._user_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._in_flight: dict[int, dict[str, Any]] = {}

    def is_in_flight(self, user_id: int) -> bool:
        return user_id in self._in_flight

    def get_in_flight_info(self, user_id: int) -> dict[str, Any] | None:
        info = self._in_flight.get(user_id)
        return dict(info) if info is not None else None

    async def get_remaining_quota(self, user_id: int) -> int:
        today = self.settings.local_today_str()
        async with self.db.connect() as conn:
            row = await (
                await conn.execute("SELECT daily_chat_count, daily_chat_date FROM users WHERE id = ?", (user_id,))
            ).fetchone()
        if not row:
            return 0
        used = int(row["daily_chat_count"] or 0) if row["daily_chat_date"] == today else 0
        return max(0, self.settings.daily_chat_limit - used)

    async def _check_and_increment_quota(self, user_id: int) -> tuple[bool, int]:
        today = self.settings.local_today_str()
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            global_used = (
                await (
                    await conn.execute(
                        "SELECT COALESCE(SUM(daily_chat_count), 0) FROM users WHERE daily_chat_date = ?",
                        (today,),
                    )
                ).fetchone()
            )[0]
            if global_used >= self.settings.global_daily_chat_limit:
                await conn.execute("ROLLBACK")
                return False, 0

            row = await (
                await conn.execute("SELECT daily_chat_count, daily_chat_date FROM users WHERE id = ?", (user_id,))
            ).fetchone()
            used = int(row["daily_chat_count"] or 0) if (row and row["daily_chat_date"] == today) else 0
            if used >= self.settings.daily_chat_limit:
                await conn.execute("ROLLBACK")
                return False, 0

            new_used = used + 1
            await conn.execute(
                "UPDATE users SET daily_chat_count = ?, daily_chat_date = ? WHERE id = ?",
                (new_used, today, user_id),
            )
            await conn.commit()
            return True, max(0, self.settings.daily_chat_limit - new_used)

    async def _refund_quota(self, user_id: int) -> int:
        today = self.settings.local_today_str()
        async with self.db.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            await conn.execute(
                """
                UPDATE users
                SET daily_chat_count = MAX(0, daily_chat_count - 1)
                WHERE id = ? AND daily_chat_date = ?
                """,
                (user_id, today),
            )
            row = await (
                await conn.execute("SELECT daily_chat_count FROM users WHERE id = ?", (user_id,))
            ).fetchone()
            await conn.commit()
        used = int(row["daily_chat_count"] or 0) if row else 0
        return max(0, self.settings.daily_chat_limit - used)

    async def _build_system_prompt(self, user: CurrentUser) -> str:
        rules = await self.taste.list_rules(user.id)
        greens = [f"{r['label']} (+{r['weight']})" for r in rules if int(r["weight"]) > 0][:12]
        antis = [f"{r['label']} ({r['weight']})" for r in rules if int(r["weight"]) < 0][:12]

        async with self.db.connect() as conn:
            top_rated = await (
                await conn.execute(
                    """
                    SELECT m.title, m.release_year, m.media_type, r.season_number, r.score,
                           r.liked_traits_json, r.notes
                    FROM ratings r JOIN media_items m ON m.id = r.media_item_id
                    WHERE r.user_id = ?
                    ORDER BY r.score DESC, r.updated_at DESC LIMIT 8
                    """,
                    (user.id,),
                )
            ).fetchall()
            bottom_rated = await (
                await conn.execute(
                    """
                    SELECT m.title, m.release_year, m.media_type, r.season_number, r.score,
                           r.status, r.drop_reasons_json, r.notes
                    FROM ratings r JOIN media_items m ON m.id = r.media_item_id
                    WHERE r.user_id = ? AND (r.score <= 5 OR r.status = 'dropped')
                    ORDER BY r.score ASC, r.updated_at DESC LIMIT 5
                    """,
                    (user.id,),
                )
            ).fetchall()
            lib_rows = await (
                await conn.execute(
                    """
                    SELECT title, release_year, media_type FROM media_items
                    WHERE in_jellyfin_library = 1
                    ORDER BY COALESCE(jellyfin_added_at, metadata_updated_at) DESC
                    LIMIT 60
                    """
                )
            ).fetchall()
            killed_rows = await (
                await conn.execute(
                    """
                    SELECT m.title, p.kill_reason FROM pitch_requests p
                    JOIN media_items m ON m.id = p.media_item_id
                    WHERE p.user_id = ? AND p.status = 'killed'
                    ORDER BY p.updated_at DESC LIMIT 10
                    """,
                    (user.id,),
                )
            ).fetchall()

        prompts = await self.ratings.get_pending_prompts(user.id, limit=3)

        def fmt_item(r) -> str:
            s_tag = f" S{r['season_number']}" if r["media_type"] == "series" else f" ({r['release_year']})"
            return f"{r['title']}{s_tag}: {r['score']}/10"

        lib_str = ", ".join(f"{r['title']} ({r['release_year'] or '?'})" for r in lib_rows)[:1800]
        top_str = "; ".join(fmt_item(r) + (f" [{r['notes'][:60]}]" if r["notes"] else "") for r in top_rated) or "None yet"
        bot_str = "; ".join(
            fmt_item(r) + f" drops={json.loads(r['drop_reasons_json'] or '[]')}" for r in bottom_rated
        ) or "None yet"
        prompt_str = ", ".join(
            f"{p['title']}" + (f" S{p['season_number']}" if p["media_type"] == "series" else "") for p in prompts
        ) or "None"
        killed_str = ", ".join(f"{r['title']} ({r['kill_reason']})" for r in killed_rows) or "None"

        return (
            f"You are Cinight, a sharp, warm, spoiler-free Movie Night Partner chatting with {user.username}.\n"
            "Rules:\n"
            "- Grade EVERY movie or TV recommendation explicitly against the user's Taste Rubric below.\n"
            "- Never recommend anything in the Killed Pitches list or violating hard Anti-Profile dealbreakers.\n"
            "- For TV shows, NEVER suggest grabbing an airing season; explain that Cinight waits until the season finishes airing.\n"
            "- You have ONLY 4 safe user-scoped commands:\n"
            "  1. `log_watched` — log movies or TV season(s) the user watched outside Jellyfin, with sentiment (liked/disliked/neutral/dropped), optional 1-10 score, optional season_end range, liked_traits, and drop_reasons.\n"
            "  2. `save_rating` — save/update an explicit 1-10 rating + liked_traits + drop_reasons + notes.\n"
            "  3. `update_taste_rule` — save a general green flag, anti-trope, or Trope Firewall DTDD trigger when the user states preferences/dealbreakers.\n"
            "  4. `create_download_request` — queue a Pitch Card / download request (always requires Admin 1-click approval).\n"
            "- You CANNOT run shell commands, delete files, edit other users' data, or download directly.\n"
            "- When the user says they watched something outside Jellyfin (even without a number), call `log_watched` immediately and capture liked_traits / drop_reasons.\n"
            "- When pitching a new title to request, include a concise `pacing_vibe` and `why_youll_bite` citing their rubric.\n"
            f"\nUser Green Flags (+): {', '.join(greens) or 'Not set yet'}\n"
            f"User Anti-Profile Dealbreakers (-): {', '.join(antis) or 'Not set yet'}\n"
            f"Top Rated: {top_str}\n"
            f"Low Rated / Dropped: {bot_str}\n"
            f"Recently Finished & Unrated (ask what they thought if natural): {prompt_str}\n"
            f"Killed Pitches (do not re-pitch): {killed_str}\n"
            f"Currently In Jellyfin Library: {lib_str or 'Empty'}\n"
        )

    async def _resolve_tmdb_candidate(
        self, title: str, media_type: str, year: int | None, tmdb_id: int | None
    ) -> tuple[int | None, list[dict[str, Any]]]:
        if tmdb_id:
            return int(tmdb_id), []
        results = await self.tmdb.search(title, media_type, year=year)
        if not results:
            return None, []
        if len(results) == 1:
            return int(results[0]["tmdb_id"]), []
        exact = [
            r
            for r in results
            if r["title"].strip().lower() == title.strip().lower()
            and (year is None or r["release_year"] == year)
        ]
        if len(exact) == 1:
            return int(exact[0]["tmdb_id"]), []
        return None, results[:3]

    async def send_message(self, user: CurrentUser, message_text: str) -> dict[str, Any]:
        clean_msg = message_text.strip()[:2000]
        if not clean_msg:
            raise ValueError("Message cannot be empty")

        async with self._user_locks[user.id]:
            allowed, remaining = await self._check_and_increment_quota(user.id)
            if not allowed:
                return {
                    "reply_html": sanitize_markdown_to_html(
                        "Daily chat limit reached for today — your Vault, Taste Map, Series Radar, and Requests still work normally!"
                    ),
                    "receipts": [],
                    "chat_remaining": 0,
                }

            # Load clean text-only replay window (last 12 non-system messages), then persist user msg immediately
            now_start = utc_now_iso()
            async with self.db.connect() as conn:
                hist_rows = await (
                    await conn.execute(
                        """
                        SELECT role, content FROM chat_messages
                        WHERE user_id = ? AND COALESCE(provider, '') != 'system'
                        ORDER BY id DESC LIMIT 12
                        """,
                        (user.id,),
                    )
                ).fetchall()
                cur = await conn.execute(
                    "INSERT INTO chat_messages(user_id, role, content, action_receipts_json, created_at) VALUES (?, 'user', ?, '[]', ?)",
                    (user.id, clean_msg, now_start),
                )
                user_msg_id = int(cur.lastrowid or 0)
                await conn.commit()

            history = [{"role": r["role"], "content": r["content"]} for r in reversed(hist_rows)]
            history.append({"role": "user", "content": clean_msg})
            system_prompt = await self._build_system_prompt(user)
            self._in_flight[user.id] = {"user_message_id": user_msg_id, "started_at": now_start}

            async def tool_executor(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
                if tool_name == "update_taste_rule":
                    rtype = str(args.get("rule_type") or "anti_trope")
                    label = str(args.get("label") or "").strip()
                    weight = int(args.get("weight") or (-7 if rtype != "green_flag" else 7))
                    if rtype == "green_flag" and weight < 0:
                        weight = abs(weight)
                    elif rtype != "green_flag" and weight > 0:
                        weight = -weight
                    ddd_id = int(args["ddd_topic_id"]) if args.get("ddd_topic_id") else None
                    if ddd_id is None and rtype in ("ddd_trigger", "anti_trope"):
                        low = label.lower()
                        for preset in STARTER_DDD_PRESETS:
                            if preset["ddd_topic_id"] and (
                                preset["label"] in low or low in preset["label"] or any(w in low for w in preset["label"].split() if len(w) > 4)
                            ):
                                ddd_id = int(preset["ddd_topic_id"])
                                rtype = "ddd_trigger"
                                break
                    saved_rule = await self.taste.upsert_rule(
                        user_id=user.id,  # Server-injected ONLY!
                        rule_type=rtype,
                        label=label,
                        ddd_topic_id=ddd_id,
                        weight=weight,
                        source="chat",
                    )
                    return {"outcome": "rule_saved", "rule": saved_rule}

                mtype = str(args.get("media_type") or "movie")
                title = str(args.get("title") or "").strip()
                year = int(args["year"]) if args.get("year") else None
                tmdb_id_arg = int(args["tmdb_id"]) if args.get("tmdb_id") else None
                snum = int(args.get("season_number") or 0)

                resolved_id, candidates = await self._resolve_tmdb_candidate(title, mtype, year, tmdb_id_arg)
                if not resolved_id:
                    if candidates:
                        return {"outcome": "ambiguous", "candidates": candidates}
                    return {"outcome": "not_found", "title": title}

                if tool_name == "log_watched":
                    sentiment = str(args.get("sentiment") or "liked").lower()
                    if sentiment not in SENTIMENT_DEFAULT_SCORES:
                        sentiment = "liked"
                    score = int(args["score"]) if args.get("score") else SENTIMENT_DEFAULT_SCORES[sentiment]
                    status = "dropped" if sentiment == "dropped" else "completed"
                    liked_traits = args.get("liked_traits")
                    drop_reasons = args.get("drop_reasons")
                    notes = args.get("notes")

                    if mtype == "movie":
                        saved = await self.ratings.save_rating(
                            user_id=user.id,  # Server-injected ONLY!
                            media_type="movie",
                            tmdb_id=resolved_id,
                            season_number=0,
                            score=score,
                            status=status,
                            liked_traits=liked_traits,
                            drop_reasons=drop_reasons,
                            notes=notes,
                            source="chat",
                        )
                        return {
                            "outcome": "logged",
                            "title": saved["title"],
                            "media_type": "movie",
                            "tmdb_id": resolved_id,
                            "sentiment": sentiment,
                            "score": score,
                            "seasons_logged": [0],
                        }
                    else:
                        start_s = max(1, snum)
                        end_s = int(args.get("season_end") or start_s)
                        end_s = max(start_s, min(start_s + 14, end_s))
                        logged_seasons: list[int] = []
                        last_title = title
                        for sn in range(start_s, end_s + 1):
                            saved = await self.ratings.save_rating(
                                user_id=user.id,  # Server-injected ONLY!
                                media_type="series",
                                tmdb_id=resolved_id,
                                season_number=sn,
                                score=score,
                                status=status,
                                liked_traits=liked_traits,
                                drop_reasons=drop_reasons,
                                notes=notes,
                                source="chat",
                            )
                            logged_seasons.append(sn)
                            last_title = saved["title"]
                        return {
                            "outcome": "logged",
                            "title": last_title,
                            "media_type": "series",
                            "tmdb_id": resolved_id,
                            "sentiment": sentiment,
                            "score": score,
                            "seasons_logged": logged_seasons,
                        }

                if tool_name == "save_rating":
                    saved = await self.ratings.save_rating(
                        user_id=user.id,  # Server-injected ONLY!
                        media_type=mtype,
                        tmdb_id=resolved_id,
                        season_number=snum,
                        score=int(args["score"]),
                        status=str(args.get("status") or "completed"),
                        liked_traits=args.get("liked_traits"),
                        drop_reasons=args.get("drop_reasons"),
                        notes=args.get("notes"),
                        source="chat",
                    )
                    return {"outcome": "saved", "rating": saved}

                if tool_name == "create_download_request":
                    return await self.requests.create_request(
                        user_id=user.id,  # Server-injected ONLY!
                        is_admin=user.is_admin,
                        media_type=mtype,
                        tmdb_id=resolved_id,
                        season_number=snum,
                        origin="chat",
                        pacing_vibe=args.get("pacing_vibe"),
                        why_youll_bite=args.get("why_youll_bite"),
                        user_note=args.get("user_note"),
                    )

                return {"outcome": "rejected", "error": "Unsupported command"}

            t0 = time.monotonic()
            try:
                try:
                    result = await self.gemini.run_turn(system_prompt, history, tool_executor)
                except GeminiRateLimitError:
                    remaining = await self._refund_quota(user.id)
                    err_text = (
                        "Movie Night Partner is taking a quick break (rate limit). "
                        "Your Vault, Taste Map, Series Radar, and Requests still work normally!"
                    )
                    err_now = utc_now_iso()
                    async with self.db.connect() as conn:
                        await conn.execute(
                            "INSERT INTO chat_messages(user_id, role, content, action_receipts_json, provider, model, created_at) VALUES (?, 'assistant', ?, '[]', 'system', 'error', ?)",
                            (user.id, err_text, err_now),
                        )
                        await conn.commit()
                    return {
                        "reply_html": sanitize_markdown_to_html(err_text),
                        "receipts": [],
                        "chat_remaining": remaining,
                        "provider": "system",
                        "model": "error",
                        "is_error": True,
                    }
                except GeminiTemporaryError:
                    remaining = await self._refund_quota(user.id)
                    err_text = (
                        "All configured AI providers are temporarily busy — "
                        "your daily quota was not charged. Try sending that again in a few seconds!"
                    )
                    err_now = utc_now_iso()
                    async with self.db.connect() as conn:
                        await conn.execute(
                            "INSERT INTO chat_messages(user_id, role, content, action_receipts_json, provider, model, created_at) VALUES (?, 'assistant', ?, '[]', 'system', 'error', ?)",
                            (user.id, err_text, err_now),
                        )
                        await conn.commit()
                    return {
                        "reply_html": sanitize_markdown_to_html(err_text),
                        "receipts": [],
                        "chat_remaining": remaining,
                        "provider": "system",
                        "model": "error",
                        "is_error": True,
                    }

                reply_html = sanitize_markdown_to_html(result.text)
                provider = getattr(result, "provider", "") or ""
                model = getattr(result, "model", "") or ""
                now = utc_now_iso()
                async with self.db.connect() as conn:
                    cur_a = await conn.execute(
                        "INSERT INTO chat_messages(user_id, role, content, action_receipts_json, provider, model, created_at) VALUES (?, 'assistant', ?, ?, ?, ?, ?)",
                        (user.id, result.text, json.dumps(result.receipts), provider or None, model or None, now),
                    )
                    assistant_msg_id = int(cur_a.lastrowid or 0)
                    await conn.commit()

                logger.info(
                    "Chat turn user_id=%s provider=%s model=%s elapsed=%.2fs",
                    user.id,
                    provider or "-",
                    model or "-",
                    time.monotonic() - t0,
                )

                return {
                    "reply_html": reply_html,
                    "receipts": result.receipts,
                    "chat_remaining": remaining,
                    "provider": provider,
                    "model": model,
                    "assistant_message_id": assistant_msg_id,
                }
            finally:
                self._in_flight.pop(user.id, None)

    async def get_history(self, user_id: int, limit: int = 40) -> list[dict[str, Any]]:
        async with self.db.connect() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT id, role, content, action_receipts_json, provider, model, created_at
                    FROM chat_messages
                    WHERE user_id = ?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (user_id, max(1, min(100, limit))),
                )
            ).fetchall()
        out = []
        for r in reversed(rows):
            out.append(
                {
                    "id": r["id"],
                    "role": r["role"],
                    "content": r["content"],
                    "html": sanitize_markdown_to_html(r["content"]) if r["role"] == "assistant" else None,
                    "receipts": json.loads(r["action_receipts_json"] or "[]"),
                    "provider": r["provider"] or "",
                    "model": r["model"] or "",
                    "created_at": r["created_at"],
                }
            )
        return out

    async def clear_history(self, user_id: int) -> None:
        async with self.db.connect() as conn:
            await conn.execute("DELETE FROM chat_messages WHERE user_id = ?", (user_id,))
            await conn.commit()
