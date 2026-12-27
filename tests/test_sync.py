import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from pypco.exceptions import PCORequestException

from planning_center_mcp.sync import SyncManager


def _make_sync_manager():
    db = MagicMock()
    db.sync_meta.find_one.return_value = None
    pco = MagicMock()
    pco.get.return_value = {}
    pco.iterate.return_value = iter([])
    return SyncManager(db, pco)


class TestSyncLock:
    def test_rejects_concurrent_sync(self):
        mgr = _make_sync_manager()
        # Acquire the lock manually to simulate an in-progress sync
        mgr._lock.acquire()
        try:
            result = mgr.sync_all()
            assert "error" in result
            assert "already in progress" in result["error"]
        finally:
            mgr._lock.release()

    def test_allows_sync_after_previous_completes(self):
        mgr = _make_sync_manager()
        result1 = mgr.sync_all()
        assert "error" not in result1
        result2 = mgr.sync_all()
        assert "error" not in result2

    def test_full_sync_ignores_last_sync(self):
        mgr = _make_sync_manager()
        mgr.db.sync_meta.find_one.return_value = {"_id": "last_sync", "timestamp": "2024-01-01"}
        result = mgr.sync_all(full=True)
        assert result["mode"] == "full"

    def test_incremental_sync_uses_last_sync(self):
        mgr = _make_sync_manager()
        mgr.db.sync_meta.find_one.return_value = {"_id": "last_sync", "timestamp": "2024-01-01"}
        result = mgr.sync_all(full=False)
        assert result["mode"] == "incremental"

    def test_records_duration(self):
        mgr = _make_sync_manager()
        result = mgr.sync_all()
        assert "duration_seconds" in result
        assert isinstance(result["duration_seconds"], float)

    def test_captures_phase_errors(self):
        mgr = _make_sync_manager()
        mgr.pco.iterate.side_effect = RuntimeError("API down")
        result = mgr.sync_all()
        assert "errors" in result
        assert any("API down" in e for e in result["errors"])


class TestLastSync:
    def test_stamped_with_the_start_of_an_error_free_sync(self):
        mgr = _make_sync_manager()
        seen_at = []

        def iterate(url, **kwargs):
            seen_at.append(datetime.now(timezone.utc).isoformat())
            return iter([])

        mgr.pco.iterate.side_effect = iterate
        mgr.sync_all()
        stamp = mgr.db.sync_meta.update_one.call_args.args[1]["$set"]["timestamp"]
        assert stamp <= seen_at[0]

    def test_not_advanced_when_a_phase_fails(self):
        mgr = _make_sync_manager()
        mgr.pco.iterate.side_effect = RuntimeError("API down")
        mgr.sync_all()
        saved = [c.args[0]["_id"] for c in mgr.db.sync_meta.update_one.call_args_list]
        assert "last_sync" not in saved and "last_attempt" in saved


def _rec(rec_id, relationships=None, **attributes):
    return {"data": {"id": rec_id, "attributes": attributes, "relationships": relationships or {}}}


def _manager(listings, service_types=("1", "2"), last_sync=None):
    """A manager whose PCO answers by URL suffix; an Exception value is raised."""
    db, pco = MagicMock(), MagicMock()
    db.sync_meta.find_one.return_value = {"timestamp": last_sync} if last_sync else None
    db.service_types.find.return_value = [{"_id": i, "name": f"Type {i}"} for i in service_types]
    db.service_types.find_one.return_value = {}
    db.songs.find_one.return_value = None
    db.plans.find.return_value = []

    def iterate(url, **kwargs):
        matches = [key for key in listings if url.endswith(key)]
        if not matches:
            return iter([])
        value = listings[max(matches, key=len)]
        if isinstance(value, Exception):
            raise value
        return iter(value)

    pco.iterate.side_effect = iterate
    pco.get.return_value = {}
    return SyncManager(db, pco)


_TYPES = [_rec("1", name="Type 1"), _rec("2", name="Type 2")]


class TestServiceTypes:
    def test_one_failing_type_does_not_stop_the_others(self):
        mgr = _manager({
            "/service_types": _TYPES,
            "/service_types/1/teams": RuntimeError("404"),
            "/service_types/2/plans": [_rec("p2")],
        })
        result = mgr.sync_all()
        assert result["plans"] == 1
        assert result["errors"] == ["plans (service type 1): 404"]

    def test_unlisted_types_are_marked_inactive_and_keep_their_plans(self):
        pco = _Pco({"/service_types": [_TYPES[0]], "/service_types/2/plans": [_rec("new")]})
        mgr = _memory_sync(
            pco, service_types=[{"_id": "1", "name": "Type 1"}, {"_id": "2", "name": "Type 2"}],
            plans=[{"_id": "history", "service_type_id": "2"}])
        for full in (False, True):
            mgr.sync_all(full=full)
        assert mgr.db.service_types.docs["2"]["inactive"] is True
        assert set(mgr.db.plans.docs) == {"history"}
        pco.listings["/service_types"] = _TYPES
        mgr.sync_all()
        assert mgr.db.service_types.docs["2"]["inactive"] is False
        assert set(mgr.db.plans.docs) == {"history", "new"}

    def test_a_new_or_returning_type_gets_all_its_plans(self):
        old = _rec("old", updated_at="2020-01-01")
        pco = _Pco({"/service_types": _TYPES, "/service_types/2/plans": [old]})
        mgr = _memory_sync(
            pco, service_types=[{"_id": "2", "name": "Type 2", "inactive": True}],
            sync_meta=[{"_id": "last_sync", "timestamp": "2025-01-01"}])
        pco.listings["/service_types/1/plans"] = [_rec("first", updated_at="2020-01-01")]
        assert mgr.sync_all()["mode"] == "incremental"
        assert set(mgr.db.plans.docs) == {"first", "old"}
        assert mgr.db.sync_meta.docs["failed"]["types"] == {}
        # Once fetched, the type goes back to incremental
        mgr.db.plans.docs.clear()
        mgr.sync_all()
        assert mgr.db.plans.docs == {}

    @pytest.mark.parametrize("listing", [[], RuntimeError("boom")])
    def test_types_stay_active_after_an_empty_or_failed_listing(self, listing):
        mgr = _memory_sync(_Pco({"/service_types": listing}), service_types=[{"_id": "1", "name": "Type 1"}])
        mgr.sync_all()
        assert not mgr.db.service_types.docs["1"].get("inactive")


def _http_error(status):
    return PCORequestException(status, f"HTTP {status}")


class _Coll:
    """The slice of a Mongo collection that sync uses."""

    def __init__(self, *docs):
        self.docs = {d["_id"]: dict(d) for d in docs}

    def find(self, query=None, *args, **kwargs):
        def matches(doc, key, cond):
            if not isinstance(cond, dict):
                return doc.get(key) == cond
            if "$nin" in cond:
                return doc.get(key) not in cond["$nin"]
            return doc.get(key) != cond["$ne"]

        return [dict(d) for d in self.docs.values()
                if all(matches(d, k, v) for k, v in (query or {}).items())]

    def find_one(self, query=None, *args, **kwargs):
        return next(iter(self.find(query)), None)

    def update_one(self, match, update, upsert=False):
        if upsert or match["_id"] in self.docs:
            self.docs.setdefault(match["_id"], {"_id": match["_id"]}).update(update["$set"])

    def delete_many(self, query):
        for doc in self.find(query):
            del self.docs[doc["_id"]]


class _Pco:
    """Listings and single records keyed by URL suffix; an Exception value is raised."""

    def __init__(self, listings, records=None):
        self.listings, self.records = listings, records or {}
        self.opened = 0

    def _lookup(self, table, url):
        matches = [key for key in table if url.endswith(key)]
        value = table[max(matches, key=len)] if matches else None
        if isinstance(value, Exception):
            raise value
        return value

    def iterate(self, url, **kwargs):
        rows = self._lookup(self.listings, url) or []
        since = kwargs.get("updated_after")
        if since:
            rows = [r for r in rows if r["data"]["attributes"].get("updated_at", "") > since]
        return iter(rows)

    def get(self, url, **kwargs):
        if "per_page" in kwargs:  # the count request that precedes a listing
            return {"meta": {"total_count": len(list(_Pco.iterate(self, url, **kwargs)))}}
        record = self._lookup(self.records, url)
        if record is None:
            raise _http_error(404)
        return record

    def post(self, url, *args):
        self.opened += 1
        return {"data": {"attributes": {"attachment_url": "http://files.example/x.pro"}}}


def _memory_sync(pco, **collections):
    names = ("service_types", "plans", "songs", "people", "sync_meta")
    db = SimpleNamespace(**{n: _Coll(*collections.get(n, ())) for n in names})
    return SyncManager(db, pco)


class TestPruning:
    LISTINGS = {
        "/service_types": [_TYPES[0]],
        "/service_types/1/plans": [_rec("p1")],
        "/services/v2/songs": [_rec("s1")],
    }
    # Unlisted: "gone" answers 404, "skipped" is still there, "flaky" cannot be checked
    RECORDS = {
        "/plans/skipped": _rec("skipped", title="Edited"), "/songs/skipped": _rec("skipped", author="Edited"),
        "/plans/flaky": _http_error(500), "/songs/flaky": _http_error(500),
    }

    def _mgr(self, listings, **kwargs):
        ids = ("gone", "skipped", "flaky")
        return _memory_sync(
            _Pco(listings, self.RECORDS),
            plans=[{"_id": i, "service_type_id": "1"} for i in ids],
            songs=[{"_id": i} for i in ids], **kwargs)

    def test_only_records_pco_answers_404_for_are_deleted(self):
        mgr = self._mgr(self.LISTINGS)
        mgr.sync_all(full=True)
        assert set(mgr.db.plans.docs) == {"p1", "skipped", "flaky"}
        assert set(mgr.db.songs.docs) == {"s1", "skipped", "flaky"}
        # Still there, so the paging skipped it: it is refreshed
        assert mgr.db.plans.docs["skipped"]["title"] == "Edited"
        assert mgr.db.songs.docs["skipped"]["author"] == "Edited"

    def test_incremental_sync_deletes_nothing(self):
        mgr = self._mgr(self.LISTINGS, sync_meta=[{"_id": "last_sync", "timestamp": "2026-01-01"}])
        mgr.sync_all()
        assert "gone" in mgr.db.plans.docs and "gone" in mgr.db.songs.docs

    @pytest.mark.parametrize("listing", [[], RuntimeError("boom")])
    def test_nothing_deleted_for_an_errored_or_empty_collection(self, listing):
        mgr = self._mgr({**self.LISTINGS, "/service_types/1/plans": listing, "/services/v2/songs": listing})
        mgr.sync_all(full=True)
        assert "gone" in mgr.db.plans.docs and "gone" in mgr.db.songs.docs


class TestPlanIsolation:
    def test_one_bad_plan_blocks_neither_later_ones_nor_the_prune(self):
        mgr = _memory_sync(_Pco({
            "/service_types": [_TYPES[0]],
            "/service_types/1/plans": [_rec("bad"), _rec("p2")],
            "/plans/bad/items": RuntimeError("500"),
        }), plans=[{"_id": "gone", "service_type_id": "1"}, {"_id": "bad", "service_type_id": "1"}])
        result = mgr.sync_all(full=True)
        assert result["errors"] == ["plan bad: 500"]
        assert result["plans"] == 1 and set(mgr.db.plans.docs) == {"bad", "p2"}


class TestShortListing:
    @pytest.mark.parametrize("suffix, collection", [
        ("/services/v2/songs", "songs"), ("/service_types/1/plans", "plans")])
    @pytest.mark.parametrize("skips, listings", [(0, 1), (1, 2), (2, 2)])
    def test_rows_skipped_by_paging_are_listed_again_once(self, suffix, collection, skips, listings):
        class Skipping(_Pco):
            listed = 0

            def iterate(self, url, **kwargs):
                rows = list(super().iterate(url, **kwargs))
                if url.endswith(suffix):
                    self.listed += 1
                    if self.listed <= skips:
                        rows = rows[1:]
                return iter(rows)

        pco = Skipping({"/service_types": [_TYPES[0]], suffix: [_rec("new"), _rec("other")]})
        mgr = _memory_sync(pco)
        mgr.sync_all()
        assert pco.listed == listings
        expected = {"other"} if skips == 2 else {"new", "other"}
        assert set(getattr(mgr.db, collection).docs) == expected


class TestPeople:
    def test_one_document_per_person_across_plans(self):
        member = lambda i: _rec(i, {"person": {"data": {"id": "77"}}}, name="Ann")
        mgr = _memory_sync(_Pco({
            "/service_types": [_TYPES[0]],
            "/service_types/1/plans": [_rec("p1"), _rec("p2")],
            "/plans/p1/team_members": [member("a1")],
            "/plans/p2/team_members": [member("a2")],
        }), people=[{"_id": "old-assignment", "name": "Ann"}])
        assert mgr.sync_all(full=True)["people"] == 1
        assert list(mgr.db.people.docs) == ["77"]

    def test_a_bad_song_does_not_stop_the_people_cleanup(self):
        member = _rec("a1", {"person": {"data": {"id": "77"}}}, name="Ann")
        mgr = _memory_sync(_Pco({
            "/service_types": [_TYPES[0]],
            "/service_types/1/plans": [_rec("p1")],
            "/plans/p1/team_members": [member],
            "/services/v2/songs": [_rec("s1")], "/songs/s1/tags": RuntimeError("500"),
        }), people=[{"_id": "old-assignment"}])
        assert mgr.sync_all(full=True)["errors"]
        assert list(mgr.db.people.docs) == ["77"]

    def test_people_are_kept_when_the_full_sync_had_errors(self):
        mgr = _manager({"/service_types": _TYPES, "/services/v2/songs": RuntimeError("boom")})
        mgr.db.plans.find.return_value = [{"team_members": [{"person_id": "77", "name": "Ann"}]}]
        mgr.sync_all(full=True)
        mgr.db.people.delete_many.assert_not_called()


class TestProDownload:
    def test_error_response_keeps_the_stored_lyrics(self):
        mgr = _manager({"/songs/s1/attachments": [_rec("a1", filename="x.pro", updated_at="new")]})
        stored = {"text": "Amazing grace", "attachment_id": "a1", "updated_at": "old"}
        mgr.db.songs.find_one.return_value = {"pro_lyrics": stored}
        response = requests.Response()
        response.status_code, response._content = 403, b"<Error>AccessDenied</Error>"
        with patch("planning_center_mcp.sync.requests.get", return_value=response):
            assert mgr._fetch_pro_lyrics("s1") == (stored, "HTTP 403")

    @pytest.mark.parametrize("body", [b"", b"  \n", b"<html>login</html>", b'\n<?xml version="1.0"?>', rb"{\rtf0\pard }"])
    def test_a_200_without_lyrics_keeps_the_stored_lyrics(self, body):
        mgr = _manager({"/songs/s1/attachments": [_rec("a1", filename="x.pro", updated_at="new")]})
        stored = {"text": "Amazing grace", "attachment_id": "a1", "updated_at": "old"}
        mgr.db.songs.find_one.return_value = {"pro_lyrics": stored}
        response = requests.Response()
        response.status_code, response._content = 200, body
        with patch("planning_center_mcp.sync.requests.get", return_value=response):
            assert mgr._fetch_pro_lyrics("s1")[0] == stored


class TestSongIsolation:
    def test_one_bad_song_blocks_neither_the_rest_nor_the_prune(self):
        mgr = _memory_sync(_Pco({
            "/services/v2/songs": [_rec("s1"), _rec("s2")],
            "/songs/s1/arrangements": RuntimeError("bad song"),
        }), songs=[{"_id": "s1"}, {"_id": "gone"}])
        result = mgr.sync_all(full=True)
        assert result["songs"] == 1
        assert result["errors"] == ["song s1: bad song"]
        assert set(mgr.db.songs.docs) == {"s1", "s2"}


class TestProWithoutText:
    # The second header is 60 bytes long, so the file starts with a "<" after whitespace
    @pytest.mark.parametrize("body", [b"\n&\x08\x02\x12\x0fImage only", b"\n<\x08\x02\x12\x0fImage only"])
    def test_an_image_only_file_is_stored_as_empty_and_not_retried(self, body):
        pco = _Pco({"/service_types": [_TYPES[0]], "/services/v2/songs": [_rec("s1")],
                    "/songs/s1/attachments": [_rec("a1", filename="x.pro", updated_at="u1")]})
        mgr = _memory_sync(pco)
        response = requests.Response()
        response.status_code, response._content = 200, body
        with patch("planning_center_mcp.sync.requests.get", return_value=response):
            assert "errors" not in mgr.sync_all()
        assert mgr.db.songs.docs["s1"]["pro_lyrics"]["text"] == ""
        assert mgr.db.sync_meta.docs["failed"]["pro"] == []


class TestRetries:
    def _sync(self, listings, records=None, **collections):
        pco = _Pco({"/service_types": [_TYPES[0]], **listings}, records)
        return pco, _memory_sync(pco, **collections)

    def test_failed_records_do_not_hold_last_sync_and_are_retried_until_they_succeed(self):
        pco, mgr = self._sync({
            "/service_types/1/plans": [_rec("p1")], "/plans/p1/items": RuntimeError("500"),
            "/services/v2/songs": [_rec("s1")], "/songs/s1/tags": RuntimeError("500"),
        })
        mgr.sync_all()
        assert mgr.get_last_sync()
        assert mgr.db.sync_meta.docs["failed"]["plans"] == {"p1": "1"}
        assert mgr.db.sync_meta.docs["failed"]["songs"] == ["s1"]
        assert mgr.db.sync_meta.docs["last_attempt"]["failed_count"] == 2
        # An incremental listing no longer returns them, so they are fetched by id
        pco.listings = {"/service_types": [_TYPES[0]]}
        pco.records = {"/service_types/1/plans/p1": _rec("p1"), "/songs/s1": _rec("s1")}
        result = mgr.sync_all()
        assert "errors" not in result and (result["plans"], result["songs"]) == (1, 1)
        assert "p1" in mgr.db.plans.docs and "s1" in mgr.db.songs.docs
        assert mgr.db.sync_meta.docs["last_attempt"]["failed_count"] == 0

    def test_an_unreadable_retry_response_fails_only_that_record(self):
        _, mgr = self._sync({}, {"/plans/p1": {"data": []}, "/songs/s1": {"data": []}},
                            sync_meta=[{"_id": "failed", "plans": {"p1": "1"}, "songs": ["s1"]}])
        result = mgr.sync_all()
        assert [e.split(":")[0] for e in result["errors"]] == ["plan p1", "song s1"]
        assert mgr.get_last_sync()

    def test_a_retried_record_pco_no_longer_has_is_dropped(self):
        _, mgr = self._sync({}, sync_meta=[{"_id": "failed", "plans": {"p1": "1"}, "songs": ["s1"], "pro": ["s2"]}])
        mgr.pco.listings["/songs/s2/attachments"] = _http_error(404)
        assert "errors" not in mgr.sync_all()
        assert mgr.db.sync_meta.docs["failed"] == {
            "_id": "failed", "types": {}, "plans": {}, "songs": [], "pro": []}

    def test_a_failing_type_keeps_its_own_since_and_lets_last_sync_advance(self):
        plan = _rec("p1", updated_at="2025-06-01")
        pco, mgr = self._sync({"/service_types/1/teams": _http_error(403), "/service_types/1/plans": [plan]},
                              service_types=[{"_id": "1", "name": "Type 1"}],
                              sync_meta=[{"_id": "last_sync", "timestamp": "2025-01-01"}])
        for _ in range(2):
            result = mgr.sync_all()
        assert result["errors"][0].startswith("plans (service type 1): ")
        assert mgr.get_last_sync() > "2025-06-01"
        assert mgr.db.sync_meta.docs["failed"]["types"] == {"1": "2025-01-01"}
        del pco.listings["/service_types/1/teams"]
        assert "errors" not in mgr.sync_all()
        assert set(mgr.db.plans.docs) == {"p1"}
        assert mgr.db.sync_meta.docs["failed"]["types"] == {}

    def test_a_listing_failure_still_holds_last_sync(self):
        _, mgr = self._sync({"/services/v2/songs": _http_error(500)})
        mgr.sync_all()
        assert mgr.get_last_sync() is None
        assert mgr.db.sync_meta.docs["last_attempt"]["errors"] == ["songs (HTTP 500)"]

    def test_failed_pro_download_is_retried(self):
        listings = {"/services/v2/songs": [_rec("s1")],
                    "/songs/s1/attachments": [_rec("a1", filename="x.pro", updated_at="u1")]}
        pco, mgr = self._sync(listings)
        with patch("planning_center_mcp.sync.requests.get", side_effect=RuntimeError("signed-url")):
            result = mgr.sync_all()
        assert result["errors"] == ["pro lyrics for song s1: download failed"]
        assert mgr.get_last_sync() and mgr.db.sync_meta.docs["failed"]["pro"] == ["s1"]
        del pco.listings["/services/v2/songs"]
        response = requests.Response()
        response.status_code, response._content = 200, rb"{\rtf0\pard Joy}"
        with patch("planning_center_mcp.sync.requests.get", return_value=response):
            assert "errors" not in mgr.sync_all()
        assert mgr.db.songs.docs["s1"]["pro_lyrics"]["text"] == "Joy"
        assert mgr.db.sync_meta.docs["failed"]["pro"] == []

    @pytest.mark.parametrize("status", [404, 422])
    def test_a_file_pco_cannot_open_is_not_a_failure(self, status):
        pco, mgr = self._sync({"/services/v2/songs": [_rec("s1")],
                               "/songs/s1/attachments": [_rec("a1", filename="x.pro")]})
        pco.post = MagicMock(side_effect=_http_error(status))
        assert "errors" not in mgr.sync_all()
        assert mgr.db.sync_meta.docs["failed"]["pro"] == []
