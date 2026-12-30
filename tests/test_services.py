import asyncio
import json
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from fastmcp import Client, FastMCP
from pypco import PCO

from planning_center_mcp.services import slim_response, _pco_error_handler, register_tools


class TestSlimResponse:
    def test_flattens_attributes(self):
        data = {
            "id": "1",
            "type": "Song",
            "attributes": {"title": "Amazing Grace"},
            "links": {"self": "http://..."},
            "relationships": {"tags": {}},
            "meta": {"can_edit": True},
        }
        result = slim_response(data)
        assert result == {"id": "1", "title": "Amazing Grace"}
        assert "type" not in result
        assert "links" not in result
        assert "attributes" not in result

    def test_strips_attribute_keys(self):
        data = {
            "id": "1",
            "attributes": {
                "title": "Test",
                "created_at": "2024-01-01",
                "updated_at": "2024-01-02",
                "permissions": "admin",
                "html_details": "<p>hi</p>",
                "notes_count": 5,
                "attachments_count": 2,
                "plan_notes_count": 1,
            },
        }
        result = slim_response(data)
        assert result == {"id": "1", "title": "Test"}

    def test_handles_list(self):
        data = [
            {"id": "1", "type": "Song", "attributes": {"title": "A"}, "links": {}},
            {"id": "2", "type": "Song", "attributes": {"title": "B"}, "meta": {}},
        ]
        result = slim_response(data)
        assert len(result) == 2
        assert result[0] == {"id": "1", "title": "A"}
        assert result[1] == {"id": "2", "title": "B"}

    def test_handles_primitives(self):
        assert slim_response("hello") == "hello"
        assert slim_response(42) == 42
        assert slim_response(None) is None

    def test_preserves_nested_non_attribute_dicts(self):
        data = {"id": "1", "custom": {"key": "value"}}
        result = slim_response(data)
        assert result["custom"] == {"key": "value"}

    def test_multiple_attributes_flattened(self):
        data = {
            "id": "1",
            "attributes": {"title": "Song", "author": "Bach", "bpm": 120},
        }
        result = slim_response(data)
        assert result == {"id": "1", "title": "Song", "author": "Bach", "bpm": 120}


class TestPcoErrorHandler:
    def _make_error(self, status_code):
        err = Exception("test")
        resp = MagicMock()
        resp.status_code = status_code
        err.response = resp
        return err

    def test_returns_result_on_success(self):
        @_pco_error_handler
        def ok():
            return {"data": "hello"}
        assert ok() == {"data": "hello"}

    def test_handles_401(self):
        @_pco_error_handler
        def fail():
            raise self._make_error(401)
        result = fail()
        assert "error" in result
        assert "Authentication" in result["error"]

    def test_handles_403(self):
        @_pco_error_handler
        def fail():
            raise self._make_error(403)
        result = fail()
        assert "Permission denied" in result["error"]

    def test_handles_404(self):
        @_pco_error_handler
        def fail():
            raise self._make_error(404)
        result = fail()
        assert "not found" in result["error"]

    def test_handles_429(self):
        @_pco_error_handler
        def fail():
            raise self._make_error(429)
        result = fail()
        assert "Rate limited" in result["error"]

    def test_handles_generic_error(self):
        @_pco_error_handler
        def fail():
            raise ValueError("something broke")
        result = fail()
        assert "fail failed" in result["error"]
        assert "something broke" not in result["error"]

    def test_generic_error_keeps_the_status(self):
        @_pco_error_handler
        def fail():
            raise self._make_error(422)
        assert "HTTP 422" in fail()["error"]


def _register_and_get_tools(mock_pco):
    """Register tools with a mock PCO and return the locally-defined functions."""
    mock_mcp = MagicMock()
    captured = {}

    def fake_tool(func):
        captured[func.__name__] = func
        return func

    mock_mcp.tool = fake_tool
    register_tools(mock_mcp, mock_pco)
    return captured


class TestSearchPeople:
    def test_search_params_and_pagination(self):
        mock_pco = MagicMock()
        mock_pco.get.return_value = {
            "data": [
                {"id": "1", "type": "Person", "attributes": {"first_name": "John"}}
            ],
            "meta": {"total_count": 1},
        }
        tools = _register_and_get_tools(mock_pco)
        result = tools["search_people"](search="John", page=2, per_page=10)
        mock_pco.get.assert_called_once()
        call_kwargs = mock_pco.get.call_args
        assert call_kwargs[1]["per_page"] == 10
        assert call_kwargs[1]["offset"] == 10
        assert result["page"] == 2
        assert result["total"] == 1
        assert result["data"][0]["first_name"] == "John"

    def test_search_uses_correct_where_param(self):
        mock_pco = MagicMock()
        mock_pco.get.return_value = {"data": [], "meta": {"total_count": 0}}
        tools = _register_and_get_tools(mock_pco)
        tools["search_people"](search="test@example.com")
        call_kwargs = mock_pco.get.call_args
        assert call_kwargs[1]["where[search_name_or_email_or_phone_number]"] == "test@example.com"


class TestGetPerson:
    def test_merges_sub_resources(self):
        mock_pco = MagicMock()
        mock_pco.get.side_effect = [
            {"data": {"id": "1", "attributes": {"first_name": "Jane"}}},
            {"data": [{"id": "e1", "attributes": {"address": "jane@test.com"}}]},
            {"data": [{"id": "p1", "attributes": {"number": "555-1234"}}]},
            {"data": []},
        ]
        tools = _register_and_get_tools(mock_pco)
        result = tools["get_person"](person_id="1")
        assert result["first_name"] == "Jane"
        assert len(result["emails"]) == 1
        assert result["emails"][0]["address"] == "jane@test.com"
        assert len(result["phone_numbers"]) == 1
        assert result["addresses"] == []
        assert mock_pco.get.call_count == 4

    def test_empty_sub_resources(self):
        mock_pco = MagicMock()
        mock_pco.get.side_effect = [
            {"data": {"id": "2", "attributes": {"first_name": "Solo"}}},
            {"data": []},
            {"data": []},
            {"data": []},
        ]
        tools = _register_and_get_tools(mock_pco)
        result = tools["get_person"](person_id="2")
        assert result["first_name"] == "Solo"
        assert result["emails"] == []
        assert result["phone_numbers"] == []
        assert result["addresses"] == []


class TestUpdatePerson:
    def test_partial_update(self):
        mock_pco = MagicMock()
        mock_pco.template.return_value = {
            "data": {"type": "Person", "attributes": {"first_name": "Updated"}}
        }
        mock_pco.patch.return_value = {
            "data": {"id": "1", "attributes": {"first_name": "Updated", "last_name": "Doe"}}
        }
        tools = _register_and_get_tools(mock_pco)
        result = tools["update_person"](person_id="1", first_name="Updated")
        mock_pco.template.assert_called_once_with("Person", {"first_name": "Updated"})
        assert result["first_name"] == "Updated"

    def test_no_fields_error(self):
        mock_pco = MagicMock()
        tools = _register_and_get_tools(mock_pco)
        result = tools["update_person"](person_id="1")
        assert result == {"error": "No fields provided to update."}
        mock_pco.patch.assert_not_called()


class TestCreatePerson:
    def test_basic_creation(self):
        mock_pco = MagicMock()
        mock_pco.template.return_value = {
            "data": {"type": "Person", "attributes": {"first_name": "New", "last_name": "User"}}
        }
        mock_pco.post.return_value = {
            "data": {"id": "99", "attributes": {"first_name": "New", "last_name": "User"}}
        }
        tools = _register_and_get_tools(mock_pco)
        result = tools["create_person"](first_name="New", last_name="User")
        assert result["id"] == "99"
        assert mock_pco.post.call_count == 1

    def test_with_email_and_phone(self):
        mock_pco = MagicMock()
        mock_pco.template.side_effect = [
            {"data": {"type": "Person", "attributes": {}}},
            {"data": {"type": "Email", "attributes": {}}},
            {"data": {"type": "PhoneNumber", "attributes": {}}},
        ]
        mock_pco.post.side_effect = [
            {"data": {"id": "100", "attributes": {"first_name": "A", "last_name": "B"}}},
            {"data": {"id": "e1", "attributes": {"address": "a@b.com"}}},
            {"data": {"id": "p1", "attributes": {"number": "555-0000"}}},
        ]
        tools = _register_and_get_tools(mock_pco)
        result = tools["create_person"](
            first_name="A", last_name="B", email="a@b.com", phone="555-0000"
        )
        assert result["id"] == "100"
        assert result["email"]["address"] == "a@b.com"
        assert result["phone_number"]["number"] == "555-0000"
        assert mock_pco.post.call_count == 3


class TestCreatePersonPartialFailure:
    def test_returns_the_new_id_with_a_warning(self):
        pco = MagicMock()
        pco.post.side_effect = [
            {"data": {"id": "100", "attributes": {}}},
            RuntimeError("422"),
            {"data": {"id": "p1", "attributes": {}}},
        ]
        result = _register_and_get_tools(pco)["create_person"]("A", "B", email="bad", phone="555-0000")
        assert result["id"] == "100"
        assert "email" in result["warning"] and "error" not in result
        assert result["phone_number"] == {"id": "p1"}


def _mock_pco_with_service_type(service_type_id="7", song_title="Song Title"):
    """A mock that answers plan and song lookups the way PCO does."""
    mock_pco = MagicMock()

    def _get(url, **kwargs):
        if "/songs/" in url:
            return {"data": {"id": "42", "attributes": {"title": song_title}}}
        return {
            "data": {"relationships": {"service_type": {"data": {"type": "ServiceType", "id": service_type_id}}}}
        }

    mock_pco.get.side_effect = _get
    return mock_pco


class TestGetPlanItems:
    def test_requests_a_full_page(self):
        """PCO defaults to 25 per page, silently truncating longer plans."""
        mock_pco = MagicMock()
        mock_pco.get.return_value = {"data": []}
        tools = _register_and_get_tools(mock_pco)
        tools["get_plan_items"](plan_id="1")
        assert mock_pco.get.call_args.kwargs["per_page"] == 100


class TestCreatePlanItem:
    def test_song_item_with_position(self):
        mock_pco = _mock_pco_with_service_type()
        mock_pco.template.return_value = {
            "data": {"type": "Item", "attributes": {"item_type": "song", "song_id": "42", "sequence": 5}}
        }
        mock_pco.post.return_value = {
            "data": {"id": "999", "attributes": {"item_type": "song", "title": "Our God", "sequence": 5}}
        }
        tools = _register_and_get_tools(mock_pco)
        result = tools["create_plan_item"](
            plan_id="1", item_type="song", song_id="42", sequence=5
        )
        mock_pco.template.assert_called_once_with(
            "Item", {"item_type": "song", "title": "Song Title", "song_id": "42", "sequence": 5}
        )
        mock_pco.post.assert_called_once_with(
            "/services/v2/service_types/7/plans/1/items", mock_pco.template.return_value
        )
        assert result["id"] == "999"
        assert result["title"] == "Our God"

    def test_header_item_defaults(self):
        mock_pco = _mock_pco_with_service_type()
        mock_pco.template.return_value = {"data": {"type": "Item", "attributes": {"item_type": "header", "title": "Worship"}}}
        mock_pco.post.return_value = {"data": {"id": "1", "attributes": {"item_type": "header", "title": "Worship"}}}
        tools = _register_and_get_tools(mock_pco)
        tools["create_plan_item"](plan_id="1", item_type="header", title="Worship")
        mock_pco.template.assert_called_once_with("Item", {"item_type": "header", "title": "Worship"})

    def test_song_title_defaults_to_song_title(self):
        """PCO links the song but titles the item "New Item"."""
        mock_pco = _mock_pco_with_service_type(song_title="Reckless Love")
        mock_pco.post.return_value = {"data": {"id": "999", "attributes": {}}}
        tools = _register_and_get_tools(mock_pco)
        tools["create_plan_item"](plan_id="1", item_type="song", song_id="42")
        attrs = mock_pco.template.call_args[0][1]
        assert attrs["title"] == "Reckless Love"

    def test_explicit_title_is_not_overridden(self):
        mock_pco = _mock_pco_with_service_type()
        mock_pco.post.return_value = {"data": {"id": "999", "attributes": {}}}
        tools = _register_and_get_tools(mock_pco)
        tools["create_plan_item"](plan_id="1", item_type="song", song_id="42", title="Custom")
        attrs = mock_pco.template.call_args[0][1]
        assert attrs["title"] == "Custom"

    def test_never_posts_to_redirecting_shortcut(self):
        """The /plans/{id}/items shortcut 302s and downgrades POST to GET."""
        mock_pco = _mock_pco_with_service_type()
        mock_pco.post.return_value = {"data": {"id": "1", "attributes": {}}}
        tools = _register_and_get_tools(mock_pco)
        tools["create_plan_item"](plan_id="1", item_type="header", title="Worship")
        url = mock_pco.post.call_args[0][0]
        assert url.startswith("/services/v2/service_types/")

    def test_service_type_lookup_is_cached_per_plan(self):
        mock_pco = _mock_pco_with_service_type()
        mock_pco.post.return_value = {"data": {"id": "1", "attributes": {}}}
        tools = _register_and_get_tools(mock_pco)
        tools["create_plan_item"](plan_id="1", item_type="header", title="A")
        tools["create_plan_item"](plan_id="1", item_type="header", title="B")
        assert mock_pco.get.call_count == 1


class TestUpdatePlanItem:
    def test_partial_update(self):
        mock_pco = _mock_pco_with_service_type()
        mock_pco.template.return_value = {"data": {"type": "Item", "attributes": {"sequence": 6}}}
        mock_pco.patch.return_value = {"data": {"id": "999", "attributes": {"sequence": 6}}}
        tools = _register_and_get_tools(mock_pco)
        result = tools["update_plan_item"](plan_id="1", item_id="999", sequence=6)
        mock_pco.template.assert_called_once_with("Item", {"sequence": 6})
        mock_pco.patch.assert_called_once_with(
            "/services/v2/service_types/7/plans/1/items/999", mock_pco.template.return_value
        )
        assert result["sequence"] == 6

    def test_no_fields_error(self):
        mock_pco = _mock_pco_with_service_type()
        tools = _register_and_get_tools(mock_pco)
        result = tools["update_plan_item"](plan_id="1", item_id="999")
        assert result == {"error": "No fields provided to update."}
        mock_pco.patch.assert_not_called()


class TestDeletePlanItem:
    def test_deletes_and_confirms(self):
        mock_pco = _mock_pco_with_service_type()
        tools = _register_and_get_tools(mock_pco)
        result = tools["delete_plan_item"](plan_id="1", item_id="999")
        mock_pco.delete.assert_called_once_with("/services/v2/service_types/7/plans/1/items/999")
        assert result == "Deleted item 999 from plan 1"


class TestTextToolErrors:
    @pytest.mark.parametrize("tool, args", [
        ("delete_plan_item", {"plan_id": "1", "item_id": "2"}),
        ("assign_tags_to_song", {"song_id": "1", "tag_names": ["x"]}),
        ("create_song_tag", {"tag_name": "x"}),
    ])
    def test_the_message_reaches_an_mcp_client(self, tool, args):
        denied = Exception("denied")
        denied.status_code = 403
        pco = MagicMock()
        for verb in ("get", "post", "delete", "iterate"):
            getattr(pco, verb).side_effect = denied
        mcp = FastMCP("t")
        register_tools(mcp, pco)

        async def call():
            async with Client(mcp) as client:
                return await client.call_tool(tool, args)

        assert asyncio.run(call()).content[0].text.startswith("Error: Permission denied")


class TestGetPersonFieldData:
    def test_merges_field_definitions(self):
        mock_pco = MagicMock()
        mock_pco.iterate.return_value = [{
            "data":
                {
                    "id": "fd1",
                    "attributes": {"value": "Large"},
                    "relationships": {
                        "field_definition": {"data": {"type": "FieldDefinition", "id": "def1"}}
                    },
                },
            "included": [
                {
                    "id": "def1",
                    "type": "FieldDefinition",
                    "attributes": {"name": "T-Shirt Size", "data_type": "select"},
                }
            ],
        }]
        tools = _register_and_get_tools(mock_pco)
        result = tools["get_person_field_data"](person_id="1")
        assert len(result) == 1
        assert result[0]["value"] == "Large"
        assert result[0]["field_name"] == "T-Shirt Size"
        assert result[0]["field_type"] == "select"

    def test_no_field_definitions(self):
        mock_pco = MagicMock()
        mock_pco.iterate.return_value = [{
            "data": {"id": "fd2", "attributes": {"value": "Yes"}, "relationships": {}},
            "included": [],
        }]
        tools = _register_and_get_tools(mock_pco)
        result = tools["get_person_field_data"](person_id="2")
        assert len(result) == 1
        assert result[0]["value"] == "Yes"
        assert "field_name" not in result[0]


BAD_IDS = ["abc", "12/34", "1?x=", "1#f", "", " 12", "١٢", "..", "1\n"]

# tool name -> kwargs with valid ids; each id kwarg is swapped for a bad value.
ID_TOOL_CASES = {
    "get_plans": {"service_type_id": "1"},
    "get_plan_items": {"plan_id": "1"},
    "get_plan_team_members": {"plan_id": "1"},
    "get_plan_details": {"plan_id": "1"},
    "create_plan_item": {"plan_id": "1", "song_id": "2", "title": "t", "arrangement_id": "3", "key_id": "4"},
    "update_plan_item": {"plan_id": "1", "item_id": "2", "title": "t", "song_id": "3", "arrangement_id": "4", "key_id": "5"},
    "delete_plan_item": {"plan_id": "1", "item_id": "2"},
    "get_song": {"song_id": "1"},
    "get_song_schedules": {"song_id": "1"},
    "get_arrangements": {"song_id": "1", "arrangement_id": "2"},
    "get_keys_for_arrangement": {"song_id": "1", "arrangement_id": "2"},
    "assign_tags_to_song": {"song_id": "1", "tag_names": ["x"]},
    "get_arrangement_attachments": {"song_id": "1", "arrangement_id": "2"},
    "get_team_positions": {"service_type_id": "1"},
    "create_attachment_type": {"name": "n", "group_id": "1"},
    "map_positions_to_attachment_types": {
        "service_type_id": "1", "team_id": "2", "position_id": "3", "attachment_type_ids": ["4"],
    },
    "enable_attachment_types": {"service_type_id": "1"},
    "get_person": {"person_id": "1"},
    "update_person": {"person_id": "1", "first_name": "a"},
    "get_person_field_data": {"person_id": "1"},
}

def _assert_no_http(pco):
    for verb in ("get", "post", "patch", "delete", "iterate", "template"):
        assert not getattr(pco, verb).called, verb


def _id_params():
    for tool, kwargs in ID_TOOL_CASES.items():
        for key in kwargs:
            if key.endswith("_id") or key.endswith("_ids"):
                yield tool, key


class TestIdValidation:
    def test_covers_every_id_tool(self):
        tools = _register_and_get_tools(MagicMock())
        import inspect
        for name, fn in tools.items():
            id_params = [p for p in inspect.signature(fn).parameters if p.endswith("_id") or p.endswith("_ids")]
            if id_params:
                assert name in ID_TOOL_CASES, name
                assert set(id_params) <= set(ID_TOOL_CASES[name]), name

    def test_valid_ids_reach_pco(self):
        pco = MagicMock()
        pco.get.return_value = {"data": [], "meta": {}}
        tools = _register_and_get_tools(pco)
        tools["get_plan_items"](plan_id=12)
        assert pco.get.call_args.args[0] == "/services/v2/plans/12/items"

    def test_bad_ids_rejected_without_http(self):
        import inspect
        for tool, key in _id_params():
            for bad in BAD_IDS:
                if bad == "" and tool in ("get_song", "get_arrangements", "create_attachment_type") and key in ("song_id", "arrangement_id", "group_id") and not (tool == "get_arrangements" and key == "song_id"):
                    continue
                pco = MagicMock()
                tools = _register_and_get_tools(pco)
                kwargs = dict(ID_TOOL_CASES[tool])
                if key.endswith("_ids"):
                    kwargs[key] = ["4", bad]
                else:
                    kwargs[key] = bad
                result = tools[tool](**kwargs)
                if inspect.signature(tools[tool]).return_annotation is str:
                    assert result.startswith("Error: Invalid"), (tool, key, bad)
                else:
                    assert isinstance(result, dict) and "error" in result, (tool, key, bad)
                _assert_no_http(pco)


def _wire_pco(body):
    """A real pypco client whose HTTP layer records each request and answers with body."""
    pco = PCO(application_id="x", secret="y")
    sent = []

    def request(method, url, **kwargs):
        sent.append(requests.Request(method, url, params=kwargs.get("params")).prepare().url)
        response = requests.Response()
        response.status_code, response._content = 200, json.dumps(body).encode()
        return response

    pco.session.request = request
    return pco, sent


class TestWhereFilters:
    @pytest.mark.parametrize("tool, kwargs, expected", [
        ("get_song", {"title": "Holy"}, {"where[title]": ["Holy"]}),
        ("get_songs", {}, {"where[hidden]": ["false"], "per_page": ["100"], "offset": ["0"]}),
    ])
    def test_query_string(self, tool, kwargs, expected):
        pco, sent = _wire_pco({"data": []})
        _register_and_get_tools(pco)[tool](**kwargs)
        assert parse_qs(urlsplit(sent[0]).query) == expected


class TestAssignTags:
    def _pco(self):
        pco = MagicMock()
        group = {"data": {"id": "9"}, "included": [{"id": "2", "attributes": {"name": "Joy"}}]}
        pco.iterate.side_effect = lambda url, **k: iter(
            [group] if url.endswith("/tag_groups") else [{"data": {"id": "1"}}]
        )
        return pco

    def _sent_ids(self, pco):
        return [t["id"] for t in pco.post.call_args.args[1]["data"]["relationships"]["tags"]["data"]]

    def test_keeps_current_tags_and_reports_unmatched_names(self):
        pco = self._pco()
        result = _register_and_get_tools(pco)["assign_tags_to_song"]("5", ["Joy", "Typo"])
        assert self._sent_ids(pco) == ["1", "2"]
        assert "Assigned 1 tag(s)" in result and "Typo" in result

    def test_replace_drops_current_tags(self):
        pco = self._pco()
        _register_and_get_tools(pco)["assign_tags_to_song"]("5", ["Joy"], replace=True)
        assert self._sent_ids(pco) == ["2"]

    def test_replace_with_an_unmatched_name_writes_nothing(self):
        pco = self._pco()
        result = _register_and_get_tools(pco)["assign_tags_to_song"]("5", ["Joy", "Typo"], replace=True)
        assert result.startswith("Error:") and "Typo" in result
        pco.post.assert_not_called()

    @pytest.mark.parametrize("names, iterate_error", [(["Typo"], None), (["Joy"], RuntimeError("down"))])
    def test_writes_nothing_without_a_match_or_the_current_tags(self, names, iterate_error):
        pco = self._pco()
        listed = pco.iterate.side_effect

        def iterate(url, **kwargs):
            if iterate_error and url.endswith("/tags"):
                raise iterate_error
            return listed(url, **kwargs)

        pco.iterate.side_effect = iterate
        result = _register_and_get_tools(pco)["assign_tags_to_song"]("5", names)
        assert isinstance(result, str)
        pco.post.assert_not_called()


def _paged_pco(rows):
    """A real pypco client serving rows the way PCO pages them."""
    pco = PCO(application_id="x", secret="y")

    def request(method, url, params=None, **kwargs):
        start, size = int(params.get("offset", 0)), int(params.get("per_page", 25))
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({
            "data": rows[start:start + size],
            "links": {"next": "more"} if start + size < len(rows) else {},
            "meta": {"total_count": len(rows)},
            "included": [],
        }).encode()
        return response

    pco.session.request = request
    return pco


_ROWS = [{"id": str(i), "type": "Row", "attributes": {}} for i in range(130)]


class TestPaging:
    @pytest.mark.parametrize("tool, kwargs", [
        ("get_service_types", {}),
        ("get_plan_team_members", {"plan_id": "1"}),
        ("get_arrangements", {"song_id": "1"}),
        ("get_keys_for_arrangement", {"song_id": "1", "arrangement_id": "2"}),
        ("get_person_field_data", {"person_id": "1"}),
    ])
    def test_returns_every_row(self, tool, kwargs):
        assert len(_register_and_get_tools(_paged_pco(_ROWS))[tool](**kwargs)) == 130

    def test_long_schedule_history_states_the_total(self):
        result = _register_and_get_tools(_paged_pco(_ROWS))["get_song_schedules"]("1")
        assert (len(result["data"]), result["total"], result["truncated"]) == (100, 130, True)
        short = _register_and_get_tools(_paged_pco(_ROWS[:30]))["get_song_schedules"]("1")
        assert len(short) == 30

    @pytest.mark.parametrize("tool, kwargs", [
        ("get_arrangement_attachments", {"song_id": "1", "arrangement_id": "2"}),
    ])
    def test_returns_every_attachment(self, tool, kwargs):
        assert len(_register_and_get_tools(_paged_pco(_ROWS))[tool](**kwargs)) == 130

    def test_attachment_types_are_read_past_the_first_page(self):
        rows = [{"id": str(i), "attributes": {"name": str(i)}} for i in range(130)]
        groups = _register_and_get_tools(_paged_pco(rows))["get_attachment_types"]()["groups"]
        assert (len(groups), len(groups[0]["types"])) == (130, 130)

    def test_tag_groups_past_the_first_page(self):
        rows = [{"id": str(i), "attributes": {"name": f"g{i}"}} for i in range(130)]
        pco = _paged_pco(rows)
        tools = _register_and_get_tools(pco)
        assert len(tools["get_song_tags"]()) == 130
        pco.post = MagicMock(return_value={"data": {"id": "500"}})
        assert "(id=129)" in tools["create_song_tag"]("new", "g129")
        pco.post.assert_called_once()

    def test_assigns_a_tag_from_a_later_group(self):
        groups = [
            {"data": {"id": str(i)}, "included": [{"id": f"t{i}", "attributes": {"name": f"n{i}"}}]}
            for i in range(130)
        ]
        pco = MagicMock()
        pco.iterate.side_effect = lambda url, **k: iter(groups)
        _register_and_get_tools(pco)["assign_tags_to_song"]("5", ["n129"], replace=True)
        sent = pco.post.call_args.args[1]["data"]["relationships"]["tags"]["data"]
        assert [t["id"] for t in sent] == ["t129"]
