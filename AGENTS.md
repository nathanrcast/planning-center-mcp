# planning-center-mcp — agent notes

MCP server + pip package for Planning Center Online (Services): PCO API tools, a MongoDB cache with report queries, and an Ollama-backed `ask_question` agent. Tool list and setup: `README.md`. **Public repo** — lab details go in the gitignored `CLAUDE.local.md`.

## Commands

- `pip install -e ".[dev]" && pytest -q` (tests in `tests/`, no network).
- `docker compose up -d --build` — service `mcp` + `mongo`.

## Consumers — changes ship by commit pin

- **Downstream consumers install this package from GitHub, pinned to a commit.** A change reaches one only after it is pushed to `main` *and* the consumer bumps its pin and rebuilds. Keep `queries`/`agent` signatures backward compatible or change the consumer in step.
- The container runs code from `/app`, not site-packages (the Dockerfile installs only `__init__.py`, then copies the source). Scripts run inside it need `cd /app && PYTHONPATH=/app python …` or they fail with `ModuleNotFoundError: planning_center_mcp.sync`.

## Invariants

- **Lyrics come from Mongo, never the PCO API** (it has no lyric search). Two sources per song, both stored by `sync_pco_data`: PCO arrangement lyrics, and ProPresenter 7 `.pro` attachments (protobuf with RTF slide text, parsed in `propresenter.py` — no published schema). **Bump `PARSER_VERSION` after changing extraction** and re-sync; the cache is keyed on attachment id + `updated_at` and never re-reads otherwise.
- **PCO's `assign_tags` replaces a song's whole tag set** — `assign_tags_to_song` reads the current tags and sends them back with the new ones unless `replace=True`. Keep any other tag write doing the same.
- **Sync deletes a cached plan or song only on a full sync, after a non-empty listing that did not fail, and only once a GET of that id returns 404** (offset paging can skip a live record; one that answers is stored). A service type missing from the listing is marked `inactive` and skipped, and its plans are never deleted. `sync_meta` `failed` holds what is still owed: failed plans, songs and `.pro` downloads (retried every sync until they succeed or PCO answers 404), and per service type the `updated_after` its plans still need. `last_sync` advances unless the service type or song listing itself failed.
- **`agent.ask()` offers the People tools (`DIRECTORY_TOOL_NAMES`) only with `include_directory=True`** — the default is off so a consumer has to opt in per caller. A new agent tool that returns personal records belongs in that set. The `ask_question` MCP tool opts in: its clients can already call `search_people` directly.
- Agent calls to Ollama use `/api/chat` with `think: false`; the model comes from `AGENT_MODEL` (the hardcoded fallback in `agent.py` is overridden in every deployment).

## Traps

- **The PCO token can't create tags** — `create_song_tag` returns "Permission denied". It can assign existing tags; new ones are created in the PCO Services UI (Songs → Tags).
- One song (Gratitude) 422s on PCO's `/attachments/{id}/open` — PCO-side; it's logged and skipped.
- Nothing schedules `sync_pco_data`. Each consumer's Mongo drifts until someone syncs it.
- PCO filters must be passed as `**{"where[field]": value}`; pypco sends `where={...}` as `?where=field`, which filters nothing.
- After a `PARSER_VERSION` bump, run a full sync: an incremental one only revisits songs PCO reports as updated.
- `llm.py` hardcodes `EMBED_MODEL` (`nomic-embed-text`) — that model must stay installed on the Ollama host.

## Review focus

- Signature or return-shape changes in `queries.py`/`agent.py` (downstream consumers import them).
- Tag writes that drop existing tags; extraction changes without a `PARSER_VERSION` bump.
