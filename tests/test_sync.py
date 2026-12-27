import threading
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from planning_center_mcp.sync import SyncManager


def _make_sync_manager():
    db = MagicMock()
    db.sync_meta.find_one.return_value = None
    pco = MagicMock()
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
        mgr.db.sync_meta.update_one.assert_not_called()


def _rec(rec_id, relationships=None, **attributes):
    return {"data": {"id": rec_id, "attributes": attributes, "relationships": relationships or {}}}


def _manager(listings, service_types=("1", "2"), last_sync=None):
    """A manager whose PCO answers by URL suffix; an Exception value is raised."""
    db, pco = MagicMock(), MagicMock()
    db.sync_meta.find_one.return_value = {"timestamp": last_sync} if last_sync else None
    db.service_types.find.return_value = [{"_id": i, "name": f"Type {i}"} for i in service_types]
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

    def test_unlisted_types_are_removed(self):
        mgr = _manager({"/service_types": _TYPES})
        mgr.sync_all()
        mgr.db.service_types.delete_many.assert_called_once_with({"_id": {"$nin": ["1", "2"]}})

    @pytest.mark.parametrize("listing", [[], RuntimeError("boom")])
    def test_types_are_kept_after_an_empty_or_failed_listing(self, listing):
        mgr = _manager({"/service_types": listing})
        mgr.sync_all()
        mgr.db.service_types.delete_many.assert_not_called()


class TestPruning:
    LISTINGS = {
        "/service_types": _TYPES,
        "/service_types/1/plans": [_rec("p1")],
        "/service_types/2/plans": [_rec("p2")],
        "/services/v2/songs": [_rec("s1")],
    }

    def test_full_sync_deletes_unseen_plans_and_songs(self):
        mgr = _manager(self.LISTINGS)
        mgr.sync_all(full=True)
        assert [c.args[0] for c in mgr.db.plans.delete_many.call_args_list] == [
            {"service_type_id": "1", "_id": {"$nin": ["p1"]}},
            {"service_type_id": "2", "_id": {"$nin": ["p2"]}},
            {"service_type_id": {"$nin": ["1", "2"]}},
        ]
        mgr.db.songs.delete_many.assert_called_once_with({"_id": {"$nin": ["s1"]}})
        assert not mgr.db.stories.method_calls

    def test_incremental_sync_deletes_nothing(self):
        mgr = _manager(self.LISTINGS, last_sync="2026-01-01")
        mgr.sync_all()
        mgr.db.plans.delete_many.assert_not_called()
        mgr.db.songs.delete_many.assert_not_called()

    def test_nothing_deleted_for_an_errored_or_empty_collection(self):
        mgr = _manager({**self.LISTINGS,
                        "/service_types/1/plans": RuntimeError("boom"),
                        "/service_types/2/plans": [],
                        "/services/v2/songs": []})
        mgr.sync_all(full=True)
        mgr.db.plans.delete_many.assert_not_called()
        mgr.db.songs.delete_many.assert_not_called()


class TestPeople:
    def test_one_document_per_person_across_plans(self):
        member = lambda i: _rec(i, {"person": {"data": {"id": "77"}}}, name="Ann")
        mgr = _manager({
            "/service_types": [_TYPES[0]],
            "/service_types/1/plans": [_rec("p1"), _rec("p2")],
            "/plans/p1/team_members": [member("a1")],
            "/plans/p2/team_members": [member("a2")],
        }, service_types=("1",))
        stored = {}
        mgr.db.plans.update_one.side_effect = lambda f, u, **k: stored.update({f["_id"]: u["$set"]})
        mgr.db.plans.find.side_effect = lambda *a, **k: [
            *stored.values(), {"team_members": [{"id": "old-assignment", "name": "Ann"}]},
        ]
        assert mgr.sync_all(full=True)["people"] == 1
        assert mgr.db.people.update_one.call_args.args[0] == {"_id": "77"}
        mgr.db.people.delete_many.assert_called_once_with({"_id": {"$nin": ["77"]}})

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
            assert mgr._fetch_pro_lyrics("s1") == stored


class TestSongIsolation:
    def test_one_bad_song_is_recorded_and_the_rest_are_synced(self):
        mgr = _manager({
            "/services/v2/songs": [_rec("s1"), _rec("s2")],
            "/songs/s1/arrangements": RuntimeError("bad song"),
        })
        result = mgr.sync_all(full=True)
        assert result["songs"] == 1
        assert result["errors"] == ["song s1: bad song"]
        assert mgr.db.songs.update_one.call_args.args[0] == {"_id": "s2"}
        mgr.db.songs.delete_many.assert_not_called()
