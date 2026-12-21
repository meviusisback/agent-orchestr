<div align="center">

# Agent Orchestrator

**Live status, active tasks and one-click workspace switching for AI coding agents — Herdr, T3 Code, OMP, Hermes, Claude, Codex, OpenCode, Agy and Grok — right in the Omarchy bar.**

[![License: MIT](https://img.shields.io/github/license/meviusisback/agent-orchestr)](LICENSE)
![Linux](https://img.shields.io/badge/linux-supported-1793d1)

![Agent Orchestrator panel with agent cards](preview.png)

</div>

## Why

When several AI coding agents work at once — across terminals, Herdr panes and remote machines — you lose track of who's doing what and where. Agent Orchestrator collapses that into the bar: which agents are working, waiting or done, what they're doing, and one click to jump to the right workspace and window.

## Features

- **Live multi-source tracking** — Herdr panes from both generations (0.9 `herdr.sock` snapshots, local and remote machines, and 0.1 `herdr-core` JSON-RPC rosters, which are local-only), **T3 Code** live threads (`~/.t3/userdata/statev2.sqlite`, read-only), **Orca** sessions (`~/.config/orca/agent-session-domain.db`, read-only), **remote Hermes peers** (gateways registered with `hermes peer add`, read-only), standalone terminal windows (Ghostty, Foot, Kitty, Alacritty, WezTerm), **OMP** sessions (`~/.omp/agent/sessions/`) and **Pi** sessions (`~/.pi/agent/sessions/`), **Hermes** CLI and Desktop app databases (`~/.hermes/state.db`), and **Grok** Build TUI sessions (`$GROK_HOME/active_sessions.json` + `events.jsonl`).
- **One-click workspace & window switching** — click any agent card to switch Hyprland workspaces and focus the exact terminal window, Herdr pane, T3 Code window or Hermes Desktop window.
- **Visual status bar display** — `Icon` mode (orchestrator glyph with an activity badge that pulses while agents work), `Status` mode (real-time ticker of active tasks), `Compact` mode (live counts like `4 ag · 1 busy`, `3 done`). The bar's base ink — glyph, badge and ticker words — takes the colour the bar resolves for its own surface instead of the theme foreground, so it stays legible on a light bar as well as a dark one. State colours stay semantic: waiting and working draw in the theme's `warning` and `accent`, the count on a tinted badge in the theme background, and the popup keeps the theme foreground on its own surface.
- **Interactive popup panel** — smart filter tabs (`All`, `Working`, `Waiting`, `Done`, `Idle`); rich cards with model tags, latest human prompt, real-time tool execution, repo/working-directory breadcrumbs and session indicators; terminate agent processes or close Herdr panes from card buttons.
- **Privacy first** — automatic redaction of API keys and tokens in prompts, detail lines and error text (terminal and tab titles are shown exactly as the terminal sets them); optional `privacyHidePrompts` hides all task text in bar and cards (counts, status, repo and workspace only) for screen sharing.
- **Adaptive polling** — 2 s refresh while the popup is open, 5 s while agents are working or waiting in the background, and at least 15 s when everything is idle (or your configured `refreshIntervalSec` if higher).

## Install

Via the Omarchy Marketplace / plugin manager:

```bash
omarchy plugin add https://github.com/meviusisback/agent-orchestr --enable
```

Or manually — symlink into the plugins directory:

```bash
mkdir -p ~/.config/omarchy/plugins
ln -sfn ~/repo/agent-orchestr ~/.config/omarchy/plugins/meviusisback.agent-orchestr
```

then add it to the status bar layout in `~/.config/omarchy/shell.json`:

```json
{
  "id": "meviusisback.agent-orchestr",
  "barDisplay": "Icon",
  "refreshIntervalSec": 3
}
```

and restart the shell:

```bash
omarchy restart shell
```

## Usage

Toggle the popup with a global Hyprland key — add to `~/.config/hypr/bindings.lua`:

```lua
o.bind("SUPER + A", "Agent Orchestrator", "omarchy shell meviusisback.agent-orchestr toggle")
```

Shell IPC commands:

```bash
omarchy shell meviusisback.agent-orchestr toggle    # popup on/off
omarchy shell meviusisback.agent-orchestr open     # explicit open
omarchy shell meviusisback.agent-orchestr close    # explicit close
omarchy shell meviusisback.agent-orchestr refresh  # force live refresh
```

## Requirements

The plugin binds the shell's `warning` palette role, which only exists from **Omarchy 4.6.0** (released 2026-12-05). An older shell binds it `undefined`, so a waiting agent's status colour goes blank — run 4.6.0 or newer.

- Omarchy with Hyprland and the Quickshell shell
- `python3` (collector uses the standard library plus `http.client`)
- One or more agent runtimes to watch: Herdr, T3 Code, OMP, Hermes CLI/Desktop, Claude Code, Codex, OpenCode, Agy, Grok — standalone terminal windows are picked up with nothing installed
- Optional: `hermes` CLI (peer registration), `herdr` CLI (remote machines), the Claude Code status hook below for real Claude working/waiting/completed states

## Configuration

| Key | Default | Description |
|---|---|---|
| `barDisplay` | `"Icon"` | `"Icon"`, `"Status"` or `"Compact"` |
| `refreshIntervalSec` | `3` | Polling frequency in seconds (idle polling with the popup closed never goes below 15 s) |
| `showIdleInBar` | `false` | Badge count when all agents are idle |
| `maxTaskLength` | `45` | Max characters of the bar status ticker |
| `privacyHidePrompts` | `false` | Hide agent task/prompt text in bar and cards (counts, status, repo, workspace only) |

**Herdr generations:** the 0.9 server is read from `~/.config/herdr/herdr.sock` (`session.snapshot`, plus per-session sockets under `~/.config/herdr/sessions/`); the 0.1 generation is read from its `herdr-core` socket under `$XDG_RUNTIME_DIR/herdr-core/` (or `HC_SOCKET`) through `terminal.list`. A 0.1 terminal is shown as an agent only when the program it runs is a recognized agent; shells are skipped and finished terminals dropped. The herdr-core roster labels a `pi` foreground program as `Pi`, matching Orca's own terminal classifier and DB records; OMP stays `OMP` on every source. Its status comes from the OSC 7501 record the core stores in `status`, and an agent that never writes one still appears with its status inferred from its session transcript. Clicking a 0.1 card runs `herdr-app do pane.focus --terminal=<address>` and focuses the Herdr window; ✕ sends `terminal.kill` to the core that owns the terminal — a card names its core, because terminal addresses are allocated per core.

**Pi:** Pi is a separate agent with its own JSONL session root (`~/.pi/agent/sessions/`), its own `Pi` label on every path (session records, Orca titles, standalone argv0 and the client fallback), and its own brand mark (`assets/icons/pi.svg`). Its session files are opened through validated root/directory descriptors, not a raw path.

**OpenCode:** a standalone OpenCode TUI card takes its status from OpenCode's own session DB (`~/.local/share/opencode/opencode.db`, table `session_v2`), opened read-only through a validated descriptor (`file:/proc/self/fd/<fd>?mode=ro`, `PRAGMA query_only = ON`, symlinks and group/world-writable files refused) so the live WAL is visible. The reader never writes the DB, but SQLite's read-only WAL connection may create the `-wal` and `-shm` sidecar files beside it if they are missing. A parent session is attached to a process only when that process itself named it on its command line (`--session <id>`, `-s <id>`): `session_v2` has no process column and OpenCode writes no per-pid marker, so a directory's newest row is not identity and two TUIs in one directory would otherwise swap sessions by scan order. A TUI started without `--session` (or with `--continue`, which OpenCode resolves from the directory itself) is refused: its card reads `Session unknown · this process named no session` and hides the ✕, so a card that cannot say which session it is cannot stop a session it does not own. Rows with a non-null `parent_id` are child sessions and are never attached. Status mapping: a JSON **object** in `permission` is a pending ask (`waiting`, `PROMPT`); a `time_suspended` at least as new as the last busy/idle stamp is idle; `time_busy` newer than `time_idle` is `working`; otherwise the last turn's `idle_outcome` gives `completed` (`DONE ✓`) or `error` for 30 minutes, `interrupted` reads as idle, and anything older is idle (`Ready for prompt`). A busy session therefore counts as working even with `showIdleInBar` off. The headless `opencode serve --service` helper is not a session (and is not killable): one TUI yields exactly one card. When the DB is missing or unreadable the card falls back to the `/proc` `R`/`D` process-state heuristic instead of crashing the collector.

**T3 Code:** when a live T3 Code app or server process is running, the collector reads `~/.t3/userdata/statev2.sqlite` (or `$T3CODE_HOME` when strictly inside `$HOME`) read-only (`?mode=ro`, `PRAGMA query_only = ON`) after verifying regular-file ownership and directory confinement. Active runs report `working` with live tool/command/file activity, pending runtime requests and waiting turn items report `waiting` (`PROMPT`) with the question or prompt label, recently completed unsettled threads report `completed` (`DONE ✓`) for 30 minutes, failed unsettled runs report `error`, and warm dedicated provider sessions report `idle`. Deleted, archived, snoozed and subagent threads are skipped, and provider subprocesses spawned under T3 Code (`agy`, `opencode`, `claude`, `codex`, `pi`, `omp`) are deduplicated so they never appear as duplicate idle terminal cards. Clicking a T3 Code card switches to and focuses the T3 Code window; threads are managed inside T3 Code so cards hide the ✕ terminate button and `kill` refuses `t3:` targets.

**Orca:** native Orca sessions are read from `~/.config/orca/agent-session-domain.db` read-only (`file:/proc/self/fd/<fd>?mode=ro`, `PRAGMA query_only = ON`, never `immutable=1`, so the live WAL is visible), and the legacy `agent-session-journal.db` is never opened. Cards are keyed by the record's `session_id` (`orca:session:<id>`); `working` comes from a running turn or live-work row, `waiting` only from a pending `approval`/`question` journal row (never from `lastTurn.state='open'` alone — zero pending rows existed at the time this was written, so the mapping is schema-verified rather than observed live), and `error`/`completed` from the last turn's outcome. A waiting card also carries `waiting_kind` (`approval`/`question`), which the panel uses for its `APPROVAL`/`PROMPT` badge. Provider subprocesses under the Orca window are not duplicated as generic terminal cards. Folder workspaces are deduplicated by the session's process id **where both sources expose one**; this Orca build's `orca terminal list --json` exposes no pid at all, so the terminal card is kept — a duplicate is preferred over a hidden agent. The workspace-id prefix is used only when neither side has a pid. Records the bounded reader cannot represent (malformed or oversized JSON, an unusable identity, or a cap overflow) are counted in `orca_skipped_records`; unless `orca_read_degraded` is set (a failed read wins the footer), a non-zero count shows `N Orca records skipped · check the state DB`. Each diagnostic count scans at most `ORCA_MAX_COUNT_ROWS` (512) rows; when one hits that cap it reports the cap plus one (`ORCA_MAX_COUNT_ROWS + 1`, i.e. `513`) and the footer says `at least 513 Orca records skipped · record count capped` — the cap is named beside the lower bound rather than a sentinel passed off as the truth. The oversized count is length-only and counts a row even after it has aged out of the live window, because a "check the state DB" nag is safer than hiding a record the reader cannot parse (the deliberate trade for never parsing a >4 MiB row). A failed read (refused/missing schema, exhausted budget, query/deadline failure, or an unexpected state DB read error reported content-free as `state DB read failed`) sets `orca_read_degraded` and shows `Orca read degraded: <reason>`, so an unread DB cannot look like a clean one with nothing dropped. Orca's DB has no window or pane handle, so Orca cards are read-only: `can_focus`/`can_control` are false and `focus`/`kill` refuse `orca:` targets.

**Remote sources (read-only — no focus, no terminate; those windows aren't on this desktop):**

- **Herdr** — save a machine with `herdr machine add`, verify SSH access and a matching remote Herdr install. The plugin reads enabled rows from `herdr machine list --json` and queries each machine through the read-only `herdr --session <name> api snapshot`.
- **Hermes peers** — register the gateway once with Hermes itself (`hermes peer add <name> --url http://host:8377 --key <API_SERVER_KEY>`; remove with `hermes peer remove <name>`). The plugin reads the `bot_peers` block of `~/.hermes/config.yaml`, loads the key from `~/.hermes/.env` into an `Authorization` header only, and polls each enabled peer over HTTP/1.1 or HTTPS pinned to the system CA bundle. Per tick it probes at most 4 peers (config order, rest reported as skipped) with ~5 calls and a 3 s budget each; `http://` is accepted for any peer host you configure — the key travels in the `Authorization` header, so use `https://` outside your LAN — redirects never followed, proxies ignored. Peers on this machine (`127.x`, `::1`, `localhost`) are skipped — local discovery already covers them. Unreachable peers surface in the panel footer instead of silently showing no cards.
- **Hermes Desktop gateways** — only non-secret labels and URLs from `~/.config/Hermes/connections.json` are read; OAuth tokens stay with Hermes Desktop. A gateway also registered as a peer gets its label annotated with the peer's session count.

**Claude Code status (optional):** without help, every `claude` process reads as generic idle. For real `working` / `waiting` / `completed` states, install the bundled hook (purely additive — without it, behavior is today's fallback):

```bash
mkdir -p ~/.claude/hooks
cp hooks/claude-code-status.sh ~/.claude/hooks/
chmod +x ~/.claude/hooks/claude-code-status.sh
```

then merge its `PreToolUse`, `UserPromptSubmit`, `Notification`, `Stop`, `SubagentStop` and `SessionEnd` entries into `~/.claude/settings.json` (merge the matchers alongside existing entries — don't replace the array). Each status file is keyed by the `claude` PID (walked from the hook's `$PPID`), removed on `SessionEnd`, pruned when a session was `SIGKILL`ed.

## How it works

`agent_ctl.py` collects every source into one JSON snapshot per tick — local processes/terminals, Herdr sockets, T3 Code state (`statev2.sqlite`, read-only `?mode=ro` with ownership/symlink/confinement checks), OpenCode sessions (`opencode.db`, read-only through the validated descriptor, live WAL included, child rows and the `serve --service` helper skipped), Orca sessions (`agent-session-domain.db`, read-only through the validated descriptor, WAL included), OMP sessions, Hermes databases (read-only `?mode=ro`), Claude hook files (trusted only with a known status + fresh timestamp), Grok roster/events through one guarded reader (ownership, symlink, size and budget checks; anything planted degrades to "no detail", never a wrong card) — and `Panel.qml` renders bar and cards from it. Prompts, detail lines and error text pass secret redaction (API keys, tokens, the peer key itself) before they reach the panel; terminal and tab titles are displayed exactly as the terminal sets them. Everything renders as `Text.PlainText`, never rich text; peer transport uses `http.client` with the system CA bundle, bounded responses and a watchdog deadline per peer. The Orca CLI is resolved by absolute path from known install locations (including Orca's Linux shim) or from `PATH`, then validated against the same owner/mode/ancestor-chain rule; `ORCA_CLI_PATH` is an explicit override, and a refusal surfaces as `orca_cli_refusal` in the footer instead of only on stderr. The Orca probe carries one wall-clock budget per tick, clamped under the panel's 18 s watchdog with time held back for its own cleanup. Each probe records its own process group in a validated, owner-only `$XDG_RUNTIME_DIR` file (one record per collector, keyed by pid **and** start time, so a recycled pid cannot clobber an unreaped record); the next probe reaps only groups whose collector is gone, never a live sibling probe's in-flight group. A zero exit with empty or unparseable output still counts as a failed call whose helpers are killed, while a well-formed non-success reply is a clean teardown that serves last-known-good without touching a runtime helper.

**Stop blast radius:** a card's ✕ signals only that agent's verified process tree through pidfds. The terminal window is closed only on **positive exclusivity**, never because no other *agent* was found: the recorded terminal must still be the live client (pid plus start time) and own exactly one window; the session must be that terminal's direct payload; and the window's whole live process inventory must be exactly the session's verified tree, compared by pid and start time. A shell, editor, background job or another agent anywhere in the window — including another tab or split — is a foreign process that leaves the window open and is named in the reply. An unreadable inventory, an unattributable multi-window terminal, a non-direct session or any other unproven provenance is "unknown" and also leaves the window open. The legacy address-only form records no terminal identity, so it signals but never closes a window. When signalling is refused or skipped — pidfd unavailable, identity mismatch, process gone — the reply says `status: "skipped"` or `"gone"` and nothing is closed; a successful stop reports `signalled: true`, `window_closed`, and `window_close_skipped` with the reason (not exclusive, unknown provenance, or another process present) when the window was deliberately kept.

Verify with the hermetic suites (no network, no `hyprctl`, no real `~/.grok`, `~/.hermes` or `~/.t3`; the peer suite serving only a loopback `http.server`):

```bash
python3 -m unittest discover -s tests   # whole suite, run from the repo root
```

The per-file commands remain useful for narrowing a failure:

```bash
python3 tests/test_grok_sessions.py       # Grok collector fixtures
python3 tests/test_kill_target.py         # target verification, all patched
python3 tests/test_stop_blast_radius.py   # Stop blast radius: shared windows, skipped signals
python3 tests/test_peer_sources.py        # peer parser, confined reader, transport guards
python3 tests/test_claude_hook_argv.py
python3 tests/test_discovery_regression.py
python3 tests/test_hermes_activity.py
python3 tests/test_remote_sources.py
python3 tests/test_orca_cli_bounds.py      # Orca CLI bounds, tick budget, group kill, orphan reap, PDEATHSIG
python3 tests/test_audit_hardening.py      # peer header deadline, Claude hook status confined reads
python3 tests/test_t3_agents.py            # T3 Code thread states, redaction, confinement, dedup, focus/kill
python3 tests/test_orca_sessions.py        # Orca domain DB reader, state mapping, dedup, ancestor guard, refusals
python3 tests/test_pi_standalone.py        # Pi vs OMP label agreement, Pi session root, no OMP default
node tests/model_client_test.js            # Model.js client labels/icons (pi != omp)
```

Tests that need a host capability the sandbox cannot provide — a writable user-owned `$HOME` for the T3/Claude trust-walk fixtures, or a runtime directory whose ancestors are owned by root/this uid for the Orca journal — skip loudly with that reason instead of failing; the rest of the suite still runs.

## Removal

```bash
omarchy plugin remove meviusisback.agent-orchestr
```

Or remove the symlink from `~/.config/omarchy/plugins/meviusisback.agent-orchestr` and drop `"meviusisback.agent-orchestr"` from `~/.config/omarchy/shell.json`.

## License

MIT — see [LICENSE](LICENSE).
