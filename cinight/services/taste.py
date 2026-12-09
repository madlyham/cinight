from __future__ import annotations

from collections import defaultdict
import json
from typing import Any

from cinight.clients.dtdd import STARTER_DDD_PRESETS
from cinight.config import utc_now_iso
from cinight.db import Database


BAYESIAN_PRIOR_C = 3.0


def bayesian_score_to_100(scores: list[int]) -> float:
    """Centered Bayesian genre affinity mapped linearly [-4.5, +4.5] -> [0, 100]."""
    if not scores:
        return 50.0
    delta_sum = sum(s - 5.5 for s in scores)
    affinity = delta_sum / (len(scores) + BAYESIAN_PRIOR_C)
    scaled = 50.0 + (affinity / 4.5) * 50.0
    return round(max(0.0, min(100.0, scaled)), 1)


class TasteService:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def upsert_rule(
        self,
        *,
        user_id: int,
        rule_type: str,
        label: str,
        weight: int,
        ddd_topic_id: int | None = None,
        source: str = "manual",
    ) -> dict[str, Any]:
        if rule_type not in ("anti_trope", "green_flag", "ddd_trigger"):
            raise ValueError("Invalid rule_type")
        clean_label = " ".join(label.strip().lower().split())[:60]
        if not clean_label:
            raise ValueError("label cannot be empty")
        w = max(-10, min(10, int(weight)))
        if w == 0:
            w = -5 if rule_type != "green_flag" else 5
        now = utc_now_iso()

        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO user_taste_rules(
                    user_id, rule_type, label, ddd_topic_id, weight, evidence_count, source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(user_id, rule_type, label) DO UPDATE SET
                    ddd_topic_id = COALESCE(excluded.ddd_topic_id, user_taste_rules.ddd_topic_id),
                    weight = excluded.weight,
                    evidence_count = user_taste_rules.evidence_count + 1,
                    updated_at = excluded.updated_at
                """,
                (user_id, rule_type, clean_label, ddd_topic_id, w, source, now, now),
            )
            row = await (
                await conn.execute(
                    "SELECT * FROM user_taste_rules WHERE user_id = ? AND rule_type = ? AND label = ?",
                    (user_id, rule_type, clean_label),
                )
            ).fetchone()
            await conn.commit()
        return dict(row)

    async def delete_rule(self, user_id: int, rule_id: int) -> bool:
        async with self.db.connect() as conn:
            cur = await conn.execute(
                "DELETE FROM user_taste_rules WHERE id = ? AND user_id = ?",
                (rule_id, user_id),
            )
            await conn.commit()
            return cur.rowcount > 0

    async def list_rules(self, user_id: int) -> list[dict[str, Any]]:
        async with self.db.connect() as conn:
            rows = await (
                await conn.execute(
                    "SELECT * FROM user_taste_rules WHERE user_id = ? ORDER BY weight DESC, evidence_count DESC",
                    (user_id,),
                )
            ).fetchall()
        return [dict(r) for r in rows]

    async def get_taste_summary(self, user_id: int) -> dict[str, Any]:
        async with self.db.connect() as conn:
            rated_rows = await (
                await conn.execute(
                    """
                    SELECT r.score, r.status, r.season_number, r.notes,
                           m.id AS media_item_id, m.media_type, m.tmdb_id, m.title, m.release_year,
                           m.genres_json, m.directors_json, m.collection_id, m.collection_name
                    FROM ratings r
                    JOIN media_items m ON m.id = r.media_item_id
                    WHERE r.user_id = ?
                    """,
                    (user_id,),
                )
            ).fetchall()
            watch_stats = await (
                await conn.execute(
                    """
                    SELECT COUNT(*) AS total_watched,
                           SUM(CASE WHEN dropped_flag = 1 THEN 1 ELSE 0 END) AS total_dropped
                    FROM user_watch_progress
                    WHERE user_id = ?
                    """,
                    (user_id,),
                )
            ).fetchone()

        rules = await self.list_rules(user_id)
        histogram = [0] * 10
        genre_scores: dict[str, list[int]] = defaultdict(list)
        director_scores: dict[str, list[int]] = defaultdict(list)
        franchises_map: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
        series_map: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
        all_scores: list[int] = []

        for r in rated_rows:
            sc = int(r["score"])
            all_scores.append(sc)
            histogram[sc - 1] += 1
            for g in json.loads(r["genres_json"] or "[]"):
                genre_scores[g].append(sc)
            for d in json.loads(r["directors_json"] or "[]"):
                director_scores[d].append(sc)
            if r["media_type"] == "movie" and r["collection_id"] and r["collection_name"]:
                franchises_map[(int(r["collection_id"]), str(r["collection_name"]))].append(
                    {
                        "tmdb_id": r["tmdb_id"],
                        "title": r["title"],
                        "release_year": r["release_year"] or 0,
                        "score": sc,
                    }
                )
            if r["media_type"] == "series":
                series_map[(int(r["tmdb_id"]), str(r["title"]))].append(
                    {
                        "season_number": int(r["season_number"]),
                        "score": sc,
                        "status": r["status"],
                        "notes": r["notes"],
                    }
                )

        genres = sorted(
            [
                {"genre": g, "score": bayesian_score_to_100(scs), "count": len(scs), "avg": round(sum(scs) / len(scs), 2)}
                for g, scs in genre_scores.items()
            ],
            key=lambda x: (-x["score"], -x["count"]),
        )[:8]

        directors = sorted(
            [
                {"name": d, "score": bayesian_score_to_100(scs), "count": len(scs), "avg": round(sum(scs) / len(scs), 2)}
                for d, scs in director_scores.items()
                if len(scs) >= 2
            ],
            key=lambda x: (-x["score"], -x["count"]),
        )[:6]

        franchises = [
            {
                "collection_id": cid,
                "collection_name": cname,
                "items": sorted(items, key=lambda x: (x["release_year"], x["title"])),
            }
            for (cid, cname), items in franchises_map.items()
            if len(items) >= 2
        ]

        series_arcs = [
            {
                "tmdb_id": tid,
                "title": title,
                "seasons": sorted(seasons, key=lambda x: x["season_number"]),
            }
            for (tid, title), seasons in series_map.items()
            if len(seasons) >= 2
        ]

        return {
            "total_watched": int(watch_stats["total_watched"] or 0),
            "total_dropped": int(watch_stats["total_dropped"] or 0),
            "total_rated": len(all_scores),
            "average_score": round(sum(all_scores) / len(all_scores), 2) if all_scores else None,
            "genres": genres,
            "histogram": histogram,
            "franchises": franchises,
            "series_arcs": series_arcs,
            "directors": directors,
            "rules": rules,
            "ddd_presets": STARTER_DDD_PRESETS,
        }
