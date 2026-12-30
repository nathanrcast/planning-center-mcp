# Planning Center MCP Server

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io) server for [Planning Center Online Services](https://www.planningcenteronline.com/services). Gives AI agents (Claude, etc.) direct access to your worship plans, song library, teams, and volunteer data.

Includes a built-in AI agent (`ask_question`) that accepts natural language questions and calls tools automatically using a local [Ollama](https://ollama.ai) model.

## Tools

### AI Agent
| Tool | Description |
|------|-------------|
| `ask_question` | Ask a natural language question about your PCO data. Uses a local Ollama model to call the appropriate tools and return a human-readable answer. |

### Services & Plans
| Tool | Description |
|------|-------------|
| `get_service_types` | List all service types |
| `get_plans` | Paginated plans for a service type (most recent first) |
| `get_plan_items` | Get songs, headers, and media in a plan |
| `get_plan_team_members` | Get volunteers assigned to a plan |
| `get_plan_details` | Get items and team members in one call |
| `create_plan_item` | Add a song, header, media, or generic item to a plan, optionally positioned by sequence |
| `update_plan_item` | Update a plan item's title, song/arrangement/key, sequence, length, or description |
| `delete_plan_item` | Remove an item from a plan |

### Songs & Arrangements
| Tool | Description |
|------|-------------|
| `get_songs` | Paginated song library listing |
| `get_song` | Get a song by ID or search by title |
| `get_song_schedules` | Schedule history for a song, newest first (past 100 entries: the newest 100 and the total) |
| `get_arrangements` | List arrangements, or get a specific one by ID |
| `get_keys_for_arrangement` | Available keys for an arrangement |
| `get_arrangement_attachments` | List file attachments (PDFs, audio, etc.) |
| `create_song` | Create a new song |

### Tags
| Tool | Description |
|------|-------------|
| `get_song_tags` | List all available song tags by group |
| `assign_tags_to_song` | Add tags to a song by name, keeping its other tags (`replace=True` drops them) |

### File Visibility (Attachment Types)
| Tool | Description |
|------|-------------|
| `get_attachment_types` | List org-level file classification types |
| `create_attachment_type` | Create custom types (Lead Sheet, Guitar Tab, etc.) |
| `get_team_positions` | Get teams, positions, and their attachment type mappings |
| `map_positions_to_attachment_types` | Assign which file types a position can see |
| `enable_attachment_types` | Toggle position-based file visibility on a service type |

### Reports (cached data)

**Sync**
| Tool | Description |
|------|-------------|
| `sync_pco_data` | Sync PCO data (incremental by default, `full=True` for complete re-sync, which also removes what was deleted in PCO) |
| `get_sync_status` | Last sync and last attempt times, what the last attempt failed on, and how many records await a retry |
| `get_team_names` | All team names from synced data |

**Song Library**
| Tool | Description |
|------|-------------|
| `song_usage_report` | Ranked song play counts with optional date range and service type filters |
| `song_detail_report` | Full song details: arrangements, times played in each key, key-per-schedule history |
| `song_key_usage_report` | Keys ranked by frequency across all songs in a time period |
| `songs_by_key_report` | All songs ever played in a specific key (e.g. `G`, `Bb`), ranked by count |
| `songs_not_played_report` | Songs not played in the last N months — sorted by most recently used before the cutoff |
| `songs_played_together_report` | Songs most frequently paired with a given song in the same service |
| `song_retirement_report` | Songs that were played frequently in an older window but have since dropped off |
| `service_bpm_flow_report` | Tempo (BPM) and key progression across recent services, in song order |
| `search_lyrics_report` | Songs whose lyrics or themes contain any of the given terms (word-prefix match: `joy` finds `joyful`), with the matching lines |
| `get_songs_missing_lyrics` | Songs with no lyrics stored — these can never match a lyric search |
| `find_songs_by_tags` | Songs carrying all the given tags, or any of them with `match_all=False` |

**Service Plans**
| Tool | Description |
|------|-------------|
| `service_plan_report` | Recent plans with setlists (including key per song) and team rosters |
| `upcoming_services_report` | Upcoming plans with confirmed / pending / declined team members |
| `service_position_report` | Songs most commonly used in a given service position (`intro`, `outro`, `middle`) |

`start_date` and `end_date` can each be given alone (the other defaults to the `months` cutoff or to now), and a date-only `end_date` includes that day.

**Volunteers & People**
| Tool | Description |
|------|-------------|
| `volunteer_activity_report` | Volunteer frequency with optional team and date filters |
| `volunteer_decline_report` | Volunteers with the most declined requests, including decline rate |
| `person_song_keys_report` | Keys used in plans where a person served, optionally filtered by role |
| `person_song_preferences_report` | Songs played when a person served, optionally filtered by role |

---

## AI Agent: `ask_question`

The `ask_question` tool runs a multi-step tool-calling loop using a local Ollama model. It selects and chains the appropriate tools automatically based on your question, then returns a concise, human-readable answer. The same loop is importable as `planning_center_mcp.agent.ask()`.

### How It Works

1. Your question is sent to the Ollama model along with the schemas for 22 curated read-only tools
2. The model decides which tools to call and with what parameters
3. Tool results are fed back to the model; a result over 4,000 characters is cut down to whole records, with a note of how many are shown
4. Steps 2–3 repeat (up to 6 rounds) until the model produces a final answer

Most of the tools read the synced data. The live ones are `get_service_types`, `get_song_tags`, `search_people` and `get_person`. Lyric search is not among the agent's tools.

`search_people` and `get_person` return personal records. `ask_question` offers them; `agent.ask()` leaves them out unless the caller passes `include_directory=True`.

### Configuration

| Environment Variable | Default | Description |
|---|---|---|
| `OLLAMA_URL` | `http://localhost:11434` | Ollama instance URL |
| `AGENT_MODEL` | `mistral-small3.1` with Docker Compose, `qwen3.5:9b` otherwise | Model to use for tool calling |

Any model with tool-calling support works. Larger models (24B+) are significantly more reliable at multi-step reasoning. Tested with `mistral-small3.1`.

### Example Questions

**Song Library**
```
What are our top 10 most played songs over the last 6 months?
When did we last play "How Great Is Our God"?
What key do we usually play "Blessed Be Your Name" in?
What songs have we not played in the last 3 months?
What songs have we quietly dropped from rotation this year?
```

**Keys & Setlist Planning**
```
What are the most popular keys we use?
What songs can we do in G?
What songs pair well with "Cornerstone"?
What do we usually open with?
What's our typical tempo arc through a service?
```

**Service Plans**
```
What songs did we play last Sunday?
Show me the last 3 Sunday morning setlists with keys.
Who hasn't responded yet for upcoming services?
```

**Volunteers & Teams**
```
Who are our most active volunteers over the last 3 months?
Who has been declining a lot of service requests lately?
Who is on the worship team this Sunday?
```

**Person-Specific**
```
What keys does [name] play in when on guitar?
What songs does [name] tend to pick when leading worship?
What key does [name] usually play "Cornerstone" in?
```

**General**
```
When was the data last synced from Planning Center?
What service types do we have?
```

### Prompting Tips

- **Be specific with time ranges**: "last 3 months" or "since January" works better than "recently"
- **Name songs directly**: Use the song title as it appears in PCO for best results
- **Ask one thing at a time**: Multi-part questions ("top songs AND who played last week") can confuse the model — ask them separately
- **For volunteers, specify the team**: "Who is on the band this Sunday?" is clearer than "who is volunteering?"
- **Synced data vs live data**: Reports (song usage, volunteer activity, upcoming services) query the local MongoDB cache — run a sync first if your data may be stale. Service types, tag names and directory lookups hit PCO live.
- **The agent won't modify data**: It only has access to read-only tools. Write operations (creating songs, assigning tags) must be called directly.

---

## Setup

### 1. Get PCO API Credentials

Create a Personal Access Token at the [PCO Developer Portal](https://api.planningcenteronline.com/oauth/applications).

### 2. Configure

```bash
cp .env.example .env
# Edit .env with your PCO credentials, MongoDB password, and Ollama URL
```

### 3. Run with Docker (recommended)

```bash
docker compose up -d
```

The MCP endpoint will be available at `http://localhost:8080/mcp`. Every request needs `Authorization: Bearer <MCP_AUTH_TOKEN>`; the server refuses to start without a 32+ char token.

### 4. Run Locally (alternative)

```bash
pip install .
planning-center-mcp
```

Requires a running MongoDB instance (set `MONGO_URI` in `.env`).

---

## Connect to Claude

### Claude Desktop

Add to your `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "planning-center": {
      "type": "http",
      "url": "http://localhost:8080/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_AUTH_TOKEN>"
      }
    }
  }
}
```

### Claude Code

Add to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "planning-center": {
      "type": "http",
      "url": "http://localhost:8080/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_AUTH_TOKEN>"
      }
    }
  }
}
```

---

## Architecture

```
PCO API ← pypco ─┬─ services.py   (direct API tools)
                 └─ sync.py ──── MongoDB ─┬─ queries.py ─ reports.py (cached reports)
                                          └─ llm.py (embeddings, optional AI summaries)

agent.py  ─ Ollama (tool-calling loop) ─ dispatches to any registered tool
```

- **Direct tools** (`services.py`): Hit the PCO API live. No cache needed.
- **Report tools** (`reports.py`): Query local MongoDB for aggregated data. Run `sync_pco_data` to refresh.
- **Lyrics**: sync stores each arrangement's lyrics from PCO, and the slide text of the song's ProPresenter `.pro` attachment (`propresenter.py` reads the RTF blocks inside the protobuf). `search_lyrics_report` covers both and says which matched. A `.pro` is re-downloaded only when PCO reports it changed, or after a parser update, which takes a full sync to reach every song.
- **Sync** (`sync.py`): Incremental by default — only fetches records updated since the last sync. A failure is listed under `errors` and the rest carries on. A plan, song or `.pro` download that failed is retried on every sync, and a service type whose plans could not be listed catches up from where it stopped. The last-sync time is held back only when the service type or song listing itself fails. Deleted plans and songs are removed by a full sync; a service type PCO stops listing is no longer synced but keeps its history.
- **Agent** (`agent.py`): Accepts a natural language question, builds an Ollama tool-calling loop over 22 curated read-only tools, and returns a plain-text answer.
- **AI features** (`llm.py`): Optional. Enables AI-generated summaries via Ollama.

---

## Development

```bash
pip install -e ".[dev]"
pytest
```
