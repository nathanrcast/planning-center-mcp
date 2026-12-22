import asyncio
import json
from types import SimpleNamespace

from fastmcp import FastMCP

from planning_center_mcp.agent import MAX_TOOL_RESULT_CHARS, _call_tool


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
    result = SimpleNamespace(content=[], structured_content={"result": []})
    assert json.loads(_run(_server(result))) == {"result": []}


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
