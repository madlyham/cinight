from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any

import httpx

from cinight.config import utc_now_iso
from cinight.db import Database


DTDD_BASE = "https://www.doesthedogdie.com"
DTDD_CACHE_TTL_DAYS = 30

# Starter presets users can 1-click toggle on /taste (topic IDs match DTDD catalog)
STARTER_DDD_PRESETS: list[dict[str, Any]] = [
    {"label": "cheating subplot", "ddd_topic_id": 120, "default_weight": -9, "hint": "Someone cheats / infidelity"},
    {"label": "explicit sex or nudity", "ddd_topic_id": 200, "default_weight": -8, "hint": "Graphic sexual content or nudity"},
    {"label": "animal dies", "ddd_topic_id": 153, "default_weight": -9, "hint": "A dog or animal dies"},
    {"label": "sexual assault", "ddd_topic_id": 156, "default_weight": -10, "hint": "Sexual violence or assault"},
    {"label": "jump scares", "ddd_topic_id": 159, "default_weight": -5, "hint": "Frequent jump scares"},
    {"label": "love triangle melodrama", "ddd_topic_id": None, "default_weight": -7, "hint": "TMDB keyword + rubric filter"},
    {"label": "snail pacing", "ddd_topic_id": None, "default_weight": -7, "hint": "Slow pacing anti-trope"},
]


class DTDDClient:
    def __init__(self, api_key: str, http: httpx.AsyncClient) -> None:
        self.api_key = api_key.strip()
        self.http = http

    def _headers(self) -> dict[str, str]:
        return {
            "X-API-KEY": self.api_key,
            "Accept": "application/json",
        }

    async def get_topics_for_media(self, db: Database, media_item: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Return cached or freshly fetched DTDD topic stats, or None when unverified."""
        checked_at = media_item.get("ddd_checked_at")
        cached_raw = media_item.get("ddd_topics_json")
        if checked_at:
            try:
                ts = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
                if datetime.now(timezone.utc) - ts < timedelta(days=DTDD_CACHE_TTL_DAYS):
                    if cached_raw is None:
                        return None
                    return json.loads(cached_raw)
            except (ValueError, json.JSONDecodeError):
                pass

        if not self.api_key:
            return None

        imdb_id = media_item.get("imdb_id")
        title = media_item.get("title") or ""
        params = {"imdb": imdb_id} if imdb_id else {"q": title}
        try:
            search_resp = await self.http.get(
                f"{DTDD_BASE}/dddsearch",
                params=params,
                headers=self._headers(),
                timeout=12.0,
            )
            if search_resp.status_code != 200:
                return None
            items = (search_resp.json() or {}).get("items") or []
            if not items:
                await self._save_cache(db, int(media_item["id"]), None, None)
                return None
            ddd_id = int(items[0]["id"])
            media_resp = await self.http.get(
                f"{DTDD_BASE}/media/{ddd_id}",
                headers=self._headers(),
                timeout=12.0,
            )
            if media_resp.status_code != 200:
                return None
            stats_raw = (media_resp.json() or {}).get("topicItemStats") or []
            normalized = []
            for st in stats_raw:
                topic = st.get("topic") or {}
                if not topic.get("id"):
                    continue
                normalized.append(
                    {
                        "id": int(topic["id"]),
                        "name": str(topic.get("name") or ""),
                        "yes_sum": int(st.get("yesSum") or 0),
                        "no_sum": int(st.get("noSum") or 0),
                    }
                )
            await self._save_cache(db, int(media_item["id"]), ddd_id, normalized)
            return normalized
        except (httpx.HTTPError, ValueError, KeyError):
            return None

    async def _save_cache(
        self, db: Database, media_item_id: int, ddd_media_id: int | None, topics: list[dict[str, Any]] | None
    ) -> None:
        async with db.connect() as conn:
            await conn.execute(
                """
                UPDATE media_items
                SET ddd_media_id = ?, ddd_topics_json = ?, ddd_checked_at = ?
                WHERE id = ?
                """,
                (
                    ddd_media_id,
                    json.dumps(topics) if topics is not None else None,
                    utc_now_iso(),
                    media_item_id,
                ),
            )
            await conn.commit()
