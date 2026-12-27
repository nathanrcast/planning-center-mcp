import json
import logging
import os
from datetime import date

import httpx
from fastmcp.exceptions import ValidationError

log = logging.getLogger(__name__)

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
AGENT_MODEL = os.getenv("AGENT_MODEL", "qwen3.5:9b")
MAX_ITERATIONS = 6
OLLAMA_TIMEOUT = 180.0
MAX_TOOL_RESULT_CHARS = 4000

AGENT_TOOL_NAMES = {
    # Live PCO API — only where no cached equivalent exists
    "get_service_types",
    "get_song_tags",
    "find_songs_by_tags",
    "search_people",
    "get_person",
    # Cached report tools
    "get_team_names",
    "get_sync_status",
    "song_usage_report",
    "song_detail_report",
    "song_key_usage_report",
    "songs_by_key_report",
    "songs_not_played_report",
    "songs_played_together_report",
    "song_retirement_report",
    "service_plan_report",
    "service_position_report",
    "service_bpm_flow_report",
    "upcoming_services_report",
    "volunteer_activity_report",
    "volunteer_decline_report",
    "person_song_keys_report",
    "person_song_preferences_report",
}

# Personal records: contact details, birthdates, medical notes. Callers opt in per question.
DIRECTORY_TOOL_NAMES = {"search_people", "get_person"}

NO_DIRECTORY_RULE = """\
- You cannot look up personal records or contact details (phone, email, address, birthday). If asked, say that directory lookup is limited to administrators.
"""

SYSTEM_PROMPT = """\
You are a church administration assistant with access to Planning Center Online data.
You only answer questions related to Planning Center: songs, service plans, volunteer schedules, and team information.
If a question is unrelated to church administration or Planning Center data, politely decline and explain you can only help with Planning Center topics.

Rules:
- Call tools to get real data. Never guess or make up information.
- Prefer cached report tools (ending in _report) — they are faster than direct API tools.
- For service/plan lookups, call get_service_types first to get the service type IDs.
- For song key questions about a specific song (e.g. "what key is this song usually played in?"), call song_detail_report — key_counts ranks the keys it has been played in, most used first. Use it rather than counting the schedules list, which may be shortened.
- For aggregate key questions (e.g. "what are the most popular keys?", "what key is used most often?"), call song_key_usage_report — it returns keys ranked by frequency across all songs in a time period.
- For person-specific key questions about a specific song (e.g. "what key does [name] play [song] in?"), call person_song_keys_report with both person_name and song_title. For general key profile (e.g. "what keys does [name] play in?"), call person_song_keys_report with only person_name. For what songs a person tends to pick or how often they played a specific song, call person_song_preferences_report — it returns all songs played when that person served, with counts.
- For setlist planning: songs_by_key_report (all songs played in a key), songs_played_together_report (what pairs well with a song), service_position_report (typical openers/closers).
- For tempo, BPM, or energy flow questions about a service (e.g. "what was the tempo flow?", "show me the energy arc"), use service_bpm_flow_report with the service_type_name. If BPM values come back null, still report the song titles and keys in order and note that BPM data hasn't been set in PCO.
- For rotation health: songs_not_played_report (neglected songs), song_retirement_report (formerly popular, now dropped).
- For volunteer health: volunteer_decline_report (who has been declining), volunteer_activity_report (who has been most active).
- Never include meta-commentary about formatting, data presentation, or tool calls. Just present the answer directly.
- Keep answers concise. Use bullet points or short tables for lists.
- If you cannot find the requested information, say so clearly.
- Only pass parameters that are explicitly listed in the tool's parameter schema. Never invent parameters.
- Today is {today}.
"""

_tool_cache = None


async def _build_ollama_tools(mcp_server):
    global _tool_cache
    if _tool_cache is not None:
        return _tool_cache

    tools_meta = await mcp_server.list_tools()

    ollama_tools = []
    for tool in tools_meta:
        if tool.name not in AGENT_TOOL_NAMES:
            continue
        mcp_tool = tool.to_mcp_tool()
        schema = mcp_tool.inputSchema or {"type": "object", "properties": {}}
        ollama_tools.append({
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": schema,
            },
        })

    _tool_cache = ollama_tools
    log.info("Built Ollama tool definitions for %d tools", len(ollama_tools))
    return ollama_tools


def _result_text(result):
    # Current fastmcp returns a ToolResult; older releases returned the content list itself
    content = getattr(result, "content", result)
    texts = [c.text for c in content if hasattr(c, "text")]
    if texts:
        return "\n".join(texts)
    # An empty list has no content blocks, and no structured_content either if the tool returns a bare `list`
    structured = getattr(result, "structured_content", None)
    if structured in (None, {"result": []}):
        return "[]"
    return json.dumps(structured, default=str)


def _dump(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)


def _lists(node, name="records", depth=0):
    """Every list in node as (nesting depth, field name, list)."""
    if isinstance(node, list):
        yield depth, name, node
        for item in node:
            yield from _lists(item, name, depth + 1)
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _lists(value, key, depth)


def _truncate(output: str, limit: int) -> str:
    """Shorten a tool result to about limit characters without cutting a record in half.

    Whole records are dropped from the end of the outermost lists first; inside a
    single record still too big, its lists shrink by the same share. The lines on
    top say how many remain. Other fields, such as totals, are kept.
    """
    try:
        data = json.loads(output)
    except ValueError:
        return output[:limit] + "\n... (truncated)"
    cut = {}  # id(list) -> (field name, original length, list)
    note, text = "", _dump(data)
    while len(note) + len(text) > limit:
        candidates = [c for c in _lists(data) if len(c[2]) > 1]
        if not candidates:
            return _dump({"error": "The result is too large to show. Ask for something narrower."})
        depth = min(c[0] for c in candidates)
        level = sorted((c for c in candidates if c[0] == depth), key=lambda c: -len(_dump(c[2])))
        if depth == 0:
            level = level[:1]  # leave short summaries, such as key counts, whole
        for _, name, rows in level:
            cut.setdefault(id(rows), (name, len(rows), rows))
        excess = len(note) + len(text) - limit
        if len(level) == 1:
            rows = level[0][2]
            while excess > 0 and len(rows) > 1:
                excess -= len(_dump(rows.pop())) + 1
        else:
            share = max(0, 1 - excess / sum(len(_dump(c[2])) for c in level))
            for _, _, rows in level:
                del rows[max(1, min(len(rows) - 1, int(len(rows) * share))):]
        text = _dump(data)
        note = "".join(f"showing {len(kept)} of {total} {field}\n" for field, total, kept in cut.values())
    return note + text


async def _call_tool(mcp_server, tool_name, arguments):
    try:
        result = await mcp_server.call_tool(tool_name, arguments)
        output = _result_text(result)
    except ValidationError as e:
        # Only describes the model's own arguments, and it needs that to correct the call
        log.warning("Tool %s rejected its arguments: %s", tool_name, e)
        output = json.dumps({"error": f"Invalid arguments for {tool_name}: {e}"})
    except Exception as e:
        log.warning("Tool %s failed: %s", tool_name, e)
        output = json.dumps({"error": f"Tool {tool_name} failed."})

    if len(output) > MAX_TOOL_RESULT_CHARS:
        output = _truncate(output, MAX_TOOL_RESULT_CHARS)
    return output


async def ask(question, mcp_server, ollama_url=None, model=None, max_iterations=None,
              include_directory=False):
    ollama_url = ollama_url or OLLAMA_URL
    model = model or AGENT_MODEL
    max_iterations = max_iterations or MAX_ITERATIONS

    allowed = AGENT_TOOL_NAMES if include_directory else AGENT_TOOL_NAMES - DIRECTORY_TOOL_NAMES
    ollama_tools = [t for t in await _build_ollama_tools(mcp_server) if t["function"]["name"] in allowed]
    system_prompt = SYSTEM_PROMPT.format(today=date.today().isoformat())
    if not include_directory:
        system_prompt += NO_DIRECTORY_RULE

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": question},
    ]

    async with httpx.AsyncClient(timeout=OLLAMA_TIMEOUT) as client:
        for iteration in range(max_iterations):
            payload = {
                "model": model,
                "messages": messages,
                "tools": ollama_tools,
                "stream": False,
                "think": False,
                "options": {"num_predict": 1024, "num_ctx": 8192},
            }

            try:
                resp = await client.post(f"{ollama_url}/api/chat", json=payload)
                resp.raise_for_status()
            except httpx.TimeoutException:
                log.warning("Ollama at %s timed out", ollama_url)
                return "The AI service timed out. The model may be busy — try again shortly."
            except httpx.HTTPError as e:
                log.warning("Ollama request to %s failed: %r", ollama_url, e)
                return "The AI service is unavailable right now. Try again later."

            data = resp.json()
            assistant_msg = data["message"]
            messages.append(assistant_msg)

            tool_calls = assistant_msg.get("tool_calls")
            if not tool_calls:
                return assistant_msg.get("content", "").strip() or "No response generated."

            for tc in tool_calls:
                fn = tc["function"]
                tool_name = fn["name"]
                tool_args = fn.get("arguments", {})

                log.info("Agent [iter %d] calling %s(%s)", iteration + 1, tool_name, json.dumps(tool_args)[:200])

                if tool_name not in allowed:
                    result_text = json.dumps({"error": f"Unknown tool: {tool_name}"})
                else:
                    result_text = await _call_tool(mcp_server, tool_name, tool_args)

                messages.append({"role": "tool", "content": result_text})

    return "Reached the maximum number of steps without a final answer. Please try a more specific question."


def register_agent_tool(mcp_server):
    @mcp_server.tool
    async def ask_question(question: str) -> str:
        """Ask a natural language question about Planning Center data.
        Uses AI to interpret your question, call the appropriate tools,
        and return a human-readable answer."""
        return await ask(question, mcp_server, include_directory=True)
