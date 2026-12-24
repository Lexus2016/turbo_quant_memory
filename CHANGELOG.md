# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.1] - 2026-12-24

### Fixed
- World model: an episode that closed by itself (client disconnected, or 30 minutes without calls) now accepts `record_observation` and the agent's own verdict when the call names its `episode_id`. Before, a client that started one server process per call could not finish its task with `outcome_source=agent`.

## [1.0.0] - 2026-12-23

### Added
- World model, on by default (`TQMEMORY_WORLD_MODEL=0` turns it off for a client, `TQMEMORY_LEARNING=off` keeps the tools but stops automatic episodes and reminders): the agent turns reviewed work into confirmed rules, map nodes and tested procedures, and gets them back in a short brief at the start of a task. Eight new MCP tools, `source_filter="world"` in search, world checks in `lint_knowledge_base`. Dated rules keep their earlier text for earlier work. See `docs/world-model.md`.
- Projects with existing notes profit at once: the brief of a task includes up to five earlier notes about it (45-70 ms on a base of ten thousand notes), and the agent distills a few of them into rules as it works.
- `turbo-memory-mcp procedure test | run | approve | list` runs procedures in their own process with limits on time, output and environment; vault secrets are passed by name and masked. External effects need the owner's approval of every version.
- The brief divides the work: rules that a tested procedure applies are only named, the others are given in full for the agent to watch. While learning, the server names confirmed rules that a procedure still leaves out.
- `turbo-memory-mcp world list | show | rollback | retire | status` lets the owner review and undo what was learned.
- The world model refuses text that holds a well-known credential or a value from the project's vault, also when it is encoded. While the vault is locked only the first check works.
- Optional prompt and stop hooks for Claude Code; see `CLIENT_INTEGRATIONS.md`. tqmemory never edits client settings.
- `jsonschema` and `pyyaml` are now direct dependencies; they were already installed through the MCP SDK and `fastembed`.

### Changed
- Clients see eight more tools (37 instead of 29) and longer server instructions. With `TQMEMORY_WORLD_MODEL=0` the tool list is the same as before.
- Restart every MCP client after the upgrade: they share one background process, and an older one does not know the new tools.
- `server.py` is split into `mcp_app`, `dispatcher`, `index_sync` and `tools/`; its public names are still importable from `turbo_memory_mcp.server`.

### Fixed
- Windows: saving a note or a secret no longer fails with "Access is denied" when another process reads the same file at that moment; tqmemory tries again for up to three seconds.
- Windows: vault metadata that cannot be read for a moment is no longer taken for missing. Writing it back without its salt could have locked a passphrase vault for good.

## [0.36.1] - 2026-11-09

### Fixed
- `doctor` now checks a running daemon through the authenticated protocol. Its former raw socket probe could block the daemon listener and cause a reconnecting agent to mistake a healthy primary for a stale one.
- The daemon authenticates each client in its own worker, so a silent or disconnected peer cannot block the listener and prevent other agents from connecting.

## [0.36.0] - 2026-11-09

### Added
- Automatic, primary-owner-only LanceDB maintenance starts in the background after startup and repeats every six hours. It optimizes tables with unindexed full-text rows or versions past the seven-day retention window, under the same per-scope locks as MCP calls. Proxy and uncoordinated standalone clients do not run duplicate workers.
- `turbo-memory-mcp index-status` reports retrieval size, row coverage, and expired-version counts without modifying storage.

### Changed
- Full retrieval sync compares streamed non-vector row signatures and skips unchanged rows, avoiding repeated embeddings and LanceDB versions while still detecting same-second content or metadata edits. Legacy tables re-embed once; changes to the model, backend, or backend package version force a full vector rebuild on the next full sync.
- Source Markdown and canonical JSON remain unchanged; LanceDB maintenance never deletes unverified files.

## [0.35.0] - 2026-11-09

### Added
- `list_projects`, `set_project_labels`, `bind_project`, and `unbind_project`
  expose the local project catalog and exact folder aliases to agents. The
  `projects` CLI command lists saved projects and labels.
- `select_project(project_id)` switches one MCP connection to an existing
  project without saving a folder path; `select_project()` restores automatic
  detection. Selection leaves the original project manifest unchanged.
- Isolated transfer and restore coverage for project notes, global notes,
  project labels, and the secrets vault. Test storage is removed afterwards.
- **`doctor` now checks that the index can be read** (#7). It checked the
  lockfile, the socket, migrations and the project, but never opened the
  index, so it printed `All checks passed.` for a table that `semantic_search`
  could not read (#5). It now runs the same read probe as `self_test` (#6) and
  prints `[PASS] read path (project): N rows checked` per scope, or
  `[FAIL] read path (project): <item_id>: <error>`, which counts as an issue
  and gives a non-zero exit code. The check only reads, so it is safe next to
  a running daemon. The `SKILL.md` diagnostics row says so too.

## [0.34.0] - 2026-10-21

### Added
- **`self_test` now reads the index and reports `degraded` when a search could
  not** (#6). It returned a static snapshot of the contract and never opened
  the index, so a table that `semantic_search` could not read (#5) still
  reported ok. It now runs up to 10 rows of each source kind, per scope,
  through the code a search runs on a row (scoring, the result card and its
  payload) and returns `read_probe` with a `state` of `ok` or `failed` for
  `project` and `global`. A failed scope names the first row that broke
  (`item_id`) and the error, and sets `status` to `degraded`. The probe is
  read-only and needs no embedder: it never syncs, backfills or builds an
  index. Rows are sampled by kind because a sync writes every markdown block
  before the notes, so a plain head sample would never reach a damaged note.
  A note whose JSON is gone is counted in `rows_skipped`, as a search skips
  it. If the probe itself crashes, `read_probe` is `{"state": "unavailable"}`
  with the error and `status` stays `ok`. `health` is unchanged on purpose: it
  is a liveness check with no access to the store.

## [0.33.1] - 2026-10-21

### Fixed
- **`semantic_search` no longer fails with `TypeError: 'NoneType' object is not
  iterable` on an index that holds NULL list columns** (#5). The 0.32.0 repair
  of null-typed mirror columns dropped and re-added `heading_path` and `tags`,
  and the re-added column is NULL in every existing row, although those rows
  meant an empty list. Search read `heading_path`/`tags` with
  `.get(key, [])`, which does not help when the key is present with a `None`
  value, so project and hybrid search failed on any table repaired that way
  (a global table breaks the same way after its next write). Rows now leave
  the index with NULL list columns read as `[]`, so an existing table is
  searchable at once. The first search of a table in a process, and any later
  write to it, also fills those NULLs with empty lists in place (no
  re-embedding, no full re-sync); a failed fill never fails the search. Only
  the list columns are filled; a NULL `block_id`, `note_kind` or `note_id` is
  correct for the other kind of row.

## [0.33.0] - 2026-10-19

### Changed
- **An idle session no longer counts as an active peer.** A session whose
  process was alive but that made no tqmemory call for 30 minutes stayed in
  `workspace_status.sessions` and its announced areas stayed in `overlaps`,
  so an agent that had been quiet for an hour could still make another
  agent hold back. Such a session now appears under `idle_sessions` (with
  `idle_for_s`) and an `idle_note`, and its areas are left out of
  `overlaps` in `workspace_status` and `announce_work`. `health` and
  `server_info` report `live_sessions` for active sessions only, plus a new
  `idle_sessions` count; the calling session always counts as active. The row is kept: the session's next call makes it
  active again, and journaling and the process-liveness pruning are
  unchanged. A session that edits files without calling tqmemory looks
  idle; its file changes still show under `recent_changes`.

## [0.32.0] - 2026-10-17

### Changed
- **Calls for different projects no longer wait on each other.** The daemon
  had one dispatch lock for the whole machine. A long reindex in one project
  therefore made every other agent's tqmemory call fail. Each call now takes
  the lock of its own project. Only writes to global memory also take one
  global-scope lock, always after the project lock: `promote_note`,
  `self_test`, and `remember_note`, `deprecate_note`, `link_entities` and
  `unlink_entities` with `scope="global"`. A global or hybrid search takes
  it only around its refresh of the global index, so it never holds it
  across its own project's refresh. Reads need no lock, because every store
  write is an atomic file replace. The busy error still names the call that
  blocks.
- The shared embedding model is now loaded once under a lock. It encodes in
  chunks of 64 texts, so a bulk re-embed in one project delays another
  project's query by at most one chunk.
- Usage statistics take a lock around their read-modify-write. With
  parallel projects, concurrent searches lost counts: 170 of 200 updates in
  a test.
- **A full index rebuild streams in chunks.** It used to build every row,
  embed every text in one call and keep every row with its 384-float vector
  in memory, which reached several hundred MB at 40k blocks. It now embeds
  and merges 256 rows at a time, then deletes rows the store no longer has,
  with at most 500 ids per delete statement. The rows it returns carry no
  vectors or content. Incremental block syncs stream the same way.
- **A search no longer waits for a large reindex.** Before answering, a
  search or hydrate used to bring its project's index fully up to date. A
  large change, such as a new agent worktree or a first index, then took
  minutes and timed out that call and every other call of the project.
  Now the inline refresh does at most 25 changed files and 500 mirror rows
  (`TQMEMORY_INLINE_REFRESH_FILES`, `TQMEMORY_INLINE_REFRESH_ITEMS`). The
  row budget includes the blocks of changed files, so even one file with
  thousands of sections is split across batches. A background worker
  finishes the rest in batches of 50 files and 1,000 rows, each batch under
  the project's lock. While that runs, results carry
  `index_refresh: {"state": "refreshing", "pending_files": N,
  "pending_items": M}`.
  - Files past the budget are never mistaken for deleted ones.
  - A job that stops making progress, such as one blocked by unreadable
    blocks, ends instead of looping.
  - On shutdown the background batch finishes before the daemon lock is
    handed to another process.
  - `index_paths` payloads gain `remaining_files`.
- **Index runs no longer read every block file.** A file's existing block
  ids come from its manifest. Block files no manifest references, left
  behind by a crash, are deleted by the next run.
- **An interrupted index run can no longer leave the index stale for good.**
  Before, a run that died after writing manifests but before updating the
  mirror left old content searchable indefinitely. Each manifest now records
  which of its blocks still have to reach the mirror, in the same atomic
  write as its new checksum, and the next refresh mirrors them.
- Mirror sync calls (`sync_project`, `sync_global`, `sync_project_notes`,
  `sync_global_notes`, `sync_project_blocks`, `upsert_rows`) return a row
  count instead of row lists that grew with the corpus.

### Fixed
- **Note writes no longer force a full re-sync of the project index.** A
  mirror table first created from markdown rows alone got its schema
  inferred from that data: `note_kind`/`note_id` typed as null and `tags` as
  `list<null>`. From then on every note upsert failed with LanceDB's `Spill
  has sent an error` and fell back to re-embedding the whole project. Tables
  are now created with the declared schema. Existing tables have their
  null-typed columns, which hold no data, dropped and re-added with the
  right type before the next write, with no re-embedding.
- **Proxied calls honour the dispatch-lock bound.** The daemon listener took
  the dispatch lock with no time limit before handing a call to the
  dispatcher, which then re-entered the same lock for free. So the 30 s
  bound from issue #103 never applied to calls from other sessions. They
  waited out the 120 s RPC deadline and failed with `daemon connection
  timeout`. They now get `memory server busy: '<tool>' holds the dispatch
  lock` after `TQMEMORY_DISPATCH_LOCK_TIMEOUT` (30 s), naming the call that
  blocks them.
- **A search no longer reads every markdown block file or every vector.**
  The rebuild check read all block JSON files to evaluate a yes/no question,
  and drift repair read them all again just for their ids. Block ids now come
  from file names. The mirror's id and timestamp columns are read without
  the 384-float vectors. On a 5k-block project a warm search dropped from
  about 1.5 s; at 40k blocks each skipped read was about 4 s. Per-search
  memory for the mirror read falls from about 5 KB to under 0.1 KB per row.
- **A corrupt block file no longer forces a full re-sync on every search.**
  The block sync now skips an unreadable block with a log line instead of
  failing into the full-rebuild fallback.
- **Indexing streams blocks.** Grouping block ids for an index run, and
  dropping a root, iterate the block files one at a time. They no longer
  hold every block's full JSON in memory.

## [0.31.1] - 2026-10-17

### Fixed
- **Markdown indexing no longer rereads every block once per file.** For each
  changed or deleted file, an index run read all of the project's block JSON
  files to find that file's blocks, so one run cost O(files × blocks). In a
  project with 40k blocks, the search-time reindex ran for hours under the
  daemon's dispatch lock. Every other client's call then failed with
  `daemon RPC ... mid-call failure after send: TimeoutError: daemon connection
  timeout`. A run now scans the blocks a fixed number of times, however many
  files changed, and dropping a root scans them once per root.
- **Directory patterns in `.tqmemoryignore` work.** A trailing slash
  (`.data/`, `backups/`) was matched literally, so those patterns skipped
  nothing. It now marks a directory, as in `.gitignore`. A pattern with an
  inner slash (`.claude/worktrees`) also matches the files under that
  directory.
- **Agent worktrees are skipped by default.** Claude Code keeps full copies of
  the repository for its agents under `.claude/worktrees`. Indexing and
  linting now skip that directory, so the corpus no longer grows with every
  agent.

## [0.31.0] - 2026-10-16

### Added
- **Workspace coordination for several agents in one working tree.** Automatic,
  no setup, MCP only. Sessions see each other's live status, announced work
  and recent file changes. On ordinary tool responses a short `workspace`
  field appears only when something new happened, and never for a lone
  session; `health` and `server_info` always carry a workspace diagnostics
  block.
- **Five tools:** `announce_work`, `finish_work`, `workspace_status`,
  `file_history` and `restore_file`. Announcements are information only; they
  never block or order work.
- **Version journal.** While two or more sessions share a git working tree,
  new versions of changed text files (up to 1 MiB, not ignored) are recorded
  content-addressed under tqmemory storage and can be restored; a restore is
  itself undoable. Defaults: 1 MiB per file, a 256 MiB per-project size target
  (not a hard maximum) and 14 days retention, set by
  `TQMEMORY_JOURNAL_MAX_FILE_BYTES`, `TQMEMORY_JOURNAL_MAX_BYTES` and
  `TQMEMORY_JOURNAL_RETENTION_DAYS`. `TQMEMORY_WORKSPACE_DISABLE=1` turns the
  feature off.
- **`turbo-memory-mcp files log PATH` and `files restore PATH VERSION`** work
  from a terminal without the daemon.
- **`watchdog` dependency** for the file watcher.
- SKILL.md §3.6 tells agents how to use the coordination tools.

## [0.30.0] - 2026-10-04

### Added
- **`recent_context(format="text")`** returns the same recency window as
  compact plain text: a header, then one line per note with date, kind,
  title and its `hydrate("<id>", "<scope>")` handle, followed by an indented
  summary. On real notes it is about 20% of the JSON size.
- **`recent_context(format="hook")`** wraps that text as Claude Code
  `SessionStart` hook output (`hookSpecificOutput.additionalContext`).
  `CLIENT_INTEGRATIONS` ships a ready `SessionStart` (`matcher: "compact"`)
  `mcp_tool` snippet that re-injects recent memory after every compaction.
  Verified end to end on Claude Code 2.1.289: an `mcp_tool` hook's plain text
  is recorded in the transcript but never shown to the model, while its JSON
  `additionalContext` is. The default JSON payload never reached the
  context either, because it is not hook-output JSON. The default
  `format="json"` output and its output schema are unchanged.

- **SKILL.md §2.5 "Keep tqmemory and this skill in sync".** It covers how to
  compare the skill's `version:` with the package, the upgrade order
  (`uv tool upgrade` → `skill install` → restart MCP clients → `health()`),
  and why installed copies must never be hand-edited. It also states the
  rule for editing the canonical skill: the edit ships in a release that bumps
  the package version, because `skill install` rewrites a copy only when its
  `version:` differs. An edit without a bump never reaches users; this
  machine's copies were still at 0.26.0.
- SKILL.md mentions the optional Claude Code compaction hook and
  `recent_context(format="text")`.

### Changed
- Minimum `mcp` raised from 1.12.4 to 1.19.0. Returning bare text content
  while keeping the dict output schema needs
  `Annotated[CallToolResult, dict]`, which `mcp` < 1.19 mis-parses: on 1.18 the
  JSON mode fails with a `CallToolResult` validation error.

### Fixed
- `skill install --dry-run` printed "would upgraded" / "would installed"; it now
  prints "would be upgraded" / "would be installed".
- **A rejected `index_paths` root stayed registered and broke every later
  reindex.** `index_paths(paths=[...])` persisted each root before checking
  that it was a directory, so a call with a file or a missing path failed but
  left that root behind. Every later `index_paths()` without arguments then
  failed on it, and the pre-search doc refresh swallowed the same error, so
  indexed docs silently stopped updating. All paths are now validated before
  any root is written. A file is rejected with `NotADirectoryError`, a missing
  path with `FileNotFoundError`, and either way nothing is registered.
- **A registered root whose directory vanished aborted the whole reindex.**
  The run raised mid-loop after earlier roots had already written their file
  manifests, so their changes never reached the retrieval index and the next
  run saw them as up to date. Such a root is now skipped and listed under
  `missing_roots` in the `index_paths` payload, and the other roots are
  indexed normally.
- **The doc-freshness check compared each file against the wrong manifest.**
  It used a variable left over from an earlier loop (the last manifest in the
  store) instead of the file's own, so a file whose mtime moved but whose
  content did not (after `git checkout`, `git stash`, `touch`) counted as
  changed, and `health` reported the index as `stale`. Such files are now
  counted separately as `touched_file_count`: they do not mark the index
  stale, but they trigger one cheap pass that records the new mtime without
  re-embedding, so they are not re-hashed before every search.
- **A vanished root started a reindex before every search.** The
  search-time refresh is now gated on a new `needs_reindex` flag that counts
  only what a reindex can act on (changed, touched, deleted and unindexed
  files). `is_stale`, and therefore `health`, still report the missing root.

## [0.29.1] - 2026-09-20

### Fixed
- **`--version` reported the wrong number on every install since 0.28.0.**
  `__init__.py` read package metadata under the pre-rename distribution name
  `turbo-memory-mcp`, which stopped resolving when 0.28.0 renamed the
  distribution to `turbo-quant-memory`. Every installed copy therefore fell
  through to the hardcoded source fallback; 0.28.1-0.28.3 happened to be right
  because the release ritual bumped that literal, and 0.29.0 did not — so
  `turbo-memory-mcp --version` answered `0.28.3`. The same stale string reached
  `server_info`/`health` (`version`), the daemon handshake (`server_version`),
  and the migration log (`package_version`). Fixed by reading the new name
  first, keeping the old one as a fallback for pre-rename environments, and
  pinning the literal to pyproject.toml in `tests/test_version_metadata.py`.
  Reported in #4.
- `server_info`/`health` advertised `package_name: turbo-memory-mcp`, a
  distribution that has not existed since 0.28.0. It is now
  `turbo-quant-memory`. `runtime_command` is deliberately unchanged — the
  console script really is still `turbo-memory-mcp serve`.
- The packaged `SKILL.md` was still stamped `0.28.3`, so `skill install` left
  0.29.0 copies claiming the previous version. The guard that should have
  caught it (`test_skill_version_matches_package_version`) passed only because
  `__version__` was stale in the same way.
- `uv tool upgrade turbo-memory-mcp` no longer resolves after the rename.
  Existing installs upgrade once with `uv tool install --force
  turbo-quant-memory`; the README install section now says so.

## [0.29.0] - 2026-09-20

### Changed
- **The BM25 lane was silenced, not down-weighted, and is now audible.**
  `FTS_LANE_WEIGHT` moves 0.3 -> 0.9. At 0.3 the lane could not surface a single
  row the vector lane had not already found — arithmetic, not corpus luck: with
  `k=60` and `fetch_limit=30` every vector-only RRF score sits in `[1/90, 1/61]`
  while an FTS-only hit at BM25 rank 1 scores `w/61`, so reaching position `p`
  needs `w > (k+1)/(k+p)` (0.87 for position 10, 0.97 for the top 3). At 0.3 an
  FTS-only row scored 0.0049 against a worst-case vector 0.0111 and could only
  reorder rows both lanes already shared. The symptom was in the benchmarks the
  whole time: Hit@3 45.0% against Hit@5 46.3%, a result list that stops filling up.
  - Measured on 300 identifier queries over a real note corpus:
    **Hit@1 35.3% -> 49.0%, Hit@5 46.3% -> 64.7%, MRR 0.402 -> 0.561.**
  - Measured on 179 doc-block queries: **unchanged** (Hit@1 95.5%, MRR 0.973). 0.9
    is Pareto-dominant, so the doc-heavy regression that motivated the original
    down-weighting does not reappear. Equal weight (1.0) buys a further +0.012 MRR
    on notes but costs -0.015 on docs, and was left on the table.
  - Because `0.9/(k+1) < 1/(k+1)`, an FTS-only row still cannot displace a confident
    dense top hit. The lane finally behaves as its own docstring described.
  - No migration, no re-embed, no schema change: the weight is applied at query
    time, so existing installs pick this up without reindexing. Result ORDER will
    change, which is the point.

### Added
- `scripts/build_paraphrase_fixture.py` — builds fixtures for the previously
  unusable `benchmark_paraphrase.py`, whose queries do not come from the gold
  item's own text (`body` and `ident` regimes). The two harnesses that did run
  derive each query from the gold title and saturate (notes: Hit@1 0.99, Hit@3
  1.00), which is why no ranking constant could be calibrated before now.
- `scripts/sweep_ranking_constant.py` — sweeps `VECTOR_GATE_THRESHOLD`,
  `RECENCY_BONUS_MAX` or `FTS_LANE_WEIGHT` over a grid sharing ONE embed pass.
- `scripts/probe_rerank_headroom.py` — measures the ceiling a reranker would be
  competing for before anyone builds one.

### Fixed
- Constant documentation now records what was measured rather than asking for a
  tune. `VECTOR_GATE_THRESHOLD` stays 0.82 (validated: 0.82/0.95/1.01 identical,
  0.00 costs -0.064 MRR). `RECENCY_BONUS_MAX` stays 0.05, at the peak of a
  unimodal curve whose upside is noise and whose downside is not.
  `PROVENANCE_HUMAN_BONUS` is documented as UNCALIBRATABLE: 898 of 905 active
  notes are `provenance=agent` and 7 are `human-explicit`, so no Hit@k/MRR
  benchmark can separate it from noise. The RRF `k` is documented as not a useful
  dial — swept over {10, 20, 60} at five weights, every cell identical.

## [0.28.3] - 2026-09-16

### Security
- **The 0.28.2 sdist shipped a stray `.playwright-mcp/` console log**, which
  GitGuardian flagged. The log contained a single token-shaped string: an
  ephemeral Fastly anti-bot challenge token for pypi.org that had already been
  rejected with HTTP 401 (`PAT challenge aborted` on the next line). It is not a
  credential, grants no access and was tied to one browser session, so the
  practical impact is nil — but it should never have been committed or
  published. The directory is now gitignored and removed from the repository.
  - 0.28.2 should be yanked on PyPI; its files are immutable and cannot be
    edited in place.
  - The wheel was never affected — it only ever contained the module.

### Fixed
- **The sdist now uses an explicit allow-list** instead of hatchling's default,
  which sweeps in everything not gitignored. 0.28.2 therefore published
  `.planning/`, `.github/`, `AUDIT_REPORT*.md`, `benchmarks/`, `scripts/`,
  `CLAUDE.md`, `AGENTS.md` and the stray Playwright log. That default is the
  actual root cause: it turns any stray file in a working tree into a published
  artifact. The sdist drops from 1.11 MB to 708 KB and now carries only `src`,
  `tests`, `docs`, `examples`, `assets`, the READMEs, `CHANGELOG`, `LICENSE`
  and `server.json`.

## [0.28.2] - 2026-09-16

### Fixed
- **The hero banner was a broken image on PyPI.** `README.md` is the PyPI
  long_description, and PyPI serves description images through its `pypi-camo`
  proxy, which cannot resolve a repository-relative path — the proxied URL
  decoded to the literal string `assets/readme-hero-en.svg` and returned
  nothing, leaving a blank 820px gap at the top of the project page. The `src`
  is now absolute (raw.githubusercontent.com) with a comment saying why, so it
  does not get "tidied" back to a relative path.
  - The badges were never affected, which is also the proof that the format was
    not the issue: they are SVG too and proxy fine, so only the relative path
    was at fault.
  - `README.uk.md` / `README.ru.md` deliberately keep relative paths — they are
    only ever rendered on GitHub, where relative is correct.
  - This needed a release because a published PyPI description is immutable.

## [0.28.1] - 2026-09-16

### Fixed
- **The MCP Registry namespace is case-sensitive**, and 0.28.0 used
  `io.github.lexus2016/turbo-quant-memory` against a GitHub login of
  `Lexus2016`. The registry refused the publish with
  `403 ... You have permission to publish: io.github.Lexus2016/*`. Corrected in
  `server.json` and in the `mcp-name:` token in `README.md`.
  - This needed a new PyPI release rather than an edit: the registry verifies
    ownership by finding the literal `mcp-name: <server-name>` in the PyPI long
    description via a case-sensitive `strings.Index`, and a published release's
    description is immutable. The 0.28.0 description carries the lowercase
    token permanently, so the registry can only ever validate 0.28.1 onward.
  - The JSON schema's own `name` pattern (`^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$`)
    accepts either case, so schema validation could not catch this — only the
    live publish could.

### Added
- **`glama.json`** at the repository root, which is what Glama reads to index an
  MCP server rather than relying on keyword crawling.
- **`.github/workflows/publish-mcp.yml`** publishes `server.json` to
  registry.modelcontextprotocol.io using GitHub Actions OIDC — no PAT stored and
  no interactive browser login. It asserts `server.json` agrees with
  `pyproject.toml` on both version fields, then polls PyPI until the version is
  actually resolvable, because the registry rejects a version it cannot find
  there and the upload is not queryable the instant `publish.yml` finishes.

## [0.28.0] - 2026-09-16

### Changed
- **The PyPI distribution is now `turbo-quant-memory`, renamed from
  `turbo-memory-mcp`.** The project answered to four different names — repo
  `turbo_quant_memory`, distribution `turbo-memory-mcp`, server id `tqmemory`,
  registry name `io.github.lexus2016/turbo-quant-memory` — and the distribution
  was the only one that matched nothing. With zero PyPI users this was the free
  moment to align it with the repository, the README title and the registry
  entry. `uv tool install turbo-quant-memory` is now the documented install.
  - **The `turbo-memory-mcp` command is unchanged**, so every existing MCP
    client config keeps working untouched. A `turbo-quant-memory` console-script
    alias was added alongside it so `uvx turbo-quant-memory serve` resolves
    without `--from`, which is what `server.json`'s `uvx` runtime hint needs.
  - `[tool.hatch.build.targets.wheel] packages` is now explicit: the
    distribution name no longer matches the `turbo_memory_mcp` module directory,
    so hatchling can no longer infer it.
  - The `[torch]` fallback instructions named a `pip install` that would land in
    the wrong environment (the active venv, not the uv-tool environment actually
    running the server). They now say
    `uv tool install --force 'turbo-quant-memory[torch]'`, in the README docs and
    in the `RuntimeError` hint that `_load_torch_embedder` raises.

### Added
- **MIT `LICENSE`.** The repository shipped with no license file, so GitHub
  reported `"license": null` and the code was legally "all rights reserved" —
  a hard blocker for corporate users, for `awesome-*` lists, and for every MCP
  directory. Declared via PEP 639 (`license = "MIT"` + `license-files`), so the
  built wheel now carries `License-Expression: MIT` and bundles the file.
- **`server.json`** — the manifest for the official MCP registry
  (`registry.modelcontextprotocol.io`), validated against the 2025-12-11 schema.
  Server name `io.github.lexus2016/turbo-quant-memory`, PyPI package
  `turbo-memory-mcp`, `uvx` runtime hint, the four tunable env vars declared.
- **`.github/workflows/publish.yml`** — builds sdist + wheel on a published
  release and uploads to PyPI via Trusted Publishing (OIDC, no stored token),
  with a guard that fails when the git tag and `pyproject.toml` version disagree.
- **`mcp-name:` ownership token** in `README.md`, which the registry requires to
  find in the PyPI long description before it will accept the package claim.
- Python 3.12/3.13 classifiers (CI already covered 3.13) and the `cursor`,
  `knowledge-graph`, `local-first`, `rag` keywords.

### Changed
- **The three READMEs were rewritten from 349 to ~140 lines each.** The old
  first screen spent ~40 lines on beginner framing, then gave a quarter of the
  file to the secrets vault and another quarter to Hermes troubleshooting. The
  new one leads with the hero banner (previously unreferenced), badges, the
  problem statement, and a comparison table against mem0 / OpenMemory / the
  stock MCP `memory` server. Nothing was deleted — the long-form sections moved
  to `docs/features*.md`, `docs/secrets-vault*.md` and `docs/hermes*.md` in all
  three languages.
- The README install command and title pinned `v0.24.1` while the package was
  at `0.27.0`; same stale pin in the bundled `SKILL.md`. Both now track 0.27.0.

### Fixed
- **The "zero network code" claim was overstated and its proof command did not
  hold.** `grep -rE 'requests|httpx|urllib\.request|aiohttp' src/` matched the
  word "requests" inside an English error-message string in
  `retrieval_index.py`, so the command a reader was told returns nothing in fact
  returned a hit. The check is now anchored to import statements, and the claim
  states the real boundary: no HTTP client and no telemetry in the package, with
  `fastembed`'s one-time model download named explicitly as the exception.

## [0.27.0] - 2026-08-25

### Fixed
- **Dispatch-lock contention now fails fast instead of hanging** (issue #103):
  `make_local_dispatcher` acquires the shared RLock with a bounded
  `dispatch_lock_timeout` (default 30s) and raises an explicit
  "memory server busy" error when another operation still holds it. Previously
  a slow/runaway operation made every concurrent caller — the primary's stdio
  handler and proxied daemon calls from other agent profiles — queue on the
  lock until the MCP host's tool-call timeout (up to 600s in the field),
  surfacing as the 420s-class hard timeouts with silently dropped memory
  writes. Callers now get a prompt, retryable error and can back off.
- The `__version__` fallback in `turbo_memory_mcp/__init__.py` was stale at
  `0.24.1`. It only applies to un-installed source checkouts (the live value
  comes from `importlib.metadata`), but it now tracks the real version again.

### Added
- **`TQMEMORY_DISPATCH_LOCK_TIMEOUT`** tunes the dispatch-lock bound above
  without a release. A value `<= 0` restores the previous unbounded wait, the
  escape hatch for deployments whose legitimate long operations — a large
  `index_paths` run, a cold embedding backend — would rather queue than get
  "server busy". Unparseable values log a warning and fall back to the 30s
  default rather than disabling dispatch.
- The busy error now **names the tool holding the lock**, both in the message
  and in a `[tqmemory]` stderr log line. A caller only ever sees its own tool
  name, so the holder is the part that makes a field stall diagnosable.

## [0.26.0] - 2026-08-23

### Added
- GitHub Actions CI: pytest matrix on ubuntu (3.11, 3.13) + windows (3.11) with a cached fastembed model; the Windows job exercises the AF_PIPE daemon transport on a real runner for the first time.
- Lint job: `ruff` and `mypy` gates pinned at a zero-violation baseline (rule set pinned explicitly so ruff minor bumps cannot silently widen it).
- Calibration regression tests asserting confidence-state BANDS on labeled query classes (targeted / multi-topic / weak), so future recalibration is data-driven.

### Changed
- **Confidence recalibration from measured distribution**: the old single threshold (`0.82`) equalled the median top-1 score of targeted queries, so half of precise queries missed "high". New labels: high >= 0.72, medium >= 0.52. The BM25 fusion gate is decoupled and stays at its own 0.82.
- **`semantic_search` warnings**: per-item low-confidence warnings are gone (they fired on every hit of broad multi-topic queries - alert fatigue). A single response-level notice ("Results may be broad...") appears only when the top hit scores below "medium".
- **`recent_context(scope="hybrid")` is project-first**: the current project's notes fill the window newest-first; global notes only backfill leftover slots. Fixes the measured failure where fresher other-project promotions evicted this project's own handoff from every slot. Promoted copies are deduplicated against their project original. Single-scope behaviour unchanged.
- README tagline and retrieval description now state verifiable facts only (dropped unverifiable superlatives and numbers that did not match tool output); applied across en/uk/ru.
- `lancedb` floor bumped to `>=0.30.2`: 0.30.1 published no Windows wheel, breaking installs on windows-latest.

### Fixed
- Static-analysis findings: 37 mypy errors fixed at source without casts (Sequence-covariant payload params, platform guards for `ctypes.windll`/`binascii`/`fcntl`, `_TorchEmbedder` protocol adapter, `Subsystem` migrated to `StrEnum`), plus 141 ruff findings under the pinned rule set.
- Test-suite portability bugs surfaced by the first Windows run: unconditional `fcntl` import (now module-level skip), POSIX mode-bit assertions on NTFS (skipped on win32), an os.sep path assertion (now compares `Path.parts`).

### Known Issues
- On GitHub Actions `windows-latest` runners, creating the daemon named pipe fails with `PermissionError [WinError 5]`; local Windows machines are unaffected. The 10 affected daemon tests carry an explicit skip pending investigation on a real Windows machine (see TECHNICAL_SPEC follow-ups).

## [0.25.0] - 2026-07-25

### Added
- `semantic_search` now applies a small recency bonus in `effective_score` (`RECENCY_BONUS_MAX = 0.05`, linear decay over 30 days) so a freshly updated note wins a close race against an older note with slightly stronger lexical overlap — the live-reported failure where months-old notes outranked the current one. The bonus is capped well below a real relevance gap and never buries a clearly better old match; `score`/`confidence` stay time-free.

### Fixed
- Drift repair now catches on-disk edits to an EXISTING note: previously it reconciled the LanceDB mirror against the store by id only, so a hand-edited note JSON kept ranking by its pre-edit embedding indefinitely. Repair compares `updated_at` per note and re-embeds changed rows (`RetrievalIndex.existing_item_updated_at`), and it now also runs on the search path for both scopes — before, notes-only projects and the global scope never repaired on search at all.

## [0.24.1] - 2026-07-25

Documentation-correctness patch for the agent skill. Ships as a release because
`skill install` is version-gated: installed copies only refresh when the
frontmatter version marker changes.

### Fixed
- `SKILL.md` §2.4 documented `index_paths()` as defaulting to the project root. It does not — a bare call re-indexes already-registered roots and raises `ValueError` when there are none, so the documented first-run command failed on every fresh project. Now `index_paths(paths=["."])`.
- `SKILL.md` §4 prescribed `pkill -f turbo-memory-mcp && rm -f ~/.turbo-quant-memory/.daemon.lock` for tool timeouts. That pattern matches every tqmemory server on the host (including the agent's own), the hardcoded path is wrong under `TQMEMORY_HOME`, and removing a live lock lets a second primary claim the same store. Replaced with `turbo-memory-mcp doctor` first, which reports owner liveness; stale locks are already reclaimed automatically on next start.
- `SKILL.md` §3.5 / §4 covered only `master_key_unavailable`. Vault errors are now handled code-agnostically (`master_key_mismatch`, `vault_error`), with the usual mismatch cause named: a `TQMEMORY_SECRETS_PASSPHRASE` shadowing a keyring-keyed vault.
- `SKILL.md` §2.3 deferred four clients to repo-local `CLIENT_INTEGRATIONS.md`, which a standalone-installed skill cannot read. The generic MCP server entry and the Hermes recipe are now inline, with an absolute URL for the details.
- README (en/ru/uk) Hermes section installed a nonexistent package (`uv tool install turbo-quant-memory`; the distribution is `turbo-memory-mcp` and is not published to PyPI). Now uses the same `git+https://…` command as the rest of the docs.

## [0.24.0] - 2026-07-25

### Added
- `turbo-quant-memory` agent skill: the canonical agent operating manual (`SKILL.md`) now ships as a package resource; `turbo-memory-mcp skill install` deploys it into `~/.agents/skills/` and all detected client skill dirs — idempotent, upgrades older copies (`--client`, `--dry-run`).

### Changed
- README "Instructions for AI Agents" sections (en/ru/uk) now point to the bundled skill instead of duplicating the full directive.

## [0.23.0] - 2026-07-18

Hardening release addressing an external acceptance audit of v0.21/0.22.

### Security
- **Ingestion confinement (S1/S2/S3).** `_iter_markdown_files` (indexing and
  linting) now skips any `.md` whose real path escapes the indexed root,
  closing a symlink-based read/exfil of files outside the project (e.g. a
  `docs/leak.md -> ~/.aws/credentials`). `index_paths` rejects roots outside the
  project tree unless `TQMEMORY_ALLOW_EXTERNAL_ROOTS=1`. Slash-less
  `.tqmemoryignore` patterns now also match nested filenames (gitignore
  semantics).

### Fixed
- **Corrupt-file resilience (X1-X6).** One malformed JSON no longer breaks core
  tools: a shared tolerant reader for manifests/relations, isinstance guards in
  the migration version helpers and telemetry, a strict relations write path
  that refuses to clobber a corrupt file, a search that skips a candidate whose
  note JSON is unreadable, and `server_info`/telemetry that isolate per-file
  read errors.
- **Phantom migrations on fresh installs (M#1).** A brand-new install no longer
  reports "pending migrations" forever. Notes manifests are stamped at the
  current schema only for an empty layout — a legacy layout still runs the tier
  reclass because the write path never advances the on-disk version — and a
  fresh storage root stamps the v2 secrets marker.
- **Windows importability (F1).** The top-level `import fcntl` is guarded so the
  server imports on non-POSIX platforms; the vault lock degrades to a no-op with
  a one-time warning there.
- **Daemon failover (F8) and standalone visibility (F6).** A failover-promoted
  primary now runs the same migrate/ready gate as normal startup (never serving
  writes against an unmigrated store) and fails closed on gate error; `health()`
  emits a `daemon_warning` when the daemon fell back to uncoordinated standalone
  mode.
- **Reversible restore (U2).** `migrate --restore-from` snapshots the current
  state first (printed as an undo handle) and refuses to proceed if that fails.
- **Snapshot retention (M#9).** `TQMEMORY_SNAPSHOTS_KEEP` is clamped to `>= 2`.

### Docs
- Corrected the `link_entities` examples (valid `source_uri`/`target_uri`,
  `note://<id>`, project-root-relative `file://`) and removed the unimplemented
  "self-cleaning graph" claims across all three READMEs.

### Agent UX
- `remember_note` docstring lists the exact note kinds; the `doctor`
  pending-migration hint points at `migrate --dry-run`; `contracts.__all__`
  exports the newest phase tool-name constants.

## [0.22.0] - 2026-07-17

### Added
- **`source_filter` on `semantic_search`.** Pass `"notes"` to search only
  memory notes (decisions/lessons/patterns/handoffs) or `"markdown"` for
  indexed doc blocks only. Measured on this repository: in doc-heavy corpora
  the reference blocks crowd notes out of the top-5 on question-shaped
  queries ("what did we decide about X"); the filter gives agents a direct
  way out. Default behavior (mixed) is unchanged.
- **Embedding near-duplicate detection in `lint_knowledge_base`.** New
  `near_duplicate_notes` issue kind (severity medium): flags active note
  pairs whose title+summary embeddings exceed cosine 0.90 — typically the
  same note saved in two languages, which then crowds itself out of top-k
  retrieval. Embeds one short probe per active note (a few seconds on real
  stores; capped at 2000 notes, degrades to no-findings on any failure).
  Calibrated on real data: bilingual twins score 0.905–0.969 in probe space
  while the closest distinct pair stays at 0.877; the full-content vectors
  stored in the retrieval index cannot drive this check (cross-lingual twins
  drop below 0.70 there and mix with unrelated pairs). Complements the
  write-time `similar_notes` hint, which is now pinned by a real-model test
  to fire on cross-lingual twins (EN note + UK translation) at save time.

## [0.21.0] - 2026-07-17

### Changed
- **ONNX (fastembed) is now the default embedding backend — PyTorch is gone
  from the client install.** `fastembed` moved from the `[onnx]` extra into
  core dependencies and `TQMEMORY_EMBEDDING_BACKEND` now defaults to
  `fastembed`; `sentence-transformers` (and the heavy torch wheels it pulls
  in — hundreds of MB on macOS, multi-GB with CUDA on Linux) is no longer
  installed for clients. Retrieval quality is identical
  (measured MRR parity) and the embeddings are vector-compatible, so upgrading
  requires **no reindex**. The legacy PyTorch backend remains available for
  rollback via `pip install turbo-memory-mcp[torch]` +
  `TQMEMORY_EMBEDDING_BACKEND=sentence-transformers`, and stays in the dev
  dependency group as the reference for the backend parity test. The old
  `[onnx]` extra is kept as an empty alias so existing install instructions
  don't break. Note: the first run after upgrading downloads the ONNX model
  once (~0.2 GB) — the old PyTorch model cache is not reused. Requesting the
  PyTorch backend without the `[torch]` extra installed now fails with an
  actionable error instead of a bare ImportError.

### Tests
- Real-model backend parity test: encodes multilingual reference phrases with
  both backends and fails if per-phrase cosine similarity drops below 0.99 —
  guarding against silent drift in fastembed's ONNX conversions (a pooling
  change for our model has already happened once upstream). Skips when the
  PyTorch reference isn't installed (bare client install).

## [0.20.1] - 2026-07-15

### Fixed
- **Clean exit when the MCP client closes the stdio pipe (issue #2, reported by
  Alisa / Hermes Agent, Nous Research).** When the parent process closed
  stdout/stdin — client restart, session reload, graceful shutdown — the anyio
  stdio transport raised `BrokenPipeError`, usually wrapped in a
  `BaseExceptionGroup`, and it propagated out of the three daemon entry points
  (`_run_primary`, `_run_proxy`, `_run_standalone`), crashing the server with an
  unhandled `ExceptionGroup` traceback and leaving the parent to see "endpoint
  unreachable". The entry points now recognize a client disconnect — by
  `BrokenPipeError` / `ConnectionResetError` subclass and by benign `OSError`
  errno (`EPIPE`, `ECONNRESET`, `ESHUTDOWN`, `ENOTCONN`) for platforms that
  surface a bare `OSError` — and exit cleanly, while any genuine error travelling
  in the same `BaseExceptionGroup` is split out (`BaseExceptionGroup.split`,
  recursive) and re-raised so real failures are never masked. tqmemory is now
  resilient regardless of the matching gap in upstream `mcp/server/stdio.py`
  (whose `stdout_writer` catches only `anyio.ClosedResourceError`).

## [0.20.0] - 2026-07-15

### Added
- **Knowledge-graph discoverability (issues #1, #2, #5).** `remember_note` now
  auto-links any `source_refs` that are entity URIs (`note://`, `file://`,
  `issue://`, `https://`, …) as `references` relations, and its response carries
  a `hints` list that nudges `link_entities` and 2-3 tags when a note has none.
  Its description now documents `tags`, `source_refs`, `provenance` (including
  when to use `human-explicit`), and `tier`.
- **Stale episodic reporting (issue #3).** `lint_knowledge_base` reports handoff
  / episodic notes older than `TQMEMORY_EPISODIC_STALE_DAYS` (default 14; `0`
  disables) so accumulated session notes can be pruned with `deprecate_note`.

### Fixed
- **`lint_knowledge_base` no longer fails on an MCP-only store (issue #4).** A
  store with notes but no indexed Markdown roots previously returned a failure;
  it now lints cleanly (`status: "ok"`, `markdown_configured: false`) and still
  runs the note-level checks.
- **`link_entities` validates entity URIs (issue #6).** The common `note:abc`
  (missing `//`) typo used to be stored as a broken relation; it now raises a
  clear error. `note`/`file`/`issue`/`task`/`http(s)` require the `scheme://`
  form; other RFC schemes (`mailto:`, `urn:`, …) are accepted. The
  `get_related_entities` / `unlink_entities` descriptions now document the URI
  forms too.

## [0.19.1] - 2026-07-15

### Fixed
- **Knowledge-base lint no longer mangles non-ASCII (Cyrillic) titles.**
  `_normalize_title` used an ASCII-only class (`[^a-z0-9]+`), so every UK/RU
  title collapsed to `"untitled"` — producing false `duplicate_title` reports
  across translated docs and colliding non-ASCII filenames in the wikilink
  lookup. It now keeps Unicode letters/digits (`[\W_]+`), so distinct Cyrillic
  titles get distinct keys (verified: 3 false duplicate-title groups → 0 on the
  repo's tri-lingual docs).

## [0.19.0] - 2026-07-15

### Performance
- **Project identity is cached instead of re-forking git on every tool call.**
  `resolve_project_identity` forked git twice (`rev-parse --show-toplevel` +
  `remote get-url origin`) on every tool invocation, under the daemon's
  single-writer dispatch lock — ~30 ms of head-of-line blocking for all clients
  per call. It is now memoized per `(resolved cwd, TQMEMORY_PROJECT_* env,
  git-config fingerprint)` with a 30 s TTL backstop; the cached path is ~780×
  faster (~0.04 ms vs ~30 ms). The cache key includes the full identity inputs,
  not just cwd, so a shared daemon serving proxies from different repos never
  crosses namespaces (preserves the issue-#1 fix); it keys on the *resolved*
  absolute path so a process that changes its working directory between
  `cwd=None` calls can't collide on a stale entry. A cheap `.git/config` mtime
  fingerprint invalidates the entry the instant a repo gains or loses a remote —
  including submodules and worktrees, where the `.git` file's `gitdir:` pointer
  is followed to the real config — so identity is never stale.

### Security
- **Path-traversal guard on client-supplied ids.** `note_id` (via
  hydrate/deprecate/promote), `project_id` (via `TQMEMORY_PROJECT_ID`), and the
  markdown `block_id`/`root_id`/`file_key` are interpolated into filesystem paths
  such as `projects/<project_id>/notes/<note_id>.json`. A value containing a path
  separator or a `..`/`.` segment could read or clobber another project's files,
  breaking project isolation. `MemoryStore` now validates every such id through
  `_ensure_safe_id` and fails closed with a clear `ValueError`; internally minted
  ids (uuid/sha hex, `mdblk-…`) are unaffected. Crucially, a client-set
  `TQMEMORY_PROJECT_ID` is validated at the resolution *source*
  (`resolve_project_identity`), so the bucket name can never point the notes
  store **or the encrypted secrets vault** (`SecretsStore`) outside the storage
  root. Same-user threat model, but the isolation invariant is now enforced
  rather than assumed.

### Fixed
- **`migrate --status` / `--apply` no longer crash on a corrupt manifest.**
  `_status_for` read each subsystem's version outside any guard, so one
  truncated/unreadable manifest raised an uncaught traceback out of the exact
  command you run to recover. The read is now wrapped: the subsystem is reported
  with an `error` and an empty pending chain, so `apply` safely skips it instead
  of crashing, and the startup warning now points at
  `migrate --list-snapshots` / `--restore-from` for recovery.
- **Pre-migration snapshots are safer.** The default retention is now 2 (was 1)
  so re-running a failed `--apply` — which snapshots the half-migrated state —
  can no longer immediately prune the clean pre-migration snapshot you need to
  restore from (explicit `TQMEMORY_SNAPSHOTS_KEEP` is still honored). And a
  snapshot is now built into a dot-prefixed staging dir and published with a
  single atomic `os.replace`, so a copy that dies partway leaves nothing that
  `--list-snapshots` / `--restore-from` could mistake for a complete backup.
- **One corrupt markdown-cache file no longer takes down all retrieval.** Notes
  were already quarantined (skip-with-warning), but `list_markdown_blocks` /
  `list_markdown_file_manifests` / `list_markdown_roots` used a bare `_read_json`,
  so a single unreadable/partial block/manifest/root JSON raised out of
  `semantic_search`, `hydrate`, and `server_info` — taking down search for the
  whole project. These reads now skip a corrupt file with a `[tqmemory]` stderr
  warning, mirroring the note quarantine.
- **Telemetry milestone was re-announced on every search.** `_maybe_emit_milestone`
  bumps the `last_announced_*` markers, but `record_semantic_search_usage`
  persisted the stats *before* that bump, so the marker never reached disk and the
  same "N tokens saved / N retrievals" milestone re-fired on every subsequent
  search. The milestone is now computed before the write.
- **`build_block_id` / `build_file_key` collision for dot-leading paths.**
  `str.lstrip("./")` strips a character set, not a prefix, so `.github/x.md` and
  `github/x.md` produced the same block id / file key (silent overwrite). Both
  use `removeprefix("./")` now.
- **`lint_knowledge_base` crashed on a non-UTF-8 file.** One file with invalid
  UTF-8 aborted the entire lint; reads now use `errors="replace"`.
- **Removed dead redundant `try/except` in `RetrievalIndex.reset_scope`** (both
  branches were identical).
- **Daemon proxy no longer inherits the primary's project namespace (issue
  #1).** When a shared primary daemon was started with an explicit
  `TQMEMORY_PROJECT_ROOT`, a second stdio client attaching as a proxy from a
  different repository could resolve the primary's project instead of its own,
  so `server_info.current_project`, project-scoped retrieval, and
  project-scoped writes pointed at the wrong namespace. `make_local_dispatcher`
  now distinguishes an absent `_environ` field (a direct primary call, behaviour
  unchanged) from a present-but-empty/partial proxy `_environ`, and strips the
  primary's project-identity keys (`TQMEMORY_PROJECT_ROOT` / `_PROJECT_ID` /
  `_PROJECT_NAME`) before applying the proxy's forwarded values. A proxy that
  forwards no identity now resolves its project from its own forwarded `_cwd`.
  Storage home and the secrets passphrase are intentionally left untouched.
  No schema change; no migration required.

## [0.18.0] - 2026-06-23

### Fixed
- **Cross-process lock around secrets-vault writes (M1).** The daemon
  (`set_secret`) and the standalone `secret-set` CLI mutate the same
  `vault.tqv` from different processes; an interleaved read-modify-write could
  lose an update (last writer wins, the other secret vanishes). Writes
  (`set` / `delete` / `provision`) now hold an exclusive `fcntl.flock` on a
  stable `.vault.lock` for the whole RMW (POSIX; reads stay lock-free —
  an atomic rename means a reader sees a whole file). Crash-safety bonus
  (peer-review): a new env vault now persists its random salt in `meta.json`
  BEFORE the vault ciphertext, so an interrupted first write leaves a
  recoverable not-yet-created vault instead of one whose salt was lost. No
  schema change.

### Security
- **Random per-vault Argon2id salt for new env vaults (M5).** A new
  passphrase-derived (`TQMEMORY_SECRETS_PASSPHRASE`) vault now generates a
  random 32-byte salt stored in `meta.json`, instead of deriving it
  deterministically from `project_id` (predictable for a public-remote
  project). Fully backward compatible: a vault whose `meta.json` has no `salt`
  keeps deriving the legacy deterministic key, so existing secrets never lose
  access; an existing vault is never re-keyed. Keyring-backed vaults are
  unaffected (their key is random, not passphrase-derived). No migration —
  `migrate --apply` not required; safe to roll back.

## [0.17.0] - 2026-06-22

### Added
- **`TQMEMORY_FTS_LANGUAGE` env var (default `English`).** Selects the Snowball
  stemmer for the BM25 full-text lane. A Cyrillic-dominant deployment can set
  `Russian` to also match *inflected* Ukrainian/Russian forms (e.g. `документ` ↔
  `документами`), at the cost of English stemming — LanceDB applies one stemmer
  per index. Unsupported values (including `Ukrainian`, which has no Snowball
  stemmer) fall back to English with a stderr warning instead of silently
  killing the FTS lane. Apply a change with a retrieval reset + reindex (or
  `RetrievalIndex.rebuild_fts`). Empirically verified on LanceDB 0.30.1: the
  default tokenizer already matches UA/RU/EN *exact* terms (case- and
  accent-insensitive, Cyrillic preserved); a stemmer only adds inflection
  matching, which the dense vector lane already covers semantically.

### Changed
- **FTS tokenizer config is now pinned explicitly** in `_fts_index_kwargs()`
  rather than inherited from LanceDB's implicit defaults, so a future LanceDB
  upgrade cannot silently change retrieval tokenization. Behavior is
  byte-identical for existing English indexes — **no rebuild required**.

### Fixed
- **Retrieval drift repair no longer re-embeds the whole corpus (M4).**
  `_repair_project/global_retrieval_if_needed` compared row counts and, on any
  drift, ran a full `O(corpus)` re-embed synchronously under the dispatch lock.
  It now reconciles by id — diffing the index's `item_id` set against the
  store's notes∪blocks, deleting stale rows and re-embedding only the missing
  ids. Cheaper, and strictly more correct: it also catches a
  count-matches-but-membership-differs drift the count-only check was blind to.
  Drift is rare (all mutation paths sync incrementally), so this is a
  worst-case latency/cost fix. No schema change — `migrate --apply` not required.

### Security
- **Documented the same-user daemon IPC trust boundary (M7).** The secrets-vault
  threat model now states explicitly that `TQMEMORY_SECRETS_PASSPHRASE` is
  forwarded to the primary on every RPC over the `multiprocessing` pickle
  channel, and that a same-user attacker able to read the `0600` lockfile authkey
  could inject a pickle payload (RCE) and observe the passphrase — an accepted
  same-user compromise. Documentation only; no behavior change.

## [0.16.0] - 2026-06-10

### Fixed
- **Split-brain race in daemon bootstrap (H1).** Between claiming the lockfile
  and starting its listener a freshly-elected primary was briefly unreachable;
  a racing process pinged once, judged the live primary stale, evicted its
  lockfile and became a second primary — two processes holding LanceDB write
  handles. `acquire_daemon_role()` now retries the ping with backoff before
  evicting a live-pid endpoint, so the loser of the atomic claim waits for the
  winner's listener and proxies instead.
- **A hung `git` froze the whole daemon (H2).** `resolve_project_identity()`
  ran `git` with no timeout on every tool call; a stuck git (network disk,
  credential helper) blocked every client behind the single dispatch lock. The
  git subprocess now has a 3s timeout and falls back to path identity; a
  missing git binary degrades the same way instead of raising.
- **One corrupt note broke every scan (H3).** A single malformed note JSON (or
  an unknown status/kind) made `list_notes()` raise, taking down
  `recent_context`, scope sync, retrieval repair and `server_info`. Unreadable
  notes are now quarantined — skipped with a `[tqmemory]` warning and surfaced
  per scope in `server_info` as `quarantined_notes`; a malformed `updated_at`
  no longer breaks retrieval ordering.
- **A wedged primary hung every new client.** The multiprocessing connect
  handshake had no timeout, so a stale primary that accepted the socket but
  never answered blocked all new clients indefinitely (a server that "never
  connects"). The client connect is now time-bounded, after which the bootstrap
  reclaims a genuinely wedged primary.

### Changed
- **Listener binds before the startup migration (H1 follow-up).** A minutes-long
  startup re-embed used to run between the lockfile claim and the listener
  start, re-opening the split-brain window. The primary now binds its listener
  first and answers HELLO/ping immediately while deferring tool calls until the
  migration finishes, so a racing process always reaches a live primary.
- **Resilient markdown indexing.** A non-UTF-8 or oversized file no longer
  aborts the whole index/staleness pass — files are decoded with replacement
  and capped at 5 MiB (skipped with a warning).
- **Silent expensive work is now visible.** Retrieval search-lane failures and
  every full re-sync (row-count drift, post-upgrade format rebuild, and
  incremental-update fallbacks) log a `[tqmemory]` line, so a multi-minute
  re-embed in the middle of a normal write is no longer silent.

### Notes
- No schema change — `migrate --apply` is **not** required for this release.

## [0.15.0] - 2026-06-09

### Added
- **Daemon startup observability.** `acquire_daemon_role()` now logs every
  bootstrap decision to stderr with a `[tqmemory]` prefix — primary claimed,
  proxy connected, endpoint unreachable, stale lock reclaimed, lock
  contention, standalone fallback. A client that sees an MCP timeout can read
  *why* from the gateway logs (`[tqmemory] role=...`) instead of guessing
  between a network, lock, or migration problem.
- **Opt-in migration auto-apply on startup.** Set
  `TQMEMORY_MIGRATE_ON_STARTUP=1` and a primary/standalone server applies any
  pending schema migrations on boot, taking a rolling snapshot first. Off by
  default — apply stays an explicit, snapshotted operation. A proxy never
  migrates (it does not own storage), and a failure is captured rather than
  crashing startup.
- **`turbo-memory-mcp doctor`** — one-shot diagnostics for the failure mode
  behind silent MCP timeouts: storage-root presence, stale `.daemon.lock`
  (dead-PID detection with the exact `rm` command), socket reachability,
  pending migrations, and project identity. Exit code equals the number of
  issues found.
- **`health()` reports daemon state.** The payload now carries `daemon_role`
  (primary / proxy / standalone, snapshotted at startup) and
  `migration_auto_result`, so a client can distinguish a lock/migration
  problem from a network one without waiting for a 120s timeout.
- README troubleshooting section (EN/RU/UK) for the Hermes Agent: stale-lock
  recovery, auto-migration setup, and a symptom → cause → fix table.

### Notes
- No schema change — `migrate --apply` is **not** required for this release.

## [0.14.0] - 2026-06-06

### Added
- **`prune-orphans` CLI — the action half of orphaned-bucket lifecycle.**
  `turbo-memory-mcp prune-orphans` lists project buckets whose recorded
  `project_root` no longer exists on disk (the same set surfaced in
  `server_info.orphaned_buckets`); `--apply` MOVES them to
  `staging/orphan-prune-<ts>/` (reversible) rather than deleting. Dry run by
  default, never a hard delete, never automatic — a missing root is not proof a
  project is dead (an unmounted volume, or storage shared across machines).
  Orphan buckets are by definition not the active project, so the move is safe
  with a daemon running.

## [0.13.0] - 2026-06-06

### Added
- **Sticky project-identity resolution — a repo no longer loses its memory when
  a git remote is added (or removed).** Previously `resolve_project_identity`
  was a pure function of the current git/path state, so adding `origin` to a
  repo that already had path-keyed notes flipped `identity_source` and minted a
  brand-new, empty bucket — stranding every existing note (the kind of split
  that had to be healed by hand). New `store.reconcile_project_identity` reads
  the manifests already on disk and adopts the matching bucket: by a
  previously-seen identity source, or by repo root — **unless** a different
  recorded remote proves a different project reused the same path, in which case
  a new bucket is minted (the safety boundary). It is wired into the single
  `build_runtime_context` chokepoint, so every MCP tool and the CLI get it.
  Identity-preserving for all already-established projects; it only changes the
  answer at the moment the identity source actually transitions.
- **`identity_sources` on the project manifest.** `write_project_manifest` now
  accumulates every identity source ever resolved to a bucket (union, lazy-
  seeded from the legacy single `identity_source`). This pins the bucket on a
  later remote add/remove and is a transparent on-disk record of how a project
  has been addressed. Additive — **no `format_version` bump and no migration**;
  v2 manifests converge on next write (same lazy-normalize approach as the
  provenance field).
- **Orphaned-bucket detection in `server_info`.** New `orphaned_buckets` field
  lists project buckets whose recorded `project_root` no longer exists on disk
  (`{project_id, project_name, project_root, note_count}`) so dead weight is
  visible instead of accumulating silently forever. Read-only and surfaced on
  the diagnostic call only (not `health`, the liveness probe). It never deletes:
  a missing root is not proof a project is dead (an external/network volume may
  be unmounted, or the storage root shared across machines), so pruning stays a
  deliberate, assisted action.

### Notes
- Backward compatible; no migration required. The bucket id of an established
  project never changes — see `docs/superpowers/specs/2026-06-06-project-identity-lifecycle-design.md`.

## [0.12.0] - 2026-06-06

### Added
- **`recent_context` tool — query-free session bootstrap.** A new MCP tool (the
  19th) that returns the most recently updated notes, newest first, reading
  canonical note JSON directly (no embedding, no vector search, deterministic).
  It includes the `episodic` tier by default, so session `handoff` notes surface
  here even though `semantic_search` hides them. This is the reliable
  "where did I leave off" entry point for a fresh session or a post-compaction
  recovery, closing the cold-start gap where an agent had to guess a query
  against context it could not yet know existed. `scope` defaults to `project`;
  `tier_filter` defaults to all tiers.

### Fixed
- **`semantic_search` now exposes `tier_filter` on the MCP surface.** The
  `episodic` tier (session handoffs) was reachable only from the internal
  `semantic_search_impl`, never from the `@mcp.tool()` wrapper, so MCP clients
  could not retrieve their own handoff notes — the very mechanism meant to bridge
  sessions was structurally invisible. The wrapper and dispatcher now thread
  `tier_filter` through; pass `tier_filter=["episodic"]` to recover handoffs.

### Changed
- **`remember_note` accepts an explicit `tier` override.** Storage already
  supported it; the MCP tool now exposes it. An agent can force a `handoff` into
  the durable (default-searched) set with `tier="durable"`, or keep a noisy note
  out of regular search with `tier="episodic"`. Without it the kind→tier default
  is unchanged (handoff → episodic, everything else → durable).

## [0.11.0] - 2026-06-01

### Fixed
- **Secrets vault: `InvalidTag` no longer escapes as an empty, hintless MCP
  error.** When the resolved master key did not match the vault (most commonly a
  `TQMEMORY_SECRETS_PASSPHRASE` shadowing — or forwarded onto — a keyring-keyed
  vault), `get_secret` / `list_secrets` / `set_secret` / `delete_secret` raised a
  bare `cryptography.exceptions.InvalidTag` whose `str()` is `""`, producing an
  opaque `Error executing tool …:` with no `code` and no `setup_hint`. A new typed
  `VaultDecryptError` is now raised at the store boundary and every secrets impl
  translates it (and any other unexpected error) into a structured payload with a
  distinct `code` (`master_key_mismatch` / `vault_error`) and an actionable
  `setup_hint`. (DEFECT A)
- **Latent data-loss: a transient keyring READ failure no longer mints a new
  key.** `resolve_master_key` previously swallowed any `KeyringError` on read and
  fell through to bootstrap, which could mint a fresh key and permanently orphan
  an existing vault (locked keychain, ACL change, headless "interaction not
  allowed"). Read paths now pass `allow_bootstrap=False` and a non-`NoKeyringError`
  read failure raises `MasterKeyUnavailable` instead of minting. (DEFECT D)
- **CLI `secret-set` mirrors the structured error.** A key mismatch on an
  existing vault now exits `4` with the actionable hint on stderr instead of
  printing a raw `VaultDecryptError` traceback.
- **`provision()` no longer clobbers an existing vault's key fingerprint.**
  Because provisioning never decrypts, a freshly resolved key cannot be trusted
  to match a pre-existing vault; the recorded fingerprint is now preserved on
  re-provision (only a vault created in the same call is stamped).

### Added
- **Key-provenance fingerprint.** A one-way `key_fingerprint` is recorded in
  `meta.json` on vault creation / first write and verified on resolve, so a wrong
  key fails fast with `master_key_mismatch` *before* any ciphertext is touched.
  Legacy vaults without a fingerprint fall back to the wrapped decrypt-time check.
  (DEFECT B)
- **Env-var footgun warning.** When `TQMEMORY_SECRETS_PASSPHRASE` base64-decodes
  to exactly 32 bytes (i.e. looks like the raw keyring key pasted in by mistake),
  a one-time warning is logged. Docs and `setup_hint` now state plainly that the
  env var is an Argon2id passphrase, not the raw key. (DEFECT C)

## [0.10.0] - 2026-05-30

### Added
- **User-flagged memory (`provenance`).** `remember_note` now accepts an optional
  `provenance` parameter (`human-explicit` | `agent`, default `agent`). Notes the
  user explicitly asks to remember are flagged `human-explicit` and rank above
  agent-written notes of equal relevance — via a deterministic provenance
  tie-breaker plus a small score bonus for close matches. The field is optional
  and backward compatible: legacy notes read as `agent` (lazy normalize-on-read),
  so no migration and no format-version bump are required.

## [0.9.0] - 2026-05-29

### Added
- **Opt-in ONNX embedding backend.** `TQMEMORY_EMBEDDING_BACKEND=fastembed` (with
  `pip install turbo-memory-mcp[onnx]`) runs the same multilingual model via ONNX
  Runtime instead of PyTorch — a much smaller RAM footprint for ~2 GB machines,
  vector-compatible with the default backend so no reindex is needed. The default
  backend (`sentence-transformers`) is unchanged.
- **Write-time duplicate/conflict hints.** `remember_note` now surfaces highly
  similar existing project notes as `similar_notes` (supersede or
  review-for-conflict candidates) so the agent can reconcile. The server only
  surfaces candidates — it never auto-deprecates.

### Changed
- **Retrieval fusion is now vector-first and gated.** When the dense lane's top
  hit is confident the BM25 lane is skipped; otherwise BM25 is fused via RRF as a
  down-weighted rescue (previously an equal-weight RRF). Measured to cut the
  hybrid-vs-vector MRR deficit from -0.049 to -0.006 across 28 real corpora while
  preserving the cases where the keyword lane genuinely helps.
- The retrieval vector dimension is now derived from the active embedding model
  (no longer hardcoded to 384), so switching to a different-dimension model needs
  no schema change.

## [0.8.1] - 2026-05-29

Patch release. Fixes the reported server version, which was hardcoded and had
drifted from the actual release.

### Fixed
- `__version__` (surfaced by `server_info`, `health`, the CLI `--version`, and
  the daemon handshake) was a hardcoded literal still reading `0.7.1` even on
  the 0.7.2 and 0.8.0 installs. It now derives from the installed package
  metadata (single source of truth, driven by `pyproject.toml`), so it can no
  longer drift from the release. Falls back to a literal only when running from
  un-installed source. Note: the 0.7.2 and 0.8.0 tags still report `0.7.1` via
  `server_info`; upgrade to 0.8.1 to get accurate version reporting.

## [0.8.0] - 2026-05-29

Minor release. Switches the default embedding model to a multilingual one,
dramatically improving retrieval for non-English content (Cyrillic, Polish,
Spanish, Chinese). Requires a one-time re-embed migration.

### Changed
- Default embedding model is now
  `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (was
  `all-MiniLM-L6-v2`). On a controlled 6-language probe (EN/UK/RU/PL/ES/ZH),
  avg recall@1 rose from 0.55 to 0.98; Cyrillic in particular went from ~0.25
  to 1.0. The model is still 384-dimensional, so the LanceDB schema is
  unchanged.
- The embedding model is now overridable per install via the
  `TQMEMORY_EMBEDDING_MODEL` environment variable, with no code change.

### Migration
- New retrieval migration v3 -> v4 re-embeds every block and note with the new
  model. Source data (note JSONs, markdown) is untouched; the derived vector
  index is rebuilt from the canonical store, so nothing is lost. After
  upgrading, stop all MCP clients and run `turbo-memory-mcp migrate --apply`.
  Because it re-encodes the whole corpus it can take a while on large stores —
  the `health` / `server_info` migration hint now says so explicitly.

### Tests
- Added `test_upgrade_retrieval_v3_to_v4_reembeds_both_scopes`; made two
  retrieval-manifest version assertions version-agnostic so future format
  bumps no longer require touching them.

## [0.7.2] - 2026-05-29

Patch release. Improves hybrid-retrieval ranking so exact keyword (BM25)
matches are no longer suppressed, and hardens secrets test isolation.

### Fixed
- Hybrid retrieval scored every BM25/FTS-only hit with a flat synthetic
  distance (0.5) regardless of its BM25 rank, capping even a perfect
  exact-term match at "medium" confidence and discarding the BM25 lane's
  ranking signal in the additive scorer. An FTS-only hit's synthetic distance
  is now derived from its BM25 rank (rank 1 → 0.15, +0.08 per rank, capped at
  0.6), so a strong exact match can reach high confidence. The
  `_rank_candidates` sort-key rounding was also tightened (2 → 3 decimals) so
  fine relevance differences are no longer flattened into recency-ordered
  ties. Runtime-only: no stored data, schema, or format-version change;
  existing indexes work unchanged (no migration required).

### Tests
- Added `test_semantic_search_bm25_only_hit_ranks_first_with_high_confidence`
  as a regression guard for the BM25 scoring fix, and updated `test_rrf_merge`
  to assert the rank-aware synthesized distance.
- Isolated the two `*_unavailable_key_returns_structured_error` secrets tests
  from a `TQMEMORY_SECRETS_PASSPHRASE` inherited from the developer's shell
  (the key resolver reads the real process env via priority 1), which produced
  false failures on machines that have the passphrase configured.

## [0.7.1] - 2026-05-28

Patch release. Fixes a stale-lockfile deadlock that could block
`turbo-memory-mcp migrate --apply` (and `--restore-from`) indefinitely after a
daemon exited uncleanly.

### Fixed
- The migration guard treated the mere *existence* of `<storage_root>/.daemon.lock`
  as proof that a primary daemon was running. A daemon that exits uncleanly
  (SIGKILL, crash, host sleep) never runs its release hook, leaving behind a
  lockfile that names a now-dead PID — so `migrate --apply` / `--restore-from`
  would refuse forever even though nothing was writing, forcing operators to
  reach for `--force` or delete the file by hand. The guard now reads the PID
  from the lockfile and checks liveness via the same `_is_pid_alive` helper the
  daemon uses at startup: only a lock whose PID is still alive blocks. A
  lockfile naming a dead PID is correctly treated as stale, and a malformed or
  unreadable lock stays conservative (reported as present) so `--force` remains
  the deliberate escape hatch. This makes the migrate guard and daemon-startup
  staleness detection agree on what counts as a live owner.

### Tests
- Added regression coverage in `tests/test_migrations.py`:
  `test_cli_apply_ignores_stale_lockfile_with_dead_pid` (dead PID → migration
  proceeds) and `test_cli_apply_refuses_when_daemon_pid_alive` (live PID via
  `os.getpid()` → migration blocked).

## [0.7.0] - 2026-05-25

Project-scoped encrypted secrets vault. Agents can now persist and retrieve
connection credentials (SSH keys, DB DSNs, API tokens) across sessions and
machine reboots — encrypted at rest, hard-isolated from `semantic_search`,
`hydrate`, and `lint_knowledge_base`, and never transmitted anywhere
(`src/` continues to contain zero outbound HTTP code).

### Added
- Four new MCP tools: `set_secret(name, value)`, `get_secret(name)`,
  `list_secrets()`, `delete_secret(name)`. Each is implicitly scoped to the
  active project; there is no `scope` parameter.
- `Subsystem.SECRETS` migration chain (`v1 -> v2`) that walks
  `<storage_root>/projects/*` on first `turbo-memory-mcp migrate --apply`
  after upgrade and provisions an empty per-project vault under
  `projects/<project_id>/secrets/`. Idempotent and unconditionally green —
  if the master key cannot be resolved during migration, a stub `meta.json`
  is written and the vault initializes on first successful `set_secret`.
- Per-project encrypted store: `vault.tqv` (AES-256-GCM, 12-byte nonce,
  16-byte GCM tag), `meta.json` (KDF params + key_mode for diagnostics,
  no key material), `audit.jsonl` (append-only access log;
  `(timestamp, action, name)` only, values never logged).
- Subsystem-level marker `<storage_root>/secrets-manifest.json` tracking
  the SECRETS migration `format_version`.
- Master-key resolution priority: env `TQMEMORY_SECRETS_PASSPHRASE`
  (Argon2id, per-project salt) → existing OS keyring entry
  (`turbo-quant-memory` / `secrets-master-<project_id>`) → keyring
  auto-bootstrap (generate + store) on a writable backend → hard fail with
  an actionable setup hint. No interactive prompt fallback — it would
  silently die on reboot.
- Three new runtime dependencies (all pure-Python wheels with native
  CPython extensions, no system-level deps): `keyring>=25.0.0,<26.0`,
  `cryptography>=43.0.0,<47.0`, `argon2-cffi>=23.1.0,<24.0`.
- New CLI subcommand `turbo-memory-mcp secret-set NAME` for first-time
  secret provisioning without exposing the value to a chat transcript.
  On a TTY it reads via `getpass` (hidden input, never enters shell
  history or scrollback); on a pipe it consumes stdin verbatim. Exit
  codes: `0` stored, `2` invalid input (empty / bad name), `3` master
  key unavailable (the setup hint is printed to stderr verbatim).
- 73 new unit / integration tests (`tests/test_secrets_*.py`) covering
  crypto round-trips, KDF determinism, key-resolver branches,
  store CRUD + permissions + tampering, migration provisioning,
  MCP response shapes, ingest/lint/retrieval isolation, and a
  sentinel-grep regression that proves planted secret values never
  surface via `semantic_search`.

### Changed
- `self_test.tool_count` grows `14 -> 18`. `EXPECTED_TOOL_NAMES` extended
  in `tests/test_tools.py` and `scripts/smoke_test.py`. Smoke
  `tool_count` assertion also bumped from `11` (stale) to `18` in the
  same pass.
- `scripts/smoke_test.py` now performs a full `set_secret -> list_secrets
  -> get_secret -> delete_secret -> get_secret(==missing)` round-trip
  against a temp `TQMEMORY_HOME` with a smoke-only
  `TQMEMORY_SECRETS_PASSPHRASE`. New `PASS secrets vault round-trip` line
  in the success summary.

### Security
- New `Security and Trust > Secrets vault threat model` section in
  `TECHNICAL_SPEC` (EN/UK/RU). In scope: accidental backup leaks
  (Time Machine, rsync, iCloud), share-screen / screenshot leaks,
  accidental `git add`. Explicitly out of scope: root compromise, live
  daemon takeover, hardware attacks, multi-tenant isolation. Users with
  bigger threat models should use a dedicated secret manager.
- Ingestion (`ingestion._resolve_roots`) and lint (`knowledge_lint._resolve_roots`)
  refuse to register any path inside the vault subtree with a clear
  `ValueError`. Both `_iter_markdown_files` walkers skip files under
  `projects/<id>/secrets/` as defense in depth.
- `get_secret` response keeps the value in a dedicated `secret_value`
  field only; `set` / `list` / `delete` responses never echo the value.
- Agent recipe documented in `AGENTS.md`, project `CLAUDE.md`, README
  EN/UK/RU section 5, and MEMORY_STRATEGY EN/UK/RU. Split by whether
  the value is already in the chat:
    * NOT yet in chat -> recommend `turbo-memory-mcp secret-set NAME`
      from a terminal (getpass hidden input keeps it out of any
      transcript). This is the prophylactic path.
    * Already in chat (user pasted or agent generated) -> call
      `set_secret(name, value)` directly. The agent's deterministic
      `project_id` resolution is the safer write path once exposure
      has happened; pushing the user back to the CLI just to redo a
      value already in the transcript is friction without protection
      and risks landing the secret in the wrong project if the user's
      terminal cwd does not match the intended one.

### Migration
- Stop all MCP clients, then run `turbo-memory-mcp migrate --apply`.
  A rolling snapshot is taken automatically; on failure the CLI prints
  the exact `--restore-from` command. The v1->v2 step creates the
  vault directory structure for every existing project, then bumps
  `secrets-manifest.json` to `format_version=2`. The migration is
  idempotent — re-running on a fully-provisioned tree is a no-op.

### Documentation
- New "Secrets Vault (NEW in v0.7.0)" sections in all three README
  variants (EN/UK/RU), written in user-reassurance tone: WHY built,
  WHAT CHANGES, WHAT DOES NOT CHANGE, WHERE secrets live and where
  they don't, HOW to use, THREAT MODEL, FAQ.
- `TECHNICAL_SPEC` (EN/UK/RU): MCP Tool Surface table extended; new
  "Secrets vault" subsection under Data Model; "Security and Trust"
  extended with the explicit "src/ contains zero outbound HTTP code"
  claim plus the threat-model breakdown.
- `MEMORY_STRATEGY` (EN/UK/RU): new "Secrets vs Notes" subsection plus
  guardrails extension.
- Per-phase planning artifacts under `.planning/phases/09-secrets-vault/`
  with 3 wave plans + 2 wave summaries + 1 context document.

## [0.6.1] - 2026-05-22

Knowledge Graph Relations implementation. Allows linking memory notes, source files, issues, or tasks in a structured graph at both project and global scopes.

### Added
- Three new MCP tools: `link_entities(...)`, `unlink_entities(...)`, and `get_related_entities(...)`.
- Automatic graph relation enrichment: `semantic_search` and `hydrate` now automatically query the graph and return matching relations inside the payload (`relations` field).
- Cross-scope capability: relations can be created and queried at both `project` and `global` scopes.
- Fully automated Pytest suite for graph relations verifying store logic, search enrichment, and contract compliance.

### Changed
- Refactored `CURRENT_TOOL_NAMES` in `contracts.py` to support 14 tools (up from 11).
- Enhanced retrieval decoration pipeline to look up relations on candidate blocks during retrieval.

## [0.6.0] - 2026-05-22

Phase 3 of the Memory Quality v1 milestone: hybrid retrieval combining
dense-vector search with BM25 (full-text-search) via Reciprocal Rank
Fusion. Particularly addresses the structural overhead-on-short-notes
problem documented in v0.5.x — exact-term hits (function names, file
paths, IDs) now bubble up reliably even when their vector signal is
weak.

### Added
- BM25 lane in `RetrievalIndex.search`: every query now hits the
  dense-vector index AND the FTS index in parallel, results combined
  via RRF (`k=60`). Synthetic `_distance=0.5` for FTS-only hits keeps
  downstream scoring stable.
- `_ensure_fts_index(table)` idempotent helper that creates the BM25
  index on `content_search` on first use.
- `_safe_vector_search` / `_safe_fts_search` defensive wrappers — one
  broken lane no longer takes down the whole query.
- `_rrf_merge` utility producing reproducible rankings (preserves
  vector-row `_distance` when an item appears in both lanes).

### Migration
- New `Subsystem.RETRIEVAL` upgrade v2 -> v3 in `migrations/upgrades.py`:
  no data movement, just creates the FTS index on existing tables.
  Fast on any size of corpus.
- `RETRIEVAL_FORMAT_VERSION` bumped to 2 in `store.py` so fresh
  installs land at v2 and only the v2 -> v3 step is pending.
- Pre-existing v1 installs run both `v1 -> v2` (tier column reset) and
  `v2 -> v3` (FTS index) in a single `migrate --apply` invocation.

### Backwards compatibility
- Legacy installs that have not yet run `migrate --apply` get an empty
  FTS lane and the same vector-only behavior as v0.5.x. No regression.
- The agent-visible `migrations_pending` / `migrations.pending` signals
  introduced in v0.5.1 surface the new pending step exactly the same
  way: agents say "run `turbo-memory-mcp migrate --apply`" to the user.

### Tests
- `_rrf_merge` correctness (combining lanes, synthetic distance,
  skipping rows without `item_id`).
- `_ensure_fts_index` idempotency on a real LanceDB instance.
- `_safe_fts_search` graceful degradation contract.
- Live LanceDB hybrid probe: an item that tops both lanes ranks #1.
- `upgrade_retrieval_v2_to_v3` exercise via stubbed `RetrievalIndex` —
  both scopes open, both get `_ensure_fts_index`. No reset.
- Full suite: 168/168 green.

## [0.5.1] - 2026-05-22

Agent-visible pending-migration signal. Closes the UX gap from v0.5.0:
the stderr warning at daemon startup is only visible to humans reading
client logs. After upgrading the binary, agents still ran against the
legacy v1 schema silently. v0.5.1 surfaces the same detection through
two MCP probes every agent calls at session start.

### Added
- `mcp__tqmemory__health` payload now includes:
  - `migrations_pending: bool` — single flag so agents can branch cheaply.
  - `migrations_hint: str` (only when pending) — one-line operator
    instruction safe to surface in a tool response.
- `mcp__tqmemory__server_info` payload now includes a `migrations`
  block with per-subsystem detail:
  ```json
  "migrations": {
    "pending": true,
    "subsystems": [
      {"subsystem": "notes", "current_version": 1, "latest_version": 2,
       "pending": true, "step_count": 1},
      ...
    ],
    "hint": "Stop all MCP clients, then run `turbo-memory-mcp migrate --apply` ..."
  }
  ```
- Tests cover both the payload shape and the live store -> probe path
  (legacy manifest yields `pending=true`; clean store yields
  `pending=false`).

### Agent integration recommendation
Agents (Claude Code / Codex / Gemini CLI / Cursor / OpenCode / etc.)
should query `mcp__tqmemory__server_info` (or the cheaper
`mcp__tqmemory__health`) on session start. If `migrations.pending`
(or `migrations_pending`) is true, surface the included `hint`
verbatim to the user — it already names the exact command and
notes the lockfile requirement.

## [0.5.0] - 2026-05-22

Phase A (migration framework) and Phase 2 (tier separation) of the
Memory Quality v1 milestone. Behavior change: episodic notes (handoffs)
no longer pollute default semantic_search.

Backward-compatible upgrade: legacy LanceDB tables keep working until
`migrate --apply` runs. The daemon-lock guard blocks `--apply` while a
primary MCP daemon is running so users do not race with a live writer.

### Phase 2 — Tier separation (this release)

- Notes now carry a `tier` field: `durable` (decisions / patterns /
  lessons), `episodic` (handoffs), or `reference` (markdown blocks).
- `semantic_search` accepts a new `tier_filter` argument. Default is
  `("durable", "reference")` so session handoffs no longer drown durable
  knowledge in the default search. Opt episodic in via
  `tier_filter=("episodic",)` or list every tier to query everything.
- `remember_note` auto-assigns tier from `kind`: `handoff` -> episodic,
  everything else -> durable. Explicit `tier=` overrides for tests.
- New `Subsystem.NOTES` migration chain in the framework. Pre-Phase-2
  manifests (without a `format_version` field) are detected as v1 and
  the `notes v1->v2` migration tags every existing note with the right
  tier — idempotent on re-run.
- New `Subsystem.RETRIEVAL` v1->v2 migration resets the LanceDB tables
  on first run so the new `tier` column appears in the vector index.
- Migration framework: project + global manifests now record
  `format_version` (was absent before Phase 2).
- MCP wrapper `semantic_search_impl` exposes `tier_filter` so MCP
  clients can opt into episodic search (e.g. `tier_filter=("episodic",)`)
  when needed; default still excludes episodic.
- `promote_note` preserves an explicit `tier` set on the project note
  when copying it to global scope (previously the tier was silently
  re-derived from `kind` on the global side).
- Graceful upgrade path: until `migrate --apply` runs, existing LanceDB
  tables stay on the v1 schema (no `tier` column). `RetrievalIndex.search`
  introspects the live table and skips the WHERE clause when the column
  is missing, so search keeps working between upgrade and migrate.
- `semantic_search` and `hydrate` payloads now expose the `tier` field
  on every item (both note and markdown). Clients can filter or render
  by tier without re-fetching the source record. `tier` is omitted on
  legacy hits that pre-date Phase 2; markdown blocks always carry
  `tier="reference"`.
- All manifest writers (`write_project_manifest`, `write_global_manifest`,
  `write_markdown_manifest`, `write_*_retrieval_manifest`) now preserve
  any bumped `format_version` on disk instead of overwriting it with
  the in-code constant. Without this every `remember_note` /
  `index_paths` after a `migrate --apply` would silently revert the
  manifest and re-trigger the detect/apply loop forever. Auto-repair
  of stale `format_version=0` manifests still works because the
  effective value is `max(existing, in_code_baseline)`.
- `_bump_manifest` for `NOTES` now creates the proper full project /
  global manifest payloads (scope, identity, storage_root) when they
  do not exist on disk, instead of writing a stripped
  `{format_version, updated_at}` dict.

### Phase A — Migration framework foundation

Foundation activated earlier this cycle. Internal — surfaces only when
the daemon detects a pending upgrade or when the operator runs
`turbo-memory-mcp migrate`.

### Added
- `migrations/` package: `@migration` decorator, `Subsystem` enum
  (`markdown`, `retrieval`, `usage_stats`), linear-chain registry,
  per-subsystem `format_version` detection.
- Runner with detect / dry-run / atomic apply (manifest is bumped last
  per step so a crash leaves storage at the previous version and the
  upgrade can be safely retried).
- Rolling-backup snapshot helper under `<storage_root>/.snapshots/` with
  microsecond-precision timestamps and configurable retention
  (`TQMEMORY_SNAPSHOTS_KEEP`, default 1). `restore_snapshot` uses a
  staging-then-copy pattern so a failed copy rolls back to the original
  state instead of leaving storage half-written.
- Structured JSONL log at `~/.turbo-quant-memory/migration.log`
  (overridable via `TQMEMORY_MIGRATION_LOG_PATH`).
- Daemon startup (primary / standalone roles only) detects pending
  upgrades and writes a single-line warning to stderr. Detection never
  blocks startup; proxies skip the check.
- `turbo-memory-mcp migrate` CLI subcommand:
  - `--status` (default): per-subsystem current vs latest.
  - `--dry-run`: list pending upgrades without touching storage.
  - `--apply`: snapshot + atomic apply. Refuses to run if a daemon
    lockfile is present unless `--force` is set. On failure, prints the
    exact `--restore-from` command to roll back.
  - `--snapshot-only`: take a backup without applying.
  - `--list-snapshots`: list available snapshots.
  - `--restore-from <path>`: restore live storage from a snapshot.
  - `--no-snapshot`: escape hatch (tests only).
  - `--force`: bypass daemon-lockfile check.
- Test coverage for registry chain/gap/duplicate, runner atomicity /
  idempotency / failure path / multi-subsystem, snapshot
  create / restore / rollback / retention, log JSONL shape, and the
  full CLI surface (status, dry-run, apply, list, restore, daemon-lock
  guard, snapshot-failure handling).

## [0.4.3] - 2026-05-22

Maintenance baseline before the next architecture cycle. No behavioral changes.

### Added
- `CHANGELOG.md` with the full release history.
- `.claude/` directory listed in `.gitignore` so Claude Code local configuration is no longer tracked.

### Changed
- README and SMOKE checklist install commands now point at `v0.4.3`.

## [0.4.2] - 2026-04-28

### Added
- Gemini CLI fixture and the bundled `.gemini/settings.json` now ship `"context": {"fileName": ["AGENTS.md", "GEMINI.md"]}`, so Gemini CLI picks up the same `AGENTS.md` project prompts the rest of the agents already use — no duplicate `GEMINI.md` mirror required.
- New SMOKE checklist step warning operators that merging the Gemini fixture into an existing `settings.json` must preserve the `context` block.
- Tracking entry `.planning/todos/2026-04-28-lint-false-positives.md` for two `lint_knowledge_base` issues (ASCII-only title-key normalization, `broken_link` reports for `DEFAULT_IGNORED_DIR_NAMES`).

### Changed
- README and SMOKE checklist install commands updated to point at the actual current release, with a new `Upgrading` subsection covering `uv tool install --reinstall` and the one-time `~/.gemini/settings.json` migration.

## [0.4.1] - 2026-04-24

### Fixed
- Automatic proxy failover when the primary process dies. Proxies detect the loss via `PrimaryUnreachable` on the next RPC call, one surviving proxy atomically promotes itself to primary, and every other orphaned proxy reconnects. No MCP client restart required.
- Race in concurrent promotion serialized via lockfile ordering.
- Phase-aware RPC error handling: connect/send-phase failures translate into `PrimaryUnreachable` (safe to replay); mid-call failures surface unchanged so non-idempotent tools like `remember_note` are never silently duplicated.
- Hardened singleton rollout from v0.4.0.

### Added
- Gemini CLI fixture ships `context.fileName: ["AGENTS.md", "GEMINI.md"]` for consistent project prompts across agents.

## [0.4.0] - 2026-04-24

### Added
- Singleton daemon transport for cross-process memory sharing. Only one `turbo-memory-mcp` process per machine holds the sentence-transformers model and LanceDB handles; every additional MCP-client launch becomes a thin stdio↔socket proxy.
- Cross-platform coordination: `AF_UNIX` socket on Unix/macOS (short path, 0600 perms), named pipe on Windows. Authenticated via a 32-byte random authkey stored in `~/.turbo-quant-memory/.daemon.lock`.
- Lazy imports in `retrieval_index` so proxy processes do not pay the ~470 MB cost of PyTorch / LanceDB / PyArrow when they only forward RPC.

### Changed
- Measured savings: ~1 GB RSS for four concurrent MCP clients (primary 530 MB, proxies ~50 MB each vs 437 MB each before).

### Notes
- Existing on-disk state (JSON notes, LanceDB tables, Markdown blocks, manifests) is unchanged and fully backward-compatible.
- Escape hatch: set `TQMEMORY_DAEMON_DISABLE=1` to fall back to per-process mode.

## [0.3.2] - 2026-04-12

### Added
- `.tqmemoryignore` support for excluding paths from Markdown indexing. One glob pattern per line, `#` for comments; works in project root or any indexed directory.

### Fixed
- `__version__` bump and telemetry payload corrections.

## [0.3.1] - 2026-04-04

### Added
- Shared-memory guidance for Codex and Gemini CLI handoffs in README and client integration docs.
- Ready Gemini CLI fixture plus smoke-check steps for validating the same `tqmemory` server across clients.

### Changed
- Clarified that shared memory is local same-machine continuity, not remote cloud sync.

## [0.3.0] - 2026-04-03

### Added
- Resilience and telemetry rollout.
- Audit hardening todos captured in `.planning/`.

### Changed
- Trilingual README copy (English, Ukrainian, Russian).

## [0.2.4] - 2026-04-03

### Added
- Knowledge-base linting (`lint_knowledge_base`) for broken links, orphans, and duplicate titles.

### Changed
- Release notes and documentation refresh.

## [0.2.3] - 2026-03-28

### Added
- Trilingual documentation set across README, TECHNICAL_SPEC, MEMORY_STRATEGY, and SMOKE checklists.

## [0.2.2] - 2026-03-26

### Fixed
- Package metadata corrections for PyPI/GitHub release artifacts.

## [0.2.1] - 2026-03-26

### Changed
- Memory hygiene improvements (note lifecycle housekeeping, telemetry payload cleanup).

## [0.2.0] - 2026-03-25

### Added
- Note lifecycle tools: `deprecate_note`, `promote_note`, and release-grade documentation around them.

## [0.1.0] - 2026-03-15

### Added
- Initial release.
- `remember_note`, `semantic_search`, `hydrate`, `index_paths`, `lint_knowledge_base` core tools.
- Project/global scope memory.
- Hydration paths and benchmark suite.
- Trilingual documentation (English, Ukrainian, Russian).

[0.6.1]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.4.3...v0.5.0
[0.4.3]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.2.4...v0.3.0
[0.2.4]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Lexus2016/turbo_quant_memory/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Lexus2016/turbo_quant_memory/releases/tag/v0.1.0
