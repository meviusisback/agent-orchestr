# Orca tracking in Agent Orchestrator: what it reads today and what it still misses

Read-only investigation of the collector at `3f074ca`, the base of this document. No code
changed. It was first written at `fb19181` (1.1.12), before the state-DB reader landed;
every citation and behavioural claim below has been re-derived on `3f074ca` (1.1.18).

Repo: `/home/alberto/repo/agent-orchestr` (worktree `orca-tracking-investigate`, which is
this document's branch; `manifest.json` 1.1.18). Orca state was opened only with
`sqlite3 "file:<path>?mode=ro"`, and the reader itself was imported from this commit and
run against the live DB. Counts are from the live WAL databases, move between reads, and
are given as "at read time" (2026-12-08).

## 0. What this base already does

The gap this report originally described is closed on `3f074ca`. `b470a10` ("track Orca
agent sessions from the read-only state DB", 1.1.14, PR #36) added
`read_orca_sessions()` (`agent_ctl.py:6356`), and `scan_orca_agents()` calls it before the
CLI roster (`agent_ctl.py:5133`). The refusals landed with it:

- `focus_pane()` refuses an `orca:` target with `ok:false` and a reason
  (`agent_ctl.py:8370-8380`). It does not reach the Herdr branch.
- `kill_target()` refuses `orca:` with `code:"orca-read-only"`, `signalled:false`,
  `status:"skipped"` (`agent_ctl.py:9107-9124`). It sends nothing.

Exercised on this host at read time, from this commit:

```
read_orca_sessions()      -> db_readable=True, 8 cards (6 completed, 1 working, 1 idle)
scan_orca_agents(set())   -> 8 cards, origin "orca", label "Orca Session"
focus_pane("orca:session:x") -> ok:false, "Orca sessions have no focus target: ..."
kill_target("orca:session:x") -> ok:false, code orca-read-only, status skipped
```

A second read minutes later returned 7 cards: the slice is recency-bounded (section 7), so
it shrinks as sessions age out. The read used for these numbers reported
`orca_read_degraded` empty and `orca_skipped_records` 0.

Two claims this document used to carry are therefore wrong for this base: that the plugin
opens no database under `~/.config/orca`, and that focus/kill fall through to Herdr. What
is still true is narrower: a DB card has no *general* focus target, and the collector reads
only one of Orca's databases (section 6).

### The empty-directory hypothesis, re-checked

Still false, now for a different reason: nothing reads `agent-sessions/` or
`agent-session-runtimes/`; the domain DB is read instead.

- `grep -rn "agent-sessions\|agent-session-runtimes\|orchestration.db" agent_ctl.py
  Panel.qml Model.js manifest.json` returns no match. The only Orca database the code
  names for opening is `ORCA_STATE_DB_NAME = "agent-session-domain.db"`
  (`agent_ctl.py:109`); the legacy journal DB appears only in the comment that forbids
  opening it (`agent_ctl.py:104-106`).
- `agent-sessions/` is empty (0 entries). `agent-session-runtimes/` holds 13 runtime
  heartbeat JSON files (`runtime`, `startedAt`, optional `end.trigger`/`end.at`); none
  carries a session id, prompt, workspace or terminal handle. Neither directory is read.

## Bottom line

- Orca support is two sources merged in one function: the read-only domain DB
  (`agent-session-domain.db`) is authoritative for state, prompt and identity; the CLI
  roster (`orca terminal list --json`) exists only for terminal-only sessions
  (`agent_ctl.py:5121-5131`).
- The reader is real and bounded: 119 records in the DB, 8 (then 7) cards, because the
  slice is a live lease or an update within 30 minutes (`agent_ctl.py:110-118`).
- Orca cards are inert by construction: `can_focus` and `can_control` are false
  (`agent_ctl.py:6768-6769`), and both verbs refuse `orca:` before any window or signal
  work (`agent_ctl.py:8370-8380`, `agent_ctl.py:9107-9124`).
- Still missing: a focus target, a branch, a tab title for DB-only sessions, a model for
  59 of 119 records, bot cards, and any read of `orchestration.db` — which is where the
  only populated session-to-terminal mapping lives (section 6).

## 1. Today's wiring

| Layer | What happens | File:line |
|---|---|---|
| Panel poll | Fires every **2 s when the popup is open**, **5 s when any agent is working/waiting**, otherwise `max(15 s, refreshIntervalSec)` | `Panel.qml` polling Timer |
| Panel fetch | `fetchStatus()` sets `fetchProc.running`; each poll starts a **fresh collector process** | `Panel.qml:196-201`, `Panel.qml:270` |
| CLI entry | `status`/`fetch` runs `fetch_all_agents()` and prints one JSON snapshot | `agent_ctl.py:9516-9528` |
| Tick | Publishes one 15 s deadline: the panel's 18 s watchdog minus a 3 s margin | `agent_ctl.py:4174-4179`, `agent_ctl.py:7731` |
| Orca source | `scan_orca_agents()` runs before the standalone process scan | `agent_ctl.py:8149`, `agent_ctl.py:8157` |
| DB reader | `read_orca_sessions()` reads the domain DB, one card per `session_id` | `agent_ctl.py:6356`, `agent_ctl.py:5133` |
| CLI roster | `query_orca_terminals()` runs `[ORCA_CLI, "terminal", "list", "--json"]` (default `orca`, override `ORCA_CLI_PATH`) | `agent_ctl.py:4867`, `agent_ctl.py:4984-4992`, `agent_ctl.py:5020-5037` |
| Merge | DB card wins on a matching worktree path; a folder workspace is matched by pid only where both sides expose one | `agent_ctl.py:5173-5193` |
| Cache | The roster is cached 5 s, but the cache is per collector process and a collector lives one tick | `agent_ctl.py:3959-3967`, `agent_ctl.py:4937-4951`, `agent_ctl.py:4184-4189` |
| Second call | `orca_connected` calls `query_orca_terminals()` again at the end of the tick | `agent_ctl.py:8252` |
| Rendering | `Model.js` maps `origin === "orca"` to the ORCA badge, colour, icon and summary | `Model.js:35`, `Model.js:49`, `Model.js:65`, `Model.js:75`, `Model.js:96`, `Model.js:136` |

There is no source class. Orca is one collector function inside the single `agent_ctl.py`
process, and the DB card is tagged `origin: "orca"` at `agent_ctl.py:6748`.

Consequence: the 5 s roster cache cannot span polls, because every poll is a new process
(`agent_ctl.py:4184-4189`). Its only job is to stop the second call in the same tick from
probing twice. The DB reader has no cache at all and runs on every tick under a 4 s
ceiling (`agent_ctl.py:118`, `agent_ctl.py:6413`).

## 2. What it reads today (files, directories, databases, modes)

For Orca, the plugin reads exactly:

- `~/.config/orca/agent-session-domain.db`, read-only through held descriptors:
  `.config` and `.config/orca` are opened relative to the validated home; the DB and its
  `-wal`/`-shm` sidecars are validated on the open fd; SQLite then opens
  `file:/proc/self/fd/<fd>?mode=ro` (`agent_ctl.py:6164-6253`, `agent_ctl.py:6392-6406`).
  `PRAGMA query_only=ON`, `busy_timeout=300`, `trusted_schema=OFF`, and a progress-handler
  deadline from `_tick_budget(4.0)` (`agent_ctl.py:6409-6426`). `immutable=1` is never
  used, so the live WAL is visible (`tests/test_orca_sessions.py:916`,
  `tests/test_orca_sessions.py:931`).
- the CLI roster, one subprocess (`agent_ctl.py:4984-4992`), raw output capped at 256 KiB
  (`_ORCA_MAX_BYTES`, `agent_ctl.py:4166`) and parsed from `payload["result"]["terminals"]`
  (`agent_ctl.py:5030-5037`).
- `/proc` files for pid start times, boot id and uptime (probe bookkeeping,
  `agent_ctl.py:4420-4463`), and its own orphan-process journal under
  `$XDG_RUNTIME_DIR` (`agent_ctl.py:4273-4277`, `agent_ctl.py:4363-4378`,
  `agent_ctl.py:4469`).

It does **not** open:

- `agent-sessions/`
- `agent-session-runtimes/`
- `orchestration.db`
- `agent-session-journal.db` (deliberately: legacy, section 4)
- any Orca config/JSON file

The fields consumed from each roster terminal are `title`, `preview`, `worktreePath`,
`worktreeId`/`workspaceId`, `branch`, `handle`, `connected`, `orphaned` and `lastOutputAt`
(`agent_ctl.py:5155-5271`). The DB path consumes only `record_json` fields and journal
columns (section 4).

## 3. Field-by-field: what a card shows today

Card layout is rendered in `Panel.qml`: model chip `Panel.qml:802-815`, status badge
`Panel.qml:849`, terminate button `Panel.qml:862-886`, title `Panel.qml:894`, detail
`Panel.qml:907-909`, breadcrumb `workspace > tab > pane_label` `Panel.qml:963-970`.

| Panel field | Where it comes from on this base | Still missing from the DBs |
|---|---|---|
| **State / status** | DB card: `working` = running turn or live work; `waiting` = pending `approval`/`question` item only; `error` = last outcome failure/cancellation; `completed` = settled + success within 30 min; else `idle` (`agent_ctl.py:6660-6685`). Terminal-only card: transcript `status_override`, else `lastOutputAt` younger than 30 s (`agent_ctl.py:5239-5249`). | Nothing structural. Orca's own status field is still not read; the mapping is derived. `completed` decays to `idle` after 30 min, deliberately (`agent_ctl.py:111`, `agent_ctl.py:6654-6658`). |
| **Provider / model** | DB card: `record_json.provider` normalised (`opencode2 -> opencode`, `antigravity -> agy`, `pi` kept distinct) at `agent_ctl.py:6281-6296`. Model: `record_json.options.model` (`agent_ctl.py:6728-6730`), present in **60 of 119** records at read time. Terminal card: `classify_orca_terminal()` (`agent_ctl.py:4104`), model from transcript or the OMP default. | Model for 59 records. No model key in `journal_items` payloads: 0 rows have a top-level `$.model` (the 434 `LIKE '%"model"%'` hits are tool-call text). |
| **Workspace breadcrumb** | DB card: repo from the path half of `location.workspaceId`, label `Orca · <repo>` (`agent_ctl.py:6702-6719`), tab `"Orca session"`, `pane_label` the workspace kind (`agent_ctl.py:6758-6760`). Terminal card: repo from `worktreePath`, `branch` in `pane_label`, roster `title` in `tab` (`agent_ctl.py:5266-5267`). | **Branch** for a DB-only card, and a real tab title. The DB has neither (section 8). A DB card for a git worktree shows `git worktree` where a terminal card shows the branch. |
| **Last prompt** | DB card: settled session -> `lastTurn.prompt`; live session -> latest `journal_items` row with `hidden=0 AND prompt=1`, text from `payload_json.body.blocks[].text`; both through `clean_user_prompt` (ANSI strip, redaction, 400-char cap) (`agent_ctl.py:6687-6700`, `agent_ctl.py:6255-6278`, `agent_ctl.py:3219`). Terminal card: transcript `user_goal`, roster title, first preview line (`agent_ctl.py:5216-5237`). | Nothing for live sessions: 869 prompt rows across 113 sessions at read time. `journal_text_tail` had 10 rows and is a transient streaming tail, not a prompt source. |
| **Focus action** | Card id is `orca:session:<session_id>` (`agent_ctl.py:6746`); `can_focus:false` (`agent_ctl.py:6768`). `Panel.qml:206` returns before invoking the CLI, so the collector's refusal is defence in depth. | No window, pane or terminal handle in the agent-session tables. A dispatch-side handle exists in `orchestration.db` for 31 of 119 sessions (section 6). |
| **Session identity** | DB card: `agent_session_records.session_id`, one card per `session_id`, duplicates skipped (`agent_ctl.py:6546-6554`). Terminal card: `orca:term:<handle>` (`agent_ctl.py:5200-5201`). Cross-source key: `providerHandleChain[#-1].handle.nativeId`. | Nothing: `session_id` is the canonical id. `conversationName` is not unique (89 distinct across 119, 10 empty, 5 names repeated). |

## 4. What the databases hold (read-only, at read time)

### `agent-session-domain.db`

About 182 MB with an 8.5 MB WAL. Table sizes at read time: 119 `agent_session_records`,
119 `journal_chat_state`, 26,311 `journal_items`, 10 `journal_text_tail`,
791 `journal_input_end_observations`, 22,554 `journal_events`, 775
`journal_ended_turn_rows`, 342 `journal_queue_cards`, 11 `agent_session_tabs`.

Re-runnable 119-row sample (read-only; no prompt text):

```sh
sqlite3 "file:/home/alberto/.config/orca/agent-session-domain.db?mode=ro" \
  "SELECT COALESCE(json_extract(record_json,'$.lastTurn.state'),'NULL') AS last_turn_state,
          COALESCE(json_extract(record_json,'$.lease.claimStatus'),'NULL') AS claim_status,
          count(*) AS n
     FROM agent_session_records
    GROUP BY 1,2
    ORDER BY 1,2;"
```

Observed at read time:

| `lastTurn.state` | `lease.claimStatus` | rows |
|---|---|---|
| `NULL` | `released` | 6 |
| `open` | `live` | 1 |
| `settled` | `live` | 4 |
| `settled` | `released` | 108 |
| **total** | | **119** |

This is why neither field alone is a state: 5 rows are live but only 1 has an open
turn, and 4 settled turns still hold a live lease. The reader treats neither as
authoritative on its own (`agent_ctl.py:6660-6685`).

- `agent_session_records`: 119 rows. `record_json` top-level keys observed: `sessionId`,
  `provider`, `location`, `accountHome`, `acquiredAccount`, `launchedAccount`,
  `createdAt`, `updatedAt`, `conversationName`, `conversationNameSource`,
  `providerConversationTitle`, `instructionsKey`, `lastTurn`, `lease`, `options`,
  `providerHandleChain`, `lastRunPlacement`, `permissionMode`, `schemaVersion`, `sleptAt`.
- `location`: always an object with `executionHostId` (`local` for all 119),
  `workspaceId`, `workspaceKind` (`git-worktree` 55 records over 39 workspaces, `folder`
  64 over 6), `wslDistro`.
  45 distinct workspaces across 119 records.
- `lease`: `claimStatus`, `ownerProcess.{pid,processStartTimeMs,runtime,hostId}`,
  `deathEvidence`, `sessionId`, plus fence/handoff bookkeeping. 5 sessions `live`.
- `lastTurn`: `state`, `at`, `outcome`, `prompt`, `reply`.
- `options.model` in 60 of 119 records; `options.effort` in 18.
- `providerHandleChain`: `origin`, `linkId`, `handle.{transport,agent,nativeId,resumeCursor}`.
  102 records have a last-handle `nativeId`; 102 distinct, no duplicate.
- Providers at read time: `opencode2` 59, `pi` 31, `omp` 12, `hermes` 12, `opencode` 3,
  `claude` 1, `antigravity` 1.
- `journal_chat_state`: one row per session (119), with `workspace_id`, `epoch`,
  `last_sequence`, `last_activity_at`, `derived_turn_item_id` and queue revisions.
  The reader selects `last_activity_at` (`agent_ctl.py:6602`) but currently derives
  recency from `updatedAt`/`lastTurn.at`, not from that column.
- `journal_items`: the conversation/state projection. 26,311 rows with 54 columns
  including `kind`, `lifecycle_state`, `message_role`, `prompt`, `live_work`, `hidden`,
  `sequence`, `ordinal`, `payload_json`; the reader selects only `session_id`, `kind`,
  `lifecycle_state`, `prompt`, `live_work`, `hidden`, `sequence`, `ordinal` and
  `payload_json`. **`lifecycle_state` has no CHECK constraint** (the table DDL
  contains none), so it is not an enum. Values observed at read time: `completed` 13,426,
  `NULL` 12,685, `failed` 163, `resolved` 30, `interrupted` 4, `running` 2, `cancelled` 1.
  `pending` is what the reader waits for (`agent_ctl.py:6596-6601`) but had 0 rows.
  `kind` observed: `tool-call`, `message`, `diff`, `turn`, `bot-item-note`, `status`,
  `agent-start`, `approval`, `automation-saved` — **no `question` row at all**, so the
  question half of the waiting mapping is schema- and test-verified, not observed live.
  At read time: 1 running turn, 0 live-work rows, 0 pending approvals/questions, 30
  resolved approvals, 1 cancelled approval.
- `journal_text_tail`: 10 rows at read time; transient streaming text, not a prompt source.
- `journal_input_end_observations`: 791 rows; `observation_json` keys `kind`, `event`,
  `turnId`.
- `journal_events`: 22,554 delta rows; `changes_json` keys `items`, `cards`, `submissions`,
  `removedItemIds`. Serialized change log, not a card-ready projection; `saved_at` is a
  heartbeat only.
- `journal_ended_turn_rows`: 775 rows keyed `(session_id, epoch, turn_id)` with a `rows`
  counter; useful for completion counts, not live state.
- `journal_queue_cards`: 342 rows, `dispatched` 228 / `withdrawn` 114; 0 `waiting`. Queue
  state, not agent-session state.
- `agent_session_tabs`: 11 rows, `tab_id`, `session_id`, `position`. `tab_id` is not
  opaque: `tab_id == "structured-agent-session-" + session_id` for all 11 rows. It is a
  tab, not a window or terminal handle.

### `orchestration.db`

About 7.9 MB with a 4.1 MB WAL.

- `bot_groups`: **0 rows**, schema `id`, `record` (opaque JSON). One field name is still
  established by schema: the trigger `bot_groups_keep_remoteMembers` reads
  `json_type(record,'$.remoteMembers')`. The rest of the shape is unknown, so mapping bot
  name/state/model would be invented.
- `peer_runs`: **0 rows**. Columns `run_id`, `conversation_id`, `peer_fingerprint`,
  `home_run_id`, `home_label`, `state`, `created_at`.
- `peer_mail_messages`: **0 rows**. Columns `message_id`, `conversation_id`,
  `sender_label`, `remote_party`.
- `remote_dispatches`: **0 rows**. 27 columns, including `status`, `worker_state`, `agent`,
  `last_failure`, `last_report`, `progress_note`, `worktree_id`,
  `creator_orca_session_id`, `creator_pane_key`, `creator_handle`, `creator_turn_source`.
- `question_threads`: **2 rows, both `answered`**, `taken_by` set,
  `answered_by_generation` present, `awaiting` NULL. 0 pending at read time.
- `dispatch_contexts`: **109 rows**, and this is the populated dispatch join:
  `assignee_orca_session_id`, `creator_orca_session_id`, `assignee_handle` and
  `assignee_pane_key` are non-null in all 109; `creator_handle`/`creator_pane_key` are
  null in all 109. All 109 assignee ids match a `agent_session_records.session_id`
  (31 distinct sessions); the creator ids resolve to 2 distinct records. Every
  `assignee_pane_key` is `structured-agent-session-<assignee_orca_session_id>:<uuid>`, so
  the session id is embedded in the key. 31 distinct `structworker_<uuid>` handles, one
  per session.
- `worker_terminal_resources`: **67 rows**, `terminal_handle` (`structworker_*`, 31
  distinct), `pane_key`, `worktree_id`, ownership. `worktree_id` equals a record's
  `location.workspaceId` in **all 67** rows (29 distinct worktrees). 4 rows are currently
  `owned` (3 `retained`, 1 `not_requested`); 63 are `released`/`released`.
- `worker_dispatches`: 109 rows (108 `succeeded`, 1 `ready`), `agent_terminal_handle`
  non-null in all 109. `worker_presence`: 109 rows, `presence` all `working`. `tasks`: 109.
  `runs`: 4 rows, 2 with `coordinator_orca_session_id`. `bot_requests`: 163 rows,
  `awaiting` NULL in all.

### `agent-session-journal.db`

- 21 `agent_session_records` (max `updatedAt` 2026-11-20), 21 `journal_sessions`, 19,583
  `journal_rows` (max `ts` 2026-11-19), 10 `journal_outcomes`, 0 `queued_messages`.
- Has `journal_rows` / `journal_sessions` / `journal_outcomes` / `queued_messages`, **not**
  the `journal_*` tables listed above. Treat as legacy/stale; the code never opens it
  (`agent_ctl.py:104-109`).

## 5. Dedupe points

1. **Implemented: DB card vs CLI terminal card.** The DB is read first and a terminal
   roster row is skipped when its worktree path equals a DB card's path
   (`agent_ctl.py:5192`); otherwise a workspace-prefix + pid match skips it
   (`agent_ctl.py:5173-5182`). On this Orca build the roster carries no pid, so
   `_orca_terminal_pid()` returns `None` for every row (code comment
   `agent_ctl.py:5183-5191`, helper `agent_ctl.py:5098`). The path arm does the work for
   worktrees; a **folder** workspace has no path half, so a same-folder session can still
   appear twice. That is deliberate: a visible duplicate is safer than a hidden agent.
2. **Implemented: ACP provider process under the Orca window.** `is_in_orca` is computed
   from the ancestor chain (`agent_ctl.py:7329`) and the process is dropped when the DB
   read was clean (`agent_ctl.py:7446-7447`); if the DB was unreadable it becomes an inert
   `orca:proc:<pid>` card instead of a `Terminal (Orca)` card (`agent_ctl.py:7448-7469`).
3. **Existing: `claimed_sessions` is not a card dedupe.** Orca claims a transcript path
   when it enriches a terminal card (`agent_ctl.py:5206`, `agent_ctl.py:5214`). The
   standalone scan passes the set to `find_session_for_process`, which filters claimed
   paths (`agent_ctl.py:3082`, `agent_ctl.py:3090`, `agent_ctl.py:7513`), and still
   appends a card with `status_override = "idle"` when no session is found
   (`agent_ctl.py:7552-7556`, `agent_ctl.py:7606`). So a claim prevents a second
   enrichment read, not a second card.
4. **New: domain DB vs legacy journal DB.** Both contain `agent_session_records`
   (119 vs 21). Reading both would double-count stale sessions; the code reads only the
   domain DB (`agent_ctl.py:104-109`).
5. **Implemented: record vs journal tables in the same DB.** One card per
   `session_id` (`agent_ctl.py:6546-6554`), with one aggregate row per session joined
   through `journal_chat_state` (`agent_ctl.py:6589-6612`). Journal rows never become
   cards.
6. **New: resumed/handoff sessions.** 102 records carry a last-handle `nativeId`, 102
   distinct; `session_id` stays the canonical card id. Do not use `conversationName`
   (5 repeated names) or `workspaceId` (45 workspaces for 119 records) as identity.
7. **New, and now avoidable: bot/orchestration cards vs session cards.** The dispatch
   tables already key on the Orca session: `dispatch_contexts.assignee_orca_session_id`
   matches a record in 109 of 109 rows (31 sessions), and `creator_orca_session_id`
   matches 2. A bot card built from those rows can join an agent card exactly, but the
   collector never opens `orchestration.db`, so today the same bot can appear twice.
8. **New: multiple terminals for one worktree.** A session reattached in two Orca
   terminals has two CLI handles but one DB session; `handle` is not a stable session
   identity.
9. **Existing: T3 agents never become terminal cards.** The scan's skip condition
   (`agent_ctl.py:7336`) covers Herdr, broker/children, Claude and Grok helpers, the usage
   script, `__omp_worker`, `gateway run`, zygote and `agent_ctl.py` itself — it does not
   mention T3. The T3 server process is skipped on its own (`agent_ctl.py:7319-7322`), and
   an agent under T3 is routed later (`agent_ctl.py:7570`, `7576-7604`) to a
   `t3:proc:<pid>` card with `can_focus` and `can_control` false. T3 is routed, not
   skipped by the shared condition.

## 6. Focus story

What the panel needs: a target the collector can resolve to a specific window/workspace/
tab, plus a truthful `can_focus` flag. On this base the answer is a deliberate "no", for
every Orca card:

- `focus_pane()` handles `hermes-peer:` (`agent_ctl.py:8365`), `herdr-remote:`
  (`agent_ctl.py:8368`), `orca:` (`agent_ctl.py:8370-8380`), `t3:` (`agent_ctl.py:8385`),
  `desktop:` (`agent_ctl.py:8402`), terminal identities (`agent_ctl.py:8418`,
  `agent_ctl.py:8456`, `agent_ctl.py:8470`), `herdr-core:` (`agent_ctl.py:8489`) and
  `herdr:` (`agent_ctl.py:8498-8501`). The `orca:` branch returns `ok:false` with a reason
  before any Hyprland or Herdr call.
- `kill_target()` handles `orca:` at `agent_ctl.py:9107-9124` with
  `code:"orca-read-only"`, `signalled:false`, `status:"skipped"`,
  `killed_pids:[]`. It never reaches the pid or Herdr branches.
- `Panel.qml:206` already returns when `can_focus === false`, and the terminate button is
  hidden when `can_control === false` (`Panel.qml:865`, `Panel.qml:886`). So the collector
  refusal is defence in depth, not the first line.

What the DBs carry:

- The agent-session DB has **no terminal handle, pane key or window address** anywhere:
  scanning every column name, the only near-matches are `journal_items.context_window`
  (an integer context size) and a retry flag; `agent_session_tabs.tab_id` is a tab id
  derived from `session_id`, not a window. **There is no join inside the agent-session
  tables.**
- A dispatch-authored join **does exist, and is populated, in `orchestration.db`**:
  109 `dispatch_contexts` rows map `assignee_orca_session_id` -> `assignee_handle`
  (`structworker_<uuid>`) and `assignee_pane_key`
  (`structured-agent-session-<session_id>:<uuid>`), covering 31 distinct sessions; 67
  `worker_terminal_resources` rows add `worktree_id`, equal to a record's
  `location.workspaceId` in all 67. `remote_dispatches.creator_orca_session_id`,
  `creator_pane_key` and `creator_handle` exist but that table has 0 rows.
- What is missing is not the join key but the *window*: no column named for a window or
  an address in any of the three DBs holds a Hyprland address (0x...), and the populated
  handle columns are structured ids (`structworker_<uuid>`,
  `structured-agent-session-...`). Whether the `structworker_*` handle is the same string
  `orca terminal list --json` returns as `handle` could not be verified: the roster was
  empty at read time (`totalCount: 0`).

So the accurate conclusion is narrower than "no join exists":

- For an arbitrary DB-only card there is nothing to focus: the card's own DB has no
  handle, and the collector does not open the DB that does.
- For the 31 dispatched worker sessions a handle is recorded, but the mapping is partial
  (31 of 119), mostly historical (4 of 67 terminal resources are `owned`), and its handle
  vocabulary is not yet proven equal to the CLI's `handle`.
- A DB-only card must therefore stay **non-clickable**, because the join is partial,
  stale and unverified — not because it is absent. The join to test first is
  `agent_session_records.session_id` -> `dispatch_contexts.assignee_orca_session_id` ->
  `assignee_pane_key`/`assignee_handle` -> `worker_terminal_resources`.

Two smaller focus facts on this base:

- A DB card does carry `pid` (lease owner, else `lastRunPlacement.agent.pid`,
  `agent_ctl.py:6732-6743`); every card checked at read time carried one (7 of 7 on the
  second read). `kill_target()` refuses `orca:` before looking at it, because that pid is
  not a proven exclusive stop identity.
- The footer explains a failed Orca *read* (`Panel.qml:131-149`) but has no Orca-specific
  reason for an inert card: an all-Orca set falls through to the generic
  `"Cards are read-only"` (`Panel.qml:173-179`), because only `t3` and the remote origins
  are special-cased. The reason exists in the collector but is not surfaced on the card.

## 7. What is still missing (and the risks)

1. **A focus/stop join that the collector may use.** Today it reads one DB and one roster.
   The only populated handle source is `orchestration.db` (31 sessions, 4 live terminal
   resources at read time), and its handle equality with the roster is unproven. Until
   both are established, keeping every Orca card inert is the correct behaviour.
2. **Branch and tab title for DB-only cards.** The DB has no branch column and no tab
   title; a git-worktree DB card currently shows `pane_label: "git worktree"` where a
   terminal card shows the branch (`agent_ctl.py:6758-6760` vs `agent_ctl.py:5266-5267`).
3. **Model for 59 of 119 records.** `options.model` is the only source
   (`agent_ctl.py:6728-6730`); `journal_items` payloads have no top-level model key.
4. **Bot cards.** The named bot tables are empty (`bot_groups`, `peer_runs`,
   `peer_mail_messages`, `remote_dispatches`), and `bot_groups` has an opaque `record`
   whose only key the schema references is `remoteMembers` (from the trigger). A bot card
   built today would render from `dispatch_contexts`/`worker_*` or from nothing.
5. **Live-slice visibility.** The reader shows a live lease or an update within 30 minutes
   (`agent_ctl.py:110`, `agent_ctl.py:6480-6487`): 111 of 119 records were outside that
   window, and a second read minutes later returned 7 cards instead of 8. At most 64
   candidates and 32 cards per tick (`agent_ctl.py:112-113`, `agent_ctl.py:6781`); overflow
   is reported as `orca_skipped_records`, not silently dropped
   (`agent_ctl.py:6492-6536`).
6. **Read cost per tick.** The DB is about 182 MB plus an 8.5 MB WAL, the read is
   uncached, and the candidate query's `WHERE`/`ORDER BY` over `json_extract` has no index,
   so `LIMIT` bounds the result, not the scan — the code calls this out and relies on
   `agent_session_records` being small (`agent_ctl.py:6453-6460`). The 4 s ceiling and the
   progress-handler deadline are the guards (`agent_ctl.py:118`, `agent_ctl.py:6413-6426`).
7. **Prompt text in the status payload.** A DB card's `title` is prompt text. It is
   capped at 400 chars and passes `redact_secrets` (`agent_ctl.py:3219-3238`), but it is
   still in the JSON the panel reads on every poll.
8. **Waiting was never observed live.** 0 pending approvals/questions and 0 `question`
   rows at read time; the mapping rests on schema and
   `tests/test_orca_sessions.py:249`, `tests/test_orca_sessions.py:1336`.

## 8. Not derivable (and why)

- **Branch** for an Orca worktree: no branch column in any of the three DBs and no
  `branch` key at any depth of any `record_json` or journal payload (0 rows). Only the CLI
  roster supplies it.
- **A window address or terminal-window id**: absent from every DB. `tab_id` and the
  dispatch `pane_key` are structured ids, not window handles.
- **A terminal handle inside the agent-session DB**: absent. The populated handles live in
  `orchestration.db` and cover 31 of 119 sessions.
- **Model** for most sessions: `options.model` in 60 of 119; nothing in the journal.
- **A tab title** for a DB-only card: the DB stores a conversation name, not the
  live Orca tab title (which the roster has, and which Orca rewrites as the task runs).
- **The rest of the `bot_groups` record shape**: 0 rows, opaque `record`; only
  `$.remoteMembers` is established, by `bot_groups_keep_remoteMembers`.
- **A live agent-waiting example**: 0 pending approvals/questions at read time; the
  mapping is schema-verified only, and it must come from the pending journal item for that
  session, never from `lastTurn.state` (`agent_ctl.py:6660-6685`).
