import re
from collections import Counter
from datetime import date, datetime, timezone, timedelta

from pymongo.database import Database

CONFIRMED = ["C", "confirmed"]
DECLINED = ["D", "declined"]


def _months_ago(months: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()


def _date_range(months: int, start_date: str | None, end_date: str | None) -> dict:
    """Condition on sort_date. Either bound may be omitted; a date-only end_date is inclusive."""
    condition = {"$gte": start_date or _months_ago(months)}
    if end_date and len(end_date) == 10:
        try:
            # sort_date is a full timestamp, which sorts after the bare date of the same day
            condition["$lt"] = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
            return condition
        except (ValueError, OverflowError):
            pass
    condition["$lte"] = end_date or datetime.now(timezone.utc).isoformat()
    return condition


def period_label(months: int, start_date: str | None = None, end_date: str | None = None) -> str:
    """Describe the range the reports query for the same arguments."""
    if start_date:
        return f"{start_date} to {end_date or 'now'}"
    if end_date:
        return f"{_months_ago(months)[:10]} to {end_date}"
    return f"last {months} months"


def _last_played() -> dict:
    """$group accumulator for the newest plan date that is not in the future."""
    now = datetime.now(timezone.utc).isoformat()
    return {"$max": {"$cond": [{"$lte": ["$sort_date", now]}, "$sort_date", None]}}


def _name_matches(text: str) -> tuple[dict, dict]:
    """Case-insensitive conditions for text: the whole value, then any substring."""
    escaped = re.escape(text)
    return ({"$regex": f"^{escaped}$", "$options": "i"},
            {"$regex": escaped, "$options": "i"})


def _find_song(db: Database, title: str) -> dict | None:
    exact, partial = _name_matches(title)
    return db.songs.find_one({"title": exact}) or db.songs.find_one({"title": partial})


def _service_type_match(db: Database, name: str) -> dict:
    """The service type called name, or failing that every type containing it."""
    exact, partial = _name_matches(name)
    return exact if db.plans.find_one({"service_type_name": exact}, {"_id": 1}) else partial


def song_usage(db: Database, months: int = 3, service_type_ids: list[str] | None = None,
               start_date: str | None = None, end_date: str | None = None,
               tags: list[str] | None = None) -> list[dict]:
    match_filter = {"sort_date": _date_range(months, start_date, end_date)}
    if service_type_ids:
        match_filter["service_type_id"] = {"$in": service_type_ids}

    item_match = {"items.song_id": {"$ne": None}}
    if tags:
        tag_song_ids = db.songs.distinct("_id", {"tags": {"$in": tags}})
        item_match["items.song_id"] = {"$ne": None, "$in": tag_song_ids}

    pipeline = [
        {"$match": match_filter},
        {"$unwind": "$items"},
        {"$match": item_match},
        {"$group": {
            "_id": {"$toLower": "$items.title"},
            "title": {"$first": "$items.title"},
            "song_id": {"$first": "$items.song_id"},
            "count": {"$sum": 1},
            "last_played": {"$max": "$sort_date"},
        }},
        {"$sort": {"count": -1}},
    ]
    results = list(db.plans.aggregate(pipeline))
    song_ids = [r["song_id"] for r in results if r.get("song_id")]
    tag_map = {
        s["_id"]: s.get("tags", [])
        for s in db.songs.find({"_id": {"$in": song_ids}}, {"tags": 1})
    }
    return [
        {
            "title": r["title"],
            "count": r["count"],
            "last_played": r["last_played"][:10] if r.get("last_played") else None,
            "tags": tag_map.get(r.get("song_id"), []),
        }
        for r in results
    ]


def volunteer_activity(db: Database, months: int = 3, service_type_ids: list[str] | None = None,
                       start_date: str | None = None, end_date: str | None = None,
                       team_names: list[str] | None = None) -> list[dict]:
    match_filter = {"sort_date": _date_range(months, start_date, end_date)}
    if service_type_ids:
        match_filter["service_type_id"] = {"$in": service_type_ids}

    team_match = {"team_members.status": {"$in": CONFIRMED}}
    if team_names:
        team_match["team_members.team_name"] = {"$in": team_names}

    pipeline = [
        {"$match": match_filter},
        {"$unwind": "$team_members"},
        {"$match": team_match},
        {"$group": {
            "_id": "$team_members.name",
            "plans": {"$addToSet": "$_id"},
            "teams": {"$addToSet": "$team_members.team_name"},
        }},
        {"$project": {"count": {"$size": "$plans"}, "teams": 1}},
        {"$sort": {"count": -1}},
    ]
    results = list(db.plans.aggregate(pipeline))
    return [
        {
            "name": r["_id"],
            "teams": ", ".join(sorted(t for t in r["teams"] if t)),
            "count": r["count"],
        }
        for r in results
    ]


def team_names_list(db: Database) -> list[str]:
    return sorted(
        name for name in db.plans.distinct("team_members.team_name") if name
    )


def song_tags_list(db: Database) -> list[str]:
    return sorted(t for t in db.songs.distinct("tags") if t)


def songs_by_tags(db: Database, tags: list[str], match_all: bool = True) -> list[dict]:
    """Songs carrying the given tags — all of them, or any when match_all is False."""
    if not tags:
        return []
    query = {"tags": {"$all": tags} if match_all else {"$in": tags}}
    return sorted(
        ({"song_id": s["_id"], "title": s.get("title"), "tags": s.get("tags", []),
          "last_scheduled_at": s.get("last_scheduled_at")}
         for s in db.songs.find(query, {"title": 1, "tags": 1, "last_scheduled_at": 1})),
        key=lambda s: (s["title"] or "").lower(),
    )


def search_lyrics(db: Database, terms: list[str], exclude_tags: list[str] | None = None,
                  include_hidden: bool = False, limit: int = 50) -> list[dict]:
    """Songs whose lyrics or themes contain any of `terms`.

    Each term matches as a word prefix, so "joy" also finds "joyful" and
    "rejoic" finds "rejoicing".
    """
    if not terms:
        return []
    pattern = re.compile(
        r"\b(" + "|".join(re.escape(t) for t in terms) + r")\w*", re.IGNORECASE
    )

    query = {"$or": [
        {"arrangements.lyrics": {"$regex": pattern}},
        {"pro_lyrics.text": {"$regex": pattern}},
        {"raw_attributes.themes": {"$regex": pattern}},
    ]}
    if exclude_tags:
        query["tags"] = {"$nin": exclude_tags}
    if not include_hidden:
        query["raw_attributes.hidden"] = {"$ne": True}

    results = []
    for song in db.songs.find(query):
        sources = [("pco", arr.get("lyrics") or "") for arr in song.get("arrangements", [])]
        sources.append(("propresenter", (song.get("pro_lyrics") or {}).get("text") or ""))

        lines, count, matched_in = [], 0, []
        for source, text in sources:
            for line in text.splitlines():
                hits = pattern.findall(line)
                if not hits:
                    continue
                count += len(hits)
                if source not in matched_in:
                    matched_in.append(source)
                line = line.strip()
                if line not in lines:
                    lines.append(line)
        results.append({
            "song_id": song["_id"],
            "title": song.get("title"),
            "tags": song.get("tags", []),
            "themes": (song.get("raw_attributes") or {}).get("themes"),
            "match_count": count,
            "matching_lines": lines[:10],
            "matched_in": matched_in or ["themes"],
        })

    results.sort(key=lambda r: r["match_count"], reverse=True)
    return results[:limit]


def songs_missing_lyrics(db: Database) -> list[dict]:
    """Songs with no lyrics from PCO or ProPresenter — the blind spot in any search."""
    songs = db.songs.find(
        {"arrangements": {"$not": {"$elemMatch": {"lyrics": {"$nin": [None, ""]}}}},
         "pro_lyrics.text": {"$in": [None, ""]}},
        {"title": 1, "tags": 1},
    )
    return sorted(
        ({"song_id": s["_id"], "title": s.get("title"), "tags": s.get("tags", [])}
         for s in songs),
        key=lambda s: (s["title"] or "").lower(),
    )


def service_plans(db: Database, service_type_name: str, count: int = 5) -> list[dict]:
    now = datetime.now(timezone.utc).isoformat()
    plans = list(
        db.plans.find(
            {
                "service_type_name": _service_type_match(db, service_type_name),
                "sort_date": {"$lte": now},
            },
            sort=[("sort_date", -1)],
            limit=count,
        )
    )
    return [
        {
            "date": p.get("dates") or (p.get("sort_date", "?")[:10]),
            "title": p.get("title") or "Untitled",
            "items": [
                {
                    "title": i["title"],
                    "key_name": i.get("key_name"),
                }
                for i in p.get("items", []) if i.get("song_id")
            ],
            "team_members": [
                {
                    "name": m["name"],
                    "position_name": m.get("position_name"),
                    "status": m.get("status"),
                }
                for m in p.get("team_members", [])
            ],
        }
        for p in plans
    ]


def song_detail(db: Database, title: str) -> dict | None:
    song = _find_song(db, title)
    if not song:
        return None

    song_id = song["_id"]
    schedule_pipeline = [
        {"$unwind": "$items"},
        {"$match": {"items.song_id": song_id}},
        {"$project": {
            "date": "$sort_date",
            "service_type_name": "$service_type_name",
            "key_name": "$items.key_name",
        }},
        {"$sort": {"date": -1}},
    ]
    schedules = list(db.plans.aggregate(schedule_pipeline))
    key_counts = Counter(s["key_name"] for s in schedules if s.get("key_name"))

    return {
        "title": song["title"],
        "author": song.get("author"),
        "ccli_number": song.get("ccli_number"),
        "tags": song.get("tags", []),
        "arrangements": [
            {
                "name": a["name"],
                "bpm": a.get("bpm"),
                "meter": a.get("meter"),
            }
            for a in song.get("arrangements", [])
        ],
        "key_counts": [{"key": key, "count": n} for key, n in key_counts.most_common()],
        "schedules": [
            {
                "date": s["date"][:10] if s.get("date") else None,
                "service_type_name": s.get("service_type_name"),
                "key_name": s.get("key_name"),
            }
            for s in schedules
        ],
    }


def upcoming_services(db: Database, weeks: int = 4) -> list[dict]:
    now = datetime.now(timezone.utc).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(weeks=weeks)).isoformat()

    plans = list(
        db.plans.find(
            {"sort_date": {"$gte": now, "$lte": future}},
            sort=[("sort_date", 1)],
        )
    )

    result = []
    for plan in plans:
        members = plan.get("team_members", [])
        confirmed = [m for m in members if m.get("status") in CONFIRMED]
        pending = [m for m in members if m.get("status") not in CONFIRMED + DECLINED]
        declined = [m for m in members if m.get("status") in DECLINED]

        result.append({
            "date": plan.get("dates") or (plan.get("sort_date", "?")[:10]),
            "service_type": plan.get("service_type_name", ""),
            "confirmed": [{"name": m["name"], "position": m.get("position_name", "?")} for m in confirmed],
            "pending": [{"name": m["name"], "position": m.get("position_name", "?")} for m in pending],
            "declined": [{"name": m["name"]} for m in declined],
        })
    return result


def service_types_list(db: Database) -> list[dict]:
    return [
        {"id": st["_id"], "name": st["name"]}
        for st in db.service_types.find()
    ]


def sync_status(db: Database) -> dict:
    meta = db.sync_meta.find_one({"_id": "last_sync"})
    attempt = db.sync_meta.find_one({"_id": "last_attempt"}) or {}
    return {
        "last_sync": meta["timestamp"] if meta else None,
        "last_attempt": attempt.get("timestamp"),
        "errors": attempt.get("errors", []),
        "failed_count": attempt.get("failed_count", 0),
    }


def person_song_keys(db: Database, person_name: str,
                     role: str | None = None,
                     months: int | None = None,
                     song_title: str | None = None) -> dict:
    member_filter: dict = {"name": {"$regex": re.escape(person_name), "$options": "i"},
                           "status": {"$nin": DECLINED}}
    if role:
        member_filter["position_name"] = {"$regex": re.escape(role), "$options": "i"}

    match: dict = {"team_members": {"$elemMatch": member_filter}}
    if months:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()
        match["sort_date"] = {"$gte": cutoff}

    item_match: dict = {
        "items.song_id": {"$ne": None},
        "items.key_name": {"$nin": [None, ""]},
    }
    if song_title:
        item_match["items.title"] = {"$regex": re.escape(song_title), "$options": "i"}

    pipeline = [
        {"$match": match},
        {"$unwind": "$items"},
        {"$match": item_match},
        {"$group": {"_id": "$items.key_name", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$project": {"_id": 0, "key": "$_id", "count": 1}},
    ]
    keys = list(db.plans.aggregate(pipeline))
    return {"person": person_name, "role": role, "song_title": song_title, "keys": keys}


def songs_not_played(db: Database, months: int = 6, min_total_plays: int = 2) -> list[dict]:
    now = datetime.now(timezone.utc).isoformat()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()
    pipeline = [
        {"$unwind": "$items"},
        {"$match": {"items.song_id": {"$ne": None}}},
        {"$group": {
            "_id": "$items.song_id",
            "title": {"$first": "$items.title"},
            "total_plays": {"$sum": 1},
            "last_played": {"$max": "$sort_date"},
            "recent_plays": {"$sum": {"$cond": [{"$gte": ["$sort_date", cutoff]}, 1, 0]}},
        }},
        {"$match": {"total_plays": {"$gte": min_total_plays}, "recent_plays": 0}},
        {"$sort": {"last_played": -1}},
        {"$project": {"_id": 0, "title": 1, "total_plays": 1, "last_played": 1}},
    ]
    results = list(db.plans.aggregate(pipeline))
    return [
        {
            "title": r["title"],
            "total_plays": r["total_plays"],
            "last_played": r["last_played"][:10] if r.get("last_played") else None,
        }
        for r in results
    ]


def songs_by_key(db: Database, key_name: str) -> list[dict]:
    pipeline = [
        {"$unwind": "$items"},
        {"$match": {
            "items.song_id": {"$ne": None},
            "items.key_name": {"$regex": f"^{re.escape(key_name)}$", "$options": "i"},
        }},
        {"$group": {
            "_id": "$items.song_id",
            "title": {"$first": "$items.title"},
            "count": {"$sum": 1},
            "last_played": _last_played(),
        }},
        {"$sort": {"count": -1}},
        {"$project": {"_id": 0, "title": 1, "count": 1, "last_played": 1}},
    ]
    results = list(db.plans.aggregate(pipeline))
    return [
        {
            "title": r["title"],
            "times_in_this_key": r["count"],
            "last_played": r["last_played"][:10] if r.get("last_played") else None,
        }
        for r in results
    ]


def person_song_preferences(db: Database, person_name: str,
                             role: str | None = None,
                             months: int | None = None) -> dict:
    member_filter: dict = {"name": {"$regex": re.escape(person_name), "$options": "i"},
                           "status": {"$nin": DECLINED}}
    if role:
        member_filter["position_name"] = {"$regex": re.escape(role), "$options": "i"}
    match: dict = {"team_members": {"$elemMatch": member_filter}}
    if months:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()
        match["sort_date"] = {"$gte": cutoff}
    pipeline = [
        {"$match": match},
        {"$unwind": "$items"},
        {"$match": {"items.song_id": {"$ne": None}}},
        {"$group": {
            "_id": "$items.song_id",
            "title": {"$first": "$items.title"},
            "count": {"$sum": 1},
            "last_played": _last_played(),
        }},
        {"$sort": {"count": -1}},
        {"$project": {"_id": 0, "title": 1, "count": 1, "last_played": 1}},
    ]
    results = list(db.plans.aggregate(pipeline))
    return {
        "person": person_name,
        "role": role,
        "songs": [
            {
                "title": r["title"],
                "count": r["count"],
                "last_played": r["last_played"][:10] if r.get("last_played") else None,
            }
            for r in results
        ],
    }


def songs_played_together(db: Database, title: str, limit: int = 10) -> dict | None:
    song = _find_song(db, title)
    if not song:
        return None
    song_id = song["_id"]
    plan_ids = [p["_id"] for p in db.plans.find({"items.song_id": song_id}, {"_id": 1})]
    if not plan_ids:
        return {"title": song["title"], "co_songs": []}
    pipeline = [
        {"$match": {"_id": {"$in": plan_ids}}},
        {"$unwind": "$items"},
        {"$match": {"items.song_id": {"$nin": [None, song_id]}}},
        {"$group": {
            "_id": "$items.song_id",
            "title": {"$first": "$items.title"},
            "count": {"$sum": 1},
        }},
        {"$sort": {"count": -1}},
        {"$limit": limit},
        {"$project": {"_id": 0, "title": 1, "count": 1}},
    ]
    return {"title": song["title"], "co_songs": list(db.plans.aggregate(pipeline))}


def service_position_patterns(db: Database, position: str = "intro", limit: int = 15) -> list[dict]:
    pipeline = [
        {"$unwind": "$items"},
        {"$match": {
            "items.song_id": {"$ne": None},
            "items.service_position": {"$regex": re.escape(position), "$options": "i"},
        }},
        {"$group": {
            "_id": "$items.song_id",
            "title": {"$first": "$items.title"},
            "count": {"$sum": 1},
        }},
        {"$sort": {"count": -1}},
        {"$limit": limit},
        {"$project": {"_id": 0, "title": 1, "count": 1}},
    ]
    return list(db.plans.aggregate(pipeline))


def service_bpm_flow(db: Database, service_type_name: str | None = None, count: int = 10) -> list[dict]:
    match: dict = {"sort_date": {"$lte": datetime.now(timezone.utc).isoformat()}}
    if service_type_name:
        match["service_type_name"] = _service_type_match(db, service_type_name)
    plans = list(db.plans.find(match, sort=[("sort_date", -1)], limit=count))
    result = []
    for plan in plans:
        songs_bpm = []
        for item in sorted(plan.get("items", []), key=lambda x: x.get("sequence") or 0):
            if not item.get("song_id"):
                continue
            song = db.songs.find_one({"_id": item["song_id"]}, {"arrangements": 1})
            bpm = next(
                (a["bpm"] for a in (song or {}).get("arrangements", []) if a.get("bpm")),
                None,
            )
            songs_bpm.append({"title": item["title"], "bpm": bpm, "key": item.get("key_name")})
        if songs_bpm:
            result.append({
                "date": plan["sort_date"][:10],
                "service_type": plan.get("service_type_name"),
                "songs": songs_bpm,
            })
    return result


def song_retirement_candidates(db: Database, active_months: int = 12,
                                inactive_months: int = 6, min_plays: int = 3) -> list[dict]:
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=inactive_months * 30)).isoformat()
    old_cutoff = (datetime.now(timezone.utc) - timedelta(days=active_months * 30)).isoformat()
    old_pipeline = [
        {"$match": {"sort_date": {"$gte": old_cutoff, "$lt": recent_cutoff}}},
        {"$unwind": "$items"},
        {"$match": {"items.song_id": {"$ne": None}}},
        {"$group": {
            "_id": "$items.song_id",
            "title": {"$first": "$items.title"},
            "old_plays": {"$sum": 1},
        }},
        {"$match": {"old_plays": {"$gte": min_plays}}},
    ]
    old_songs = {r["_id"]: r for r in db.plans.aggregate(old_pipeline)}
    recent_ids = {
        r["_id"] for r in db.plans.aggregate([
            {"$match": {"sort_date": {"$gte": recent_cutoff}}},
            {"$unwind": "$items"},
            {"$match": {"items.song_id": {"$ne": None}}},
            {"$group": {"_id": "$items.song_id"}},
        ])
    }
    candidates = [
        {"title": v["title"], "plays_before": v["old_plays"]}
        for k, v in old_songs.items()
        if k not in recent_ids
    ]
    candidates.sort(key=lambda x: x["plays_before"], reverse=True)
    return candidates


def volunteer_decline_patterns(db: Database, months: int = 3, min_declines: int = 2) -> list[dict]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=months * 30)).isoformat()
    pipeline = [
        {"$match": {"sort_date": {"$gte": cutoff}}},
        {"$unwind": "$team_members"},
        {"$group": {
            "_id": "$team_members.name",
            "declined": {"$sum": {"$cond": [
                {"$in": ["$team_members.status", ["D", "declined"]]}, 1, 0,
            ]}},
            "confirmed": {"$sum": {"$cond": [
                {"$in": ["$team_members.status", ["C", "confirmed"]]}, 1, 0,
            ]}},
            "total": {"$sum": 1},
        }},
        {"$match": {"declined": {"$gte": min_declines}}},
        {"$sort": {"declined": -1}},
        {"$project": {
            "_id": 0,
            "name": "$_id",
            "declined": 1,
            "confirmed": 1,
            "total": 1,
            "decline_rate": {"$round": [{"$divide": ["$declined", "$total"]}, 2]},
        }},
    ]
    return list(db.plans.aggregate(pipeline))


def song_key_usage(db: Database, months: int = 6,
                   start_date: str | None = None,
                   end_date: str | None = None) -> list[dict]:
    pipeline = [
        {"$match": {"sort_date": _date_range(months, start_date, end_date)}},
        {"$unwind": "$items"},
        {"$match": {
            "items.song_id": {"$ne": None},
            "items.key_name": {"$nin": [None, ""]},
        }},
        {"$group": {"_id": "$items.key_name", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$project": {"_id": 0, "key": "$_id", "count": 1}},
    ]
    return list(db.plans.aggregate(pipeline))



