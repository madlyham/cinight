from __future__ import annotations

import json
from typing import Any

from cinight.clients.tmdb import TMDBClient
from cinight.config import utc_now_iso
from cinight.db import Database


def _clean_tags(tags: list[str] | None, limit: int = 4) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for t in tags or []:
        norm = " ".join(str(t).strip().lower().split())[:60]
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
            if len(out) >= limit:
                break
    return out


class RatingService:
    def __init__(self, db: Database, tmdb: TMDBClient) -> None:
        self.db = db
        self.tmdb = tmdb

    async def save_rating(
        self,
        *,
        user_id: int,
        media_type: str,
        tmdb_id: int,
        season_number: int,
        score: int,
        status: str = "completed",
        liked_traits: list[str] | None = None,
        drop_reasons: list[str] | None = None,
        notes: str | None = None,
        source: str = "ui",
    ) -> dict[str, Any]:
        if media_type not in ("movie", "series"):
            raise ValueError("media_type must be 'movie' or 'series'")
        if not (1 <= int(score) <= 10):
            raise ValueError("score must be between 1 and 10")
        if media_type == "movie":
            season_number = 0
        elif int(season_number) < 1:
            raise ValueError("TV series ratings require season_number >= 1")
        if status not in ("completed", "dropped", "watching"):
            status = "completed"

        media = await self.tmdb.ensure_media_item(self.db, media_type, int(tmdb_id))
        media_item_id = int(media["id"])
        clean_liked = _clean_tags(liked_traits)
        clean_drops = _clean_tags(drop_reasons)
        clean_notes = (notes or "").strip()[:280] or None
        now = utc_now_iso()

        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO ratings(
                    user_id, media_item_id, season_number, score, status,
                    liked_traits_json, drop_reasons_json, notes, source, rated_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, media_item_id, season_number) DO UPDATE SET
                    score = excluded.score,
                    status = excluded.status,
                    liked_traits_json = excluded.liked_traits_json,
                    drop_reasons_json = excluded.drop_reasons_json,
                    notes = excluded.notes,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    media_item_id,
                    season_number,
                    int(score),
                    status,
                    json.dumps(clean_liked),
                    json.dumps(clean_drops),
                    clean_notes,
                    source,
                    now,
                    now,
                ),
            )

            # Ensure a permanent watch vault row exists and clear any pending check-in prompt
            dropped_flag = 1 if status == "dropped" else 0
            completed_flag = 1 if status == "completed" else 0
            await conn.execute(
                """
                INSERT INTO user_watch_progress(
                    user_id, media_item_id, season_number, watched_episodes, partial_pct,
                    is_completed, dropped_flag, prompt_dismissed, first_watched_at, last_watched_at, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'manual_vault')
                ON CONFLICT(user_id, media_item_id, season_number) DO UPDATE SET
                    prompt_dismissed = 1,
                    dropped_flag = CASE WHEN ? = 1 THEN 1 ELSE user_watch_progress.dropped_flag END
                """,
                (
                    user_id,
                    media_item_id,
                    season_number,
                    1 if completed_flag else 0,
                    100.0 if completed_flag else 0.0,
                    completed_flag,
                    dropped_flag,
                    now,
                    now,
                    dropped_flag,
                ),
            )

            # Automatically reinforce structured Taste Rubric / Anti-Profile
            for trait in clean_liked:
                weight = min(10, max(5, int(score)))
                await self._reinforce_rule(conn, user_id, "green_flag", trait, weight, "rating", now)
            for reason in clean_drops:
                neg_weight = -max(5, 11 - int(score))
                await self._reinforce_rule(conn, user_id, "anti_trope", reason, neg_weight, "rating", now)

            row = await (
                await conn.execute(
                    """
                    SELECT r.*, m.title, m.media_type, m.tmdb_id, m.release_year, m.poster_path
                    FROM ratings r
                    JOIN media_items m ON m.id = r.media_item_id
                    WHERE r.user_id = ? AND r.media_item_id = ? AND r.season_number = ?
                    """,
                    (user_id, media_item_id, season_number),
                )
            ).fetchone()
            await conn.commit()

        result = dict(row)
        result["liked_traits"] = json.loads(result.pop("liked_traits_json"))
        result["drop_reasons"] = json.loads(result.pop("drop_reasons_json"))
        return result

    async def _reinforce_rule(
        self,
        conn,
        user_id: int,
        rule_type: str,
        label: str,
        weight: int,
        source: str,
        now: str,
    ) -> None:
        existing = await (
            await conn.execute(
                "SELECT id, weight, evidence_count FROM user_taste_rules WHERE user_id = ? AND rule_type = ? AND label = ?",
                (user_id, rule_type, label),
            )
        ).fetchone()
        if existing:
            new_ev = int(existing["evidence_count"]) + 1
            if weight < 0:
                new_w = max(-10, min(int(existing["weight"]) - 1, weight))
            else:
                new_w = min(10, max(int(existing["weight"]) + 1, weight))
            await conn.execute(
                "UPDATE user_taste_rules SET weight = ?, evidence_count = ?, updated_at = ? WHERE id = ?",
                (new_w, new_ev, now, existing["id"]),
            )
        else:
            await conn.execute(
                """
                INSERT INTO user_taste_rules(user_id, rule_type, label, weight, evidence_count, source, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (user_id, rule_type, label, weight, source, now, now),
            )

    async def delete_rating(self, user_id: int, rating_id: int) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "DELETE FROM ratings WHERE id = ? AND user_id = ?",
                (rating_id, user_id),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def add_manual_watch(
        self, user_id: int, media_type: str, tmdb_id: int, season_number: int, status: str = "completed"
    ) -> dict[str, Any]:
        if media_type == "movie":
            season_number = 0
        elif season_number < 1:
            raise ValueError("TV series requires season_number >= 1")
        media = await self.tmdb.ensure_media_item(self.db, media_type, int(tmdb_id))
        now = utc_now_iso()
        is_comp = 1 if status == "completed" else 0
        is_drop = 1 if status == "dropped" else 0
        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO user_watch_progress(
                    user_id, media_item_id, season_number, watched_episodes, partial_pct,
                    is_completed, dropped_flag, prompt_dismissed, first_watched_at, last_watched_at, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'manual_vault')
                ON CONFLICT(user_id, media_item_id, season_number) DO UPDATE SET
                    is_completed = MAX(user_watch_progress.is_completed, excluded.is_completed),
                    dropped_flag = excluded.dropped_flag,
                    last_watched_at = excluded.last_watched_at
                """,
                (user_id, media["id"], season_number, 1 if is_comp else 0, 100.0 if is_comp else 0.0, is_comp, is_drop, now, now),
            )
            await conn.commit()
        return {"media_item_id": media["id"], "tmdb_id": media["tmdb_id"], "title": media["title"], "season_number": season_number}

    async def list_vault(
        self,
        user_id: int,
        *,
        q: str | None = None,
        media_type: str | None = None,
        in_library: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses = ["uwp.user_id = ?"]
        params: list[Any] = [user_id]
        if q:
            clauses.append("LOWER(m.title) LIKE ?")
            params.append(f"%{q.strip().lower()}%")
        if media_type in ("movie", "series"):
            clauses.append("m.media_type = ?")
            params.append(media_type)
        if in_library in (0, 1):
            clauses.append("m.in_jellyfin_library = ?")
            params.append(in_library)

        limit = max(1, min(100, int(limit)))
        offset = max(0, int(offset))
        params.extend([limit, offset])

        sql = f"""
            SELECT uwp.id AS watch_id, uwp.season_number, uwp.watched_episodes, uwp.is_completed,
                   uwp.dropped_flag, uwp.last_watched_at, uwp.source AS watch_source,
                   m.id AS media_item_id, m.media_type, m.tmdb_id, m.title, m.release_year,
                   m.poster_path, m.in_jellyfin_library, m.collection_name,
                   r.id AS rating_id, r.score, r.status AS rating_status,
                   r.liked_traits_json, r.drop_reasons_json, r.notes
            FROM user_watch_progress uwp
            JOIN media_items m ON m.id = uwp.media_item_id
            LEFT JOIN ratings r
              ON r.user_id = uwp.user_id AND r.media_item_id = uwp.media_item_id AND r.season_number = uwp.season_number
            WHERE {' AND '.join(clauses)}
            ORDER BY uwp.last_watched_at DESC
            LIMIT ? OFFSET ?
        """
        async with self.db.connect() as conn:
            rows = await (await conn.execute(sql, params)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["liked_traits"] = json.loads(d.pop("liked_traits_json") or "[]")
            d["drop_reasons"] = json.loads(d.pop("drop_reasons_json") or "[]")
            out.append(d)
        return out

    async def get_pending_prompts(self, user_id: int, limit: int = 3) -> list[dict[str, Any]]:
        async with self.db.connect() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT uwp.media_item_id, uwp.season_number, uwp.completed_at,
                           m.media_type, m.tmdb_id, m.title, m.release_year, m.poster_path
                    FROM user_watch_progress uwp
                    JOIN media_items m ON m.id = uwp.media_item_id
                    LEFT JOIN ratings r
                      ON r.user_id = uwp.user_id AND r.media_item_id = uwp.media_item_id AND r.season_number = uwp.season_number
                    WHERE uwp.user_id = ?
                      AND uwp.is_completed = 1
                      AND uwp.completed_at IS NOT NULL
                      AND uwp.prompt_dismissed = 0
                      AND r.id IS NULL
                    ORDER BY uwp.completed_at DESC
                    LIMIT ?
                    """,
                    (user_id, limit),
                )
            ).fetchall()
        return [dict(r) for r in rows]

    async def dismiss_prompt(self, user_id: int, media_item_id: int, season_number: int) -> None:
        async with self.db.connect() as conn:
            await conn.execute(
                """
                UPDATE user_watch_progress
                SET prompt_dismissed = 1
                WHERE user_id = ? AND media_item_id = ? AND season_number = ?
                """,
                (user_id, media_item_id, season_number),
            )
            await conn.commit()
