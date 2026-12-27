import logging
import re
import threading
import time
from datetime import datetime, timezone
from functools import partial

import requests
from pymongo.database import Database
from pypco import PCO

from planning_center_mcp.propresenter import PARSER_VERSION, lyrics_from_pro

log = logging.getLogger(__name__)

# A .pro is protobuf, whose second byte is a length and can itself be "<"
_MARKUP = re.compile(rb"\s*<[!?a-zA-Z]")


def _status(exc: Exception) -> int | None:
    return getattr(exc, "status_code", None)


def _earliest(a: str | None, b: str | None) -> str | None:
    """The older of two updated_after bounds, where None means everything."""
    return None if a is None or b is None else min(a, b)


class _Run:
    """One sync's failures: what to report, and which records are still owed a retry."""

    def __init__(self, owed: dict):
        self.plans = dict(owed.get("plans") or {})  # plan id -> service type id
        self.songs = set(owed.get("songs") or [])
        self.pro = set(owed.get("pro") or [])  # ids of songs whose .pro could not be read
        # service type id -> updated_after its plan listing still needs
        self.types = dict(owed.get("types") or {})
        self.errors = []
        self.summary = []  # stored where any signed-in user can read it, so no exception text
        self.blocked = False  # a whole phase failed, so last_sync must not move

    def error(self, what: str, detail, blocking: bool = False) -> None:
        status = _status(detail)
        self.errors.append(f"{what}: {detail}")
        self.summary.append(f"{what} (HTTP {status})" if status else what)
        self.blocked = self.blocked or blocking


class SyncManager:
    def __init__(self, db: Database, pco: PCO):
        self.db = db
        self.pco = pco
        self._lock = threading.Lock()

    def sync_all(self, full: bool = False) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"error": "A sync is already in progress. Try again later."}
        try:
            return self._sync_all(full=full)
        finally:
            self._lock.release()

    def _sync_all(self, full: bool = False) -> dict:
        start = time.time()
        # Taken before fetching, so changes made in PCO mid-sync are picked up next time
        started_at = datetime.now(timezone.utc).isoformat()
        last_sync = None if full else self.get_last_sync()
        stats = {"mode": "full" if last_sync is None else "incremental"}
        run = _Run(self.db.sync_meta.find_one({"_id": "failed"}) or {})
        for phase, fn in [
            ("service_types", lambda: self._sync_service_types(run)),
            ("plans", lambda: self._sync_plans(run, since=last_sync)),
            ("songs", lambda: self._sync_songs(run, since=last_sync)),
            # People come from plans, so a bad song or .pro file does not hold back the cleanup
            ("people", lambda: self._sync_people(
                prune=last_sync is None and not (run.blocked or run.types or run.plans))),
        ]:
            try:
                stats[phase] = fn()
            except Exception as e:
                log.exception("Sync phase '%s' failed", phase)
                stats[phase] = 0
                run.error(phase, e, blocking=True)
        self._record(run, started_at)
        stats["duration_seconds"] = round(time.time() - start, 1)
        if run.errors:
            stats["errors"] = run.errors
        return stats

    def _record(self, run: _Run, started_at: str) -> None:
        # The retry list is saved first, so last_sync never moves past a record it would lose
        self._save_failed(run)
        self._save_meta("last_attempt", timestamp=started_at, errors=run.summary[:20],
                        failed_count=len(run.types) + len(run.plans) + len(run.songs) + len(run.pro))
        if not run.blocked:
            self._save_meta("last_sync", timestamp=started_at)

    def _save_failed(self, run: _Run) -> None:
        self._save_meta("failed", types=run.types, plans=run.plans,
                        songs=sorted(run.songs), pro=sorted(run.pro))

    def _save_meta(self, key: str, **fields) -> None:
        self.db.sync_meta.update_one({"_id": key}, {"$set": fields}, upsert=True)

    def _sync_service_types(self, run: _Run) -> int:
        seen = []
        for st in self.pco.iterate("/services/v2/service_types"):
            st_id = st["data"]["id"]
            known = self.db.service_types.find_one({"_id": st_id})
            if known is None or known.get("inactive"):
                # A new or returning type needs all its plans. Saved before the upsert erases the evidence
                run.types[st_id] = None
                self._save_failed(run)
            self.db.service_types.update_one(
                {"_id": st_id},
                {"$set": {
                    "name": st["data"]["attributes"]["name"],
                    "frequency": st["data"]["attributes"].get("frequency"),
                    "last_plan_from": st["data"]["attributes"].get("last_plan_from"),
                    "raw_attributes": st["data"]["attributes"],
                    "inactive": False,
                }},
                upsert=True,
            )
            seen.append(st_id)
        # Marked, never deleted: a type can drop out of the listing (archived, lost access)
        # and PCO may not give its plan history back. An empty listing is not trusted.
        if seen:
            for gone in list(self.db.service_types.find({"_id": {"$nin": seen}}, {"_id": 1})):
                self.db.service_types.update_one({"_id": gone["_id"]}, {"$set": {"inactive": True}})
        return len(seen)

    def _fetch_teams_for_service_type(self, st_id: str) -> dict:
        teams = {}
        for team in self.pco.iterate(f"/services/v2/service_types/{st_id}/teams"):
            teams[team["data"]["id"]] = team["data"]["attributes"]["name"]
        return teams

    def _sync_plans(self, run: _Run, since: str | None = None) -> int:
        count = 0
        listed = set()
        service_types = {st["_id"]: st for st in self.db.service_types.find()}
        for st_id, st in service_types.items():
            if st.get("inactive"):
                run.types.pop(st_id, None)  # everything is fetched again if it returns
                continue
            seen = []
            failed = 0
            type_since = _earliest(since, run.types.get(st_id, since))
            try:
                teams_map = self._fetch_teams_for_service_type(st_id)
                params = {}
                if type_since:
                    params["filter"] = "updated_after"
                    params["updated_after"] = type_since
                for plan in self._listing(f"/services/v2/service_types/{st_id}/plans", **params):
                    seen.append(plan["id"])
                    if self._try_plan(run, st, plan["id"], plan, teams_map):
                        count += 1
                    else:
                        failed += 1
                run.types.pop(st_id, None)
                if since is None and seen and not failed:
                    found = self._reconcile(
                        self.db.plans, {"service_type_id": st_id}, seen, "/services/v2/plans/",
                        lambda plan_id, plan: self._try_plan(run, st, plan_id, plan, teams_map))
                    seen.extend(found)
                    count += sum(found.values())
            except Exception as e:
                log.exception("Plan sync failed for service type %s", st_id)
                # The type keeps its own bound, so one broken type does not hold back last_sync
                run.types[st_id] = type_since
                run.error(f"plans (service type {st_id})", e)
            listed.update(seen)
        return count + self._retry_plans(run, service_types, listed)

    def _try_plan(self, run: _Run, service_type: dict, plan_id: str, plan: dict, teams_map: dict) -> bool:
        try:
            self._store_plan(service_type, plan, teams_map)
        except Exception as e:
            log.exception("Sync failed for plan %s", plan_id)
            run.plans[plan_id] = service_type["_id"]
            run.error(f"plan {plan_id}", e)
            return False
        run.plans.pop(plan_id, None)
        return True

    def _retry_plans(self, run: _Run, service_types: dict, listed: set) -> int:
        count = 0
        for plan_id, st_id in list(run.plans.items()):
            if plan_id in listed:
                continue
            try:
                plan = self.pco.get(f"/services/v2/service_types/{st_id}/plans/{plan_id}")["data"]
                teams_map = self._fetch_teams_for_service_type(st_id)
            except Exception as e:
                if _status(e) == 404:
                    del run.plans[plan_id]
                else:
                    run.error(f"plan {plan_id}", e)
                continue
            count += self._try_plan(run, service_types[st_id], plan_id, plan, teams_map)
        return count

    def _store_plan(self, service_type: dict, plan: dict, teams_map: dict) -> None:
        plan_id = plan["id"]
        attrs = plan["attributes"]
        items = self._fetch_plan_items(plan_id)
        team_members = self._fetch_plan_team_members(plan_id, teams_map)
        self.db.plans.update_one(
            {"_id": plan_id},
            {"$set": {
                "service_type_id": service_type["_id"],
                "service_type_name": service_type["name"],
                "title": attrs.get("title"),
                "dates": attrs.get("dates"),
                "sort_date": attrs.get("sort_date"),
                "series_title": attrs.get("series_title"),
                "created_at": attrs.get("created_at"),
                "updated_at": attrs.get("updated_at"),
                "items": items,
                "team_members": team_members,
                "raw_attributes": attrs,
            }},
            upsert=True,
        )

    def _listing(self, url: str, **params):
        """Each row of a collection once, listing it again if fewer came back than PCO counted.

        Offset paging skips a row when an earlier one is removed mid-listing.
        """
        meta = (self.pco.get(url, per_page=1, **params) or {}).get("meta") or {}
        total = meta.get("total_count") or 0
        seen = set()
        for _ in range(2):
            for row in self.pco.iterate(url, **params):
                if row["data"]["id"] not in seen:
                    seen.add(row["data"]["id"])
                    yield row["data"]
            if len(seen) >= total:
                return

    def _reconcile(self, collection, scope: dict, seen: list, url: str, store) -> dict:
        """Settle the cached records a full listing did not return.

        Those PCO answers 404 for are deleted. The rest were skipped by the paging
        and are stored; returns {id: whether storing worked}.
        """
        found = {}
        for doc in list(collection.find({**scope, "_id": {"$nin": seen}}, {"_id": 1})):
            try:
                record = self.pco.get(url + doc["_id"])["data"]
            except Exception as e:
                if _status(e) == 404:
                    collection.delete_many({"_id": doc["_id"]})
                else:
                    log.warning("Keeping %s, could not confirm it is gone: %s", url + doc["_id"], e)
                continue
            found[doc["_id"]] = store(doc["_id"], record)
        return found

    def _fetch_plan_items(self, plan_id: str) -> list:
        items = []
        for item in self.pco.iterate(f"/services/v2/plans/{plan_id}/items"):
            attrs = item["data"]["attributes"]
            song_rel = item["data"].get("relationships", {}).get("song", {}).get("data")
            song_id = song_rel["id"] if song_rel else None
            items.append({
                "id": item["data"]["id"],
                "title": attrs.get("title"),
                "item_type": attrs.get("item_type"),
                "song_id": song_id,
                "sequence": attrs.get("sequence"),
                "service_position": attrs.get("service_position"),
                "key_name": attrs.get("key_name"),
                "length": attrs.get("length"),
            })
        return items

    def _fetch_plan_team_members(self, plan_id: str, teams_map: dict) -> list:
        members = []
        for tm in self.pco.iterate(f"/services/v2/plans/{plan_id}/team_members"):
            attrs = tm["data"]["attributes"]
            team_rel = tm["data"].get("relationships", {}).get("team", {}).get("data")
            team_id = team_rel["id"] if team_rel else None
            person_rel = tm["data"].get("relationships", {}).get("person", {}).get("data")
            members.append({
                "id": tm["data"]["id"],
                "person_id": person_rel["id"] if person_rel else None,
                "name": attrs.get("name"),
                "status": attrs.get("status"),
                "team_name": teams_map.get(team_id) if team_id else None,
                "position_name": attrs.get("team_position_name"),
            })
        return members

    def _sync_songs(self, run: _Run, since: str | None = None) -> int:
        seen = []
        failed = 0
        params = {}
        if since:
            params["filter"] = "updated_after"
            params["updated_after"] = since
        for song in self._listing("/services/v2/songs", **params):
            seen.append(song["id"])
            if not self._try_song(run, song["id"], song):
                failed += 1
        count = len(seen) - failed
        if since is None and seen and not failed:
            found = self._reconcile(self.db.songs, {}, seen, "/services/v2/songs/",
                                    partial(self._try_song, run))
            seen.extend(found)
            count += sum(found.values())
        return count + self._retry_songs(run, set(seen))

    def _try_song(self, run: _Run, song_id: str, song: dict) -> bool:
        try:
            self._store_song(run, song)
        except Exception as e:
            log.exception("Sync failed for song %s", song_id)
            run.songs.add(song_id)
            run.error(f"song {song_id}", e)
            return False
        run.songs.discard(song_id)
        return True

    def _store_song(self, run: _Run, song: dict) -> None:
        song_id = song["id"]
        attrs = song["attributes"]

        arrangements = self._fetch_song_arrangements(song_id)
        schedules = self._fetch_song_schedules(song_id)
        tags = self._fetch_song_tags(song_id)
        pro_lyrics, pro_failure = self._fetch_pro_lyrics(song_id)

        self.db.songs.update_one(
            {"_id": song_id},
            {"$set": {
                "title": attrs.get("title"),
                "author": attrs.get("author"),
                "ccli_number": attrs.get("ccli_number"),
                "copyright": attrs.get("copyright"),
                "created_at": attrs.get("created_at"),
                "updated_at": attrs.get("updated_at"),
                "last_scheduled_at": attrs.get("last_scheduled_at"),
                "arrangements": arrangements,
                "schedules": schedules,
                "tags": tags,
                "pro_lyrics": pro_lyrics,
                "raw_attributes": attrs,
            }},
            upsert=True,
        )
        self._note_pro(run, song_id, pro_failure)

    def _note_pro(self, run: _Run, song_id: str, failure: str | None) -> None:
        if failure:
            run.pro.add(song_id)
            run.error(f"pro lyrics for song {song_id}", failure)
        else:
            run.pro.discard(song_id)

    def _retry_songs(self, run: _Run, listed: set) -> int:
        count = 0
        retried = run.songs - listed
        for song_id in sorted(retried):
            try:
                song = self.pco.get(f"/services/v2/songs/{song_id}")["data"]
            except Exception as e:
                if _status(e) == 404:
                    run.songs.discard(song_id)
                    run.pro.discard(song_id)
                else:
                    run.error(f"song {song_id}", e)
                continue
            count += self._try_song(run, song_id, song)
        for song_id in sorted(run.pro - listed - retried):
            try:
                pro_lyrics, failure = self._fetch_pro_lyrics(song_id)
                if not failure:
                    self.db.songs.update_one({"_id": song_id}, {"$set": {"pro_lyrics": pro_lyrics}})
            except Exception as e:
                if _status(e) == 404:
                    run.pro.discard(song_id)
                else:
                    run.error(f"pro lyrics for song {song_id}", e)
                continue
            self._note_pro(run, song_id, failure)
        return count

    def _fetch_song_arrangements(self, song_id: str) -> list:
        arrangements = []
        for arr in self.pco.iterate(f"/services/v2/songs/{song_id}/arrangements"):
            attrs = arr["data"]["attributes"]
            arrangements.append({
                "id": arr["data"]["id"],
                "name": attrs.get("name"),
                "bpm": attrs.get("bpm"),
                "meter": attrs.get("meter"),
                "length": attrs.get("length"),
                "has_chords": attrs.get("has_chords"),
                "lyrics": attrs.get("lyrics"),
            })
        return arrangements

    def _fetch_pro_lyrics(self, song_id: str) -> tuple[dict | None, str | None]:
        """(Slide text from the song's ProPresenter attachment, why it could not be read).

        Many songs carry no lyrics in PCO itself but do have a `.pro` file.
        The download is skipped while the stored copy matches the attachment
        PCO reports, so only new or changed files cost a request.
        """
        attachment = None
        for att in self.pco.iterate(f"/services/v2/songs/{song_id}/attachments"):
            attrs = att["data"]["attributes"]
            if (attrs.get("filename") or "").lower().endswith(".pro"):
                attachment = (att["data"]["id"], attrs)
                break
        if not attachment:
            return None, None

        attachment_id, attrs = attachment
        stored = (self.db.songs.find_one({"_id": song_id}, {"pro_lyrics": 1}) or {}).get("pro_lyrics")
        if (stored and stored.get("attachment_id") == attachment_id
                and stored.get("updated_at") == attrs.get("updated_at")
                and stored.get("parser_version") == PARSER_VERSION):
            return stored, None

        try:
            opened = self.pco.post(f"/services/v2/attachments/{attachment_id}/open")
            url = opened["data"]["attributes"]["attachment_url"]
            download = requests.get(url, timeout=60)
            download.raise_for_status()
            # A login or error page, or an empty body, can arrive with a 200
            if not download.content.strip() or _MARKUP.match(download.content):
                raise ValueError("response is not a ProPresenter file")
            text = lyrics_from_pro(download.content)
        except Exception as exc:
            log.warning("ProPresenter lyrics unavailable for song %s: %s", song_id, exc)
            # PCO can never open a few files (422), and a 404 is gone: nothing to retry
            if _status(exc) in (404, 422):
                return stored, None
            # A download error's message carries the signed file URL, so report only the status
            status = _status(exc) or getattr(getattr(exc, "response", None), "status_code", None)
            return stored, f"HTTP {status}" if status else "download failed"
        if not text and stored and stored.get("text"):
            log.warning("ProPresenter file for song %s has no text; keeping the stored lyrics", song_id)
            return stored, None

        return {
            "text": text,
            "attachment_id": attachment_id,
            "filename": attrs.get("filename"),
            "updated_at": attrs.get("updated_at"),
            "parser_version": PARSER_VERSION,
        }, None

    def _fetch_song_tags(self, song_id: str) -> list:
        tags = []
        for tag in self.pco.iterate(f"/services/v2/songs/{song_id}/tags"):
            name = tag["data"]["attributes"].get("name")
            if name:
                tags.append(name)
        return tags

    def _fetch_song_schedules(self, song_id: str) -> list:
        schedules = []
        for sched in self.pco.iterate(
            f"/services/v2/songs/{song_id}/song_schedules",
            order="-plan_sort_date",
        ):
            attrs = sched["data"]["attributes"]
            schedules.append({
                "id": sched["data"]["id"],
                "plan_sort_date": attrs.get("plan_sort_date"),
                "service_type_name": attrs.get("service_type_name"),
                "plan_dates": attrs.get("plan_dates"),
            })
        return schedules

    def _sync_people(self, prune: bool = False) -> int:
        count = 0
        seen_ids = set()
        for plan in self.db.plans.find({"team_members": {"$ne": []}}):
            for tm in plan.get("team_members", []):
                person_id = tm.get("person_id")
                if not person_id or person_id in seen_ids:
                    continue
                seen_ids.add(person_id)
                self.db.people.update_one(
                    {"_id": person_id},
                    {"$set": {
                        "name": tm["name"],
                    }},
                    upsert=True,
                )
                count += 1
        # Also clears documents an earlier release keyed on the assignment id
        if prune and seen_ids:
            self.db.people.delete_many({"_id": {"$nin": list(seen_ids)}})
        return count

    def get_last_sync(self) -> str | None:
        meta = self.db.sync_meta.find_one({"_id": "last_sync"})
        return meta["timestamp"] if meta else None
