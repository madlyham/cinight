from __future__ import annotations

import json
from typing import Any

from cinight.clients.dtdd import DTDDClient
from cinight.clients.tmdb import TMDBClient
from cinight.config import utc_now_iso
from cinight.db import Database
from cinight.services.taste import TasteService


# Keyword synonyms bridging natural anti-trope labels to TMDB keywords / DTDD names
TROPE_SYNONYMS: dict[str, tuple[str, ...]] = {
    "cheating": ("cheat", "infidelity", "adultery", "affair"),
    "nudity": ("nudity", "sex", "erotic", "explicit"),
    "melodrama": ("melodrama", "soap opera", "love triangle"),
    "animal": ("dog dies", "animal dies", "pet dies"),
    "pacing": ("slow burn", "slow pacing"),
}


def _token_matches(rule_label: str, candidate_text: str) -> bool:
    rl = rule_label.lower().strip()
    ct = candidate_text.lower().strip()
    if not rl or not ct:
        return False
    if rl in ct:
        return True
    for key, syns in TROPE_SYNONYMS.items():
        if key in rl or any(s in rl for s in syns):
            if any(s in ct for s in syns):
                return True
    return False


class TropeFirewallService:
    def __init__(self, db: Database, tmdb: TMDBClient, dtdd: DTDDClient, taste: TasteService) -> None:
        self.db = db
        self.tmdb = tmdb
        self.dtdd = dtdd
        self.taste = taste

    async def scan_media_for_user(self, user_id: int, media_item: dict[str, Any]) -> dict[str, Any]:
        rules = await self.taste.list_rules(user_id)
        neg_rules = [r for r in rules if int(r["weight"]) < 0]
        pos_rules = [r for r in rules if int(r["weight"]) > 0]

        ddd_topics = await self.dtdd.get_topics_for_media(self.db, media_item)
        tmdb_keywords: list[str] = json.loads(media_item.get("keywords_json") or "[]")
        tmdb_genres: list[str] = json.loads(media_item.get("genres_json") or "[]")

        flags: list[dict[str, Any]] = []
        seen_flag_keys: set[str] = set()

        # 1. Check DoesTheDogDie crowd-sourced topics
        if ddd_topics is not None:
            for rule in neg_rules:
                target_topic_id = rule.get("ddd_topic_id")
                for st in ddd_topics:
                    yes_sum = int(st.get("yes_sum") or 0)
                    no_sum = int(st.get("no_sum") or 0)
                    if yes_sum <= no_sum:
                        continue
                    low_votes = yes_sum < 3
                    if low_votes and no_sum > 0:
                        continue
                    matched = (target_topic_id is not None and int(st["id"]) == int(target_topic_id)) or _token_matches(
                        rule["label"], st.get("name") or ""
                    )
                    if matched:
                        key = f"dtdd:{st['id']}"
                        if key not in seen_flag_keys:
                            seen_flag_keys.add(key)
                            flags.append(
                                {
                                    "topic": st.get("name") or rule["label"],
                                    "rule_label": rule["label"],
                                    "yes_sum": yes_sum,
                                    "no_sum": no_sum,
                                    "low_votes": low_votes,
                                    "source": "dtdd",
                                }
                            )

        # 2. Check TMDB keywords against negative anti-tropes
        for rule in neg_rules:
            for kw in tmdb_keywords:
                if _token_matches(rule["label"], kw):
                    key = f"tmdb:{kw}"
                    if key not in seen_flag_keys:
                        seen_flag_keys.add(key)
                        flags.append(
                            {
                                "topic": f"TMDB keyword: {kw}",
                                "rule_label": rule["label"],
                                "yes_sum": 0,
                                "no_sum": 0,
                                "low_votes": False,
                                "source": "tmdb",
                            }
                        )

        # 3. Positive rubric matches against keywords/genres
        matched_greens: list[str] = []
        searchable_pos = tmdb_keywords + [g.lower() for g in tmdb_genres]
        for rule in pos_rules:
            if any(_token_matches(rule["label"], s) for s in searchable_pos):
                matched_greens.append(rule["label"])

        if flags:
            scan_status = "red_flag"
        elif ddd_topics is not None:
            scan_status = "clear"
        else:
            scan_status = "unverified"

        return {
            "trope_scan_status": scan_status,
            "trope_flags": flags,
            "rubric_match": {
                "green_flags": matched_greens,
                "red_flags": [f["rule_label"] for f in flags],
            },
        }

    async def kill_pitch(self, user_id: int, pitch_id: int, reason: str, add_anti_trope: bool = True) -> dict[str, Any] | None:
        clean_reason = " ".join(reason.strip().split())[:140]
        if not clean_reason:
            raise ValueError("Kill reason is required")
        now = utc_now_iso()
        async with self.db.connect() as conn:
            row = await (
                await conn.execute(
                    "SELECT * FROM pitch_requests WHERE id = ? AND user_id = ?",
                    (pitch_id, user_id),
                )
            ).fetchone()
            if not row:
                return None
            if row["status"] not in ("pitched", "pending_approval", "waiting_for_finale"):
                raise ValueError(f"Cannot kill pitch in status '{row['status']}'")
            await conn.execute(
                "UPDATE pitch_requests SET status = 'killed', kill_reason = ?, updated_at = ? WHERE id = ?",
                (clean_reason, now, pitch_id),
            )
            await conn.commit()

        if add_anti_trope:
            existing_rules = await self.taste.list_rules(user_id)
            norm = clean_reason.lower()[:60]
            prev = next((r for r in existing_rules if r["rule_type"] == "anti_trope" and r["label"] == norm), None)
            new_weight = max(-10, int(prev["weight"]) - 2) if prev else -6
            await self.taste.upsert_rule(
                user_id=user_id,
                rule_type="anti_trope",
                label=norm,
                weight=new_weight,
                source="kill_pitch",
            )

        return {"id": pitch_id, "status": "killed", "kill_reason": clean_reason}

    async def discover_pitches(self, user_id: int, media_type: str = "movie") -> list[dict[str, Any]]:
        summary = await self.taste.get_taste_summary(user_id)
        # Map top genre names to TMDB genre IDs for discovery
        tmdb_genre_ids = {
            "Action": 28,
            "Adventure": 12,
            "Animation": 16,
            "Comedy": 35,
            "Crime": 80,
            "Documentary": 99,
            "Drama": 18,
            "Fantasy": 14,
            "Horror": 27,
            "Mystery": 9648,
            "Romance": 10749,
            "Science Fiction": 878,
            "Sci-Fi": 878,
            "Thriller": 53,
        }
        top_ids = [tmdb_genre_ids[g["genre"]] for g in summary["genres"][:3] if g["genre"] in tmdb_genre_ids]
        raw_candidates = await self.tmdb.discover(media_type=media_type, with_genres=top_ids or None)

        async with self.db.connect() as conn:
            excluded = {
                int(r["tmdb_id"])
                for r in await (
                    await conn.execute(
                        """
                        SELECT m.tmdb_id FROM user_watch_progress uwp
                        JOIN media_items m ON m.id = uwp.media_item_id
                        WHERE uwp.user_id = ? AND m.media_type = ?
                        UNION
                        SELECT m.tmdb_id FROM pitch_requests p
                        JOIN media_items m ON m.id = p.media_item_id
                        WHERE p.user_id = ? AND m.media_type = ? AND p.status IN ('killed', 'pending_approval', 'waiting_for_finale', 'downloading', 'imported')
                        """,
                        (user_id, media_type, user_id, media_type),
                    )
                ).fetchall()
            }

        pitches: list[dict[str, Any]] = []
        now = utc_now_iso()
        for c in raw_candidates:
            tid = int(c["id"])
            if tid in excluded:
                continue
            media = await self.tmdb.ensure_media_item(self.db, media_type, tid)
            if media.get("in_jellyfin_library"):
                continue
            scan = await self.scan_media_for_user(user_id, media)
            season_num = 0 if media_type == "movie" else 1
            greens = scan["rubric_match"]["green_flags"]
            vibe = ", ".join(json.loads(media.get("genres_json") or "[]")[:3]) or "Curated pick"
            why = (
                f"Matches your green flags ({', '.join(greens[:2])})."
                if greens
                else f"Top-rated {vibe} aligned with your taste map."
            )
            async with self.db.connect() as conn:
                existing_pitch = await (
                    await conn.execute(
                        "SELECT id FROM pitch_requests WHERE user_id = ? AND media_item_id = ? AND season_number = ? AND status = 'pitched'",
                        (user_id, media["id"], season_num),
                    )
                ).fetchone()
                if existing_pitch:
                    pid = int(existing_pitch["id"])
                    await conn.execute(
                        """
                        UPDATE pitch_requests
                        SET trope_scan_status = ?, trope_flags_json = ?, rubric_match_json = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (scan["trope_scan_status"], json.dumps(scan["trope_flags"]), json.dumps(scan["rubric_match"]), now, pid),
                    )
                else:
                    cur = await conn.execute(
                        """
                        INSERT INTO pitch_requests(
                            user_id, media_item_id, season_number, status, origin,
                            pacing_vibe, why_youll_bite, rubric_match_json,
                            trope_scan_status, trope_flags_json, created_at, updated_at
                        ) VALUES (?, ?, ?, 'pitched', 'discover', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            user_id,
                            media["id"],
                            season_num,
                            vibe[:80],
                            why[:240],
                            json.dumps(scan["rubric_match"]),
                            scan["trope_scan_status"],
                            json.dumps(scan["trope_flags"]),
                            now,
                            now,
                        ),
                    )
                    pid = int(cur.lastrowid)
                await conn.commit()

            pitches.append(
                {
                    "id": pid,
                    "media_item_id": media["id"],
                    "media_type": media_type,
                    "tmdb_id": tid,
                    "season_number": season_num,
                    "title": media["title"],
                    "release_year": media["release_year"],
                    "runtime_minutes": media["runtime_minutes"],
                    "poster_path": media["poster_path"],
                    "pacing_vibe": vibe,
                    "why_youll_bite": why,
                    "trope_scan_status": scan["trope_scan_status"],
                    "trope_flags": scan["trope_flags"],
                    "rubric_match": scan["rubric_match"],
                    "status": "pitched",
                }
            )
            if len(pitches) >= 6:
                break
        return pitches
