# OpenCode Session Status Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A busy OpenCode session is shown as busy in the bar, only once, even when `showIdleInBar` is false.

**Architecture:** Add a read-only reader for OpenCode's own session DB (`~/.local/share/opencode/opencode.db`, table `session_v2`), use it to enrich the standalone process card after the existing session-ref contract, and exclude headless `opencode serve --service` children from the card list. The existing `/proc` R/D heuristic stays as the fallback for agents without session data.

**Tech Stack:** Python 3 standard library (`sqlite3`, `json`), `unittest`, QML panel unchanged.

**Spec:** Orca dispatch for meviusisback/agent-orchestr issue #44 (triage evidence in `orca bot item show 153`); reviewed commit `522fa9df78e0495ffbdf372e913b834e151fedd6`.

## Global Constraints

- OpenCode DB path: `~/.local/share/opencode/opencode.db`; table `session_v2`.
- Open it read-only with `sqlite3.connect(f"file:{path}?mode=ro", uri=True)` so the live WAL is visible; never write to that DB or its WAL.
- Columns available (verified on this host, OpenCode v2.5.1): `id`, `parent_id`, `directory`, `title`, `model`, `permission`, `time_busy`, `time_idle`, `idle_outcome`, `time_suspended`, `time_updated`.
- Match a process to a session by working directory plus recency; ignore rows with a non-null `parent_id` (child sessions).
- Derive card status from `time_busy`, `time_idle`, `permission`, `idle_outcome` (and `time_suspended` where it matters); the exact mapping is documented beside the code and covered by tests for busy and idle.
- A `serve --service` opencode child must never produce a card.
- Bump the patch version in `manifest.json`; report the old and new values.
- No new dependency; Python standard library only.

## Review Focus

- Missing or unreadable DB must not crash the collector: any `OSError`/`sqlite3.Error` in the reader yields no sessions, and the card falls back to the process heuristic.
- A busy session with `showIdleInBar` false must appear: the card must be `working`, so the bar badge condition `summary.working > 0` holds with the unchanged default.
- A stale or foreign-directory session must not be attached: rows older than the process start (minus 5 s slack) or in another directory are not candidates.
- A `parent_id` row must never win the match: child sessions are filtered in SQL and again in the status/extractor path.
- `serve --service` must be excluded: classification and the standalone skip chain both refuse it, so one TUI yields exactly one card.

---

### Task 1: Read-only OpenCode session reader

**Files:**
- Modify: `agent_ctl.py` (new constants and reader functions near `_agent_sessions_dir`, around line 3026)
- Test: `tests/test_opencode_sessions.py` (new file)

**Interfaces:**
- Produces:
  - `OPENCODE_DB_PATH: str` — `os.path.expanduser("~/.local/share/opencode/opencode.db")`.
  - `OPENCODE_MATCH_SLACK_MS = 5000`, `OPENCODE_COMPLETED_WINDOW_MS = 30 * 60 * 1000`.
  - `opencode_session_ref(session_id: str) -> str` — `f"opencode://{session_id}"`.
  - `read_opencode_session_rows(directory: str, db_path: Optional[str] = None, min_updated_ms: Optional[int] = None, limit: int = 8) -> List[Dict[str, Any]]` — newest first, `parent_id IS NULL` only, `time_updated >= min_updated_ms` when given, empty list on any failure.
  - `read_opencode_session_for_cwd(directory: str, db_path: Optional[str] = None, min_updated_ms: Optional[int] = None, claimed_sessions: Optional[Set[str]] = None) -> Optional[Dict[str, Any]]` — first unclaimed row.
  - `extract_opencode_task_from_session(session_ref: str, db_path: Optional[str] = None, now: Optional[float] = None) -> Tuple[Optional[str], str, str, Optional[str], bool]` — same tuple shape as `extract_pi_task_from_session`.
  - `opencode_status_from_row(row: Dict[str, Any], now_ms: Optional[int] = None) -> Tuple[str, str, bool]`.

**Status mapping (must be mirrored in the code docstring):**
- `permission` parses to a JSON **object** (a single pending ask; the column is a rule **array** for a normal session) → `("waiting", "Waiting for permission", True)`.
- `time_suspended` is not null and >= `max(time_busy or 0, time_idle or 0)` → `("idle", "Session suspended", False)`.
- `time_busy` is not null and (`time_idle` is null or `time_busy > time_idle`) → `("working", "Thinking…", False)`.
- else, with `time_idle` as `t`: `idle_outcome == "failed"` and `now - t <= 30 min` → `("error", "Last turn failed", False)`; `idle_outcome == "succeeded"` and within 30 min → `("completed", "Task completed", False)`; `idle_outcome == "interrupted"` → `("idle", "Last turn interrupted", False)`; otherwise `("idle", "Ready for prompt", False)`.

- [ ] **Step 1: Write the failing tests**

```python
class TestOpenCodeSessionReader(unittest.TestCase):
    def test_reads_newest_session_skips_children_and_foreign_directories(self):
        db = _make_db(self.tmp, [
            _row("ses_busy", self.cwd, now_ms, time_busy=now_ms, time_idle=now_ms - 60000),
            _row("ses_old", self.cwd, now_ms - 120000, time_busy=now_ms - 180000, time_idle=now_ms - 120000),
            _row("ses_child", self.cwd, now_ms + 1000, parent_id="ses_busy", time_busy=now_ms + 1000),
            _row("ses_foreign", "/somewhere/else", now_ms + 2000, time_busy=now_ms + 2000),
        ])
        rows = ac.read_opencode_session_rows(self.cwd, db_path=db)
        self.assertEqual([r["id"] for r in rows], ["ses_busy", "ses_old"])

    def test_missing_or_unreadable_db_returns_no_rows(self):
        self.assertEqual(ac.read_opencode_session_rows(self.cwd, db_path="/nonexistent/x.db"), [])
        bad = os.path.join(self.tmp, "bad.db")
        open(bad, "wb").write(b"not sqlite")
        self.assertEqual(ac.read_opencode_session_rows(self.cwd, db_path=bad), [])

    def test_stale_session_is_not_returned(self):
        db = _make_db(self.tmp, [_row("ses_old", self.cwd, now_ms - 60000)])
        self.assertEqual(
            ac.read_opencode_session_rows(self.cwd, db_path=db, min_updated_ms=now_ms - 5000), [])
```

- [ ] **Step 2: Run and see them fail**

Run (guest): `python3 -m unittest tests.test_opencode_sessions -v`
Expected: `AttributeError: module 'agent_ctl_under_test' has no attribute 'read_opencode_session_rows'`.

- [ ] **Step 3: Implement the reader**

Use `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.5)`, `PRAGMA query_only = ON`, `PRAGMA trusted_schema = OFF`; select the eleven named columns with `WHERE directory = ? AND parent_id IS NULL` plus `time_updated >= ?` when given, `ORDER BY time_updated DESC LIMIT ?`; close in `finally`; return `[]` on `OSError`/`sqlite3.Error`/`ValueError`. Reject a non-regular or symlinked DB file before connecting (never write to it).

- [ ] **Step 4: Run and see them pass**

Run (guest): `python3 -m unittest tests.test_opencode_sessions -v`
Expected: 3 tests PASS.

- [ ] **Step 5: Commit**

```bash
git add agent_ctl.py tests/test_opencode_sessions.py
git commit -m "feat(opencode): read session state from the v2 DB, read-only"
```

---

### Task 2: Status enrichment in the standalone card

**Files:**
- Modify: `agent_ctl.py` — `find_session_for_process()` (3074-3142), the standalone card branch (`session_path` handling and the `else` at 7552-7568)
- Test: `tests/test_opencode_sessions.py`

**Interfaces:**
- Consumes: Task 1 reader and status mapping.
- Produces: `find_session_for_process("opencode", pid, cwd, claimed_sessions, argv)` returns `opencode://<id>` for the newest unclaimed row in `cwd` updated at/after `get_process_start_time(pid) * 1000 - 5000`, else `None`.
- Produces: standalone `elif agent_type == "opencode":` branch calls `extract_opencode_task_from_session`, adds the ref to `claimed_sessions`, and uses its title/model/status.
- Produces: the generic `else` branch no longer forces `status_override = "idle"`; an unenriched card keeps `status_override = None` so `effective_status` uses `info["state"] in ("R", "D")`.

- [ ] **Step 1: Write the failing tests**

```python
class TestOpenCodeStandaloneStatus(unittest.TestCase):
    def test_busy_session_makes_the_card_working(self): ...
        # DB row in CWD: time_busy=now, time_idle=now-60s; opencode TUI argv ["opencode"], state "S"
        # assert one opencode card, status "working", model from the row, title from the row

    def test_idle_session_makes_the_card_idle(self): ...
        # row: time_busy=now-120s, time_idle=now-60s, idle_outcome="succeeded" older than 30 min
        # assert status "idle", detail "Ready for prompt"

    def test_unenriched_process_uses_the_r_d_heuristic(self): ...
        # empty DB; opencode argv ["opencode"], state "R"
        # assert status "working"; with state "S" assert "idle"
```

- [ ] **Step 2: Run and see them fail**

Run (guest): `python3 -m unittest tests.test_opencode_sessions -v`
Expected: busy/idle assertions fail with `status == "idle"` / no opencode session ref; unenriched `R` fails because the override still forces idle.

- [ ] **Step 3: Implement the branch and the conditional override**

Add the opencode branch first in `find_session_for_process`; add the extractor branch in both standalone enrichment chains; replace `detail_text = "Ready for prompt"; status_override = "idle"` with `detail_text = "Ready for prompt"` only.

- [ ] **Step 4: Run and see them pass**

Run (guest): `python3 -m unittest tests.test_opencode_sessions -v`
Expected: all status tests PASS.

- [ ] **Step 5: Commit**

```bash
git add agent_ctl.py tests/test_opencode_sessions.py
git commit -m "fix(opencode): busy sessions show as working, idle ones as idle"
```

---

### Task 3: One card per OpenCode TUI

**Files:**
- Modify: `agent_ctl.py` — `is_opencode_service_process()` beside `is_claude_helper_process()` (1941); `is_valid_agent_process()` (2838); `classify_standalone_agent()` (7277); the standalone skip chain (7336)
- Test: `tests/test_opencode_sessions.py`

**Interfaces:**
- Produces: `is_opencode_service_process(cmd: str, argv: Optional[List[str]] = None) -> bool` — true only when `basename(argv[0]) == "opencode"`, `argv[1] == "serve"`, and `"--service"` is one of `argv[2:]`; exact tokens, no substring matching.
- Produces: `classify_standalone_agent(cmd: str, argv: Optional[List[str]] = None) -> Optional[str]` returns `None` for that shape; the two existing call sites pass `/proc` argv.

- [ ] **Step 1: Write the failing tests**

```python
class TestOpenCodeServiceChild(unittest.TestCase):
    def test_service_child_is_not_classified_or_killable(self):
        argv = ["/home/u/.opencode/bin/opencode", "serve", "--service"]
        self.assertIsNone(ac.classify_standalone_agent(" ".join(argv), argv))
        self.assertTrue(ac.is_opencode_service_process(" ".join(argv), argv))
        self.assertFalse(ac.classify_standalone_agent("opencode --prompt serve --service", ["opencode", "--prompt", "serve --service"]))

    def test_service_child_produces_no_card_and_tui_produces_one(self):
        # procs: 400 foot terminal, 500 TUI `opencode`, 501 child `opencode serve --service`
        # ancestors(500) = [400]; ancestors(501) = [500, 400]; same matched client
        # assert exactly one card (pid 500) and its status "working" from the busy row
```

- [ ] **Step 2: Run and see them fail**

Run (guest): `python3 -m unittest tests.test_opencode_sessions -v`
Expected: `AttributeError` for the missing filter; after wiring only classification, the card test fails with two cards.

- [ ] **Step 3: Implement filter and wire all four sites**

- [ ] **Step 4: Run and see them pass**

Run (guest): `python3 -m unittest tests.test_opencode_sessions -v`
Expected: 1 card, `pid == 500`, `status == "working"`.

- [ ] **Step 5: Commit**

```bash
git add agent_ctl.py tests/test_opencode_sessions.py
git commit -m "fix(opencode): drop the serve --service child, keep one TUI card"
```

---

### Task 4: Version bump and docs

**Files:**
- Modify: `manifest.json:5` (`"version": "1.1.20"` → `"1.1.21"`)
- Modify: `README.md` (OpenCode source paragraph: read-only `opencode.db`, live WAL, busy/idle mapping, service child skipped)
- No changelog file exists in this repo; README is the only user-facing change log surface.

- [ ] **Step 1: Bump patch version and document the source**
- [ ] **Step 2: Verify the manifest still parses and the default is unchanged**

Run (guest): `python3 -c "import json;m=json.load(open('manifest.json'));print(m['version'], m['barWidget']['defaults']['showIdleInBar'])"`
Expected: `1.1.21 False`

- [ ] **Step 3: Commit**

```bash
git add manifest.json README.md
git commit -m "chore: 1.1.21 — OpenCode session status"
```

---

### Task 5: Full suite in the guest, draft PR

- [ ] **Step 1: Run the whole suite in the guest**

Run (guest): `python3 -m unittest discover -s tests`
Expected: OK (all tests, no failures).

- [ ] **Step 2: Mutation checks** — remove one assertion at a time and show the named test failing with the quoted numbers: busy->idle (busy test), missing DB try/except (reader test), parent filter (reader test), stale cutoff (reader test), service filter (card test).

- [ ] **Step 3: Push the branch and open a draft PR with the exact body from the dispatch; never ready, never merged.**

- [ ] **Step 4: Stop; report to Engineering.**
