import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import FastMCP

from planning_center_mcp import agent
from planning_center_mcp.agent import MAX_TOOL_RESULT_CHARS, _call_tool, ask


def _server(result):
    async def call_tool(name, arguments):
        return result

    return SimpleNamespace(call_tool=call_tool)


def _run(server, name="t"):
    return asyncio.run(_call_tool(server, name, {}))


def test_tool_result_is_plain_json():
    result = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='[{"title":"Gratitude"}]')],
        structured_content={"result": [{"title": "Gratitude"}]},
    )
    assert _run(_server(result)) == '[{"title":"Gratitude"}]'


def test_falls_back_to_structured_content():
    result = SimpleNamespace(content=[], structured_content={"result": 0})
    assert json.loads(_run(_server(result))) == {"result": 0}


@pytest.mark.parametrize("annotation", [list, list[dict]])
def test_empty_list_reaches_the_model_as_a_list(annotation):
    mcp = FastMCP("t")

    def songs():
        return []

    songs.__annotations__["return"] = annotation
    mcp.tool(songs)
    assert _run(mcp, "songs") == "[]"


def test_content_list_result():
    assert _run(_server([SimpleNamespace(text="a"), SimpleNamespace(text="b")])) == "a\nb"


def test_long_output_is_truncated():
    result = SimpleNamespace(content=[SimpleNamespace(text="x" * (MAX_TOOL_RESULT_CHARS + 1))])
    assert _run(_server(result)).endswith("... (truncated)")


def test_installed_fastmcp_returns_plain_json():
    mcp = FastMCP("t")

    @mcp.tool
    def songs() -> list[dict]:
        return [{"title": "Gratitude"}, {"title": "Joy"}]

    assert json.loads(_run(mcp, "songs")) == [{"title": "Gratitude"}, {"title": "Joy"}]


def test_tool_failure_is_generic():
    async def call_tool(name, arguments):
        raise RuntimeError("internal detail")

    out = _run(SimpleNamespace(call_tool=call_tool))
    assert json.loads(out) == {"error": "Tool t failed."}


def test_argument_errors_reach_the_model():
    mcp = FastMCP("t")

    @mcp.tool
    def song(title: str) -> str:
        return title

    assert "title" in json.loads(_run(mcp, "song"))["error"]


@pytest.mark.parametrize("error, expected", [
    (httpx.ConnectError("no route to ollama.example"), "unavailable"),
    (httpx.ReadError("reset by ollama.example"), "unavailable"),
    (httpx.ReadTimeout("ollama.example"), "timed out"),
])
def test_ollama_outage_is_generic(monkeypatch, error, expected):
    async def post(self, url, **kwargs):
        raise error

    monkeypatch.setattr(agent, "_tool_cache", [])
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    answer = asyncio.run(ask("q", FastMCP("t"), ollama_url="http://ollama.example:1"))
    assert expected in answer
    assert "ollama.example" not in answer


def _scripted_ask(monkeypatch, tool_name, **kwargs):
    """Run ask() against a fake model that calls tool_name once; return (first payload, called, tool reply)."""
    mcp, called, payloads = FastMCP("t"), [], []

    @mcp.tool
    def search_people(search: str) -> dict:
        called.append("search_people")
        return {"name": "Jane"}

    @mcp.tool
    def get_person(person_id: str) -> dict:
        called.append("get_person")
        return {"name": "Jane"}

    @mcp.tool
    def get_sync_status() -> dict:
        called.append("get_sync_status")
        return {"last_sync": None}

    args = {"search_people": {"search": "Jane"}, "get_person": {"person_id": "1"}}.get(tool_name, {})
    replies = [
        {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": tool_name, "arguments": args}}]},
        {"role": "assistant", "content": "done"},
    ]

    async def post(self, url, json):
        payloads.append({"tools": json["tools"], "messages": list(json["messages"])})
        return httpx.Response(200, json={"message": replies[len(payloads) - 1]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(agent, "_tool_cache", None)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert asyncio.run(ask("q", mcp, **kwargs)) == "done"
    offered = {t["function"]["name"] for t in payloads[0]["tools"]}
    return offered, payloads[0]["messages"][0]["content"], called, payloads[1]["messages"][-1]["content"]


@pytest.mark.parametrize("tool", ["search_people", "get_person"])
def test_directory_tools_are_off_by_default(monkeypatch, tool):
    offered, prompt, called, reply = _scripted_ask(monkeypatch, tool)
    assert offered == {"get_sync_status"}
    assert "limited to administrators" in prompt
    assert called == []
    assert "Unknown tool" in reply


@pytest.mark.parametrize("tool", ["search_people", "get_person"])
def test_directory_tools_with_opt_in(monkeypatch, tool):
    offered, prompt, called, reply = _scripted_ask(monkeypatch, tool, include_directory=True)
    assert offered == {"search_people", "get_person", "get_sync_status"}
    assert "limited to administrators" not in prompt
    assert called == [tool]
    assert "Jane" in reply


def test_other_tools_work_without_directory(monkeypatch):
    assert _scripted_ask(monkeypatch, "get_sync_status")[2] == ["get_sync_status"]


def _rows(count):
    return [{"name": f"Person {i}", "position": "Vocals"} for i in range(count)]


def _truncated(payload):
    text = json.dumps(payload)
    result = SimpleNamespace(content=[SimpleNamespace(text=text)])
    out = _run(_server(result))
    assert len(out) <= MAX_TOOL_RESULT_CHARS
    notes, _, body = out.rpartition("\n")
    return notes.splitlines(), json.loads(body)


def test_long_list_is_cut_between_records():
    notes, data = _truncated(_rows(200))
    assert notes == [f"showing {len(data)} of 200 records"]
    assert data == _rows(len(data)) and len(data) > 50


def test_totals_and_small_fields_survive_truncation():
    payload = {"total": 200, "key_counts": [{"key": "G", "count": 200}], "schedules": _rows(200)}
    notes, data = _truncated(payload)
    assert notes == [f"showing {len(data['schedules'])} of 200 schedules"]
    assert data["total"] == 200 and data["key_counts"] == payload["key_counts"]


def test_outer_records_are_dropped_before_inner_ones():
    plans = [{"date": f"Day {i}", "confirmed": _rows(15)} for i in range(8)]
    notes, data = _truncated(plans)
    assert notes == [f"showing {len(data)} of 8 records"]
    assert all(len(p["confirmed"]) == 15 for p in data)


def test_a_single_oversized_record_is_cut_inside_its_list():
    notes, data = _truncated([{"date": "Day 1", "confirmed": _rows(200)}])
    assert notes == [f"showing {len(data[0]['confirmed'])} of 200 confirmed"]


def test_inner_lists_of_one_record_shrink_by_the_same_share():
    plan = {"confirmed": _rows(90), "pending": _rows(60), "declined": _rows(30)}
    _, data = _truncated([plan, plan])
    kept = [len(data[0][k]) / len(plan[k]) for k in ("confirmed", "pending", "declined")]
    assert max(kept) - min(kept) < 0.05 and min(kept) > 0.2
