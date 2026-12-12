#!/usr/bin/env python3
"""
agent_ctl.py - Backend collector and orchestrator controller for Omarchy Agent Orchestrator.
Discovers and manages AI agents across:
1. Herdr workspaces & panes (Herdr daemon socket + process tree correlation)
2. Standard terminal windows (Foot, Alacritty, Kitty, Ghostty)
3. Hermes Desktop GUI instances (Electron app)
4. Grok Build TUI sessions ($GROK_HOME/active_sessions.json + events.jsonl)
5. Remote Hermes peers (gateways registered with `hermes peer add`, read-only)
6. T3 Code live threads (~/.t3/userdata/statev2.sqlite, read-only)
"""

import ctypes
from datetime import datetime, timezone
import glob
import http.client
import ipaddress
import json
import math
import os
import pwd
import re
import signal
import selectors
import shlex
import shutil
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor

import socket
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import quote, unquote, urljoin, urlsplit

HERDR_SOCK_PATH = os.path.expanduser(os.environ.get("HERDR_SOCKET_PATH", "~/.config/herdr/herdr.sock"))
OMP_SESSIONS_DIR = os.path.expanduser("~/.omp/agent/sessions")
# Pi is a separate tool and writes its own JSONL session root. Same directory
# encoding as OMP (`--home-alberto-Work--` for `/home/alberto/Work`), but a pi
# session must never be read through the OMP path or vice versa.
PI_SESSIONS_DIR = os.path.expanduser("~/.pi/agent/sessions")
HERMES_STATE_DB = os.path.expanduser("~/.hermes/state.db")
HERMES_CONNECTIONS_PATH = os.path.expanduser("~/.config/Hermes/connections.json")
HERDR_MACHINE_TIMEOUT = 0.75
HERDR_REMOTE_TIMEOUT = 2.5
HERDR_REMOTE_MAX_BYTES = 262144

# --- Confirmed-file reads (task 2) ---------------------------------------------
# Two profiles, one implementation. `strict` is for the credential file and only
# the credential file; `bounded` is for non-secret config. Applying the strict
# recipe to a 0644 config would silently empty the roster, and applying the lax
# one to a .env would be a marketplace credential-path block.
HERMES_READ_MAX_BYTES = {
    "env": 65536,             # strict: ~/.hermes/.env
    "config": 262144,         # bounded: ~/.hermes/config.yaml
    "registry": 262144,       # bounded: ~/.config/Hermes/connections.json
    "claude-status": 8192,    # strict: the Claude hook's per-PID status file
}
HERMES_CONFINE_MODE = 0o022
HERMES_CREDENTIAL_MODE = 0o077
# Roots are named, never derived from an arbitrary env value: ~/.hermes,
# ~/.config/Hermes, and $HERMES_HOME only when it resolves strictly inside a
# validated $HOME (an env-derived root may only widen from inside).
HERMES_HOME_ENV = "HERMES_HOME"
T3_HOME_ENV = "T3CODE_HOME"
T3_RECENT_COMPLETED_SEC = 1800
T3_MAX_CARDS = 32
# The DB grows with T3's own transcript history (a live install runs ~300 MB),
# so the FILE is not capped; a single row is. Real turn-item payloads on a live
# install peak around 550 KiB (message text the panel never shows in full), so
# 4 MiB leaves ~7x headroom while keeping one hostile row from allocating
# hundreds of megabytes inside a UI tick.
T3_MAX_ROW_BYTES = 4 * 1024 * 1024
# A per-row cap alone does not bound the tick: 128 active rows x 4 MiB is 512
# MiB of Python before the panel ever sees it. Budget the whole read instead, so
# a hostile DB costs a bounded slice of RAM no matter how many rows it holds.
# Per-category, not one shared pool: a single counter let a busy category eat the
# whole allowance and drop another's remainder, which could hide the one card
# awaiting input. These caps sum to a bounded total with no cross-starvation.
T3_MAX_ITEMS_BYTES = 16 * 1024 * 1024      # turn items (feed the detail line)
T3_MAX_REQS_BYTES = 2 * 1024 * 1024        # pending runtime requests
T3_MAX_SESSIONS_BYTES = 2 * 1024 * 1024    # provider sessions
# Display columns (title, project title, workspace root) are clipped to 400
# chars before they reach QML, so cap them at a human size at the SQL layer too
# rather than dragging a 4 MiB title through Python for every thread.
T3_MAX_TEXT_CHARS = 2048
# The panel discards the whole snapshot on an 18 s stall, and a hostile DB can
# make a single SELECT arbitrarily expensive (a recursive view shadowing a
# projection table burns CPU without touching our byte caps). SQLite calls the
# progress handler every N VM steps; returning non-zero ABORTS the statement.
# Budget the collector's own work, not the friend's, so a slow disk or a busy
# WAL still gets its full allowance but a runaway query dies inside the tick.
# VM steps between deadline checks. SQLite rounds this internally, so the
# effective granularity is coarser than the number suggests; 1000 keeps the
# check near-instant on a multi-second query (~34k callbacks per 2M-row
# recursion) while adding nothing measurable to an honest 3 ms read.
T3_QUERY_STEP_BUDGET = 1000    # VM instructions between deadline checks
T3_QUERY_SECONDS = 4.0         # wall clock allowed for the whole read

# --- Orca session state DB (~/.config/orca/agent-session-domain.db) ----------
# The domain DB is the live store; agent-session-journal.db is a stale legacy
# copy of the same records and is deliberately never opened (it would double
# count old sessions). The writer keeps a large WAL, so the reader must NOT use
# immutable=1: that ignores the WAL and shows yesterday's state.
ORCA_STATE_DB_NAME = "agent-session-domain.db"
ORCA_RECENT_ACTIVE_SEC = 1800     # live lease OR updatedAt within this window
ORCA_RECENT_COMPLETED_SEC = 1800  # settled+success stays completed this long
ORCA_MAX_CANDIDATES = 64          # records considered per read (ordered)
ORCA_MAX_CARDS = 32               # cards emitted per read, like T3
ORCA_MAX_RECORD_BYTES = 4 * 1024 * 1024  # whole record_json bound BEFORE json_extract
ORCA_MAX_COUNT_ROWS = 512         # rows a diagnostic COUNT may scan per tick
ORCA_MAX_PROMPT_BYTES = 256 * 1024     # one prompt payload cap before JSON parse
ORCA_QUERY_STEP_BUDGET = 1000     # VM instructions between deadline checks
ORCA_QUERY_SECONDS = 4.0          # wall clock allowed for the whole read


class ConfinedFileError(Exception):
    """A file was refused by the confined reader.

    Callers degrade softly: one stderr line, exit 0, valid JSON on stdout. The
    widget parses stdout, so a warning there would read as a parse error.
    """


class _SwappedFile(Exception):
    """The file was replaced between validation and open; one retry is allowed."""


def _trusted_dir(path: str, ancestor_uids: Sequence[int], trust_mode: int = HERMES_CONFINE_MODE) -> bool:
    """True when `path` is ours-or-root owned and not group/other writable.

    A sticky directory is the same safe-parent exception the CLI and journal
    trust walks already use: /tmp is world-writable, but another user cannot
    rename or replace an entry this uid owns there. That is what lets a
    TMPDIR-backed `$HOME` be validated without weakening a non-sticky parent.
    """
    try:
        info = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if info.st_uid not in ancestor_uids:
        return False
    if not (stat.S_IMODE(info.st_mode) & trust_mode):
        return True
    return bool(info.st_mode & stat.S_ISVTX)


def _chain_trusted(path: str, ancestor_uids: Sequence[int], trust_root: str) -> bool:
    """Walk every ancestor of `path` up to the trust anchor; all must be trusted."""
    current = os.path.dirname(path)
    while True:
        if not _trusted_dir(current, ancestor_uids):
            return False
        if current == trust_root or current == "/":
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return True
        current = parent


def validated_home(uid: Optional[int] = None, ancestor_uids: Optional[Sequence[int]] = None) -> Optional[str]:
    """Resolve $HOME as a TRUSTED input, never via expanduser().

    expanduser("~") returns "/" for an empty HOME, which makes an "inside the
    home" test true for every absolute path; a relative HOME resolves against
    the cwd. Both are treated as no home at all. `/` itself is no home.

    `ancestor_uids` is the injectable trust anchor for the directory walk. The
    default is (us, root). A bwrap dev session maps only our own uid, so root
    reads as 65534 and the default correctly refuses; the suite injects the uid
    that sandbox actually shows rather than the guard being weakened.
    """
    own = os.getuid() if uid is None else uid
    trusted_uids: Sequence[int] = (own, 0) if ancestor_uids is None else tuple(ancestor_uids)
    raw = os.environ.get("HOME") or ""
    if not raw or not os.path.isabs(raw):
        try:
            raw = pwd.getpwuid(own).pw_dir or ""
        except Exception:
            return None
    if not raw or not os.path.isabs(raw):
        return None
    real = os.path.realpath(raw)
    if real == "/":
        return None
    if not _chain_trusted(real, trusted_uids, "/"):
        return None
    return real


def hermes_confine_roots(
    uid: Optional[int] = None,
    home: Optional[str] = None,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> List[str]:
    """The roots a Hermes file may live in. An env-derived root only widens from inside."""
    own = os.getuid() if uid is None else uid
    base = validated_home(own, ancestor_uids) if home is None else home
    if not base:
        return []
    roots = [os.path.join(base, ".hermes"), os.path.join(base, ".config", "Hermes")]
    declared = os.environ.get(HERMES_HOME_ENV) or ""
    if declared and os.path.isabs(declared):
        real = os.path.realpath(declared)
        # STRICTLY inside the validated home: with HOME=/ the inside-home test is
        # true for everything, which is why validated_home() refuses "/".
        if real != base and real.startswith(base.rstrip(os.sep) + os.sep):
            roots.append(real)
    deduped: List[str] = []
    for root in roots:
        if root and root not in deduped:
            deduped.append(root)
    return deduped


def _within(real: str, root: str) -> bool:
    root = os.path.realpath(root).rstrip(os.sep)
    return real == root or real.startswith(root + os.sep)


def confined_path(
    path: str,
    roots: Sequence[str],
    *,
    trust_root: str = "/",
    ancestor_uids: Sequence[int] = (0,),
    uid: Optional[int] = None,
    home: Optional[str] = None,
) -> str:
    """Validate a path into a trusted root and return its realpath.

    The checks, in order: non-empty, no NUL byte, absolute (after expanding `~`
    against a validated home ourselves), no `..` component, NOT a symlink at the
    normalised path, realpath strictly inside a named root, and every ancestor of
    that realpath trusted. `normpath` runs BEFORE `islink` because islink("link/")
    is False for a symlink to a regular file, so a trailing slash walks past it.
    """
    own = os.getuid() if uid is None else uid
    raw = str(path or "")
    if not raw:
        raise ConfinedFileError("empty path")
    if "\x00" in raw:
        raise ConfinedFileError("NUL byte in path")
    if raw == "~" or raw.startswith("~/"):
        # Forward BOTH the injected home and the trust anchor: expanding `~`
        # against the real $HOME while the roots point at a fixture would refuse
        # every tilde path (and, on a read-only $HOME, would be unfixable).
        base = validated_home(own, ancestor_uids) if home is None else home
        if not base:
            raise ConfinedFileError("no validated home")
        raw = base if raw == "~" else os.path.join(base, raw[2:])
    if not os.path.isabs(raw):
        raise ConfinedFileError("path must be absolute")
    if ".." in raw.split(os.sep):
        raise ConfinedFileError("parent traversal in path")
    candidate = os.path.normpath(raw)
    if os.path.islink(candidate):
        raise ConfinedFileError("symlink at the exact path")
    real = os.path.realpath(candidate)
    allowed = [r for r in roots if r]
    if not any(_within(real, root) for root in allowed):
        raise ConfinedFileError("outside every trusted root")
    if not _chain_trusted(real, ancestor_uids, trust_root):
        raise ConfinedFileError("unsafe directory chain")
    return real


def read_confined_text(
    kind: str,
    path: str,
    *,
    roots: Optional[Sequence[str]] = None,
    trust_root: str = "/",
    ancestor_uids: Sequence[int] = (os.geteuid(), 0),
    uid: Optional[int] = None,
    home: Optional[str] = None,
) -> Optional[str]:
    """Read one confined file's text, or None after refusing softly.

    `kind` selects the profile: "env" is the strict credential recipe, every
    other kind is the bounded non-secret one. The handle is trusted, not the
    path: os.open with O_NOFOLLOW|O_NONBLOCK, then fstat, then samestat against
    the validated path, then /proc/self/fd containment. O_NONBLOCK is load-bearing
    — a planted FIFO passes every path check and would wedge the open forever.
    An unresolvable fd reference FAILS CLOSED rather than skipping the only half
    that sees a swapped directory or mount point.

    `ancestor_uids` is the injectable trust anchor for the ancestor walk; the
    default is (us, root). A mapped-uid sandbox injects the uid `/` shows there
    instead of the guard being weakened.
    """
    own = os.getuid() if uid is None else uid
    trusted_uids: Sequence[int] = (own, 0) if ancestor_uids is None else tuple(ancestor_uids)
    strict = kind in ("env", "claude-status")
    max_bytes = HERMES_READ_MAX_BYTES.get(kind, HERMES_READ_MAX_BYTES["config"])
    effective_roots = list(roots) if roots is not None else hermes_confine_roots(own, home, trusted_uids)

    failure: Optional[BaseException] = None
    for _attempt in range(2):  # one bounded retry: an atomic os.replace can land mid-read
        try:
            real = confined_path(
                path, effective_roots, trust_root=trust_root,
                ancestor_uids=trusted_uids, uid=own, home=home,
            )
            fd = os.open(real, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None  # absent is normal (no .env means no peers), and silent
        except (ConfinedFileError, OSError) as exc:
            failure = exc
            break  # a refusal is deterministic; a retry would change nothing

        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ConfinedFileError("not a regular file")
            if info.st_uid != own:
                raise ConfinedFileError("not owned by this user")
            if info.st_size > max_bytes:
                raise ConfinedFileError("larger than the read ceiling")
            if strict:
                if info.st_nlink != 1:
                    raise ConfinedFileError("hard-linked credential file")
                if stat.S_IMODE(info.st_mode) & HERMES_CREDENTIAL_MODE:
                    raise ConfinedFileError("credential file readable beyond its owner")
            if not os.path.samestat(info, os.stat(real)):
                raise _SwappedFile()
            descriptor = os.path.realpath(f"/proc/self/fd/{fd}")
            if not any(_within(descriptor, root) for root in effective_roots if root):
                raise ConfinedFileError("descriptor is not contained in a trusted root")
            chunks: List[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            body = b"".join(chunks)
            if len(body) > max_bytes:
                raise ConfinedFileError("larger than the read ceiling")
            return body.decode("utf-8", errors="replace")
        except _SwappedFile:
            failure = ConfinedFileError("file changed during the read")
            continue
        except (ConfinedFileError, OSError) as exc:
            failure = exc
            break
        finally:
            os.close(fd)

    if failure is not None:
        print(
            f"agent_ctl: refused {kind} file: {type(failure).__name__}: {failure}",
            file=sys.stderr,
        )
    return None


def parse_herdr_machine_list(value: Any) -> List[Dict[str, str]]:
    """Keep enabled saved Herdr machines, without auth or private config fields."""
    if not isinstance(value, list):
        return []
    machines: List[Dict[str, str]] = []
    for row in value[:64]:
        if not isinstance(row, dict) or row.get("enabled") is False:
            continue
        machine_id = str(row.get("id") or "").strip()
        target = str(row.get("target") or "").strip()
        if not machine_id or not target:
            continue
        machines.append({
            "id": machine_id,
            "label": str(row.get("label") or target).strip()[:120],
            "target": target,
            "session": str(row.get("session") or "default").strip() or "default",
        })
    return machines


def herdr_machine_list() -> List[Dict[str, str]]:
    """Read saved machines through Herdr's existing local CLI."""
    try:
        proc = subprocess.run(
            ["herdr", "machine", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=HERDR_MACHINE_TIMEOUT,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return parse_herdr_machine_list(json.loads(proc.stdout))
    except Exception:
        return []


def remote_herdr_command(machine: Dict[str, str], operation: str = "api snapshot") -> List[str]:
    """Build safe SSH argv for supported read-only Herdr operations."""
    target = str(machine.get("target") or "").strip()
    session = str(machine.get("session") or "default").strip()
    if not session or not re.fullmatch(r"[A-Za-z0-9_.-]+", session):
        raise ValueError("invalid saved Herdr session")
    ssh_target: List[str]
    if target.startswith("ssh://"):
        parsed = urlsplit(target)
        if parsed.scheme != "ssh" or not parsed.hostname or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("invalid saved Herdr SSH URI")
        ssh_target = []
        if parsed.username:
            ssh_target.append(f"{parsed.username}@{parsed.hostname}")
        else:
            ssh_target.append(parsed.hostname)
        if parsed.port:
            ssh_target = ["-p", str(parsed.port)] + ssh_target
    elif target and re.fullmatch(r"[A-Za-z0-9_.:@%+,-]+", target):
        ssh_target = [target]
    else:
        raise ValueError("invalid saved Herdr SSH target")
    if operation not in {"api snapshot"} and not re.fullmatch(r"agent read [A-Za-z0-9_.:-]+ --source detection", operation):
        raise ValueError("invalid saved Herdr operation")
    remote = f'exec "$(command -v herdr || for p in "$HOME/.local/bin/herdr" "$HOME/bin/herdr" /usr/local/bin/herdr /usr/bin/herdr; do [ -x "$p" ] && printf %s "$p" && break; done)" --session {session} {operation}'
    ssh_options = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=2"]
    if ssh_target[:1] == ["-p"]:
        ssh_options += ssh_target[:2]
        ssh_target = ssh_target[2:]
    return ["ssh", *ssh_options, "--", *ssh_target, remote]


def remote_herdr_target_id(machine_id: str, session: str, pane_id: str) -> str:
    """Build a collision-proof remote pane ID for UI routing."""
    return f"herdr-remote:{machine_id}:{session}|{pane_id}"


def run_bounded_remote_command(command: List[str]) -> Optional[str]:
    """Run read-only SSH command with timeout and pre-decode output ceiling."""
    proc = None
    selector = selectors.DefaultSelector()
    try:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None
        os.set_blocking(proc.stdout.fileno(), False)
        selector.register(proc.stdout, selectors.EVENT_READ)
        chunks: List[bytes] = []
        total = 0
        deadline = time.monotonic() + HERDR_REMOTE_TIMEOUT
        while time.monotonic() < deadline:
            events = selector.select(max(0.0, deadline - time.monotonic()))
            if not events:
                break
            try:
                chunk = os.read(proc.stdout.fileno(), min(32768, HERDR_REMOTE_MAX_BYTES + 1 - total))
            except BlockingIOError:
                continue
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > HERDR_REMOTE_MAX_BYTES:
                return None
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.returncode != 0 or not chunks:
            return None
        return b"".join(chunks).decode("utf-8", errors="replace")
    except Exception:
        return None
    finally:
        selector.close()
        if proc is not None and proc.poll() is None:
            proc.kill()


def query_remote_herdr_snapshot(machine: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """Query one saved machine through Herdr's read-only API command."""
    try:
        stdout = run_bounded_remote_command(remote_herdr_command(machine))
        if stdout is None:
            return None
        response = json.loads(stdout)
        return response if isinstance(response, dict) else None
    except Exception:
        return None


def query_herdr_pane_detection(pane_id: str, sock_path: str) -> Optional[str]:
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", str(pane_id or "")):
        return None
    response = query_herdr_socket(
        "pane.read",
        {"pane_id": pane_id, "source": "detection", "format": "text"},
        sock_path=sock_path,
    )
    read = (response or {}).get("result", {}).get("read", {})
    return read.get("text") if isinstance(read, dict) else None


def query_remote_herdr_agent_read(machine: Dict[str, str], pane_id: str) -> Optional[str]:
    """Read remote agent detection text without touching remote files."""
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", str(pane_id or "")):
        return None
    try:
        command = remote_herdr_command(machine)
        command[-1] = command[-1].replace(" api snapshot", f" agent read {pane_id} --source detection")
        return run_bounded_remote_command(command)
    except Exception:
        return None


def hermes_screen_status(text: Optional[str]) -> Optional[str]:
    """Infer Hermes activity from screen text; stale agent labels are insufficient."""
    value = str(text or "").lower()
    if not value:
        return None
    if any(marker in value for marker in ("enter to confirm", "enter confirm", "hermes needs your", "dangerous command")):
        return "waiting"
    if any(marker in value for marker in ("⏳", "ctrl+c cancel", "ctrl+c to interrupt", "thinking…", "running tool")):
        return "working"
    if "✓" in value or "ready for prompt" in value:
        return "idle"
    return None


# --- Remote Hermes peers (issue #21) -------------------------------------------
# A peer is another Hermes gateway the user registered with
# `hermes peer add <name> --url http://host:8377 --key <API_SERVER_KEY>`. Hermes
# owns that credential; the plugin only reads the one key it needs through the
# strict confined reader and never touches a Desktop OAuth token. The peer
# answers /api/sessions + /api/sessions/<id>/messages on its api_server platform.
PEER_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
PEER_SESSION_ID_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
PEER_URL_MAX = 300
PEER_MAX_PEERS_PARSED = 8      # entries kept from the config block
PEER_MAX_PEERS_PROBED = 4      # peers actually queried per tick, in config order
PEER_MAX_PEER_CARDS = 6        # cards per peer in the payload
PEER_MAX_MESSAGE_READS = 3     # per-peer message reads (the HTTP budget)
PEER_MAX_BYTES = 262144        # pre-decode ceiling on one response
PEER_REQ_BUDGET = 1.0          # per-request socket timeout
PEER_PEER_BUDGET = 3.0         # TOTAL per-peer budget for one tick
PEER_ACTIVE_WINDOW = 300.0     # "active" = ended_at is None and last_active within this
PEER_STALE_WINDOW = 14400.0    # 4 h: older than this without a lease is history, not a session
PEER_SESSIONS_QUERY = 20       # limit= on GET /api/sessions
PEER_BOT_CHAT_TITLE = "Bot Chat"
# Explicit trust anchor, NOT create_default_context(): that honours SSL_CERT_FILE /
# SSL_CERT_DIR / SSLKEYLOGFILE from the session env, which would make the trust
# store a property of the environment instead of the code. For the same reason
# there is NO env-honouring fallback below — a missing bundle means no peer TLS.
PEER_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
PEER_HOST_RE = re.compile(r"\A[a-z0-9]([a-z0-9.-]*[a-z0-9])?\Z")


def _peer_tls_context() -> Optional["ssl.SSLContext"]:
    """TLS context pinned to the system bundle, or None — never a loose default.

    Returning None makes peer_http_get refuse that peer, which is the correct
    outcome on a host without the bundle. The tempting fallback
    (`create_default_context()`, no cafile) was a real finding: it honours
    SSL_CERT_FILE / SSL_CERT_DIR from the session env, so a host missing the
    bundle would have had the peer's trust store decided by the environment.
    Verified: with a generated CA in SSL_CERT_FILE the loose context loaded that
    CA and nothing else, while the pinned one loaded 121 system CAs.
    """
    try:
        context = ssl.create_default_context(cafile=PEER_CA_BUNDLE)
    except Exception:
        return None
    try:
        context.keylog_filename = None
    except Exception:
        pass
    return context


def parse_bot_peers(text: Optional[str]) -> List[Dict[str, str]]:
    """Read the `bot_peers:` block of config.yaml, keeping only well-shaped rows.

    Deliberately NOT a YAML parser and NOT `hermes config get`: a vendor's
    documented layout is not byte-level truth, so anything unexpected is
    ignored rather than guessed (degrade to "no card"), and spawning a
    PATH-resolved Python inside an auto-running widget is the attack surface a
    marketplace reviewer counts. Only `^  <name>:$` + `^    url: <value>$` is
    accepted; `note:`, comments, quoted scalars and deeper nesting are skipped.
    """
    if not text:
        return []
    peers: List[Dict[str, str]] = []
    inside = False
    block_indent = 0
    current: Optional[int] = None  # index of the peer that may accept a url: line
    for raw_line in text.split("\n"):
        line = raw_line.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if not inside:
            # The top-level `bot_peers:` key only. A nested `bot_peers:` under
            # another section is not ours.
            if stripped == "bot_peers:" and indent == 0:
                inside = True
            continue
        if indent <= 0:
            break  # next top-level key: the block ended
        if indent == 2 and stripped.endswith(":"):
            # `current` is the index of the peer whose url we may accept. A name
            # that fails the charset check, or arrives past the cap, sets it to
            # None so its own url: line is DISCARDED instead of being written
            # into the previously accepted peer (which would send that peer's key
            # to the rejected entry's host).
            block_indent = 2
            name = stripped[:-1].strip()
            if PEER_NAME_RE.match(name) and len(peers) < PEER_MAX_PEERS_PARSED:
                peers.append({"name": name, "url": ""})
                current = len(peers) - 1
            else:
                current = None
            continue
        # The url: must be a DIRECT child of the accepted name (indent == name
        # indent + 2). `indent > block_indent` was too loose: a nested url:, or
        # one under any later sibling, overwrote the accepted peer — which is how
        # a peer's key reaches a host the user never typed (found by the round-2
        # security reviewer: spark's url became http://evil.lan:8377).
        if current is not None and indent == block_indent + 2 and stripped.startswith("url:"):
            value = stripped[len("url:"):].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]  # a quoted scalar is still a plain scalar here
            if not peers[current]["url"]:  # first url wins; never overwrite
                peers[current]["url"] = value
            current = None
    return [p for p in peers if p["name"] and p["url"]][:PEER_MAX_PEERS_PARSED]


def scrub_peer_text(value: Any, secrets: Optional[Sequence[str]] = None, limit: int = 400) -> str:
    """The ONE sanitiser for every peer-supplied string that reaches the bar.

    A peer is an untrusted remote: `redact_secrets` only catches key-SHAPED text,
    but a peer API key is an opaque string, so a peer (or anything on-path) that
    echoes the key it just received into a title or tool name would otherwise get
    it rendered in an always-on bar. Hence: ANSI out, control bytes out, known
    secret patterns out, each loaded key out, then a hard length cap.

    `clean_model_name` and `_clip_text` are NOT on this path — the first strips
    nothing but a provider prefix, the second flattens whitespace and keeps
    NUL/ESC. Callers that skip this function are the bug this exists to prevent.
    """
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    text = clean_ansi(text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", " ", text)
    text = redact_secrets(text)
    for secret in secrets or ():
        # Longest first, and only substantial values: a 1-char "key" would
        # otherwise shred every string it appears in.
        if isinstance(secret, str) and len(secret) >= 8:
            text = text.replace(secret, "[REDACTED]")
    return " ".join(text.split())[:limit]


def peer_base_url(value: str) -> Optional[str]:
    """Normalise a peer URL, refusing userinfo, a query, a fragment or a path.

    `hermes peer add --url http://user:pass@host:8377` would otherwise send Basic
    auth beside the Bearer header and leak that password into the payload, a
    stderr line and a URLError message. A non-root path prefix is refused too:
    every request target is built with urljoin on this base, so an embedded path
    would silently change what is asked for.
    """
    raw = str(value or "").strip()
    if not raw or len(raw) > PEER_URL_MAX:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/"):
        return None
    try:
        port = parts.port  # raises ValueError on a non-numeric port
    except ValueError:
        return None
    host = parts.hostname.lower().rstrip(".")
    if not host or not PEER_HOST_RE.match(host):
        return None
    authority = f"[{host}]" if ":" in host else host
    if port:
        authority = f"{authority}:{port}"
    return f"{scheme}://{authority}"


def peer_host_is_loopback(base_url: str) -> bool:
    """True for every spelling of this machine, so local cards are not duplicated.

    `urlsplit().hostname` already strips IPv6 brackets, and Python's ipaddress
    REJECTS the alternate literal forms (`127.1`, `0x7f000001`,
    `::ffff:127.0.0.1` mapped) that a resolver still routes to loopback — so each
    of those is handled explicitly instead of being assumed.
    """
    try:
        raw = (urlsplit(base_url or "").netloc or "").lower()
    except ValueError:
        return False
    if "@" in raw:  # userinfo is refused upstream; never let it steer this check
        return False
    if raw.startswith("["):
        host, _, port = raw.partition("]")
        host = host[1:]
        port = port.lstrip(":")
    else:
        host, _, port = raw.partition(":")
    host = host.rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True

    def _loopback(literal: str) -> Optional[bool]:
        try:
            return ipaddress.ip_address(literal).is_loopback
        except ValueError:
            return None

    verdict = _loopback(host)
    if verdict is not None:
        return verdict
    # Alternate literal spellings a resolver still routes to loopback but
    # ipaddress rejects: `127.1`, `127.0.53`, `0x7f000001`, `2130706433`.
    # socket.inet_aton IS the C library's parser for these, so delegate rather
    # than re-deriving its padding and radix rules (getting them wrong would
    # either miss a real loopback or skip a real remote host).
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return False
    return ipaddress.ip_address(packed).is_loopback


def peer_session_status(
    message: Optional[Dict[str, Any]],
    active: bool,
) -> Tuple[str, str, bool]:
    """(status, detail, has_question) for one peer session.

    Mirrors the local extract_hermes_session_info() semantics on the data the
    peer's api_server actually exposes. api_server has no turn-lease table, so
    `active` is the dashboard's 300 s heuristic and a turn that stalls with no
    new message reads as working — stated in the README rather than hidden.
    """
    detail = ""
    status = "idle"
    has_question = False
    if not isinstance(message, dict):
        # Not polled (over the read budget or past the deadline). The local
        # scanner has the same "unknown" status, and claiming "working" for a
        # session we never read would be a guess shown as fact.
        return "unknown", "Not polled (message budget)", False

    role = message.get("role")
    content = message.get("content") if isinstance(message.get("content"), str) else ""
    tool_name = message.get("tool_name") if isinstance(message.get("tool_name"), str) else ""
    tool_calls = message.get("tool_calls")

    if role == "assistant" and tool_calls:
        status = "working"
        detail = "Running tool"
    elif role == "tool":
        detail = f"Tool result: {tool_name or 'completed'}" if tool_name else "Tool result"
        status = "working" if active else "completed"
    elif role == "assistant" and content:
        first_line = extract_first_line(content, max_len=140)
        has_question = "?" in (first_line[-40:] if first_line else "")
        if active:
            status, detail = "working", (first_line or "Generating response…")
        else:
            status = "waiting" if has_question else "completed"
            detail = first_line
    elif role == "user":
        if active:
            status, detail = "working", "Thinking…"
        else:
            status, detail = "idle", "Ready for prompt"
    else:
        status = "working" if active else "completed"
        detail = "Thinking…" if active else "Task completed"
    return status, detail, has_question


def peer_card_title(row: Dict[str, Any]) -> str:
    """Title preference: an explicit title, else the cleaned preview."""
    for key in ("title", "preview"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def build_peer_agents(
    peers: List[Dict[str, str]],
    now: float,
    *,
    keys: Optional[Dict[str, str]] = None,
    fetch: Any = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Query each peer and build read-only cards. Returns (cards, peer_status).

    Budget per peer (the bar polls every 2-3 s and this runs every tick, in a
    FRESH process — there is no cross-tick cache to lean on):
      1 x GET /api/sessions?limit=20
      1 x GET /api/sessions?title=Bot Chat&include_hidden=1
      <=3 message reads, most-recently-active first
    all under ONE total per-peer deadline (PEER_PEER_BUDGET), peers in parallel.
    A peer that fails yields no card and a stated reason, never an exception.
    """
    get = fetch or peer_http_get
    cards: List[Dict[str, Any]] = []
    status_rows: List[Dict[str, Any]] = []
    for entry in peers:
        name = str(entry.get("name") or "")
        base = entry.get("base") or peer_base_url(entry.get("url") or "")
        if not name or not base or not PEER_NAME_RE.match(name):
            status_rows.append({"name": name[:64], "url": "", "reachable": False, "sessions": 0,
                                "error": "refused: unusable peer entry"})
            continue
        if peer_host_is_loopback(base):
            # This machine: local discovery already covers it, and showing both
            # would render every session twice.
            status_rows.append({"name": name[:64], "url": base[:PEER_URL_MAX], "reachable": True,
                                "sessions": 0, "error": "skipped: loopback (already discovered locally)"})
            continue
        key = (keys or {}).get(name) or load_peer_secret(name)
        if not key:
            status_rows.append({"name": name[:64], "url": base[:PEER_URL_MAX], "reachable": False,
                                "sessions": 0, "error": f"no API key ({peer_secret_env_name(name)} unset)"})
            continue
        try:
            peer_cards, reachable, reason = _build_one_peer(name, base, key, now, get)
        except Exception as exc:  # a peer must never take the roster down
            peer_cards, reachable, reason = [], False, f"error: {type(exc).__name__}"
        cards.extend(peer_cards)
        status_rows.append({
            "name": name[:64], "url": base[:PEER_URL_MAX], "reachable": reachable,
            "sessions": len(peer_cards), "error": reason,
        })
    return cards[:PEER_MAX_PEERS_PROBED * PEER_MAX_PEER_CARDS], status_rows


def _build_one_peer(
    name: str,
    base: str,
    key: str,
    now: float,
    get: Any,
) -> Tuple[List[Dict[str, Any]], bool, str]:
    """One peer's cards, under a single total deadline."""
    deadline = time.monotonic() + PEER_PEER_BUDGET
    first = get(base, f"/api/sessions?limit={PEER_SESSIONS_QUERY}", key, deadline=deadline)
    if first is None:
        # None covers refused, timed out, 3xx, non-2xx, a blown budget and
        # unparseable JSON — none of which are "a healthy peer with no sessions".
        return [], False, "unreachable or no usable answer"
    rows = parse_peer_sessions(first)
    if not rows:
        # Distinguish "no sessions" from "unreachable" for the diagnostics row:
        # re-ask for the Bot Chat, which a hidden filter would otherwise hide.
        bot = parse_peer_sessions(get(
            base,
            f"/api/sessions?title={quote(PEER_BOT_CHAT_TITLE)}&include_hidden=1&limit=4",
            key, deadline=deadline,
        ))
        return _cards_from_rows(name, base, key, bot, now, get, deadline), True, "no sessions in the last window"

    combined = list(rows)
    seen_ids = {peer_session_id(r) for r in rows}
    if time.monotonic() < deadline:
        bot = parse_peer_sessions(get(
            base,
            f"/api/sessions?title={quote(PEER_BOT_CHAT_TITLE)}&include_hidden=1&limit=4",
            key, deadline=deadline,
        ))
        for row in bot:
            sid = peer_session_id(row)
            if sid and sid not in seen_ids:
                seen_ids.add(sid)
                combined.append(row)
    return _cards_from_rows(name, base, key, combined, now, get, deadline), True, ""


def _cards_from_rows(
    name: str,
    base: str,
    key: str,
    rows: List[Dict[str, Any]],
    now: float,
    get: Any,
    deadline: float,
) -> List[Dict[str, Any]]:
    """Turn session rows into cards, spending at most PEER_MAX_MESSAGE_READS."""
    candidates: List[Tuple[str, Dict[str, Any]]] = []
    for row in rows:
        sid = peer_session_id(row)
        if not sid:
            continue
        try:
            last_active = float(row.get("last_active") or 0)
        except (TypeError, ValueError):
            last_active = 0.0
        # A row with neither messages nor a title is noise, and history older
        # than the stale window is not a live session (same rule as the local path).
        if not row.get("message_count") and not peer_card_title(row):
            continue
        # `not (x > 0)` is False for NaN, which kills the NaN case in one clause;
        # isfinite() drops +inf, which would otherwise compare as never-stale and
        # produce a card that never ages out.
        if not (last_active > 0) or not math.isfinite(last_active):
            continue
        if (now - last_active) > PEER_STALE_WINDOW:
            continue
        candidates.append((sid, row))

    # Most recently active first, so the message-read budget buys the rows that
    # can actually be "working".
    candidates.sort(key=lambda item: float(item[1].get("last_active") or 0), reverse=True)
    candidates = candidates[:PEER_MAX_PEER_CARDS]

    secrets = (key,)
    cards: List[Dict[str, Any]] = []
    reads = 0
    for sid, row in candidates:
        message = None
        if reads < PEER_MAX_MESSAGE_READS and time.monotonic() < deadline:
            reads += 1
            encoded = quote(sid, safe="")
            payload = get(base, f"/api/sessions/{encoded}/messages?limit=1&order=latest", key, deadline=deadline)
            message = parse_peer_message(payload)
        active = peer_session_is_active(row, now)
        status, detail, has_question = peer_session_status(message, active)
        title = scrub_peer_text(peer_card_title(row), secrets) or "Hermes session"
        cards.append({
            "pane_id": peer_target_id(name, sid),
            "origin": "hermes_peer",
            "origin_label": f"Hermes · {name}",
            # Bounded: a legal peer name is up to 64 chars, and the pill has to
            # elide rather than push the status pill and terminate button off the
            # card (measured: 137px of overflow at the user's 1.18 scale factor).
            "origin_badge": (f"PEER · {name}")[:48],
            "agent": "hermes",
            "agent_display": "Hermes",
            "status": status,
            "title": title,
            "detail": scrub_peer_text(detail, secrets, limit=200),
            "cwd": "",
            "repo": "",
            "workspace": scrub_peer_text(row.get("source") or "Remote peer", secrets, limit=80),
            "tab": f"{name} · {sid}"[:80],
            "pane_label": "Read-only",
            "focused": False,
            "model": scrub_peer_text(clean_model_name(row.get("model")) or "", secrets, limit=60),
            "session_path": "",
            "has_question": has_question,
            "can_focus": False,
            "can_control": False,
        })
    return cards


def load_peer_registry() -> List[Dict[str, str]]:
    """Peers from the confined config.yaml, normalised and de-duplicated.

    A repeated name would otherwise cost a worker slot and re-query the same
    host every tick, so the (name, base) pair is collapsed here.
    """
    text = read_confined_text("config", os.path.join("~", ".hermes", "config.yaml"))
    peers: List[Dict[str, str]] = []
    for entry in parse_bot_peers(text):
        base = peer_base_url(entry.get("url") or "")
        if not base:
            continue
        row = {"name": entry["name"], "url": base, "base": base}
        if row not in peers:
            peers.append(row)
    return peers


def peer_request_target(base_url: str, path: str) -> Optional[str]:
    """Join an API path onto a validated base, refusing traversal in `path`.

    The traversal check runs on `path` BEFORE urljoin, not after: urljoin
    normalises `/api/sessions/../messages` down to `/api/messages` (measured), so
    a post-join check on the result never sees the traversal at all. A peer
    session id is charset-checked by the caller too — but this is the layer that
    holds when a caller forgets.
    """
    raw = str(path or "")
    if not raw or "\\" in raw:
        return None
    if any(segment in (".", "..") for segment in raw.split("/")):
        return None
    if not raw.startswith("/"):
        return None
    # A scheme-relative path ("//host/x") makes urljoin REPLACE the authority,
    # which would send the Bearer key to a host the user never registered. Refuse
    # it here and re-check the netloc after the join: this function is documented
    # as the layer that holds when a caller forgets, so it must hold for the form
    # a caller is most likely to forget.
    try:
        target = urljoin(base_url, raw)
    except ValueError:
        return None
    parts = urlsplit(target)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    if parts.username or parts.password:
        return None
    try:
        if parts.netloc.lower() != urlsplit(base_url).netloc.lower():
            return None
    except ValueError:
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        return None
    return target


def peer_http_get(
    base_url: str,
    path: str,
    key: str,
    *,
    deadline: float,
    connect: Any = None,
) -> Optional[Any]:
    """GET one peer API path and return parsed JSON, or None.

    http.client, deliberately, not urllib:
      * it never follows a redirect, so the Authorization header can never be
        re-sent to a host the user never registered (a 3xx is a refusal);
      * it never consults HTTP_PROXY/HTTPS_PROXY/ALL_PROXY from the session env;
      * it exposes the socket, so the deadline can be ENFORCED.

    The deadline is a `timeout=` (per socket operation, renewed on every recv —
    useless alone against a peer that dribbles) PLUS a watchdog that shuts down
    the socket when the TOTAL per-peer budget is spent: `close()` alone does not
    interrupt a blocking recv, so header-phase and body-phase reads are both
    aborted with SHUT_RDWR. A blown budget is a refusal, not a warning.

    `connect` is the injection seam for the tests: a stand-in class whose
    constructor takes (host, port, timeout=..., context=...) and whose connect()
    hands back a socket.
    """
    target = peer_request_target(base_url, path)
    if not target:
        return None
    parts = urlsplit(target)
    host = parts.hostname or ""
    port = parts.port
    body: Optional[bytes] = None
    conn = None
    watchdog: Optional[threading.Timer] = None
    try:
        if parts.scheme == "https":
            context = _peer_tls_context()
            if context is None:
                return None
            conn = (
                connect(host, port, timeout=PEER_REQ_BUDGET, context=context)
                if connect is not None
                else http.client.HTTPSConnection(host, port, timeout=PEER_REQ_BUDGET, context=context)
            )
        else:
            conn = (
                connect(host, port, timeout=PEER_REQ_BUDGET)
                if connect is not None
                else http.client.HTTPConnection(host, port, timeout=PEER_REQ_BUDGET)
            )
        # The response watchdog cannot interrupt getaddrinfo, and conn.connect()
        # resolves the name BEFORE any socket exists — a stalling resolver
        # measured 20 s against a 3 s deadline, with the watchdog already armed.
        #
        # A PRE-resolve alone was not enough: connect() then resolved the SAME
        # name a second time with no timeout, so a resolver that answered once
        # and then stalled still held the request open (re-measured at 20 s). So
        # resolve ONCE, under the budget, and hand connect() the literal ADDRESS:
        # no second lookup, nothing left for a blackholed resolver to do.
        connect_host = _peer_resolve_address(host, port, min(deadline - time.monotonic(), PEER_REQ_BUDGET))
        if not connect_host:
            return None
        # HTTPSConnection.connect() hands self.host to wrap_socket as
        # server_hostname, so overwriting conn.host with the literal address
        # would drop SNI and verify the certificate against the IP rather than
        # the hostname the user configured — breaking every https:// peer.
        # Instead: keep conn.host as the TLS identity and pin the ADDRESS for
        # the socket, which is exactly what HTTPSConnection._tunnel_host does
        # for the same reason.
        conn.port = port or (443 if parts.scheme == "https" else 80)
        # Redirect ONLY the TCP connect to the address we already resolved.
        # conn.host stays the hostname, which is what HTTPSConnection passes to
        # wrap_socket as server_hostname — so SNI and certificate verification
        # still check the name the user configured, not the IP. Overwriting
        # conn.host instead would silently break every https:// peer.
        conn._create_connection = (
            lambda address, timeout=None, source_address=None,
            _addr=connect_host, _port=conn.port: _connect_literal(_addr, _port, timeout, source_address)
        )
        conn.connect()
        # ENFORCE the total budget. A dribbling peer blocks inside
        # HTTPResponse.read() on the BUFFERED file object, and by then the
        # connection's own socket has already been consumed into the response
        # (conn.sock is None) — so closing conn does nothing and conn.sock.close()
        # never even runs. What unblocks it is shutdown(SHUT_RDWR) on the socket
        # behind response.fp, which makes the pending read raise instead of
        # waiting for the peer to finish. Measured: 25.1 s blocked -> 0.5 s
        # aborted with that shutdown, no change with a plain close().
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        response_holder: List[Any] = []  # filled once getresponse() returns
        watchdog = threading.Timer(remaining, _abort_response, args=(response_holder, conn))
        watchdog.daemon = True
        watchdog.start()
        # Parenthesise the fallback: `parts.path or "/" + q` parses as
        # `parts.path or ("/" + q)`, so the query was sent ONLY when the path was
        # empty — i.e. never, since every call starts with /api/. Both reviewers
        # caught this independently; the stub-based tests could not, because they
        # match the string handed to an injected fetch and never see the wire.
        request_target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request(
            "GET", request_target,
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                "Connection": "close",
            },
        )
        response = conn.getresponse()
        response_holder.append(response)
        # A 3xx is REFUSED, never followed.
        if not 200 <= response.status < 300:
            return None
        body = response.read(PEER_MAX_BYTES + 1)
        if body is None or len(body) > PEER_MAX_BYTES:
            return None  # pre-decode ceiling, before json.loads can allocate
    except Exception:
        return None  # unreachable, refused, timed out — all degrade to "no card"
    finally:
        if watchdog is not None:
            watchdog.cancel()
        _close_quietly(conn)
    if body is None:
        return None
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return None


def _connect_literal(address: str, port: int, timeout: Optional[float], source_address: Any) -> socket.socket:
    """Open a TCP socket to an ALREADY-RESOLVED address, consulting no resolver.

    socket.create_connection((address, port)) looks the name up again, so a
    pinned literal still cost a second getaddrinfo call — the exact unbounded
    lookup this work set out to remove (measured: 2 calls, 20 s against a 3 s
    deadline). Building the socket here means the address we resolved under the
    budget is the address we connect to.
    """
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if timeout is not None:
            sock.settimeout(timeout)
        if source_address:
            sock.bind(source_address)
        sock.connect((address, port))
    except Exception:
        sock.close()
        raise
    return sock


def _peer_resolve_address(host: str, port: Optional[int], budget: float) -> Optional[str]:
    """Resolve the peer host to a literal address inside `budget`, or None.

    getaddrinfo is a blocking C call with no timeout, and http.client calls it
    inside connect() before any socket exists, so the response watchdog cannot
    cover it. This bounds it in a daemon thread and RETURNS the address, because
    a pre-resolve that only answered "does it resolve?" left connect() free to
    resolve the same name again — unbounded — which is what the round-2 review
    measured (20 s against a 3 s deadline on a second lookup).

    An IP literal is returned as-is: it needs no resolver at all.
    """
    try:
        ipaddress.ip_address(host.strip("[]"))
        return host.strip("[]")
    except ValueError:
        pass
    outcome: List[str] = []

    def _resolve() -> None:
        try:
            infos = socket.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
        except Exception:
            outcome.append("")
            return
        for family, _, _, _, sockaddr in infos:
            if family in (socket.AF_INET, socket.AF_INET6):
                outcome.append(str(sockaddr[0]))
                return
        outcome.append("")

    worker = threading.Thread(target=_resolve, daemon=True)
    worker.start()
    worker.join(max(0.0, budget))
    return outcome[0] if outcome else None


def _abort_response(holder: List[Any], conn: Any) -> None:
    """Interrupt a blocked response read when the total budget is spent.

    The handle that matters is the socket behind `response.fp`, not the
    connection: once getresponse() has run, the connection's own socket is gone
    and a plain close() leaves the pending read blocked. shutdown() is what makes
    it raise. Everything is best-effort — the read's own exception is what the
    caller sees, and the caller degrades to "no card" either way.
    """
    for response in holder:
        try:
            raw = getattr(getattr(response, "fp", None), "raw", None)
            sock = getattr(raw, "_sock", None)
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
    _close_quietly(conn)


def _close_quietly(conn: Any) -> None:
    """Close a connection without letting teardown raise out of a worker."""
    if conn is None:
        return
    try:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            # close() in another thread does NOT interrupt a blocking recv on
            # this fd: during getresponse() the deadline watchdog used to fire
            # and leave a peer that dribbles header bytes wedged forever.
            # shutdown() is what makes the pending read raise. Once the headers
            # have arrived, _abort_response does the same for the socket behind
            # response.fp (conn.sock is None by then).
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
    except Exception:
        pass
    try:
        conn.close()
    except Exception:
        pass


def parse_peer_sessions(payload: Any) -> List[Dict[str, Any]]:
    """Rows from GET /api/sessions; anything not shaped like a list is empty."""
    if not isinstance(payload, dict):
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    return [row for row in rows[:PEER_SESSIONS_QUERY * 4] if isinstance(row, dict)]


def parse_peer_message(payload: Any) -> Optional[Dict[str, Any]]:
    """The newest message row from GET /api/sessions/{id}/messages?order=latest."""
    if not isinstance(payload, dict):
        return None
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        return None
    for row in reversed(rows[:64]):
        if isinstance(row, dict):
            return row
    return None


def peer_session_is_active(row: Dict[str, Any], now: float) -> bool:
    """The dashboard's documented heuristic: not ended, touched recently.

    api_server exposes no turn-lease table, so "active" cannot be proven — the
    same 300 s heuristic the REST router stamps as `is_active` is the honest
    approximation, and a stalled turn therefore reads as working.
    """
    try:
        if row.get("ended_at") is not None:
            return False
        last = float(row.get("last_active") or 0)
    except (TypeError, ValueError):
        return False
    return last > 0 and (now - last) < PEER_ACTIVE_WINDOW


def peer_session_id(row: Dict[str, Any]) -> Optional[str]:
    """A session id safe to put in a URL path and in a card identity."""
    raw = str(row.get("id") or "").strip()
    if not raw or not PEER_SESSION_ID_RE.match(raw):
        return None
    # quote(safe="") leaves "." alone, so a bare ".." would encode to ".." and
    # build /api/sessions/../messages: the ENCODED value is what reaches the URL,
    # so that is what must be checked.
    encoded = quote(raw, safe="")
    if "/" in encoded or encoded in (".", ".."):
        return None
    return raw


def peer_target_id(peer: str, session_id: str) -> str:
    """Collision-proof, peer-qualified card identity."""
    return f"hermes-peer:{peer}:{session_id}"


def annotate_gateways_with_peers(
    gateways: List[Dict[str, str]],
    peer_status: List[Dict[str, Any]],
) -> List[Dict[str, str]]:
    """Link a Desktop gateway row to the peer that now has cards for it.

    Pure comparison of already-parsed data: a registry entry whose normalised
    URL equals a peer's base gains `peer` and `session_count`, so the reporter's
    existing `hermes_gateways` label is visibly the thing that now has cards.
    No new I/O, and a mismatch simply leaves the row untouched.
    """
    if not gateways or not peer_status:
        return gateways
    by_url = {
        str(row.get("url") or ""): row
        for row in peer_status
        if isinstance(row, dict) and row.get("url")
    }
    annotated: List[Dict[str, str]] = []
    for gateway in gateways:
        item = dict(gateway)
        base = peer_base_url(str(item.get("url") or ""))
        match = by_url.get(base or "")
        if match:
            item["peer"] = str(match.get("name") or "")[:64]
            item["session_count"] = str(_bounded_number(int(match.get("sessions") or 0)))
        annotated.append(item)
    return annotated


def peer_secret_env_name(peer: str) -> str:
    """The env name Hermes stores this peer's key under."""
    return f"HERMES_PEER_{peer.upper().replace('-', '_')}_KEY"


def load_peer_secret(peer: str) -> Optional[str]:
    """Load one peer's API key from the confined .env.

    split("\\n"), never splitlines(): \\x0b, \\x0c, \\x85, \\u2028 and \\u2029 would
    otherwise split one physical line into two and smuggle a second assignment
    past a per-line name check. The value is returned to the caller and NEVER
    written to os.environ — `launch_agent` spawns with no env= and would hand it
    to a child.
    """
    if not PEER_NAME_RE.match(str(peer or "")):
        return None
    want = peer_secret_env_name(peer)
    text = read_confined_text("env", os.path.join("~", ".hermes", ".env"))
    if not text:
        return None
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if name.strip() != want:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        # A short key would bypass scrub_peer_text's >=8 literal-redaction floor
        # and could then be echoed back into the always-on bar, so refuse it here
        # rather than relying on the scrubber.
        if not value or len(value) < 8:
            return None
        return value
    return None


def read_hermes_registry() -> Dict[str, Any]:
    text = read_confined_text("registry", HERMES_CONNECTIONS_PATH)
    if text is None:
        return {}
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def sanitize_hermes_registry_connections(registry: Any) -> List[Dict[str, str]]:
    """Expose Desktop gateway labels only; never read or forward OAuth secrets."""
    rows = registry.get("connections") if isinstance(registry, dict) else None
    if not isinstance(rows, list):
        return []
    result: List[Dict[str, str]] = []
    for row in rows[:64]:
        if not isinstance(row, dict):
            continue
        identity = str(row.get("id") or "").strip()
        label = str(row.get("label") or identity).strip()
        kind = str(row.get("kind") or "").strip()
        url = str(row.get("url") or "").strip()
        auth_mode = str(row.get("authMode") or "").strip()
        if not identity or not label or kind not in {"local", "remote", "cloud", "ssh"}:
            continue
        item = {"id": identity, "kind": kind, "label": label[:120]}
        if url.startswith(("http://", "https://")):
            item["url"] = url[:300]
        if auth_mode:
            item["auth_mode"] = auth_mode[:32]
        result.append(item)
    return result


# Claude Code keeps no session .jsonl file descriptor open the way OMP does and
# exposes no local session API the way Hermes does, so find_session_for_process()
# never resolves a session for it and every claude process falls back to the
# generic idle default regardless of its real state. Claude Code hooks (see
# hooks/claude-code-status.sh) write real status here instead, one file per
# session, keyed by the claude process's own PID.
CLAUDE_HOOK_STATUS_DIR = os.path.expanduser("~/.local/state/omarchy/agents/claude-status")
CLAUDE_HOOK_STATUS_MAX_AGE = 24 * 3600
CLAUDE_HOOK_STATUSES = ("working", "waiting", "completed", "idle")

KNOWN_TERMINALS = (
    "foot", "ghostty", "alacritty", "kitty", "wezterm", "gnome-terminal",
    "ptyxis", "konsole", "terminator", "xfce4-terminal", "xterm", "rio",
    "contour", "blackbox", "tmux"
)

def redact_secrets(text: str) -> str:
    """Redact common API keys, tokens, and credentials from display text."""
    if not text:
        return ""
    t = text
    # OpenAI / Anthropic / Groq / OpenRouter keys
    t = re.sub(r"\b(sk-[a-zA-Z0-9_-]{8})[a-zA-Z0-9_-]{12,}\b", r"\1…[REDACTED]", t)
    # GitHub tokens
    t = re.sub(r"\b(ghp_[a-zA-Z0-9]{4})[a-zA-Z0-9]{16,}\b", r"\1…[REDACTED]", t)
    t = re.sub(r"\b((?:gho|ghu|ghs|ghr)_[a-zA-Z0-9]{4})[a-zA-Z0-9]{12,}\b", r"\1…[REDACTED]", t)
    t = re.sub(r"\b(github_pat_[a-zA-Z0-9_]{4})[a-zA-Z0-9_]{16,}\b", r"\1…[REDACTED]", t)
    # GitLab personal/project access tokens (20-char random tail; require a
    # digit so prose like "glpat-format-documentation" is not eaten).
    t = re.sub(r"\b(glpat-[a-zA-Z0-9]{4})(?=[a-zA-Z0-9_-]*\d)[a-zA-Z0-9_-]{16,}\b", r"\1…[REDACTED]", t)
    # Stripe live/test secret and restricted keys
    t = re.sub(r"\b((?:sk|rk)_(?:live|test)_[a-zA-Z0-9]{4})[a-zA-Z0-9]{10,}\b", r"\1…[REDACTED]", t)
    # Hugging Face / npm / PyPI tokens, at their real body lengths so short
    # identifier-shaped words do not match.
    t = re.sub(r"\b(hf_[a-zA-Z0-9]{4})[a-zA-Z0-9]{30,}\b", r"\1…[REDACTED]", t)
    t = re.sub(r"\b(npm_[a-zA-Z0-9]{4})[a-zA-Z0-9]{32,}\b", r"\1…[REDACTED]", t)
    t = re.sub(r"\b(pypi-[a-zA-Z0-9_-]{4})[a-zA-Z0-9_-]{46,}\b", r"\1…[REDACTED]", t)
    # Google API keys
    t = re.sub(r"\b(AIza[0-9A-Za-z_-]{4})[0-9A-Za-z_-]{12,}\b", r"\1…[REDACTED]", t)
    # Slack bot/user/app/refresh tokens. Real `xox*` bodies start with the
    # workspace/team digits and `xapp` with its version (`xapp-1-`), so a
    # letters-only identifier such as "xoxb-configuration-value" is not a token.
    t = re.sub(r"\b(xox[abposr]-\d{4})[a-zA-Z0-9-]{10,}\b", r"\1…[REDACTED]", t)
    t = re.sub(r"\b(xapp-\d+-[a-zA-Z0-9-]{4})[a-zA-Z0-9-]{6,}\b", r"\1…[REDACTED]", t)
    # AWS Access Key IDs
    t = re.sub(r"\b(AKIA[0-9A-Z]{4})[0-9A-Z]{12}\b", r"\1…[REDACTED]", t)
    # PEM/PGP private-key blocks and three-segment JWTs. A complete block is
    # matched up to 256 KiB; an unclosed or larger block is redacted from its
    # BEGIN marker onward, so a 5000-character key is never left in clear.
    t = re.sub(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]{0,262144}?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----", "[PRIVATE KEY REDACTED]", t)
    t = re.sub(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*", "[PRIVATE KEY REDACTED]", t)
    t = re.sub(r"\b(eyJ[a-zA-Z0-9_-]{10,})\.[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}\b", r"\1…[REDACTED]", t)
    # Bearer tokens
    t = re.sub(r"(Bearer\s+)[a-zA-Z0-9._~+/-]{16,}", r"\1[REDACTED]", t, flags=re.IGNORECASE)
    # Inline key-value tokens (e.g., api_key = "...", token: '...')
    t = re.sub(r"((?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"])[^'\"]{8,}(['\"])", r"\1[REDACTED]\2", t, flags=re.IGNORECASE)
    return t



def clean_ansi(text: str) -> str:
    """Strip ANSI escape sequences from text."""
    if not text:
        return ""
    ansi_regex = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    return ansi_regex.sub("", text)


def clean_title(title: str) -> str:
    """Clean Braille spinners, prompt prefixes, and terminal noise."""
    if not title:
        return ""
    t = clean_ansi(title).strip()
    t = re.sub(r"^[\u2800-\u28FF\s]+", "", t)
    t = re.sub(r"^[π\s>#$:]+", "", t).strip()
    t = re.sub(r"^[\u2800-\u28FF\s]+", "", t).strip()
    if t.startswith("alberto@omarchy:"):
        t = t.replace("alberto@omarchy:", "").strip()
    t = t.lstrip("> -:").strip()
    return t


def clean_model_name(model_str: Optional[str]) -> str:
    """Strip common provider prefixes for a clean model badge."""
    if not model_str:
        return ""
    m = str(model_str).strip()
    if "/" in m:
        parts = m.split("/")
        # Provider prefixes that only add noise to a small badge. `xai` is Grok's
        # own provider id, and Grok session summaries may carry it.
        if parts[0] in ("google-antigravity", "openrouter", "anthropic", "openai", "deepseek", "groq", "together", "xai"):
            m = "/".join(parts[1:])
    return m

_AGENT_DISPLAY_NAMES = {
    "omp": "OMP",
    "pi": "Pi",
    "opencode": "OpenCode",
    "agy": "Agy",
    "claude": "Claude",
    "codex": "Codex",
    "grok": "Grok",
    "hermes": "Hermes",
    "herdr": "Herdr",
    "cursor": "Cursor",
    "cline": "Cline",
    "gemini": "Gemini",
}


def agent_display_name(agent_type: Optional[str]) -> str:
    """Display label for one agent type.

    OMP is the only all-caps acronym; every other tool uses its normal
    capitalisation (`pi` -> `Pi`, not `PI`). Keeping this in one place stops a
    new label path from re-inventing the OMP special case.
    """
    value = str(agent_type or "").strip().lower()
    if not value:
        return ""
    return _AGENT_DISPLAY_NAMES.get(value) or value.capitalize()


def agent_title(agent_type: Optional[str], repo_name: str = "", *,
                parenthetical: bool = False, in_orca: bool = False) -> str:
    """Headline shown on a card. Uses the same label as the chip and detail."""
    label = agent_display_name(agent_type) or str(agent_type or "")
    if in_orca:
        return f"{label} in Orca"
    repo = str(repo_name or "")
    if repo and repo not in ("tmp", "~"):
        return f"{label} session in {repo}"
    if parenthetical:
        return f"{label} session ({repo or '~'})"
    return f"{label} session"


def get_omp_default_model() -> str:
    """Extract default configured model for OMP from config.yml or fallback."""
    cfg_path = os.path.expanduser("~/.omp/agent/config.yml")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            m = re.search(r"default:\s*([^\s\n\r]+)", content)
            if m:
                return clean_model_name(m.group(1).strip("\"'"))
            m = re.search(r"defaultModel:\s*([^\s\n\r]+)", content)
            if m:
                return clean_model_name(m.group(1).strip("\"'"))
        except Exception:
            pass
    return "gemini-3.7-flash"


def herdr_session_sockets() -> List[Tuple[str, str]]:
    """Return (session_name, socket_path) for every running Herdr server.

    The default session listens on ~/.config/herdr/herdr.sock; each named
    session gets its own server and socket under
    ~/.config/herdr/sessions/<name>/herdr.sock. Sockets only exist while the
    server for that session is running.
    """
    sessions: List[Tuple[str, str]] = []
    if os.path.exists(HERDR_SOCK_PATH):
        sessions.append(("default", HERDR_SOCK_PATH))
    for sock in sorted(glob.glob(os.path.expanduser("~/.config/herdr/sessions/*/herdr.sock"))):
        sessions.append((os.path.basename(os.path.dirname(sock)), sock))
    return sessions


def herdr_socket_for_session(session_name: str) -> str:
    """Resolve the Herdr socket path for a session name (fallback: default)."""
    for name, sock in herdr_session_sockets():
        if name == session_name:
            return sock
    return HERDR_SOCK_PATH


def herdr_core_sockets() -> List[str]:
    """Return the live herdr-core (0.1.x generation) API sockets.

    The 0.1 generation keeps a JSON-RPC 2.0 socket per core under
    $XDG_RUNTIME_DIR/herdr-core/<session>.sock (the default core:
    default.sock). Holder sockets (*.holder.<id>.sock) only keep a previous
    core's terminals alive and do not answer terminal.list. HC_SOCKET names
    another local core instead of the runtime-dir default.
    """
    explicit = os.environ.get("HC_SOCKET", "").strip()
    if explicit:
        return [explicit] if os.path.exists(explicit) else []
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    found = sorted(glob.glob(os.path.join(runtime_dir, "herdr-core", "*.sock")))
    return [p for p in found if ".holder." not in os.path.basename(p)]


def herdr_core_key(sock_path: str) -> str:
    """Card identity of a core: its socket's session name.

    Terminal addresses are allocated per core ('t7' lives in every core), so a
    card must carry the core it came from or an action cannot address it.
    """
    base = os.path.basename(sock_path or "")
    return base[:-len(".sock")] if base.endswith(".sock") else base


def herdr_core_socket_for_key(core_key: str) -> Optional[str]:
    """The single socket a card's core key names, or None when unresolvable."""
    if not core_key:
        return None
    matches = [p for p in herdr_core_sockets() if herdr_core_key(p) == core_key]
    return matches[0] if len(matches) == 1 else None


def split_herdr_core_target(target_id: str) -> Tuple[Optional[str], str]:
    """Split ``herdr-core:<core>:<address>`` into (core_key, address).

    The older two-part form carries no core, so it is accepted only while a
    single core is live; with several cores the caller must refuse rather than
    guess which one owns the address.
    """
    rest = target_id.split("herdr-core:", 1)[1]
    if ":" in rest:
        core_key, address = rest.split(":", 1)
        return core_key, address
    live = herdr_core_sockets()
    if len(live) == 1:
        return herdr_core_key(live[0]), rest
    return None, rest


# herdr-core names the program owning a terminal in its roster, so this is a
# closed vocabulary (an unknown name is a shell or a tool, not an agent).
HERDR_CORE_AGENT_NAMES = {
    "omp": "omp",
    "pi": "pi",
    "hermes": "hermes",
    "grok": "grok",
    "agy": "agy",
    "claude": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "cline": "cline",
    "cursor": "cursor",
}


def herdr_core_agent_type(terminal: Dict[str, Any]) -> Optional[str]:
    """Agent type of a herdr-core terminal, or None when it hosts no agent.

    The foreground program name is the live answer; the OSC 7501 report's
    `app` is the fallback for an agent whose process was misdetected.
    """
    foreground = terminal.get("foreground") or {}
    status = terminal.get("status") or {}
    for name in (foreground.get("name"), status.get("app")):
        key = str(name or "").strip().lower()
        if key in HERDR_CORE_AGENT_NAMES:
            return HERDR_CORE_AGENT_NAMES[key]
    return None


def query_herdr_core_terminals(sock_path: str) -> Optional[List[Dict[str, Any]]]:
    """Read one herdr-core roster through `terminal.list`.

    The 0.1 generation answers a bare JSON-RPC line without a handshake, the
    same framing the 0.9 socket uses. None means the call failed; an empty
    list means the core is up but has no terminals.
    """
    res = query_herdr_socket("terminal.list", sock_path=sock_path)
    result = res.get("result") if isinstance(res, dict) else None
    terminals = result.get("terminals") if isinstance(result, dict) else None
    if not isinstance(terminals, list):
        return None
    return [t for t in terminals if isinstance(t, dict)]


def query_herdr_socket(method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 1.0, sock_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Send JSON-RPC request to a Herdr socket and return parsed response.

    ``timeout`` is a budget for the whole exchange, not per recv: a peer that
    connects and then drips bytes without a newline used to hold the caller for
    as long as it liked (the per-recv deadline was re-armed every time).
    """
    sock = sock_path or HERDR_SOCK_PATH
    if not os.path.exists(sock):
        return None
    deadline = time.monotonic() + max(0.05, float(timeout or 1.0))
    s = None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        s.settimeout(remaining)
        s.connect(sock)
        req_id = f"orchestr:{int(time.time() * 1000)}"
        payload = {"id": req_id, "method": method, "params": params or {}}
        s.sendall((json.dumps(payload) + "\n").encode("utf-8"))

        max_bytes = 262144  # 256KB max response limit
        data = b""
        while b"\n" not in data and len(data) < max_bytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            s.settimeout(remaining)
            chunk = s.recv(min(32768, max_bytes - len(data)))
            if not chunk:
                break
            data += chunk

        if not data:
            return None
        return json.loads(data.decode("utf-8", errors="replace"))
    except Exception:
        return None
    finally:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass


def herdr_error_message(res: Optional[Dict[str, Any]]) -> Optional[str]:
    """Failure reason carried by a Herdr reply, or None when it succeeded.

    query_herdr_socket() collapses a missing socket, a timeout and a malformed
    reply into None, and Herdr reports a refused request as a JSON-RPC error
    object. Both mean the call did not take effect, so callers must not treat
    either as success.
    """
    if res is None:
        return "Herdr socket did not answer"
    err = res.get("error")
    if isinstance(err, dict):
        message = err.get("message") or err.get("code")
        return str(message) if message else "Herdr refused the request"
    if err:
        return str(err)
    return None


def get_hypr_env() -> Dict[str, str]:
    """Ensure HYPRLAND_INSTANCE_SIGNATURE and XDG_RUNTIME_DIR are set for hyprctl."""
    env = dict(os.environ)
    runtime_dir = env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env["XDG_RUNTIME_DIR"] = runtime_dir
    if "HYPRLAND_INSTANCE_SIGNATURE" not in env or not env["HYPRLAND_INSTANCE_SIGNATURE"]:
        for s in glob.glob(f"{runtime_dir}/hypr/*"):
            if os.path.isdir(s) and os.path.exists(f"{s}/.socket.sock"):
                env["HYPRLAND_INSTANCE_SIGNATURE"] = os.path.basename(s)
                break
    return env


def get_hypr_clients() -> List[Dict[str, Any]]:
    """Fetch all open client windows from Hyprland."""
    env = get_hypr_env()
    try:
        out = subprocess.check_output(["hyprctl", "-j", "clients"], env=env, timeout=0.5).decode()
        return json.loads(out)
    except Exception:
        return []


def focus_hypr_window(client: Dict[str, Any]) -> bool:
    """Switch Hyprland to the client window's workspace and focus its address using Omarchy Lua dispatchers."""
    if not client:
        return False
    env = get_hypr_env()
    ws = client.get("workspace") or {}
    ws_id = ws.get("id")
    addr = client.get("address")

    # 1. Switch Hyprland workspace using Omarchy Lua dispatcher
    if ws_id is not None and re.fullmatch(r"-?[0-9]+", str(ws_id)):
        try:
            lua_ws = f'hl.dsp.focus({{ workspace = "{ws_id}" }})'
            subprocess.run(
                ["hyprctl", "dispatch", lua_ws],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=0.5,
            )
        except Exception:
            pass

    # 2. Focus the exact window address using Omarchy Lua dispatcher
    if addr and re.fullmatch(r"(?:0x)?[0-9a-fA-F]+", str(addr)):
        try:
            lua_win = f'hl.dsp.focus({{ window = "address:{addr}" }})'
            subprocess.run(
                ["hyprctl", "dispatch", lua_win],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=0.5,
            )
        except Exception:
            pass
    return True


def is_hermes_cli_process(cmd: str) -> bool:
    """Detect Hermes CLI processes across all invocation forms.

    Covers:
      - python -m hermes_cli.main (direct module invocation)
      - hermes desktop wrapper (Electron app launcher)
      - /path/hermes-agent/hermes script (standalone CLI via bash wrapper)
    """
    if "mcp_death_supervisor.py" in cmd:
        return False
    return (
        "hermes_cli.main" in cmd
        or re.search(r"(?:^|\s)[^\s]*/hermes(?:\s+desktop)?(?:\s|$)", cmd) is not None
        or re.search(r"(?:^|\s)hermes(?:\s+desktop)?(?:\s|$)", cmd) is not None
    )


def hermes_profile_from_argv(argv: Optional[List[str]]) -> Optional[str]:
    """Return explicit Hermes profile from one process argv, if present."""
    args = list(argv or [])
    for index, value in enumerate(args):
        if value in ("--profile", "-p") and index + 1 < len(args):
            return args[index + 1].strip() or None
        if value.startswith("--profile="):
            return value.split("=", 1)[1].strip() or None
        if value.startswith("-p") and len(value) > 2:
            return value[2:].strip() or None
    return None


def normalize_hermes_agent(value: Any) -> Optional[str]:
    """Normalize Herdr labels such as ``hermes tui`` to one agent identity."""
    label = str(value or "").strip().lower()
    return "hermes" if label == "hermes" or label.startswith("hermes ") else None


def normalize_herdr_status(value: Any) -> str:
    """Map Herdr's status vocabulary to plugin status vocabulary.

    An absent record returns "" — "no report at all" — not "unknown": callers
    then fall back to session inference, which is what an agent that never
    writes an OSC 7501 record is supposed to get.
    """
    if value is None or not str(value).strip():
        return ""
    status = str(value or "").strip().lower()
    if status == "blocked":
        return "waiting"
    if status in {"busy", "running", "thinking", "generating"}:
        return "working"
    if status in {"prompt", "input"}:
        return "waiting"
    if status not in {"idle", "working", "waiting", "completed", "done", "finished", "error", "failed", "unknown"}:
        return "unknown"
    return {"done": "completed", "finished": "completed", "failed": "error"}.get(status, status)


def resolve_agent_status(raw_status: str, status_override: Optional[str], title_hint: str = "") -> str:
    """Pick the plugin status from a live source report plus session inference.

    The live report (Herdr's agent_status, herdr-core's OSC 7501 state) is
    authoritative; session-file inference only fills gaps and must NEVER
    downgrade a live "working" report — a finished previous turn in the
    transcript tail does not mean the current turn is done.
    """
    if status_override == "waiting":
        return "waiting"
    if raw_status in ("waiting", "prompt", "input"):
        return "waiting"
    if raw_status in ("working", "busy", "running", "thinking", "generating"):
        return "working"
    if status_override == "working":
        return "working"
    if raw_status in ("completed", "done", "finished") or "✓" in title_hint:
        return "completed"
    if raw_status in ("blocked",):
        return "waiting"
    if raw_status in ("unknown",):
        return "unknown"
    if raw_status in ("error", "failed"):
        return "error"
    return status_override or "idle"


# Claude Code runs internal helpers under the same `claude` binary (argv[0]).
# They are identifiable by a literal subcommand verb in argv[1]; real sessions
# are invoked as `claude --session-id …`, `claude --resume …` or bare `claude`,
# where that slot holds a flag, a prompt, or nothing. (Ref: issue #10)
CLAUDE_HELPER_SUBCOMMANDS = ("daemon", "bg-pty-host", "bg-spare")


# OpenCode's TUI and its headless service child share argv[0] == "opencode".
# The helper is exactly `opencode serve --service`: a literal verb in argv[1]
# and the literal flag later. A prompt whose text happens to be "serve" or
# "--service" is ONE argv element, and exact token matching keeps it a TUI
# session. (Ref: issue #44 duplicate cards)
OPENCODE_SERVICE_VERB = "serve"
OPENCODE_SERVICE_FLAG = "--service"


def is_opencode_service_process(cmd: str, argv: Optional[List[str]] = None) -> bool:
    """True only for the headless `opencode serve --service` helper.

    Matching is on exact argv tokens, never substrings: without argv,
    cmd.split() is a best-effort approximation (the same tradeoff the Claude
    helper filter accepts). Every other `opencode` invocation, including a
    plain `opencode serve`, stays a card.
    """
    tokens = list(argv) if argv is not None else cmd.split()
    if len(tokens) < 3 or os.path.basename(tokens[0]) != "opencode":
        return False
    if tokens[1] != OPENCODE_SERVICE_VERB:
        return False
    return OPENCODE_SERVICE_FLAG in tokens[2:]


def is_claude_helper_process(cmd: str, argv: Optional[List[str]] = None) -> bool:
    """Heuristic: True for Claude Code internal helpers (daemon, bg-pty-host, bg-spare).

    Helpers share argv[0] == "claude" with real sessions but carry a literal
    subcommand verb in argv[1]; real sessions have a flag, a prompt, or nothing
    there. Pass the exact /proc argv list (get_process_info()["argv"]) so a
    prompt whose first word is e.g. "daemon" — a single argv element — is not
    mistaken for the verb; without argv, cmd.split() is used as a best-effort
    approximation (exact token match, no substring/prefix matching).
    """
    tokens = list(argv) if argv is not None else cmd.split()
    if len(tokens) < 2 or os.path.basename(tokens[0]) != "claude":
        return False
    return tokens[1] in CLAUDE_HELPER_SUBCOMMANDS


# Grok Build's interactive TUI is argv[0] == "grok" with a flag, a prompt, or
# nothing in argv[1]. The same binary also hosts one-shot CLI verbs (login,
# mcp, doctor, agent, …) and headless single-turn runs (`grok -p …`).
# Discriminate on exact argv tokens the same way Claude helpers are
# (issue #10 / PR #11): a prompt whose first word is "agent" is a single argv
# element and must not be mistaken for `grok agent`.
GROK_HELPER_SUBCOMMANDS = (
    "agent", "clone", "completions", "dashboard", "doctor", "du", "disk-usage",
    "export", "help", "inspect", "leader", "login", "logout", "mcp", "memory",
    "models", "plugin", "sessions", "setup", "trace", "update", "usage",
    "version", "v", "worktree", "wrap",
)
# Tokens that mark a non-interactive invocation: headless single-turn runs and
# info-only flags. They are matched anywhere in argv (a `grok --model x -p "…"`
# run is still not a TUI session), which costs us a prompt that is *exactly*
# one of these tokens — the same tradeoff the Claude helper filter accepts, and
# it fails in the safe direction (no card beats a wrong card).
GROK_NON_INTERACTIVE_FLAGS = (
    "-p", "--single", "--prompt-file", "--prompt-json", "--output-format",
    "--json-schema", "-v", "--version", "-h", "--help", "--show-current",
)
GROK_ARG_SCAN_LIMIT = 64            # argv elements inspected when classifying
GROK_SESSION_ID_RE = re.compile(r"\A[0-9a-fA-F-]{8,64}\Z")
GROK_ROSTER_MAX_BYTES = 256 * 1024
GROK_SUMMARY_MAX_BYTES = 1024 * 1024
GROK_CWD_MARKER_MAX_BYTES = 4096
GROK_JSONL_TAIL_BYTES = 65536
GROK_JSONL_MAX_LINE_BYTES = 512 * 1024
GROK_MAX_GROUP_DIRS = 512
GROK_MAX_GROUP_ENTRIES = 512
# Marker files are only needed for the slug+hash (long path) layout. They get
# their own allowance, sized so every group the scan is willing to visit can
# still be read — a marker flood must not be able to hide a real long-path
# session. Marker bytes are a separate bucket, so they never starve the session
# summary/events reads that share the main cycle budget.
GROK_MARKER_MAX_TOTAL_BYTES = GROK_MAX_GROUP_DIRS * GROK_CWD_MARKER_MAX_BYTES
# Bounds for the marker fallback of grok_sessions_for_cwd: how many claiming
# groups may be examined, how many sessions are taken from each (newest first),
# and how many sessions one lookup may return. Markers are attacker-controllable
# text, so a pile of groups all claiming the same cwd must not be able to spend
# the cycle budget (or take over the card) by volume; groups are ranked by the
# newest session they hold, and a group that yields no session does not consume
# the collection budget, so the freshest real session still wins.
GROK_MAX_MATCHED_GROUPS = 64
GROK_MAX_MATCHED_SESSIONS = 32
GROK_MAX_CWD_SESSIONS = 64
GROK_CYCLE_MAX_BYTES = 2 * 1024 * 1024
# A marker-bearing tree of GROK_MAX_GROUP_DIRS groups costs ~3 ops per group for
# the trust walks plus one listing, so 512 groups need ~1.6k ops; the ceiling is
# set well above that so several cards can resolve in one tick without any of
# them silently losing their session.
GROK_CYCLE_MAX_OPS = 16384
GROK_CACHE_MAX_ENTRIES = 128
GROK_WAITING_TOOLS = ("ask_user_question",)
GROK_WORKING_PHASES = (
    "waiting_for_model", "streaming_reasoning", "streaming_text", "tool_execution",
)
GROK_WAITING_PHASES = ("permission_prompt",)


def grok_home() -> str:
    """Grok's data dir; GROK_HOME overrides, default ~/.grok."""
    return os.path.expanduser(os.environ.get("GROK_HOME", "~/.grok"))


def is_grok_helper_process(cmd: str, argv: Optional[List[str]] = None) -> bool:
    """True for `grok` invocations that are not an interactive TUI session.

    Two classes: CLI verbs, identified by an exact argv[1] match, and
    headless/info-only runs, identified by an exact flag token anywhere in the
    scanned argv. Exact token matching only — never substring or prefix
    matching, so `grok "fix the agent loop"` stays a session.
    """
    tokens = list(argv) if argv is not None else cmd.split()
    if len(tokens) < 2 or os.path.basename(tokens[0]) != "grok":
        return False
    rest = tokens[1:1 + GROK_ARG_SCAN_LIMIT]
    if rest[0] in GROK_HELPER_SUBCOMMANDS:
        return True
    return any(tok in GROK_NON_INTERACTIVE_FLAGS for tok in rest)


def grok_argv_has_cwd_override(argv: Optional[List[str]]) -> bool:
    """True when the invocation passes `--cwd`, so /proc cwd != session cwd."""
    for tok in (argv or [])[:GROK_ARG_SCAN_LIMIT]:
        if tok == "--cwd" or tok.startswith("--cwd="):
            return True
    return False


class _GrokBudget:
    """Per-fetch-cycle read budget and memo for Grok session files.

    The bar collector re-runs agent_ctl.py every few seconds against whatever
    exists under $GROK_HOME, so a single tick must never become unbounded work:
    these counters cap the total bytes read and the number of file/dir
    operations, and parsed JSON is memoized by (path, mtime, size) so a large
    session tree costs one read per change rather than one per card. Counters
    reset at the start of every fetch_all_agents() call.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.bytes_read = 0
        self.ops = 0
        # Parsed-JSON memo keyed by (path, inode, mtime_ns, size, cap), plus
        # path-level memos so resolving several cards against one session tree
        # inside a tick does not re-walk and re-stat every group directory: the
        # trust cache holds the verdict per absolute path, the group list and the
        # group -> `.cwd` mapping are built once. All stay bounded because every
        # cache miss pays the op budget.
        self.cache: Dict[Tuple[str, int, int, int, int, int], Any] = {}
        self.trusted: Dict[str, bool] = {}
        self.group_dirs: Optional[List[str]] = None
        self.group_cwd: Dict[str, Optional[str]] = {}
        self.marker_bytes = 0

    def exhausted(self) -> bool:
        return self.bytes_read > GROK_CYCLE_MAX_BYTES or self.ops > GROK_CYCLE_MAX_OPS

    def spend(self, nbytes: int, ops: int = 1) -> bool:
        self.bytes_read += max(0, int(nbytes))
        self.ops += max(0, int(ops))
        return not self.exhausted()

    def get(self, key: Tuple[str, int, int, int, int, int]) -> Any:
        # Touch on hit so eviction is LRU rather than FIFO: with a FIFO, a working
        # set larger than the cache re-reads files on every look-up.
        if key not in self.cache:
            return None
        value = self.cache.pop(key)
        self.cache[key] = value
        return value

    def has(self, key: Tuple[str, int, int, int, int, int]) -> bool:
        return key in self.cache

    def store(self, key: Tuple[str, int, int, int, int, int], value: Any) -> Any:
        # Evict the oldest entry rather than refusing to store: a machine with
        # more sessions than the cache holds would otherwise re-read and re-parse
        # the same files on every lookup, which is exactly what exhausts the byte
        # budget on the machines this memo exists to protect.
        while len(self.cache) >= GROK_CACHE_MAX_ENTRIES:
            try:
                self.cache.pop(next(iter(self.cache)))
            except (StopIteration, KeyError):
                break
        self.cache[key] = value
        return value


_GROK_BUDGET = _GrokBudget()


def grok_trusted_path(path: str) -> bool:
    """True when `path` sits inside GROK_HOME with no symlinked or foreign component.

    The plugin only ever *reads* Grok session data, so a path that is a symlink,
    owned by another user or group/world-writable is never trusted: enrichment
    degrades to "no card / no detail" instead of following a redirect. (Same
    standard the Claude status-dir hardening applies to its write path.)
    Verdicts are memoized for the duration of one fetch cycle — the op budget
    bounds how many distinct paths can be walked, so the memo cannot grow past
    that.
    """
    if _GROK_BUDGET.exhausted():
        return False
    try:
        target = os.path.abspath(path)
    except (OSError, ValueError):
        return False
    cached = _GROK_BUDGET.trusted.get(target)
    if cached is not None:
        return cached
    verdict = _grok_trusted_path_uncached(target)
    _GROK_BUDGET.trusted[target] = verdict
    return verdict


def _grok_trusted_path_uncached(target: str) -> bool:
    """Walk every component of an absolute path up to (and including) GROK_HOME."""
    home = os.path.abspath(grok_home())
    if target != home and not target.startswith(home + os.sep):
        return False
    uid = os.getuid()
    current = target
    try:
        while True:
            st = os.lstat(current)
            if stat.S_ISLNK(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o022):
                return False
            if not _GROK_BUDGET.spend(0, 1):
                return False
            if current == home:
                return True
            parent = os.path.dirname(current)
            if parent == current:
                return False
            current = parent
    except (OSError, ValueError):
        return False


def _grok_fd_within_home(fd: int) -> bool:
    """Containment check on the opened fd's real target, not on a pre-open path."""
    try:
        resolved = os.path.realpath(f"/proc/self/fd/{fd}")
    except (OSError, ValueError):
        return False
    home = os.path.realpath(grok_home())
    return resolved == home or resolved.startswith(home + os.sep)


# O_NONBLOCK is not decoration: the file type is only known *after* the open, so
# without it opening a FIFO (or device node) planted under $GROK_HOME blocks
# until a writer appears — turning a hostile file into a wedged collector tick
# instead of a "no detail" card. It is a no-op for regular files.
_GROK_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _grok_open_verified(path: str, max_size: Optional[int] = None, marker: bool = False, whole: bool = False) -> Optional[int]:
    """Open a trusted Grok file and return a verified fd, or None.

    One place owns the security-critical steps: the trust walk on the path, the
    O_NOFOLLOW|O_NONBLOCK open, and fd-level verification (regular file, current
    owner, single link, optional size cap, containment in $GROK_HOME). With
    `whole=True` the file must also fit in the budget it is charged to — a
    truncated prefix must never be mistaken for the file itself. The caller owns
    closing the fd.
    """
    if _GROK_BUDGET.exhausted() or not grok_trusted_path(path):
        return None
    try:
        fd = os.open(path, _GROK_OPEN_FLAGS)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink > 1:
            raise OSError("not a regular, owned, single-link file")
        if max_size is not None and st.st_size > max_size:
            raise OSError("file larger than the allowed size")
        if whole:
            allowance = (GROK_MARKER_MAX_TOTAL_BYTES - _GROK_BUDGET.marker_bytes) if marker else _grok_allowance()
            if allowance <= 0 or st.st_size > allowance:
                raise OSError("remaining budget cannot cover the whole file")
        if not _grok_fd_within_home(fd):
            raise OSError("not contained in GROK_HOME")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None
    return fd


def _grok_allowance() -> int:
    """Bytes still available in this cycle's read budget (<= 0 when spent)."""
    return GROK_CYCLE_MAX_BYTES - _GROK_BUDGET.bytes_read


def _grok_read_at(fd: int, offset: int, length: int, marker: bool = False) -> Optional[bytes]:
    """Read `length` bytes at `offset` from a verified fd.

    Reads are charged to the cycle budget and can never take it over the ceiling.
    `marker=True` charges the separate marker allowance instead, so a tree full of
    large `.cwd` markers cannot starve real session reads.
    """
    if marker:
        allowance = GROK_MARKER_MAX_TOTAL_BYTES - _GROK_BUDGET.marker_bytes
    else:
        allowance = _grok_allowance()
    if allowance <= 0 or length <= 0:
        return None
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        data = os.read(fd, min(length, allowance))
    except (OSError, ValueError):
        return None
    if not data:
        return b""
    if marker:
        _GROK_BUDGET.marker_bytes += len(data)
    elif not _GROK_BUDGET.spend(len(data)):
        return None
    return data


def grok_read_bytes(path: str, max_bytes: int) -> Optional[bytes]:
    """Read a whole trusted Grok file, refusing anything larger than `max_bytes`.

    The opened fd is what gets verified (see _grok_open_verified), so a symlink
    swapped in after the path check cannot redirect the read and a FIFO cannot
    block it. Returns None — never raises — whenever anything is off.
    """
    fd = _grok_open_verified(path, max_size=max_bytes, whole=True)
    if fd is None:
        return None
    try:
        return _grok_read_at(fd, 0, max_bytes)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def grok_read_marker_bytes(path: str) -> Optional[bytes]:
    """Read a whole `.cwd` marker against the marker allowance.

    Whole-file only: a marker read that the remaining allowance would truncate is
    refused, because a truncated marker is a wrong path and would be accepted as a
    breadcrumb or a group match.
    """
    if _GROK_BUDGET.exhausted() or _GROK_BUDGET.marker_bytes >= GROK_MARKER_MAX_TOTAL_BYTES:
        return None
    fd = _grok_open_verified(path, max_size=GROK_CWD_MARKER_MAX_BYTES, marker=True, whole=True)
    if fd is None:
        return None
    try:
        return _grok_read_at(fd, 0, GROK_CWD_MARKER_MAX_BYTES, marker=True)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def grok_read_last_lines(path: str, max_lines: int = 200, chunk_bytes: int = GROK_JSONL_TAIL_BYTES, max_total: int = GROK_JSONL_MAX_LINE_BYTES) -> Optional[bytes]:
    """Read the tail of a trusted JSONL file backwards until `max_lines` lines.

    Chunks are read from the end and each is charged once — no window is re-read —
    so the byte cost is proportional to what is actually needed. A single very
    long line widens the read one chunk at a time up to `max_total`; a line larger
    than that absolute ceiling is dropped (documented limit) rather than parsed
    from a fragment. The returned bytes may start mid-line; callers drop that
    first fragment.
    """
    fd = _grok_open_verified(path)
    if fd is None:
        return None
    try:
        try:
            size = os.fstat(fd).st_size
        except OSError:
            return b""
        parts: List[bytes] = []
        total = 0
        newlines = 0
        pos = size
        while pos > 0 and total < max_total and newlines <= max_lines:
            allowance = _grok_allowance()
            if allowance <= 0:
                break
            # Clamp the WINDOW before computing the offset: this reader walks
            # backwards, so a length-clamped read would hand back the oldest bytes
            # of the window instead of the newest, silently losing the events that
            # decide the card's status.
            take = min(chunk_bytes, pos, max_total - total, allowance)
            if take <= 0:
                break
            data = _grok_read_at(fd, pos - take, take)
            if data is None or not data:
                break
            parts.append(data)
            total += len(data)
            pos -= len(data)
            newlines += data.count(b"\n")
        if not parts:
            return b""
        return b"".join(reversed(parts))
    finally:
        try:
            os.close(fd)
        except OSError:
            pass



def grok_read_json(path: str, max_bytes: int) -> Any:
    """Parsed JSON from a trusted Grok file, or None. Never raises."""
    raw = grok_read_bytes(path, max_bytes)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return None


def grok_read_json_cached(path: str, max_bytes: int) -> Any:
    """grok_read_json memoized per (path, inode, mtime, size, cap) for one cycle."""
    if _GROK_BUDGET.exhausted():
        return None
    try:
        st = os.stat(path)
        key = (path, int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size), int(max_bytes))
    except (OSError, ValueError):
        return None
    if _GROK_BUDGET.has(key):
        return _GROK_BUDGET.get(key)
    return _GROK_BUDGET.store(key, grok_read_json(path, max_bytes))


def grok_is_regular_file(path: str) -> bool:
    """True for a trusted regular, single-link file — never follows a symlink.

    Used wherever the code decides "this is a session / this stream exists":
    os.path.isfile()/exists() follow symlinks and would accept a planted link
    even though the guarded reader then refuses its contents.
    """
    if _GROK_BUDGET.exhausted() or not grok_trusted_path(path):
        return False
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def grok_listdir(path: str, max_entries: int = GROK_MAX_GROUP_ENTRIES) -> List[str]:
    """Bounded, trusted, sorted directory listing; [] when untrusted or over budget."""
    if _GROK_BUDGET.exhausted() or not grok_trusted_path(path):
        return []
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return []
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or not _GROK_BUDGET.spend(0, 1):
        return []
    names: List[str] = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                names.append(entry.name)
                if len(names) >= max_entries:
                    break
    except (OSError, ValueError):
        return []
    return sorted(names)


def grok_session_is_subagent(session_dir: str) -> bool:
    """Skip forked subagent sessions so the parent card is not counted twice."""
    summary = grok_read_json_cached(os.path.join(session_dir, "summary.json"), GROK_SUMMARY_MAX_BYTES)
    if not isinstance(summary, dict):
        return False
    # session_kind is the reliable flag (agent_name is the role, e.g. general-purpose).
    for key in ("session_kind", "agent_name", "session_relationship"):
        val = str(summary.get(key) or "")
        if val.startswith("subagent"):
            return True
    return False


def grok_sessions_root() -> str:
    """Grok's sessions root ($GROK_HOME/sessions)."""
    return os.path.join(grok_home(), "sessions")


def grok_group_dirs() -> List[str]:
    """Trusted group directories under the sessions root, bounded and sorted.

    Built once per fetch cycle: resolving several cards against one session tree
    would otherwise re-list and re-stat every group directory each time and burn
    the op budget.
    """
    if _GROK_BUDGET.group_dirs is not None:
        return _GROK_BUDGET.group_dirs
    root = grok_sessions_root()
    groups: List[str] = []
    for name in grok_listdir(root, GROK_MAX_GROUP_DIRS):
        if len(groups) >= GROK_MAX_GROUP_DIRS:
            break
        path = os.path.join(root, name)
        if grok_trusted_path(path):
            groups.append(path)
    _GROK_BUDGET.group_dirs = groups
    return groups


def grok_group_dir_for_name(encoded: str) -> Optional[str]:
    """Map an encoded cwd name to a real group directory, refusing dot components.

    quote(cwd, safe="") deliberately leaves '.' unescaped, so a roster cwd of
    '.' or '..' would otherwise resolve to the sessions root or to GROK_HOME
    itself. The candidate must be a direct child of the sessions root.
    """
    if not encoded or encoded in (".", "..") or "/" in encoded or os.sep in encoded:
        return None
    root = os.path.abspath(grok_sessions_root())
    candidate = os.path.abspath(os.path.join(root, encoded))
    if os.path.dirname(candidate) != root:
        return None
    return candidate


def grok_session_dir_for_id(cwd: str, session_id: str) -> Optional[str]:
    """Resolve a live session's directory from its (uuid) session id.

    The id — not the group name — is the reliable key. The encoded-cwd fast path
    short-circuits when it works; the bounded group scan then finds the session
    whatever Grok called the group, including the slug+hash group it uses when
    the encoded cwd exceeds 255 bytes (documented layout), and regardless of
    whether our encoder matches Grok's byte for byte.
    """
    if not GROK_SESSION_ID_RE.match(session_id or ""):
        return None
    root = grok_sessions_root()
    if cwd:
        encoded_names: List[str] = []
        try:
            for value in (cwd, os.path.realpath(cwd)):
                encoded = quote(value, safe="")
                if encoded not in encoded_names:
                    encoded_names.append(encoded)
        except (OSError, ValueError):
            encoded_names = []
        for encoded in encoded_names:
            group = grok_group_dir_for_name(encoded)
            if not group:
                continue
            candidate = os.path.join(group, session_id)
            if grok_is_regular_file(os.path.join(candidate, "summary.json")):
                return candidate
    for group in grok_group_dirs():
        candidate = os.path.join(group, session_id)
        if grok_is_regular_file(os.path.join(candidate, "summary.json")):
            return candidate
    return None


def grok_active_session_for_pid(pid: int) -> Optional[str]:
    """Map a live grok PID to its session directory via active_sessions.json.

    The roster is read-only input: a row only counts when its pid is this live
    process, its session_id passes the uuid check, and the resolved directory is
    inside the trusted tree. Anything else is dropped rather than guessed at.
    """
    if pid <= 1 or not os.path.exists(f"/proc/{pid}"):
        return None
    rows = grok_read_json_cached(os.path.join(grok_home(), "active_sessions.json"), GROK_ROSTER_MAX_BYTES)
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            row_pid = int(row.get("pid"))
        except (TypeError, ValueError, OverflowError):
            continue
        if row_pid != pid:
            continue
        session_id = str(row.get("session_id") or "")
        cwd = str(row.get("cwd") or "")
        if not GROK_SESSION_ID_RE.match(session_id):
            continue
        session_dir = grok_session_dir_for_id(cwd, session_id)
        if session_dir and not grok_session_is_subagent(session_dir):
            return session_dir
    return None


def grok_summary_mtime(session_dir: str) -> float:
    """summary.json mtime of a session dir (0.0 when it is not a plain file).

    lstat, not getmtime: a symlinked summary.json that every reader refuses must
    not contribute its target's mtime to the newest-first ordering.
    """
    try:
        st = os.lstat(os.path.join(session_dir, "summary.json"))
    except (OSError, ValueError):
        return 0.0
    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        return 0.0
    return float(st.st_mtime)


def grok_group_cwd_marker(group_dir: str) -> Optional[str]:
    """The absolute cwd recorded in a group's `.cwd` marker file, or None.

    Grok writes this marker only for groups whose name is a slug+hash, i.e. when
    the URL-encoded path exceeded 255 bytes. The file's contents are untrusted
    text — a local file can hold anything — so they are flattened, redacted and
    capped before use, and only a value that actually looks like an absolute path
    is accepted. The marker is never used to build a path, and the mapping is
    memoized for the cycle, which is also what keeps a 512-group scan inside the
    op budget.
    """
    if group_dir in _GROK_BUDGET.group_cwd:
        return _GROK_BUDGET.group_cwd[group_dir]
    recorded = None
    marker = grok_read_marker_bytes(os.path.join(group_dir, ".cwd"))
    if marker is not None:
        text = grok_clean_detail(marker.decode("utf-8", errors="replace"), GROK_CWD_MARKER_MAX_BYTES)
        # A marker is only ever a path: absolute, with no space or control byte
        # left in it after cleaning. Anything else is dropped rather than rendered
        # as "the repo path".
        if text.startswith("/") and " " not in text:
            recorded = text
    _GROK_BUDGET.group_cwd[group_dir] = recorded
    return recorded


def grok_group_cwd(group_dir: str) -> str:
    """The working directory a session group belongs to.

    Prefers the `.cwd` marker and falls back to the decoded group name, which is
    how Grok names groups for ordinary (short) paths.
    """
    recorded = grok_group_cwd_marker(group_dir)
    if recorded:
        return recorded
    try:
        return unquote(os.path.basename(group_dir))
    except Exception:
        return ""


def grok_sessions_for_cwd(cwd: str) -> List[str]:
    """Session directories for a cwd, best-first (encoded group, then markers).

    Two group-naming schemes are covered: the URL-encoded cwd (literal and
    realpath forms) and slug+hash groups whose `.cwd` marker names this cwd. The
    encoded name is deterministic, so it is tried first and, when it yields a
    session, the marker scan is skipped entirely: marker contents are
    attacker-controllable text, and a group that merely claims this cwd must never
    outrank the real one or spend the budget its summary/events reads need. For the
    same reason the number of marker-matched groups enumerated per cwd is capped.
    """
    if not cwd:
        return []
    wanted = [cwd]
    try:
        real = os.path.realpath(cwd)
    except (OSError, ValueError):
        real = ""
    if real and real not in wanted:
        wanted.append(real)

    fast_folders: List[str] = []
    for value in wanted:
        try:
            folder = grok_group_dir_for_name(quote(value, safe=""))
        except (OSError, ValueError):
            folder = None
        if folder and folder not in fast_folders:
            fast_folders.append(folder)

    found: List[str] = []
    for folder in fast_folders:
        for name in grok_listdir(folder):
            path = os.path.join(folder, name)
            if grok_is_regular_file(os.path.join(path, "summary.json")) and not grok_session_is_subagent(path):
                found.append(path)
    if found:
        found.sort(key=grok_summary_mtime, reverse=True)
        return found

    # Fallback: groups whose `.cwd` marker claims this cwd (the slug+hash layout
    # Grok uses for very long paths). Marker content is local file text, so a group
    # that merely claims the directory must not crowd out the real session. Two
    # rules keep that true: groups are ranked by the newest session they hold, and
    # only sessions that actually pass the filters count — a group that yields
    # nothing (empty, or subagent-only) never consumes the collection budget, so a
    # pile of claimants cannot bury the real session behind the cap.
    candidates: List[Tuple[float, str]] = []
    for group in grok_group_dirs():
        if group in fast_folders or grok_group_cwd(group) not in wanted:
            continue
        newest = max(
            (grok_summary_mtime(os.path.join(group, name)) for name in grok_listdir(group)),
            default=0.0,
        )
        candidates.append((newest, group))
    candidates.sort(reverse=True)

    found: List[str] = []
    for _, group in candidates:
        if len(found) >= GROK_MAX_CWD_SESSIONS:
            break
        # Newest-first *before* truncating: taking the first N in name order would
        # keep whichever sessions happen to sort first, not the freshest ones.
        ranked = [n for n in grok_listdir(group) if grok_is_regular_file(os.path.join(group, n, "summary.json"))]
        ranked.sort(key=lambda n: grok_summary_mtime(os.path.join(group, n)), reverse=True)
        for name in ranked[:GROK_MAX_MATCHED_SESSIONS]:
            path = os.path.join(group, name)
            if grok_session_is_subagent(path):
                continue
            found.append(path)
            if len(found) >= GROK_MAX_CWD_SESSIONS:
                break
    found.sort(key=grok_summary_mtime, reverse=True)
    return found


def _iter_jsonl_tail(path: str, max_lines: int = 200) -> List[Dict[str, Any]]:
    """Parsed events from the tail of a trusted Grok JSONL file (newest kept).

    The tail is read backwards in chunks until `max_lines` lines are covered (or
    the 512 KiB ceiling is reached), so a decisive event larger than a single
    chunk is still parsed rather than truncated into a fragment. Lines are parsed
    whole and only the newest `max_lines` non-empty ones are returned.
    """
    raw = grok_read_last_lines(path, max_lines=max_lines)
    if not raw:
        return []
    lines = [line.strip() for line in raw.decode("utf-8", errors="replace").split("\n")]
    entries: List[Dict[str, Any]] = []
    for line in [line for line in lines if line][-max_lines:]:
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def grok_clean_detail(text: str, max_len: int = 200) -> str:
    """Redact, flatten and cap an event-supplied detail line for the UI.

    events.jsonl is agent-written content like every other detail source, so it
    takes the same secret-redaction pass every other detail does — a tool name
    is normally harmless, but nothing here may leak a token into an always-on
    bar just because it arrived in the wrong field. C0/C1 control bytes are
    dropped as well: clean_ansi() only understands CSI/Fe sequences, so an OSC or
    a bare BEL would otherwise survive into a Text element.
    """
    cleaned = clean_ansi(str(text or ""))
    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", cleaned)
    return " ".join(redact_secrets(cleaned).split())[:max_len]


def grok_phase_detail(phase: str) -> str:
    """Human-readable detail text for a Grok phase name."""
    if phase == "waiting_for_model":
        return "Thinking…"
    if phase == "streaming_reasoning":
        return "Reasoning…"
    if phase == "tool_execution":
        return "Running tool"
    return "Generating response…"


def extract_grok_task_from_session(
    session_dir: str,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """Read a Grok session directory.

    Returns (latest_user_prompt, detail_text, model_name, status_override, has_question).
    Status comes from a bounded tail of events.jsonl; the title/model from summary.json
    plus the last real user line in chat_history.jsonl.
    """
    if not session_dir or not grok_trusted_path(session_dir):
        return None, None, None, None, False

    model_name = None
    latest_user_prompt = None
    last_turn_summary = None
    summary_path = os.path.join(session_dir, "summary.json")
    summary = grok_read_json_cached(summary_path, GROK_SUMMARY_MAX_BYTES)
    if isinstance(summary, dict):
        # The model id is file-supplied text like every other field, so it takes
        # the same flatten/redact/cap pass before it reaches the model chip.
        model_name = grok_clean_detail(clean_model_name(summary.get("current_model_id") or ""), 120)
        title = summary.get("generated_title") or summary.get("session_summary") or ""
        if isinstance(title, str) and title.strip():
            latest_user_prompt = grok_clean_detail(clean_user_prompt(title), 300)
        turn = summary.get("last_turn_summary")
        if isinstance(turn, str) and turn.strip():
            last_turn_summary = grok_clean_detail(extract_first_line(turn), 200)

    history_path = os.path.join(session_dir, "chat_history.jsonl")
    if grok_is_regular_file(history_path):
        for entry in reversed(_iter_jsonl_tail(history_path)):
            if entry.get("type") != "user":
                continue
            if entry.get("synthetic_reason"):
                continue
            content = entry.get("content")
            raw = content if isinstance(content, str) else ""
            cleaned = grok_clean_detail(clean_user_prompt(raw), MAX_PROMPT_CHARS)
            if cleaned and not is_system_wrapper(cleaned):
                latest_user_prompt = cleaned
                break

    # Event state is folded in log order so the LAST event wins: a tool that
    # started after a permission prompt means "working" (not "waiting"), and a
    # stale permission_prompt phase cannot mask the tool that is running now.
    pending_tool: Optional[str] = None
    pending_permission: Optional[str] = None
    phase: Optional[str] = None
    turn_open = False
    turn_finished = False
    events_path = os.path.join(session_dir, "events.jsonl")
    if grok_is_regular_file(events_path):
        for entry in _iter_jsonl_tail(events_path):
            et = entry.get("type")
            if et == "turn_started":
                turn_open = True
                turn_finished = False
                pending_tool = None
                pending_permission = None
                phase = "waiting_for_model"
            elif et == "turn_ended":
                turn_open = False
                turn_finished = True
                pending_tool = None
                pending_permission = None
                phase = None
            elif et == "phase_changed":
                value = entry.get("phase")
                if isinstance(value, str):
                    phase = value
            elif et == "tool_started":
                pending_tool = str(entry.get("tool_name") or "tool")
                pending_permission = None
                phase = "tool_execution"
            elif et == "tool_completed":
                pending_tool = None
            elif et == "permission_requested":
                pending_permission = str(entry.get("tool_name") or "tool")
                pending_tool = None
            elif et == "permission_resolved":
                pending_permission = None
                # Auto-allowed asks leave phase=permission_prompt behind; the
                # turn is no longer waiting on the user.
                if phase in GROK_WAITING_PHASES:
                    phase = "tool_execution" if pending_tool else "waiting_for_model"

    status_override = None
    detail = None
    has_question = False
    if pending_permission:
        status_override = "waiting"
        detail = grok_clean_detail(f"Permission: {pending_permission}")
        has_question = True
    elif pending_tool in GROK_WAITING_TOOLS:
        status_override = "waiting"
        detail = "Waiting for input"
        has_question = True
    elif pending_tool:
        status_override = "working"
        detail = grok_clean_detail(f"Running: {pending_tool}")
    elif phase in GROK_WORKING_PHASES:
        status_override = "working"
        detail = grok_phase_detail(phase)
    elif phase in GROK_WAITING_PHASES:
        status_override = "waiting"
        detail = "Waiting for permission"
        has_question = True
    elif turn_open:
        status_override = "working"
        detail = "Thinking…"
    elif turn_finished:
        status_override = "completed"
        detail = last_turn_summary or "Task completed"
    else:
        status_override = "idle"
        detail = "Ready for prompt"

    return latest_user_prompt, detail, model_name or "", status_override, has_question


def is_valid_agent_process(pid: int) -> bool:
    """Validate that a PID actually corresponds to an active AI agent process before signaling."""
    if pid <= 1:
        return False
    info = get_process_info(pid)
    if not info or not info.get("cmd"):
        return False
    cmd = info["cmd"]
    tokens = cmd.split()
    first = os.path.basename(tokens[0]) if tokens else ""
    argv = info.get("argv")
    # The OpenCode service child is a helper, not a session: it must not be
    # killable as an agent (issue #44).
    if first == "opencode" and is_opencode_service_process(cmd, argv):
        return False
    if first == "grok" and not is_grok_helper_process(cmd, argv):
        return True
    if first in ("omp", "pi", "claude", "codex", "opencode", "cline", "cursor", "agy") and not is_claude_helper_process(cmd, argv):
        return True
    if first in ("python", "python3") and is_hermes_cli_process(cmd):
        return True
    # The desktop app, by executable name only: a substring test over the whole
    # cmdline accepted any process with the word 'Hermes' anywhere in its argv
    # (a path, a comment, an argument) and let the Kill button SIGTERM it.
    if first in ("hermes", "hermes-desktop", "Hermes"):
        return True
    return False


def get_process_info(pid: int) -> Optional[Dict[str, Any]]:
    """Robustly parse /proc/<pid>/stat and cmdline."""
    try:
        proc_dir = f"/proc/{pid}"
        if not os.path.exists(proc_dir):
            return None
        with open(f"{proc_dir}/stat", "r") as sf:
            content = sf.read()
            last_paren = content.rfind(")")
            if last_paren == -1:
                return None
            fields = content[last_paren + 1:].split()
            state = fields[0]
            ppid = int(fields[1])
            tty_nr = int(fields[4])
        with open(f"{proc_dir}/cmdline", "rb") as cf:
            raw_cmdline = cf.read().decode("utf-8", errors="replace")
        # Exact argv elements (cmdline is NUL-separated). Empty string = zombie.
        # `argv` preserves boundaries; `cmd` keeps the legacy space-joined form
        # for substring checks (argv elements may themselves contain spaces).
        argv = [a for a in raw_cmdline.split("\x00") if a != ""]
        cmd = " ".join(argv).strip()
        cwd = os.path.realpath(f"{proc_dir}/cwd")
        return {"pid": pid, "ppid": ppid, "tty": tty_nr, "state": state, "cmd": cmd, "cwd": cwd, "argv": argv}
    except Exception:
        return None


def get_herdr_server_pids() -> List[int]:
    """Find PID(s) of running Herdr server and client instances.

    Both generations count: a 0.9 `herdr server` and a 0.1 `herdr-core
    serve`/`hold` own the terminals whose agents must not also surface as
    standalone terminal cards.
    """
    pids = []
    for p in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(p))
            info = get_process_info(pid)
            if info and (
                "herdr server" in info["cmd"]
                or info["cmd"] == "herdr"
                or "herdr --session" in info["cmd"]
                or "herdr-core serve" in info["cmd"]
                or "herdr-core hold" in info["cmd"]
            ):
                pids.append(pid)
        except Exception:
            continue
    return pids


def get_process_ancestors(pid: int, max_depth: int = 20) -> List[Dict[str, Any]]:
    """Return ordered list of ancestor process info dictionaries up to PID 1."""
    ancestors = []
    curr = pid
    visited = set()
    depth = 0
    while curr > 1 and curr not in visited and depth < max_depth:
        visited.add(curr)
        depth += 1
        info = get_process_info(curr)
        if not info or info["ppid"] <= 0:
            break
        ancestors.append(info)
        curr = info["ppid"]
    return ancestors


def get_process_start_time(pid: int) -> float:
    """Extract process start time in epoch seconds."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read().split()
        starttime_ticks = int(stat[21])
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime"):
                    btime = int(line.split()[1])
                    break
        clock_ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        return btime + (starttime_ticks / clock_ticks)
    except Exception:
        return 0.0


def get_process_hermes_home(pid: int) -> Optional[str]:
    """Read non-secret HERMES_HOME marker for one local process."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as ef:
            for item in ef.read(64 * 1024).split(b"\x00"):
                if item.startswith(b"HERMES_HOME="):
                    value = item.split(b"=", 1)[1].decode("utf-8", errors="replace").strip()
                    return os.path.realpath(os.path.expanduser(value)) if value else None
    except Exception:
        pass
    return None


def get_process_open_session(pid: int) -> Optional[str]:
    """Inspect open file descriptors of a process for active session files."""
    try:
        for fd in glob.glob(f"/proc/{pid}/fd/*"):
            try:
                target = os.readlink(fd)
                if ".jsonl" in target and os.path.exists(target):
                    return target
            except Exception:
                continue
    except Exception:
        pass
    return None


# Only a status from the known vocabulary carrying a fresh timestamp is trusted,
# so a malformed, foreign or stale file can never reach the UI. Freshness matters
# because a session killed with SIGKILL never fires SessionEnd, and its last
# "working" would otherwise stick around forever. The detail line is
# hook-supplied free text (a tool name, a permission prompt), so it runs through
# the same first-line and secret-redaction pass as every other agent detail.
def read_claude_hook_status(
    pid: int,
    ancestor_uids: Sequence[int] = (os.geteuid(), 0),
) -> Optional[Dict[str, str]]:
    """Read one Claude hook status file through the strict confined reader.

    The hook writes these files with mktemp+mv (0600), but this side must not
    trust that: a same-user process could plant a symlink or a FIFO at the
    watched path. The strict profile enforces the checks on the HANDLE we
    actually read — O_NOFOLLOW|O_NONBLOCK, fstat, samestat, /proc/self/fd
    containment, owner-only mode and a byte ceiling — closes the TOCTOU window
    the old islink/stat-then-plain-open sequence left open, and rejects a
    future-dated or non-finite timestamp.

    `ancestor_uids` is the injectable trust anchor (same contract as the Pi
    session reader and `resolve_orca_cli`): a bwrap user namespace maps root to
    another uid, so a caller that knows the sandbox shape can pass that uid
    instead of the guard being weakened. Production passes nothing.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    path = os.path.join(CLAUDE_HOOK_STATUS_DIR, f"{pid}.json")
    try:
        text = read_confined_text(
            "claude-status", path,
            roots=[os.path.realpath(CLAUDE_HOOK_STATUS_DIR)],
            ancestor_uids=ancestor_uids,
        )
    except Exception:
        return None
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    status = data.get("status")
    if status not in CLAUDE_HOOK_STATUSES:
        return None
    updated = data.get("updated")
    now = time.time()
    if (isinstance(updated, bool) or not isinstance(updated, (int, float))
            or not math.isfinite(updated)
            or updated > now + CLAUDE_HOOK_STATUS_MAX_AGE
            or now - updated > CLAUDE_HOOK_STATUS_MAX_AGE):
        return None
    detail = data.get("detail")
    return {
        "status": status,
        "detail": extract_first_line(clean_ansi(detail)) if isinstance(detail, str) else "",
    }


def _agent_sessions_dir(agent_type: str) -> Optional[str]:
    """Root of the OMP JSONL session tree.

    Pi has its own root and a stricter descriptor-based reader (`_pi_*`); it
    must never fall through this raw-path helper.
    """
    if agent_type == "omp":
        return OMP_SESSIONS_DIR
    return None


# OpenCode keeps its session state in one SQLite database under its own data
# root. The live TUI owns that DB and its WAL, so the collector only ever
# reads: descriptor opened O_NOFOLLOW, connected through /proc/self/fd, with
# PRAGMA query_only. The reader never writes the DB, but SQLite's read-only WAL
# connection can create the DB's -wal/-shm sidecars if they are missing.
OPENCODE_DB_PATH = os.path.expanduser("~/.local/share/opencode/opencode.db")
OPENCODE_DB_TABLE = "session_v2"
OPENCODE_COMPLETED_WINDOW_MS = 30 * 60 * 1000
OPENCODE_SESSION_LIMIT = 8
OPENCODE_MAX_SESSION_LIMIT = 32
OPENCODE_MODEL_MAX_CHARS = 80  # display cap for the card's model chip

OPENCODE_SESSION_COLUMNS = (
    "id", "parent_id", "directory", "title", "model", "permission",
    "time_busy", "time_idle", "idle_outcome", "time_suspended",
    "time_updated",
)


def opencode_session_ref(session_id: str) -> str:
    """Stable card/session key for one OpenCode session row."""
    return f"opencode://{session_id}"


# OpenCode options that consume the next argv token. Knowing which tokens
# are values keeps a prompt that reads like a flag from becoming a binding.
_OPENCODE_ARGV_VALUE_FLAGS = (
    "--session", "-s", "--prompt", "-p", "--server", "--log-level",
    "--completions",
)


def opencode_session_id_from_argv(argv: Optional[Sequence[str]]) -> Optional[str]:
    """The session id this OpenCode process itself named, or None.

    `session_v2` has no process column, and OpenCode writes nothing per-pid to
    disk, so a directory's newest row is not identity: every TUI in that
    directory can have written it, and which one gets it then depends only on
    the order the scan reaches the processes. The one statement about identity
    that belongs to a single process is its own command line, where
    `--session <id>` / `-s <id>` names the session it was told to run (OpenCode
    creates that id if it does not exist yet).

    `--continue` / `-c` deliberately yields None: OpenCode resolves "the last
    session for this directory" itself, so the id is a cwd-derived guess and
    must never become a card binding.
    """
    if not argv or not isinstance(argv, (list, tuple)):
        return None
    found: Optional[str] = None
    index = 0
    while index < len(argv):
        token = argv[index]
        if not isinstance(token, str):
            index += 1
            continue
        if token == "--":
            break
        name, _, inline = token.partition("=")
        if name in ("--session", "-s"):
            if inline:
                found = inline
                index += 1
                continue
            if index + 1 < len(argv):
                value = argv[index + 1]
                if isinstance(value, str) and value:
                    found = value
                    index += 2
                    continue
            index += 1
            continue
        if name in _OPENCODE_ARGV_VALUE_FLAGS:
            index += 2 if not inline else 1
            continue
        index += 1
    return found


def _opencode_confined_db_path(db_path: str) -> Optional[str]:
    """Resolve the DB to a real path strictly inside the validated home.

    `OPENCODE_DB_PATH` used to be an unchecked expanduser() result. A home
    whose `.local/share/opencode` is a symlink, or a DB reached through an
    untrusted ancestor, must not be read. confined_path() rejects the symlink,
    the ancestor chain, `..` and any realpath outside the home; the descriptor
    open in _opencode_open_db_fd() then re-checks the inode it actually reads.
    """
    own = os.getuid()
    trusted_uids: Sequence[int] = (own, 0)
    home = validated_home(own, trusted_uids)
    if not home:
        return None
    try:
        return confined_path(
            db_path, [home], trust_root="/", ancestor_uids=trusted_uids,
            uid=own, home=home)
    except (ConfinedFileError, OSError, ValueError):
        return None


def _opencode_open_db_fd(db_path: str) -> Optional[int]:
    """Open OpenCode's DB read-only and return a verified descriptor.

    Validating a name and then reopening it is a swap window: a same-uid
    writer can replace the file between the check and the read. The name is
    resolved through _opencode_confined_db_path() (validated home, no symlink,
    trusted ancestor chain), then opened once with O_NOFOLLOW|O_NONBLOCK and
    that same inode is checked with fstat. O_NONBLOCK is load-bearing: a FIFO
    planted at the path would otherwise block sqlite3.connect() forever. A
    symlink, a non-regular file, a hard-linked file, a file not owned by this
    uid, or a group/world-writable file is refused. The connection then uses
    /proc/self/fd/<fd>, so SQLite reads the inode that was validated. The
    connection only reads rows, but SQLite's read-only WAL connection may
    create the DB's -wal/-shm sidecars if they are absent.
    """
    real = _opencode_confined_db_path(db_path)
    if real is None:
        return None
    try:
        fd = os.open(real, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file")
        if st.st_uid != os.getuid():
            raise OSError("not owned by this user")
        if st.st_nlink != 1:
            raise OSError("hard-linked file")
        if st.st_mode & 0o022:
            raise OSError("writable by group or other")
        return fd
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _opencode_query(
    db_path: str, sql: str, params: Sequence[Any],
) -> List[Dict[str, Any]]:
    """Run one read-only query against OpenCode's DB; [] on any failure.

    The connection uses the validated descriptor, never the name, so the file
    cannot be swapped between validation and read. `query_only` refuses a
    write even if a later change tries one.
    """
    fd = _opencode_open_db_fd(db_path)
    if fd is None:
        return []
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:/proc/self/fd/{fd}?mode=ro", uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("PRAGMA query_only = ON;")
        cur.execute("PRAGMA busy_timeout = 300;")
        # A crafted DB owns its schema: refuse attacker-defined views/triggers.
        cur.execute("PRAGMA trusted_schema = OFF;")
        return [{key: row[key] for key in row.keys()}
                for row in cur.execute(sql, params)]
    except (sqlite3.Error, OSError, ValueError):
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def read_opencode_session_rows(
    directory: str,
    db_path: Optional[str] = None,
    min_updated_ms: Optional[int] = None,
    limit: int = OPENCODE_SESSION_LIMIT,
) -> List[Dict[str, Any]]:
    """Newest-first `session_v2` rows for one working directory.

    Child sessions (non-null `parent_id`) are work items inside a parent
    session, never a card of their own, so they are filtered in SQL and again
    while reading. Rows older than `min_updated_ms` are excluded; that filter
    is a reader capability, not an identity rule: a card's session is bound
    only by a session id the process itself names on its command line. Any
    failure -- missing, unreadable, non-SQLite, missing table/column, locked
    past the timeout -- yields no rows: the caller falls back to the process
    heuristic rather than crashing the collector.
    """
    if not directory or not isinstance(directory, str):
        return []
    try:
        limit_n = int(limit)
    except (TypeError, ValueError):
        limit_n = OPENCODE_SESSION_LIMIT
    limit_n = max(1, min(limit_n, OPENCODE_MAX_SESSION_LIMIT))
    min_ts: Optional[int] = None
    if min_updated_ms is not None:
        try:
            min_ts = int(min_updated_ms)
        except (TypeError, ValueError):
            min_ts = None

    sql = (
        "SELECT %s FROM %s WHERE directory = ? AND parent_id IS NULL"
        % (", ".join(OPENCODE_SESSION_COLUMNS), OPENCODE_DB_TABLE)
    )
    params: List[Any] = [directory]
    if min_ts is not None:
        sql += " AND time_updated >= ?"
        params.append(min_ts)
    # id is the tie-breaker so equal timestamps keep a stable order.
    sql += " ORDER BY time_updated DESC, id DESC LIMIT ?"
    params.append(limit_n)
    rows = _opencode_query(
        db_path if db_path is not None else OPENCODE_DB_PATH, sql, params)
    return [row for row in rows if row.get("parent_id") is None]


def read_opencode_session_by_id(
    session_id: str, db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """One parent session by id, or None. Child rows never resolve."""
    if not session_id or not isinstance(session_id, str):
        return None
    sql = (
        "SELECT %s FROM %s WHERE id = ? AND parent_id IS NULL LIMIT 1"
        % (", ".join(OPENCODE_SESSION_COLUMNS), OPENCODE_DB_TABLE)
    )
    rows = _opencode_query(
        db_path if db_path is not None else OPENCODE_DB_PATH, sql, [session_id])
    return rows[0] if rows and rows[0].get("parent_id") is None else None


def _opencode_timestamp(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def opencode_status_from_row(
    row: Dict[str, Any], now_ms: Optional[int] = None,
) -> Tuple[str, str, bool]:
    """Map one `session_v2` row to (status, detail, has_question).

    First match wins, and only the session's own columns are inputs:

    1. `permission` parses to a JSON **object** -> a pending ask is shown
       (`waiting`, PROMPT). A normal session stores a JSON **array** of
       allow/deny rules there, which is not an ask.
    2. `time_suspended` is at least as new as the last busy/idle stamp -> the
       session is parked (`idle`, "Session suspended").
    3. `time_busy` is newer than `time_idle` (or no idle stamp exists) ->
       (`working`, "Thinking…").
    4. Otherwise the last turn's `idle_outcome` decides: `failed` within
       30 minutes -> `error`; `succeeded` within 30 minutes -> `completed`;
       `interrupted` -> idle with its detail; anything else (or an outcome
       older than the window) -> idle, "Ready for prompt".
    """
    if not isinstance(row, dict):
        return "idle", "Ready for prompt", False

    permission = row.get("permission")
    if isinstance(permission, str):
        try:
            parsed_permission = json.loads(permission)
        except (TypeError, ValueError):
            parsed_permission = None
        if isinstance(parsed_permission, dict):
            return "waiting", "Waiting for permission", True

    busy = _opencode_timestamp(row.get("time_busy"))
    idle = _opencode_timestamp(row.get("time_idle"))
    suspended = _opencode_timestamp(row.get("time_suspended"))
    if suspended is not None and suspended >= max(busy or 0, idle or 0):
        return "idle", "Session suspended", False
    if busy is not None and (idle is None or busy > idle):
        return "working", "Thinking…", False
    if idle is None:
        return "idle", "Ready for prompt", False

    if now_ms is None:
        now = int(time.time() * 1000)
    else:
        now = _opencode_timestamp(now_ms) or int(time.time() * 1000)
    recent = 0 <= now - idle <= OPENCODE_COMPLETED_WINDOW_MS
    outcome = row.get("idle_outcome")
    if outcome == "failed" and recent:
        return "error", "Last turn failed", False
    if outcome == "succeeded" and recent:
        return "completed", "Task completed", False
    if outcome == "interrupted":
        return "idle", "Last turn interrupted", False
    return "idle", "Ready for prompt", False


def _opencode_model_name(row: Dict[str, Any]) -> str:
    """Extract the display model id from the session's `model` JSON."""
    raw = row.get("model")
    if not isinstance(raw, str):
        return ""
    model_id = raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        for key in ("id", "modelID", "model"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                model_id = value
                break
        else:
            model_id = ""
    elif isinstance(parsed, str):
        model_id = parsed
    return (clean_user_prompt(clean_model_name(model_id))[:OPENCODE_MODEL_MAX_CHARS]
            if model_id else "")


def extract_opencode_task_from_session(
    session_ref: str,
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """Card enrichment for one OpenCode session ref.

    Returns (title, detail_text, model_name, status_override, has_question),
    the same shape as the other session extractors. The row is re-read by id
    and must still be a parent session; a vanished or child row yields no
    enrichment so the card falls back to the process heuristic.
    """
    prefix = "opencode://"
    if not isinstance(session_ref, str) or not session_ref.startswith(prefix):
        return None, None, None, None, False
    row = read_opencode_session_by_id(session_ref[len(prefix):], db_path=db_path)
    if not row:
        return None, None, None, None, False
    title = row.get("title")
    user_goal = (clean_user_prompt(title)
                 if isinstance(title, str) and title.strip() else None)
    now_ms = None
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        now_ms = int(float(now) * 1000)
    status, detail, has_question = opencode_status_from_row(row, now_ms=now_ms)
    return user_goal, detail, _opencode_model_name(row), status, has_question


def _session_candidates_for_cwd(
    sessions_dir: str,
    cwd: str,
    fallback_any: bool = False,
) -> List[str]:
    """OMP JSONL sessions whose folder name mentions this cwd's last component.

    OMP names a session directory with the slash-to-dash cwd (`-tmp`,
    `-home-alberto-Work`). The final path component remains the historical
    match here; Pi uses its exact `--home-alberto-Work--` component instead.
    Newest first.
    """
    try:
        folder_part = os.path.basename(cwd.rstrip("/")) if cwd else ""
        if folder_part and folder_part not in ("tmp", "~"):
            matches = glob.glob(os.path.join(sessions_dir, f"*{glob.escape(folder_part)}*", "*.jsonl"))
        else:
            matches = glob.glob(os.path.join(sessions_dir, "*-tmp*", "*.jsonl"))
        if not matches and fallback_any:
            matches = glob.glob(os.path.join(sessions_dir, "*", "*.jsonl"))
        root_real = os.path.realpath(sessions_dir)
        safe: List[str] = []
        for m in matches:
            try:
                # Never follow a symlink candidate, and never inspect a path
                # whose target resolves outside this tool's session root.
                if os.path.islink(m) or not _within(os.path.realpath(m), root_real):
                    continue
            except OSError:
                continue
            safe.append(m)
        safe.sort(key=os.path.getmtime, reverse=True)
        return safe
    except Exception:
        return []


def find_session_for_process(agent_type: str, pid: int, cwd: str, claimed_sessions: Set[str], argv: Optional[List[str]] = None, ancestor_uids: Optional[Sequence[int]] = None) -> Optional[str]:
    """Find active or recent session file strictly belonging to this specific process."""
    if agent_type == "opencode":
        # OpenCode has no transcript path to open: its session lives in its
        # own DB, which has no process column. Attach a session only when this
        # process itself named it on its command line and that id still names
        # a parent row. A plain `opencode` TUI (or `--continue`) proves
        # nothing, so it is left unbound: the caller shows "Session unknown"
        # and withholds Stop instead of borrowing a neighbour's session. The
        # claim set is not consulted here because identity no longer comes
        # from a first-come-first-served guess: two processes that both name
        # the same id are both truthfully running that session.
        session_id = opencode_session_id_from_argv(argv)
        if not session_id:
            return None
        row = read_opencode_session_by_id(session_id)
        if not row:
            return None
        return opencode_session_ref(session_id)

    if agent_type == "grok":
        # 1. The live roster is authoritative: it is keyed by the session's own
        #    pid, so concurrent sessions in one cwd stay distinct, and its cwd is
        #    Grok's view of the session directory rather than /proc's.
        active = grok_active_session_for_pid(pid)
        if active:
            return active if active not in claimed_sessions else None
        # 2. Fallback for a session the roster has not caught up with. Skip it
        #    entirely when the invocation passed `--cwd`: the process cwd is then
        #    not the session cwd, and a wrong card is worse than no card.
        if grok_argv_has_cwd_override(argv):
            return None
        p_start = get_process_start_time(pid)
        for session_dir in grok_sessions_for_cwd(cwd):
            if session_dir in claimed_sessions or grok_session_is_subagent(session_dir):
                continue
            mtime = grok_summary_mtime(session_dir)
            if p_start > 0 and mtime >= (p_start - 5.0):
                return session_dir
        return None

    if agent_type == "pi":
        # Pi keeps its own root and must be read through held descriptors, not
        # a raw path that can be swapped for a symlink or another tool's JSONL.
        return _pi_session_for_process(
            pid, cwd, claimed_sessions, ancestor_uids=ancestor_uids)

    if agent_type == "omp":
        # 1. Check PTS terminal session mapping in ~/.omp/agent/terminal-sessions/pts-<N>
        try:
            for fd in glob.glob(f"/proc/{pid}/fd/*"):
                try:
                    target = os.readlink(fd)
                    if target.startswith("/dev/pts/"):
                        pts_num = target.split("/")[-1]
                        pts_file = os.path.expanduser(f"~/.omp/agent/terminal-sessions/pts-{pts_num}")
                        if os.path.exists(pts_file):
                            with open(pts_file, "r", encoding="utf-8") as pf:
                                lines = [line.strip() for line in pf if line.strip()]
                                if len(lines) >= 2:
                                    sess_cand = lines[1]
                                    if sess_cand not in claimed_sessions:
                                        return sess_cand
                except Exception:
                    continue
        except Exception:
            pass

    # 2. Direct open file descriptor. When this tool owns a session root, the
    #    fd's realpath must live inside it: a process can hold another tool's
    #    transcript open, and parsing it here would steal that card.
    open_s = get_process_open_session(pid)
    if open_s and open_s not in claimed_sessions:
        sessions_root = _agent_sessions_dir(agent_type)
        if not sessions_root or _within(os.path.realpath(open_s), sessions_root):
            return open_s

    # 3. If no open session, check if there is an unclaimed session modified around/after process started
    p_start = get_process_start_time(pid)
    sessions_dir = _agent_sessions_dir(agent_type)
    if sessions_dir and os.path.exists(sessions_dir):
        for m in _session_candidates_for_cwd(sessions_dir, cwd):
            if m not in claimed_sessions:
                mtime = os.path.getmtime(m)
                if p_start > 0 and mtime >= (p_start - 5.0):
                    return m
    return None


def match_hypr_client_for_terminal(ancestor_pids: List[int], cwd: str, agent_type: str) -> Optional[Dict[str, Any]]:
    """Find the exact Hyprland client window associated with a terminal process."""
    clients = get_hypr_clients()
    candidates = [c for c in clients if c.get("pid") in ancestor_pids]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    folder_part = os.path.basename(cwd.rstrip("/")) if cwd else ""
    for c in candidates:
        t = c.get("title", "").lower()
        if "omarchy:" in t or "herdr" in t:
            continue
        if folder_part and folder_part in t:
            return c
        if "π" in t or (agent_type and agent_type.lower() in t):
            return c

    for c in candidates:
        t = c.get("title", "").lower()
        if "omarchy:" not in t and "herdr" not in t:
            return c
    return candidates[0]


def find_latest_session_for_cwd(agent_type: str, cwd: str, claimed_sessions: Optional[Set[str]] = None, ancestor_uids: Optional[Sequence[int]] = None) -> Optional[str]:
    """Find the most recent session file matching a working directory that is not already claimed."""
    claimed = claimed_sessions or set()
    if agent_type == "grok":
        try:
            for session_dir in grok_sessions_for_cwd(cwd):
                if session_dir not in claimed and not grok_session_is_subagent(session_dir):
                    return session_dir
        except Exception:
            pass
        return None
    if agent_type == "pi":
        # Exact encoded cwd only: a session for another directory is a wrong
        # card, not a fallback. The old basename glob let a/work and b/work
        # compete on mtime.
        return _pi_latest_session_for_cwd(cwd, claimed, ancestor_uids=ancestor_uids)
    sessions_dir = _agent_sessions_dir(agent_type)
    if sessions_dir and os.path.exists(sessions_dir):
        for m in _session_candidates_for_cwd(sessions_dir, cwd, fallback_any=True):
            if m not in claimed:
                return m
    return None


def extract_first_line(text: str, max_len: int = 140) -> str:
    """Extract the first meaningful non-empty line of the assistant response."""
    if not text:
        return ""
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("```"):
            continue
        # Strip leading markdown headers (#, ##, ###)
        line = re.sub(r"^#+\s*", "", line).strip()
        # Strip markdown bolding (**text**), italics (*text*), code (`code`)
        line = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        line = re.sub(r"\*([^*]+)\*", r"\1", line)
        line = re.sub(r"`([^`]+)`", r"\1", line)
        line = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", clean_ansi(line)).split())
        if not line:
            continue
        line = redact_secrets(line)
        if len(line) > max_len:
            return line[:max_len - 1].rstrip() + "…"
        return line
    return ""


MAX_PROMPT_CHARS = 400  # display cap for prompt/title text (card title, bar headline)


def clean_user_prompt(text: str) -> str:
    """Clean user prompt text by stripping system wrappers, XML tags, secrets, and extra whitespace."""
    if not text:
        return ""
    cleaned = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.DOTALL).strip()
    cleaned = re.sub(r"<system-directive>.*?</system-directive>", "", cleaned, flags=re.DOTALL).strip()
    cleaned = re.sub(r"<[^>]+>", "", cleaned).strip()
    cleaned = re.sub(r"^#+\s*", "", cleaned).strip()
    # Untrusted text (session transcripts, terminal titles): drop escape sequences
    # and control bytes before redaction — an embedded control byte both reaches
    # the UI and splits a credential so the token regex no longer matches it.
    cleaned = clean_ansi(cleaned)
    cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", cleaned)
    cleaned = redact_secrets(cleaned)
    # Display text only, but it ends up in card titles and the bar headline, so cap
    # it: an unbounded prompt would otherwise inflate the whole status payload.
    return " ".join(cleaned.split())[:MAX_PROMPT_CHARS]


def is_system_wrapper(text: str) -> bool:
    """Check if a prompt is an internal system directive or retry wrapper rather than a human prompt."""
    if not text:
        return True
    t = text.strip()
    if t.startswith("[System:") or t.startswith("[system:") or t.startswith("<system-directive>"):
        return True
    return False


def _extract_jsonl_session_task(
    session_path: str,
    default_model: Optional[Callable[[], str]] = None,
    *,
    open_reader: Optional[Callable[[], Any]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """
    Parse one OMP-shaped session .jsonl file.

    OMP and Pi share the transcript layout (session/model_change/message), but
    they do not share a model fallback: OMP has a configured default, Pi has
    none, and a Pi card must never inherit the OMP default. `default_model` is
    a callable so OMP's config is only read when the session has no model.
    Pi supplies `open_reader`, which re-holds the root and file descriptors,
    so the file read is the file validated rather than a path reopened by name.
    Returns (latest_user_prompt, detail_text, model_name, status_override, has_question).
    """
    if not session_path:
        return None, None, None, None, False
    if open_reader is None and not os.path.exists(session_path):
        return None, None, None, None, False

    def _open_reader():
        if open_reader is not None:
            return open_reader()
        return open(session_path, "r", encoding="utf-8", errors="replace")

    try:
        latest_user_prompt = None
        model_name = None
        last_assistant_text = None
        pending_tool = None
        pending_ask_question = None
        session_exited = False

        with _open_reader() as f:
            file_size = os.fstat(f.fileno()).st_size
            tail_bytes = 65536  # Bounded 64KB tail read
            if file_size > tail_bytes:
                f.seek(file_size - tail_bytes)
                f.readline(4096)  # discard partial first line

            lines_read = 0
            while lines_read < 100:
                line = f.readline(8192)  # Bounded 8KB per line
                if not line:
                    break
                lines_read += 1
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    msg_type = entry.get("type")

                    if entry.get("type") == "model_change" and entry.get("model"):
                        model_name = entry["model"]
                    elif entry.get("type") == "model_change" and entry.get("modelId"):
                        # Pi records the model as a top-level `modelId`.
                        model_name = entry["modelId"]
                    elif "model" in entry and entry["model"]:
                        model_name = entry["model"]
                    elif "data" in entry and isinstance(entry["data"], dict):
                        if entry["data"].get("model"):
                            model_name = entry["data"]["model"]
                        elif entry["data"].get("modelId"):
                            model_name = entry["data"]["modelId"]
                    if msg_type == "message":
                        msg = entry.get("message", {})
                        role = msg.get("role")
                        if "model" in msg and msg["model"]:
                            model_name = msg["model"]

                        if role == "user":
                            content = msg.get("content")
                            raw_txt = ""
                            if isinstance(content, list):
                                parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("text")]
                                raw_txt = "".join(parts).strip()
                            elif isinstance(content, str):
                                raw_txt = content.strip()

                            cleaned = clean_user_prompt(raw_txt)
                            if cleaned and not is_system_wrapper(cleaned):
                                latest_user_prompt = cleaned
                        elif role == "assistant":
                            content = msg.get("content", [])
                            if isinstance(content, list):
                                for item in content:
                                    if isinstance(item, dict):
                                        if item.get("type") == "text" and item.get("text"):
                                            last_assistant_text = item["text"]
                                            pending_tool = None
                                            pending_ask_question = None
                                        elif item.get("type") == "toolCall":
                                            t_name = item.get("name") or "tool"
                                            t_intent = item.get("intent") or (item.get("arguments") or item.get("args") or {}).get("i") or t_name
                                            pending_tool = (t_name, t_intent)
                                            if t_name == "ask":
                                                args = item.get("arguments") or item.get("args") or {}
                                                questions = args.get("questions") or []
                                                if questions and isinstance(questions, list) and isinstance(questions[0], dict):
                                                    pending_ask_question = questions[0].get("question") or questions[0].get("header")

                        elif role == "toolResult":
                            pending_tool = None
                            pending_ask_question = None

                    elif msg_type == "custom":
                        c_type = entry.get("customType")
                        if c_type == "tool_execution_start":
                            data = entry.get("data", {})
                            t_name = data.get("toolName") or "tool"
                            t_intent = data.get("intent") or t_name
                            pending_tool = (t_name, t_intent)
                            if t_name == "ask":
                                q = data.get("question")
                                if q:
                                    pending_ask_question = q
                        elif c_type == "session_exit":
                            session_exited = True
                            pending_tool = None
                            pending_ask_question = None
                except Exception:
                    continue

        # If user prompt or model was earlier than the tail seek, quickly read from head with bounded lines
        if (not latest_user_prompt or not model_name) and file_size > 65536:
            try:
                with _open_reader() as f:
                    for _ in range(25):
                        line = f.readline(4096)
                        if not line:
                            break
                        try:
                            entry = json.loads(line.strip())
                            if not model_name:
                                if entry.get("type") == "model_change" and entry.get("model"):
                                    model_name = entry["model"]
                                elif entry.get("type") == "model_change" and entry.get("modelId"):
                                    model_name = entry["modelId"]
                                elif "model" in entry and entry["model"]:
                                    model_name = entry["model"]
                            if not latest_user_prompt and entry.get("type") == "message":
                                msg = entry.get("message", {})
                                if msg.get("role") == "user":
                                    content = msg.get("content")
                                    raw_txt = ""
                                    if isinstance(content, list):
                                        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("text")]
                                        raw_txt = "".join(parts).strip()
                                    elif isinstance(content, str):
                                        raw_txt = content.strip()
                                    cleaned = clean_user_prompt(raw_txt)
                                    if cleaned and not is_system_wrapper(cleaned):
                                        latest_user_prompt = cleaned
                        except Exception:
                            continue
            except Exception:
                pass
        status_override = None
        detail = None
        has_question = False

        if session_exited:
            status_override = "completed"
        elif pending_ask_question:
            status_override = "waiting"
            detail = f"❓ {pending_ask_question}"
            has_question = True
        elif pending_tool:
            status_override = "working"
            t_name, t_intent = pending_tool
            detail = f"Running: {t_intent}" if t_intent else f"Running tool: {t_name}"
        elif last_assistant_text:
            detail = extract_first_line(last_assistant_text)
            has_question = "?" in (detail[-40:] if detail else "")
            if has_question:
                status_override = "waiting"
            else:
                status_override = "completed"
        if model_name:
            eff_model = redact_secrets(clean_model_name(model_name))
        else:
            eff_model = redact_secrets(default_model()) if default_model else ""
        return latest_user_prompt, detail, eff_model, status_override, has_question
    except Exception:
        return None, None, None, None, False


def extract_omp_task_from_session(
    session_path: str,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """OMP session enrichment, including its lazily-read configured default."""
    return _extract_jsonl_session_task(session_path, get_omp_default_model)


def extract_pi_task_from_session(
    session_path: str,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """Pi session enrichment through held descriptors; no model fallback."""
    return _extract_jsonl_session_task(
        session_path,
        open_reader=lambda: _pi_open_session_reader(
            session_path, ancestor_uids=ancestor_uids))


def get_all_hermes_dbs(hermes_home: Optional[str] = None, hermes_profile: Optional[str] = None) -> List[Tuple[str, str]]:
    """Discover databases for one Hermes home/profile, or all local homes."""
    root = os.path.realpath(os.path.expanduser(hermes_home)) if hermes_home else os.path.expanduser("~/.hermes")
    if hermes_profile:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", hermes_profile):
            return []
        if os.path.basename(root) == hermes_profile and os.path.basename(os.path.dirname(root)) == "profiles":
            profile_db = os.path.join(root, "state.db")
        else:
            profile_db = os.path.join(root, "profiles", hermes_profile, "state.db")
        return [(profile_db, hermes_profile)] if os.path.exists(profile_db) else []
    base_db = os.path.join(root, "state.db")
    if hermes_home:
        return [(base_db, os.path.basename(root) or "Default")] if os.path.exists(base_db) else []
    dbs = [(base_db, os.path.basename(root) or "Default")] if os.path.exists(base_db) else []
    for p in glob.glob(os.path.join(root, "profiles", "*/state.db")):
        dbs.append((p, os.path.basename(os.path.dirname(p))))
    return dbs


# The interactive TUI writes its own session source, and Hermes renamed it
# across releases: older builds wrote `cli`/`tui`, current ones `local`.
HERMES_TUI_SOURCES = ("local", "cli", "tui")


def extract_hermes_session_info(
    source_preference: Optional[Union[str, Sequence[str]]] = None,
    specific_session_id: Optional[str] = None,
    min_start_time: Optional[float] = None,
    hermes_home: Optional[str] = None,
    hermes_profile: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """Extract prompt, model, provider, profile, message detail, and active status for Hermes.

    Scans default and profile state databases, inspects active turn leases, and evaluates
    message stream state to accurately determine working, waiting, or idle status.
    """
    now = time.time()
    sources: Tuple[str, ...] = ()
    if isinstance(source_preference, str):
        sources = (source_preference,)
    elif source_preference:
        sources = tuple(str(src) for src in source_preference if src)
    all_dbs = get_all_hermes_dbs(hermes_home, hermes_profile)
    if not all_dbs:
        return None, None, None, None, None, None, False

    candidates = []

    for db_path, db_profile in all_dbs:
        try:
            db_uri = f"file:{os.path.abspath(db_path)}?mode=ro"
            conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
            cur = conn.cursor()

            # Find active unexpired turn leases with alive holder PIDs
            active_leases: Dict[str, Dict[str, Any]] = {}
            try:
                cur.execute("SELECT conversation_id, holder, acquired_at, expires_at FROM session_turn_leases LIMIT 64;")
                for cid, holder, acq, exp in cur.fetchall():
                    if exp and float(exp) > now:
                        m = re.search(r"pid=(\d+)", holder or "")
                        pid = int(m.group(1)) if m else None
                        pid_alive = os.path.exists(f"/proc/{pid}") if pid else True
                        if pid_alive:
                            active_leases[cid] = {"holder": holder, "pid": pid, "expires_at": float(exp)}
            except Exception:
                pass

            # Query candidate sessions
            if specific_session_id:
                cur.execute(
                    "SELECT id, source, title, model, billing_provider, profile_name, last_activity_at FROM sessions WHERE id = ? LIMIT 1;",
                    (specific_session_id,)
                )
            elif hermes_profile:
                cur.execute(
                    "SELECT id, source, title, model, billing_provider, profile_name, last_activity_at FROM sessions WHERE profile_name = ? ORDER BY last_activity_at DESC LIMIT 5;",
                    (hermes_profile,),
                )
            elif sources:
                placeholders = ", ".join("?" for _ in sources)
                cur.execute(
                    f"SELECT id, source, title, model, billing_provider, profile_name, last_activity_at FROM sessions WHERE source IN ({placeholders}) ORDER BY last_activity_at DESC LIMIT 5;",
                    sources,
                )
            else:
                cur.execute(
                    "SELECT id, source, title, model, billing_provider, profile_name, last_activity_at FROM sessions ORDER BY last_activity_at DESC LIMIT 5;"
                )

            session_rows = cur.fetchall()
            for s_row in session_rows:
                s_id, s_src, s_title, s_model, s_prov, s_prof, s_active = s_row
                is_lease_active = bool(s_id in active_leases)
                candidates.append({
                    "db_path": db_path,
                    "profile": s_prof or db_profile,
                    "session_id": s_id,
                    "source": s_src,
                    "title": s_title,
                    "model": s_model,
                    "provider": s_prov,
                    "last_active": float(s_active or 0),
                    "is_lease_active": is_lease_active,
                    "lease_info": active_leases.get(s_id),
                })
            conn.close()
        except Exception:
            continue

    if not candidates:
        return None, None, None, None, None, None, False

    # If source_preference is given, strictly filter to matching sources if any exist
    if sources:
        matching = [c for c in candidates if c.get("source") in sources]
        if not matching:
            # No fallback to the unfiltered set: adopting a desktop, gateway or
            # cron session because no TUI session matched is exactly the
            # misattribution this filter exists to prevent.
            return None, None, None, None, None, None, False
        candidates = matching

    # Sort candidates: active leases first among matching, then most recent last_active
    def sort_key(c: Dict[str, Any]) -> Tuple[int, float]:
        lease_score = 1 if c["is_lease_active"] else 0
        return (lease_score, c["last_active"])

    candidates.sort(key=sort_key, reverse=True)
    best = candidates[0]

    # If the candidate session is older than the running process start time (or >4h old without an active lease),
    # then this running Hermes instance is a fresh instance with no active prompt yet.
    is_session_fresh = True
    if not best["is_lease_active"]:
        if min_start_time and best["last_active"] < (min_start_time - 30.0):
            is_session_fresh = False
        elif (now - best["last_active"]) > 14400.0:
            is_session_fresh = False

    if not is_session_fresh:
        return (
            None,
            clean_model_name(best.get("model") or "ox-alpha-free"),
            best.get("provider") or "",
            best.get("profile") or "Default",
            "Ready for prompt",
            "idle",
            False,
        )
    # Open the winning DB and session to extract detailed messages
    try:
        db_uri = f"file:{os.path.abspath(best['db_path'])}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=0.3)
        cur = conn.cursor()
        session_id = best["session_id"]

        # Latest human prompt (bounded length & limited rows)
        latest_user_prompt = None
        cur.execute(
            "SELECT substr(content, 1, 2048), display_kind FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id DESC LIMIT 5;",
            (session_id,)
        )
        for u_content, u_dk in cur.fetchall():
            if u_dk in ("hidden", "auto_continue", "model_switch"):
                continue
            if u_content:
                cleaned_p = clean_user_prompt(u_content)
                if cleaned_p and not is_system_wrapper(cleaned_p):
                    latest_user_prompt = cleaned_p
                    break

        # Latest assistant response / tool status (bounded chunk)
        cur.execute(
            "SELECT role, substr(content, 1, 2048), tool_name, substr(tool_calls, 1, 2048), finish_reason FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 1;",
            (session_id,)
        )
        msg_row = cur.fetchone()

        detail = None
        status = "idle"
        has_question = False

        is_active = best["is_lease_active"]
        # Fallback: if last activity was within 10s and any hermes process is active
        if not is_active and (now - best["last_active"] < 10.0):
            is_active = True

        if msg_row:
            role, content, tool_name, tool_calls, finish_reason = msg_row
            if role == "assistant":
                if tool_calls:
                    try:
                        tc = json.loads(tool_calls)
                        if tc and isinstance(tc, list):
                            fn = tc[0].get("function", {})
                            fname = fn.get("name") or "tool"
                            detail = f"Running: {fname}"
                        else:
                            detail = "Running tool"
                    except Exception:
                        detail = "Running tool"
                    status = "working"
                elif content:
                    first_line = extract_first_line(content)
                    has_question = "?" in (first_line[-40:] if first_line else "")
                    if is_active:
                        status = "working"
                        detail = first_line or "Generating response…"
                    elif has_question:
                        status = "waiting"
                        detail = first_line
                    else:
                        status = "completed"
                        detail = first_line
                else:
                    if is_active:
                        status = "working"
                        detail = "Thinking…"
                    else:
                        status = "completed"
                        detail = "Task completed"
            elif role == "tool":
                detail = f"Tool result: {tool_name or 'completed'}"
                status = "working" if is_active else "completed"
            elif role == "user":
                if is_active:
                    detail = "Thinking…"
                    status = "working"
                else:
                    detail = "Ready for prompt"
                    status = "idle"
        # If detail is still not set or was generic, look for the last assistant response
        if not detail or detail == "Ready for prompt":
            cur.execute(
                "SELECT substr(content, 1, 2048) FROM messages WHERE session_id = ? AND role = 'assistant' AND content IS NOT NULL ORDER BY id DESC LIMIT 1;",
                (session_id,)
            )
            ast_row = cur.fetchone()
            if ast_row and ast_row[0]:
                first_line = extract_first_line(ast_row[0])
                if first_line:
                    detail = first_line

        conn.close()

        effective_prompt = latest_user_prompt or redact_secrets(best["title"] or "")
        return (
            effective_prompt,
            clean_model_name(best["model"] or "ox-alpha-free"),
            best["provider"] or "",
            best["profile"] or "",
            detail or f"Profile: {best['profile'] or 'Default'}",
            status,
            has_question,
        )
    except Exception:
        return None, None, None, None, None, None, False

def extract_hermes_latest_session() -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """Backward-compatible wrapper for extract_hermes_session_info."""
    return extract_hermes_session_info()


def shorten_path(path: str) -> str:
    """Abbreviate path with ~ for user home directory."""
    if not path:
        return ""
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~/" + path[len(home) + 1 :]
    return path


# --- Orca-managed terminal agents -------------------------------------------
#
# Orca manages terminals inside its own GUI (worktrees, agent tabs). The
# `orca terminal list --json` CLI is a single bounded subprocess call that
# reports every live managed terminal with its worktree path, branch, tab
# title, orphan/connected state, last-output timestamp and a raw preview
# snippet. Agents running in those terminals never appear as standalone
# Hyprland windows, so they are invisible to scan_standalone_agents() and must
# be collected here.

ORCA_CLI_ENV = "ORCA_CLI_PATH"
# The CLI child gets this PATH no matter what the caller's PATH is. A shebang
# like `#!/usr/bin/env bash` then resolves bash here, not from a substituted
# earlier PATH entry.
ORCA_CLI_SAFE_PATH = "/usr/bin:/bin"
# Known install locations, including the shim Orca itself puts on PATH on this
# platform. PATH itself is not trusted; the path it resolves to is checked.
_ORCA_CLI_KNOWN_PATHS = (
    "/usr/bin/orca",
    "/usr/local/bin/orca",
    "/opt/orca/bin/orca",
    os.path.join(os.path.expanduser("~"), ".local", "bin", "orca"),
    os.path.join(os.path.expanduser("~"), ".config", "orca",
                 "linux-orca-cli-shim", "orca"),
)


def _orca_cli_chain_trusted(path: str,
                            ancestor_uids: Optional[Sequence[int]] = None) -> bool:
    """Every directory above `path` is ours-or-root owned and not writable.

    A trusted file behind a writable or foreign-owned directory can be replaced
    between the check and exec, so the file check alone is not enough. The
    sticky-bit exception matches the other trust walks in this file: /tmp can
    be a safe parent because another user cannot rename our entry there.

    `ancestor_uids` is the injectable trust anchor (same contract as
    `validated_home`). The default is root plus this euid; a bwrap user
    namespace maps root to another uid, and a caller that knows the sandbox
    shape can pass that uid rather than making the guard weaker.
    """
    trusted_uids = ((0, os.geteuid())
                    if ancestor_uids is None else tuple(ancestor_uids))
    current = os.path.dirname(path)
    while True:
        try:
            info = os.stat(current)
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if info.st_uid not in trusted_uids:
            return False
        writable = stat.S_IMODE(info.st_mode) & 0o022
        if writable and not info.st_mode & stat.S_ISVTX:
            return False
        parent = os.path.dirname(current)
        if current == "/" or parent == current:
            return True
        current = parent


def _orca_cli_trusted_uids(ancestor_uids: Optional[Sequence[int]]) -> Tuple[int, ...]:
    """File owners accepted for the CLI: root plus this uid, or the injected set."""
    return ((0, os.geteuid())
            if ancestor_uids is None else tuple(ancestor_uids))


def _orca_cli_file_trusted(path: str,
                           ancestor_uids: Optional[Sequence[int]] = None) -> Optional[str]:
    """Resolve `path` to a trusted regular executable file, else None."""
    if not path or not os.path.isabs(path):
        return None
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return None
    if not os.path.isabs(real):
        return None
    try:
        info = os.stat(real)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_uid not in _orca_cli_trusted_uids(ancestor_uids):
        return None
    if stat.S_IMODE(info.st_mode) & 0o022:
        return None
    if not os.access(real, os.X_OK):
        return None
    if not _orca_cli_chain_trusted(real, ancestor_uids):
        return None
    return real


def _orca_cli_shebang_trusted(real: str,
                              ancestor_uids: Optional[Sequence[int]] = None) -> bool:
    """True for an ELF executable or a script with a trusted absolute interpreter.

    A script's shebang must name an absolute interpreter, and that interpreter
    must pass the same file trust check. For the common `#!/usr/bin/env bash`
    form the command after `env` is resolved only through ORCA_CLI_SAFE_PATH;
    the child is also launched with that fixed PATH, so a hostile `bash`
    earlier on the caller's PATH can neither validate nor run.
    """
    try:
        fd = os.open(real, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return False
        head = os.read(fd, 512)
    finally:
        os.close(fd)
    if head.startswith(b"\x7fELF"):
        return True
    if not head.startswith(b"#!"):
        return False
    first_line = head.split(b"\n", 1)[0][2:].decode("utf-8", errors="replace").strip()
    try:
        parts = shlex.split(first_line)
    except ValueError:
        return False
    if not parts:
        return False
    interpreter = parts[0]
    if not os.path.isabs(interpreter):
        return False
    if _orca_cli_file_trusted(interpreter, ancestor_uids) is None:
        return False
    if os.path.basename(interpreter) != "env":
        return True
    command = ""
    for arg in parts[1:]:
        if arg in ("-S", "-i", "-0", "-v", "--"):
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", arg):
            continue
        if arg.startswith("-"):
            continue
        command = arg
        break
    if not command:
        return False
    if os.path.isabs(command):
        return _orca_cli_file_trusted(command, ancestor_uids) is not None
    if os.sep in command:
        return False
    found = shutil.which(command, path=ORCA_CLI_SAFE_PATH)
    return bool(found and _orca_cli_file_trusted(found, ancestor_uids))


def _orca_cli_trusted_executable(path: str,
                                 ancestor_uids: Optional[Sequence[int]] = None) -> Optional[str]:
    """Resolve `path` and return it only when it is a trusted executable.

    Both ELF binaries and scripts are accepted; scripts must pass the shebang
    rule in `_orca_cli_shebang_trusted`.
    """
    real = _orca_cli_file_trusted(path, ancestor_uids)
    if real is None:
        return None
    if not _orca_cli_shebang_trusted(real, ancestor_uids):
        return None
    return real


def _orca_cli_exec_env() -> Dict[str, str]:
    """Explicit child environment with a fixed absolute PATH.

    Copying the rest preserves what the runtime legitimately needs (HOME,
    XDG_RUNTIME_DIR, display/session values). Dropping PATH plus the loader,
    interpreter and shell startup hooks is what stops the caller's environment
    from choosing what a validated binary loads or runs.
    """
    env = dict(os.environ)
    env["PATH"] = ORCA_CLI_SAFE_PATH
    for name in (
        "BASH_ENV", "ENV", "CDPATH",
        "LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH",
        "PYTHONPATH", "PYTHONHOME", "NODE_OPTIONS",
    ):
        env.pop(name, None)
    return env


def resolve_orca_cli(override: Optional[str] = None,
                     ancestor_uids: Optional[Sequence[int]] = None) -> Tuple[str, str]:
    """Return ``(absolute_path, "")`` or ``("", refusal_reason)``.

    Known install locations are tried first, then ``shutil.which("orca")``.
    PATH is never trusted blindly: whichever path it resolves to still has to
    pass the owner/mode/executable and ancestor-chain checks. An explicit
    ``ORCA_CLI_PATH`` (or the `override` argument) is honoured, but only after
    the same check.
    """
    explicit = os.environ.get(ORCA_CLI_ENV) if override is None else override
    if explicit:
        trusted = _orca_cli_trusted_executable(explicit, ancestor_uids)
        if trusted:
            return trusted, ""
        if not os.path.isabs(str(explicit)):
            return "", f"{explicit!r} is not an absolute path"
        return "", f"{explicit!r} is not a trusted executable"
    for candidate in _ORCA_CLI_KNOWN_PATHS:
        trusted = _orca_cli_trusted_executable(candidate, ancestor_uids)
        if trusted:
            return trusted, ""
    found = shutil.which("orca")
    if found:
        trusted = _orca_cli_trusted_executable(found, ancestor_uids)
        if trusted:
            return trusted, ""
    return "", "no trusted orca executable on PATH or in " + ", ".join(_ORCA_CLI_KNOWN_PATHS)


# Resolved once per collector process (each panel poll is a fresh process).
# query_orca_terminals() validates again before every spawn, so a file swapped
# between resolution and the probe is refused instead of exec'd.
ORCA_CLI, _ORCA_CLI_RESOLVE_REASON = resolve_orca_cli()
_ORCA_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "failed_ts": 0.0,
    "failed_tick": -1,
    "tick": 0,
    "reap_tick": -1,
    "terminals": [],
}
_ORCA_CACHE_TTL = 5.0  # seconds; keeps repeated fetch cycles cheap
# Set by scan_orca_agents() each tick: when the state DB was read cleanly the
# DB cards cover Orca's native sessions, so an ACP provider process under the
# Orca window is dropped. When the DB is unreadable it becomes an inert Orca
# process card instead of a generic terminal card (mirrors the T3 fallback).
_ORCA_DB_READABLE = False
# Records the Orca reader could not represent this tick (invalid JSON,
# oversized record_json, unusable identity, or a cap overflow). A non-zero
# count means cards may be missing, even though the read itself worked.
_ORCA_DB_SKIPPED = 0
# True when at least one diagnostic COUNT hit its row LIMIT, so the record
# count is a lower bound ("at least N"), not an exact number.
_ORCA_RECORD_COUNT_CAPPED = False
# Non-empty only when the READ itself failed (untrusted/missing tables, budget,
# query error, deadline). Kept separate from the record count so "nothing was
# dropped" and "nothing was read" cannot be confused.
_ORCA_READ_DEGRADED = ""
# Non-empty when no trusted orca CLI could be spawned. This is a distinct
# failure from a DB read: the state DB may be fine while the terminal roster
# (such as `orca:term:` cards) is missing, so the footer must say so.
_ORCA_CLI_REFUSAL = ""

# Map an Orca terminal to a known agent type from its cleaned title. Titles
# like "Hermes", "OMP" or "Pi" are set by Orca's own tab-title detection.
_ORCA_AGENT_ALIASES = {
    "hermes": "hermes",
    "omp": "omp",
    # Orca's terminal-title detection names Pi separately; keep it distinct from
    # OMP so a `pi` terminal and a `pi` DB record cannot disagree in the roster.
    "pi": "pi",
    "claude": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "gemini": "gemini",
    "agy": "agy",
    "cursor": "cursor",
    "cline": "cline",
    "grok": "grok",
}

# Bare shells / system programs that mean "no agent in this terminal".
_ORCA_BARE_SHELLS = {
    "zsh", "bash", "sh", "fish", "nushell", "nu", "dash", "ksh",
    "alberto@omarchy", "omarchy", "shell", "pacman", "vim", "nvim",
}

# While an agent works inside a tab, Orca renames the tab to a dynamic title
# like "<status/spinner glyph> <task summary> · <model>[ · <extra>]", e.g.
# "✓ Prevent new instance on she… · ox-alpha-free · ~". Titles truncate (the
# "…" above), so match the STRUCTURE — arbitrary task text, then
# " · "-separated segments starting with a model token — never the exact
# string. The leading glyph is OPTIONAL because clean_title() already strips
# Braille spinners before this pattern runs (check marks survive it).
_ORCA_DYNAMIC_TITLE_RE = re.compile(
    r"^[\u2800-\u28FF✓✗✳✻✷✸✹*·•]*\s*"
    r"(?P<task>.+?)"
    r"\s+·\s+(?P<model>\S+)"
    r"(?:\s+·\s+.*)?$"
)

# Model tokens from dynamic titles mapped to the CLI that typically owns them
# (Hermes titles carry "ox-alpha-free"; Claude carries "opus"/"sonnet"/...).
# Most specific prefixes first.
_ORCA_MODEL_AGENT_HINTS = (
    ("ox", "hermes"),
    ("opus", "claude"),
    ("sonnet", "claude"),
    ("haiku", "claude"),
    ("codex", "codex"),
    ("gpt", "codex"),
    ("o3", "codex"),
    ("o4", "codex"),
    ("gemini", "gemini"),
    ("grok", "grok"),
)

# Unambiguous agent-TUI chrome strings (beyond the CLI's own name) that can
# corroborate a dynamic title's model hint in the terminal preview.
_ORCA_PREVIEW_CHROME_MARKERS = {
    "hermes": ("hermes --tui", "voice off", "voice on"),
    "omp": ("π",),
    "claude": ("? for shortcuts", "⏵⏵", "✻"),
    "gemini": ("gemini cli",),
    "codex": (),
    "opencode": (),
    "agy": (),
    "grok": (),
}

# Agent names looked up literally (as words) in the preview when the title's
# model token yields no hint. Ordered most-specific first.
_ORCA_PREVIEW_AGENT_NAMES = ("hermes", "opencode", "gemini", "claude", "codex", "omp", "agy", "pi", "grok")


def _contains_word(haystack: str, word: str) -> bool:
    """True when `word` occurs in `haystack` not glued to other letters/digits."""
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", haystack) is not None


# Full-screen TUIs (agent CLIs included) paint their frames/rules with
# box-drawing characters; interactive shell prompts use powerline glyphs
# (private-use codepoints) instead. Enough box-drawing in a preview means a
# full-screen app lives in the tab, not a bare shell.
_ORCA_TUI_FRAME_RE = re.compile(r"[│┃┆┄─═╭╮╰╯┌┐└┘]")


def _agent_from_model_token(token: str) -> Optional[str]:
    """Map a model token from a dynamic tab title to a likely agent type."""
    t = token.strip("…").strip().lower()
    if not t:
        return None
    for prefix, agent in _ORCA_MODEL_AGENT_HINTS:
        if t == prefix or t.startswith(prefix):
            return agent
    return None


def _preview_confirms_agent(preview_lower: str, agent_type: str, model_token: str) -> bool:
    """Decide whether a terminal's preview evidences the given agent TUI."""
    # The TUI echoing its own model (raw, or separators rendered as spaces).
    if model_token:
        variants = {model_token, model_token.replace("-", " ").replace("_", " ")}
        if any(v in preview_lower for v in variants):
            return True
    # Agent-specific TUI chrome (status bars, hints, key legends).
    if any(m and m.lower() in preview_lower for m in _ORCA_PREVIEW_CHROME_MARKERS.get(agent_type, ())):
        return True
    # The CLI's own name spelled out in the visible output.
    own_name = next((n for n, a in _ORCA_AGENT_ALIASES.items() if a == agent_type), "")
    if own_name and _contains_word(preview_lower, own_name):
        return True
    # Generic full-screen TUI frame: box-drawing structure a shell never draws.
    if len(_ORCA_TUI_FRAME_RE.findall(preview_lower)) >= 3:
        return True
    return False


def classify_orca_terminal(term: Dict[str, Any]) -> Optional[str]:
    """Map one Orca terminal to a known agent type.

    Two recognition paths:
      1. Static titles set by Orca's own tab detection ("Hermes", "OMP", ...)
         via a first-word alias lookup.
      2. Dynamic titles ("<glyph> <task> · <model>") renamed by the running
         agent, confirmed against the terminal's preview so bare shells and
         unrelated output never classify as agents.

    Returns None for bare shells and anything unrecognized so only real
    agents surface in the roster.
    """
    cleaned = clean_title(str(term.get("title") or "")).strip()
    lowered = cleaned.lower()
    if not lowered:
        return None
    if lowered in _ORCA_BARE_SHELLS or lowered.startswith("alberto@"):
        return None
    first_word = lowered.split()[0]
    static_type = _ORCA_AGENT_ALIASES.get(first_word)
    if static_type:
        return static_type

    # Dynamic agent titles: require the structural title pattern AND positive
    # evidence in the preview that an agent TUI really lives here.
    match = _ORCA_DYNAMIC_TITLE_RE.match(lowered)
    if not match:
        return None

    preview_lower = clean_ansi(str(term.get("preview") or "")).lower()
    if not preview_lower:
        return None

    preview_names = [
        _ORCA_AGENT_ALIASES.get(name)
        for name in _ORCA_PREVIEW_AGENT_NAMES
        if _contains_word(preview_lower, name)
    ]
    # A preview can hold output from more than one CLI (an earlier command, a
    # printed file). Naming two different agents is not evidence for either:
    # refuse instead of letting list order decide (`omp` used to beat `pi`).
    if len(preview_names) > 1:
        return None

    hinted = _agent_from_model_token(match.group("model"))

    # 1) The title names a model: require the preview to corroborate that the
    #    matching agent TUI really lives here.
    if hinted:
        model_token = match.group("model").strip("…").strip().lower()
        if _preview_confirms_agent(preview_lower, hinted, model_token):
            return hinted

    # 2) No usable hint (or it failed corroboration): trust a single literal
    #    agent name in the preview over the title's guesswork.
    if preview_names:
        return preview_names[0]

    return None


_ORCA_MAX_BYTES = 256 * 1024  # 256 KiB hard cap on raw CLI output
_ORCA_MAX_TERMINALS = 64      # maximum terminals to retain from one fetch
_ORCA_MAX_FIELD = 4096        # per-field string cap (preview, title, etc.)
_ORCA_KILL_GRACE = 0.2        # seconds between SIGTERM and SIGKILL for a wedged CLI

# Panel.qml's fetchStallTimer gives one collection tick this long before it
# kills the collector. The value is duplicated there as a literal interval and
# a test parses it, so the two files cannot drift apart silently.
PANEL_STALL_SECONDS = 18.0
# One tick has to finish, cleanup included, inside that watchdog. This margin
# covers the Orca probe's own teardown (2 x _ORCA_KILL_GRACE), an orphan reap
# and the status payload dump.
_TICK_SAFETY_MARGIN = 3.0
_TICK_WALL_BUDGET = PANEL_STALL_SECONDS - _TICK_SAFETY_MARGIN
# Held back from the tick deadline for the probe's teardown: a call admitted
# without it could still be inside its finally block when the watchdog fires.
_ORCA_CLEANUP_RESERVE = 2 * _ORCA_KILL_GRACE + 0.35
_ORCA_MIN_BUDGET = 0.5        # a shorter drain cannot yield a usable roster
# Monotonic deadline for the status build in progress; None outside one, which
# keeps a verb's or a test's own budget authoritative. Every Quickshell poll is
# a fresh process (main -> fetch_all_agents -> _flush_and_exit), so this is per
# tick by construction: nothing in this cache is meant to survive a poll, and
# the orphan journal is the only cross-process state.
_TICK_DEADLINE: Optional[float] = None

# libc is already loaded in this interpreter; prctl is only reachable through it.
_PR_SET_PDEATHSIG = 1
_ORCA_CLI_START_FAILED = 127
try:
    _LIBC = ctypes.CDLL(None, use_errno=True)
    # Resolve the callable HERE, at import time: a first-time ctypes attribute
    # lookup inside the forked child allocates and can deadlock at fork.
    _PRCTL = _LIBC.prctl
except (OSError, AttributeError):  # pragma: no cover - non-glibc platform
    _PRCTL = None


def _cap_fields(term: Dict[str, Any]) -> Dict[str, Any]:
    """Truncate large string fields to prevent memory amplification."""
    for key in ("preview", "title", "worktreePath", "branch", "handle"):
        val = term.get(key)
        if isinstance(val, str) and len(val) > _ORCA_MAX_FIELD:
            term[key] = val[:_ORCA_MAX_FIELD]
    return term


def _orca_child_preexec(parent_pid: int):
    """Build the pre-exec hook that ties the CLI's life to this collector.

    Quickshell's Process only signals its direct child (this collector), so a
    stalled or wedged `orca` would otherwise outlive the tick that spawned it
    and accumulate across stall-timer retries. PR_SET_PDEATHSIG survives
    execve, so the CLI process itself is killed by the kernel whenever this
    process dies — including the SIGKILL the panel sends when it gives up,
    which no Python-side cleanup can catch. Scope matters: fork(2) clears the
    flag for the CLI's own children, so those are covered only by the in-band
    process-group kill below, which needs this process alive to run. The
    getppid() check closes the race where the parent died between fork() and
    prctl().

    The hook does no work beyond the bound prctl callable: it runs in the
    forked child before exec, where importing, attribute lookup or locking can
    deadlock.
    """
    def _preexec() -> None:
        if _PRCTL is not None:
            try:
                _PRCTL(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
            except Exception:
                pass
        if os.getppid() != parent_pid:
            os._exit(_ORCA_CLI_START_FAILED)
    return _preexec


def _orca_group_alive(pgid: int) -> bool:
    """True while any process still lives in the CLI's process group."""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - our own process group only
        return True


# --- Orca probe orphan journal ------------------------------------------------
#
# The in-band group kill runs only while this collector is alive. If the panel
# (or anything else) SIGKILLs it mid-probe, Python never reaches its finally
# block, and PR_SET_PDEATHSIG reaches only the direct CLI: fork(2) clears the
# flag for the CLI's own children. A surviving helper holds the stdout pipe, so
# the next retry stalls the whole monitor again.
#
# The record below is the ONLY state that crosses a process boundary. It is
# written once the CLI is spawned, cleared as soon as the call is known clean,
# and reaped by the next probe otherwise — every panel poll is a separate,
# short-lived process, so nothing in _ORCA_CACHE can do this job. There is one
# record PER COLLECTOR, named by its pid: a tick probes Orca twice (the roster
# scan and `orca_connected`), and a single shared record would let one probe
# overwrite or reap the other's group. A reaper only signals a group whose
# owning collector is gone (pid + start time), so an in-flight probe is never
# killed by the very retry meant to clean up after a dead one. The files live
# in $XDG_RUNTIME_DIR, which is a setting, so that directory is validated rather
# than trusted; anything failing validation disables journaling entirely
# (fail-closed) instead of falling back to a shared location.

_ORCA_JOURNAL_PREFIX = "agent-orchestr-orca."
_ORCA_JOURNAL_SUFFIX = ".pgid"
_ORCA_JOURNAL_MAX_BYTES = 96
_ORCA_JOURNAL_MAX_AGE = 120.0  # seconds; older records are treated as stale
_ORCA_JOURNAL_DIR: Optional[str] = None  # tests point this at a scratch dir
_PIDFD_OPEN = getattr(os, "pidfd_open", None)
_PIDFD_SEND = getattr(signal, "pidfd_send_signal", None)


def _orca_journal_dir() -> str:
    """The per-user directory a record may live in, unvalidated."""
    if _ORCA_JOURNAL_DIR is not None:
        return _ORCA_JOURNAL_DIR
    return (os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}").strip()


def _orca_dir_chain_trusted(directory: str) -> bool:
    """Every component of `directory` must be a directory we can trust.

    Validating only the leaf is not confinement: a writable or symlinked
    ancestor lets another process redirect the path after the check. Each
    component is lstat'ed (so a symlink anywhere fails), must be a directory
    owned by root or by this uid, and must not be group/other writable — a
    sticky bit is accepted because it already forbids renaming other users'
    entries (that is why /tmp is a safe parent for a 0700 dir).
    """
    components = []
    current = os.path.abspath(directory)
    while True:
        components.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for path in reversed(components):
        try:
            info = os.lstat(path)
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if info.st_uid not in (0, os.geteuid()):
            return False
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            return False
    return True


def _orca_journal_name(owner_pid: int,
                       owner_start: Optional[int] = None) -> str:
    """Name of one collector's record, keyed by pid plus start time.

    The start-time segment is what keeps a recycled pid from clobbering the
    still-unreaped record of the collector that used to own that pid. Records
    written before this segment existed (`<pid>.pgid`) are still recognised by
    the reaper, so an upgrade cannot strand an orphan from the old code.
    """
    stem = str(owner_pid) if owner_start is None else f"{owner_pid}.{owner_start}"
    return f"{_ORCA_JOURNAL_PREFIX}{stem}{_ORCA_JOURNAL_SUFFIX}"


def _orca_record_identity(name: str) -> Optional[Tuple[int, Optional[int]]]:
    """(owner pid, owner start) encoded in a record name, or None if foreign.

    Used both to find records to reap and to ignore unrelated files (including
    the `.tmp` siblings left behind by interrupted writes). The start-time
    segment is optional for compatibility with older records.
    """
    if not (name.startswith(_ORCA_JOURNAL_PREFIX)
            and name.endswith(_ORCA_JOURNAL_SUFFIX)):
        return None
    middle = name[len(_ORCA_JOURNAL_PREFIX):-len(_ORCA_JOURNAL_SUFFIX)]
    parts = middle.split(".")
    if len(parts) not in (1, 2) or not all(p.isdigit() for p in parts):
        return None
    pid = int(parts[0])
    if pid <= 1:
        return None
    start = int(parts[1]) if len(parts) == 2 else None
    if start is not None and start <= 0:
        return None
    return pid, start


def _orca_record_owner(name: str) -> Optional[int]:
    """Collector pid encoded in a record name, or None if it is not ours."""
    identity = _orca_record_identity(name)
    return identity[0] if identity is not None else None


def _orca_journal_path(owner_pid: Optional[int] = None) -> Optional[str]:
    """Path of `owner_pid`'s record (default: this process), or None if unsafe.

    Path validation only. The record helpers below reopen the directory and
    verify the object they actually hold, so this is for reporting and tests —
    not the guard the file operations rely on.
    """
    if owner_pid is None:
        owner_pid = os.getpid()
    directory = _orca_journal_dir()
    if not directory or not os.path.isabs(directory):
        return None
    if not _orca_dir_chain_trusted(directory):
        return None
    start = _proc_starttime(owner_pid)  # None for a dead/recycled pid
    return os.path.join(directory, _orca_journal_name(owner_pid, start))


def _orca_journal_hold_dir() -> Optional[int]:
    """Open the validated runtime directory, or None when it is not usable.

    Opened O_DIRECTORY|O_NOFOLLOW — a symlink cannot be entered — and fstat'ed
    afterwards: the path checks can race with a rename, so the object actually
    held must itself be a directory, owned by this uid and owner-only. Every
    record operation goes through this fd, so a later swap of the path cannot
    redirect it.
    """
    directory = _orca_journal_dir()
    if not directory or not os.path.isabs(directory):
        return None
    if not _orca_dir_chain_trusted(directory):
        return None
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    # The uid/ancestor rules already ran on the path; this is the stricter
    # owner-only rule for the object actually held. S_ISDIR is kept as a second
    # net even though O_DIRECTORY above already refuses anything else.
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077:
        os.close(fd)
        return None
    return fd


def _proc_stat_fields(pid: int) -> Optional[List[bytes]]:
    """Fields of /proc/<pid>/stat after `comm`, or None when the pid is gone.

    comm sits in parentheses and may itself contain spaces and parentheses, so
    the split starts after the LAST ')': index 0 is field 3 (state).
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read(4096)
    except OSError:
        return None
    end = data.rfind(b")")
    if end < 0:
        return None
    return data[end + 2:].split()


def _proc_starttime(pid: int) -> Optional[int]:
    """Start time in clock ticks since boot (field 22): the PID-reuse guard."""
    fields = _proc_stat_fields(pid)
    if fields is None or len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _proc_pgrp(pid: int) -> Optional[int]:
    """Process group id (field 5) of a live pid."""
    fields = _proc_stat_fields(pid)
    if fields is None or len(fields) < 3:
        return None
    try:
        return int(fields[2])
    except ValueError:
        return None


def _boot_id() -> Optional[str]:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            return f.read(64).strip() or None
    except OSError:
        return None


def _uptime_ms() -> Optional[int]:
    """Boot-relative time in ms: comparable across processes on one boot."""
    try:
        with open("/proc/uptime", encoding="ascii") as f:
            return int(float(f.read(64).split()[0]) * 1000)
    except (OSError, ValueError, IndexError):
        return None


def _orca_record_orphan(pgid: int) -> None:
    """Record the probe's group under THIS collector's pid for a later reap.

    The owner's pid and start time travel in the record too: a reaper must know
    which collector wrote it, because a group whose owner is still alive is an
    in-flight probe and must never be signalled.

    Written in full to a sibling temp file and renamed into place through the
    held directory fd: writing in place (O_TRUNC then write) would let a kill
    between the two steps leave an empty or half-written record, which reads
    exactly like "no orphan" and would strand the helper this file exists to
    reap. Until the rename succeeds the previous record stays intact.
    """
    if pgid <= 1:
        return
    owner_pid = os.getpid()
    owner_start = _proc_starttime(owner_pid)
    starttime = _proc_starttime(pgid)
    boot_id, uptime_ms = _boot_id(), _uptime_ms()
    if (owner_start is None or starttime is None
            or boot_id is None or uptime_ms is None):
        return  # nothing to verify a future reap against: write no guess
    payload = (f"{boot_id} {uptime_ms} {pgid} {starttime} {owner_start}\n"
               .encode("ascii"))
    dir_fd = _orca_journal_hold_dir()
    if dir_fd is None:
        return
    name = _orca_journal_name(owner_pid, owner_start)
    tmp_name = name + ".tmp"
    try:
        try:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
        except OSError:
            return
        try:
            written = 0
            while written < len(payload):
                step = os.write(fd, payload[written:])
                if step <= 0:
                    raise OSError("short record write")
                written += step
        except OSError:
            os.close(fd)
            _orca_unlink_quietly(tmp_name, dir_fd)
            return
        os.close(fd)
        try:
            os.replace(tmp_name, name,
                       src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError:
            _orca_unlink_quietly(tmp_name, dir_fd)
    finally:
        os.close(dir_fd)


def _orca_unlink_quietly(name: str, dir_fd: int) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


def _orca_read_orphan(
    owner_pid: Optional[int] = None, name: Optional[str] = None,
) -> Optional[Tuple[str, int, int, int, int]]:
    """(boot id, uptime ms, pgid, leader start, owner start) for one collector.

    Defaults to this process's own record. The reaper passes an explicit name
    because a dead owner has no start time to reconstruct its filename with.
    O_NOFOLLOW keeps a symlink planted at the record path from redirecting the
    read to another file.
    """
    if name is None:
        if owner_pid is None:
            owner_pid = os.getpid()
        name = _orca_journal_name(owner_pid, _proc_starttime(owner_pid))
    dir_fd = _orca_journal_hold_dir()
    if dir_fd is None:
        return None
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError:
            return None
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_size > _ORCA_JOURNAL_MAX_BYTES):
                return None
            data = os.read(fd, _ORCA_JOURNAL_MAX_BYTES)
        except OSError:
            return None
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    try:
        boot_id, uptime_s, pgid_s, start_s, owner_s = data.decode(
            "ascii", "strict").split()
        uptime_ms = int(uptime_s)
        pgid, starttime, owner_start = int(pgid_s), int(start_s), int(owner_s)
    except (UnicodeDecodeError, ValueError):
        return None
    if pgid <= 1 or starttime <= 0 or owner_start <= 0 or uptime_ms < 0:
        return None
    return boot_id, uptime_ms, pgid, starttime, owner_start


def _orca_clear_orphan(owner_pid: Optional[int] = None,
                       name: Optional[str] = None) -> None:
    """Clear one collector's record (default: this process's) and its temp."""
    if name is None:
        if owner_pid is None:
            owner_pid = os.getpid()
        name = _orca_journal_name(owner_pid, _proc_starttime(owner_pid))
    dir_fd = _orca_journal_hold_dir()
    if dir_fd is None:
        return
    try:
        _orca_unlink_quietly(name, dir_fd)
        _orca_unlink_quietly(name + ".tmp", dir_fd)
    finally:
        os.close(dir_fd)


def _orca_group_member_pids(pgid: int) -> List[int]:
    """Live (non-zombie) pids whose process group is `pgid`.

    Zombies keep their pgrp in /proc, and a member we killed may sit as one
    until its own parent reaps it. Counting those would make a fully killed
    group look alive forever — and leave the record behind to be reaped again.
    """
    members = []
    for entry in glob.iglob("/proc/[0-9]*"):
        try:
            pid = int(entry.rsplit("/", 1)[1])
        except ValueError:
            continue
        fields = _proc_stat_fields(pid)
        if not fields or fields[0] in (b"Z", b"X", b"x"):
            continue
        try:
            if int(fields[2]) == pgid:
                members.append(pid)
        except ValueError:
            continue
    return members


def _signal_orca_group_member(pid: int, pgid: int, sig: int) -> bool:
    """Signal one member through a pidfd so a recycled pid is never hit.

    The pidfd pins the process, and group membership is re-read AFTER the fd
    exists: a pid that left the group — or was recycled between enumeration and
    here — fails the check and is skipped. pidfd support is REQUIRED (Linux
    5.3+, Python 3.9+): without it the only thing left is a numeric kill()
    after a non-atomic check, which can land on a recycled pid. The caller then
    keeps the record untouched instead of signalling — fail closed.
    """
    if _PIDFD_OPEN is None or _PIDFD_SEND is None:
        return False
    try:
        fd = _PIDFD_OPEN(pid)
    except ProcessLookupError:
        return False
    except OSError:
        return False
    try:
        if _proc_pgrp(pid) != pgid:
            return False
        _PIDFD_SEND(fd, sig, None, 0)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False
    finally:
        os.close(fd)


def _orca_owner_is_dead(owner_pid: int, owner_start: int) -> bool:
    """True when the collector that wrote a record is gone (or pid-reused)."""
    current = _proc_starttime(owner_pid)
    return current is None or current != owner_start


def _orca_reap_recorded_group(record: Tuple[str, int, int, int, int],
                              clear: Callable[[], None]) -> bool:
    """Signal a recorded group whose owner is gone; return True if signalled.

    Identity is proven by the record's boot id and age, plus the leader's start
    time while the leader still lives. A helper outlives the leader, so for
    that case freshness is the bound: the numeric pgid cannot be recycled
    inside a couple of minutes without the kernel wrapping its pid space.
    Members are signalled individually through pidfds — never a blind killpg —
    so the check-then-kill race cannot land on a process this probe never
    owned, and the leader is re-read before every pass so a pgid recycled
    *during* the reap aborts it instead of inheriting the signal.
    """
    boot_id, recorded_ms, pgid, starttime, _owner_start = record
    if boot_id != _boot_id():
        clear()  # different boot: the pid space is unrelated
        return False
    now_ms = _uptime_ms()
    if (now_ms is None or now_ms < recorded_ms
            or now_ms - recorded_ms > _ORCA_JOURNAL_MAX_AGE * 1000):
        clear()
        return False
    signalled = False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        # Re-read the leader for THIS pass: a pid recycled between passes looks
        # exactly like ours to a pgrp scan, and only its start time tells them
        # apart.
        leader = _proc_starttime(pgid)
        if leader is not None and leader != starttime:
            clear()
            return signalled
        members = _orca_group_member_pids(pgid)
        if not members:
            break
        for pid in members:
            signalled = _signal_orca_group_member(pid, pgid, sig) or signalled
        deadline = time.monotonic() + _ORCA_KILL_GRACE
        while time.monotonic() < deadline:
            if not _orca_group_member_pids(pgid):
                break
            time.sleep(0.01)
    if _orca_group_member_pids(pgid):
        return signalled  # still there: keep the record for the next probe
    clear()
    return signalled


def _orca_reap_orphan_orca_groups() -> bool:
    """Reap groups left by collectors that are no longer running.

    True when anything was signalled. The validated directory is scanned once
    per tick; a record whose owner is still alive belongs to an in-flight
    probe (a tick probes Orca twice) and is left completely alone — reaping it
    would cause the very stall this journal exists to prevent. A dead owner's
    group is reaped, and invalid, stale, foreign-boot and interrupted-write
    records are dropped so they cannot accumulate.

    Residual: a caller that keeps probing in the SAME long-lived process skips
    its own records until it exits. The panel is not shaped that way (each poll
    is a fresh collector), so an orphan is always another process's record by
    the time the next probe reaps it.
    """
    dir_fd = _orca_journal_hold_dir()
    if dir_fd is None:
        return False
    try:
        try:
            names = os.listdir(dir_fd)
        except OSError:
            return False
        signalled = False
        for name in names:
            if name.endswith(".tmp"):
                identity = _orca_record_identity(name[:-4])
                if identity is not None:
                    owner, start = identity
                    current = _proc_starttime(owner)
                    if current is None or (start is not None and current != start):
                        _orca_unlink_quietly(name, dir_fd)
                continue
            identity = _orca_record_identity(name)
            if identity is None:
                continue
            owner = identity[0]
            record = _orca_read_orphan(owner, name=name)
            if record is None:
                _orca_clear_orphan(owner, name=name)
                continue
            if not _orca_owner_is_dead(owner, record[4]):
                continue  # a live collector's group is never ours to signal
            signalled = _orca_reap_recorded_group(
                record,
                lambda owner=owner, name=name: _orca_clear_orphan(
                    owner, name=name)) or signalled
        return signalled
    finally:
        os.close(dir_fd)


def _tick_budget(ceiling: float) -> float:
    """Clamp `ceiling` seconds to what is left of the status build's budget."""
    if _TICK_DEADLINE is None:
        return ceiling
    return min(ceiling, _TICK_DEADLINE - time.monotonic())


def _kill_orca_process_group(proc: "subprocess.Popen[bytes]") -> None:
    """Kill the CLI's whole process group (it leads its own session) and reap.

    The group — not just the direct child — is what gets signaled, and the
    escalation keeps going until the GROUP is empty: a child that survives
    SIGTERM (or ignores it) is still there after the direct child was reaped,
    and leaving it would hand the next retry a stray process. Only this call
    reaches the CLI's helpers, because PR_SET_PDEATHSIG is cleared for the
    children of fork(2).

    With start_new_session the CLI is a session leader, so it cannot leave
    this group (setsid/setpgid both fail EPERM for it) and a group holding it
    cannot make killpg raise ESRCH. The direct-child kill after the loop is
    therefore only a last-resort net for the case where the group check and the
    signal disagree; it is never the primary mechanism.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _orca_group_alive(proc.pid):
            break
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        except PermissionError:
            try:
                proc.kill()
            except (ProcessLookupError, PermissionError):
                pass
        # Reap the direct child inside the grace window; the group check at
        # the top of the next pass decides whether a survivor needs SIGKILL.
        try:
            proc.wait(timeout=_ORCA_KILL_GRACE)
        except subprocess.TimeoutExpired:
            pass
    if proc.poll() is None:  # still alive after the group kill: last resort
        try:
            proc.kill()
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=_ORCA_KILL_GRACE)
    except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL unkillable only
        pass


def _drain_orca_stdout(proc: "subprocess.Popen[bytes]", deadline: float) -> Tuple[bytes, str]:
    """Read stdout until EOF, the byte cap, or the wall-clock deadline.

    Returns (bytes, reason) with reason in {"eof", "timeout", "overflow"}.
    The read is non-blocking and deadline-aware on purpose: a blocking
    read(n) parks forever when the producer holds the pipe open without
    writing, so a `timeout` applied only to wait() would never fire. Nothing
    here sleeps past `deadline`, so one tick can never wedge the collector.
    """
    if proc.stdout is None:  # pragma: no cover - Popen(stdout=PIPE) sets it
        raise RuntimeError("orca CLI stdout pipe was not created")
    os.set_blocking(proc.stdout.fileno(), False)
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    chunks: List[bytes] = []
    total = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return b"".join(chunks), "timeout"
            if not selector.select(remaining):
                return b"".join(chunks), "timeout"
            try:
                chunk = os.read(proc.stdout.fileno(), min(8192, _ORCA_MAX_BYTES + 1 - total))
            except BlockingIOError:
                continue
            if not chunk:
                return b"".join(chunks), "eof"
            chunks.append(chunk)
            total += len(chunk)
            if total > _ORCA_MAX_BYTES:
                return b"".join(chunks)[:_ORCA_MAX_BYTES], "overflow"
    finally:
        selector.close()


def _orca_cli_for_spawn() -> Tuple[str, str]:
    """Re-validate the configured CLI and return ``(path, "")`` or a refusal.

    `ORCA_CLI` is an injection point for the suite (and may be empty when no
    trusted binary was found at import); every value is validated again here so
    a file swapped after resolution is refused instead of exec'd.
    """
    if ORCA_CLI:
        trusted = _orca_cli_trusted_executable(ORCA_CLI)
        if trusted:
            return trusted, ""
        return "", f"{ORCA_CLI!r} is not a trusted executable"
    return resolve_orca_cli()


def _orca_cli_refusal(reason: str) -> None:
    """Record why the CLI was refused (empty clears it for the footer)."""
    global _ORCA_CLI_REFUSAL
    _ORCA_CLI_REFUSAL = str(reason or "")[:160]


def query_orca_terminals(timeout: float = 4.0) -> List[Dict[str, Any]]:
    """Return the live terminals known to the Orca runtime, cached briefly.

    Single bounded subprocess invocation with structural output capping:
    the raw stdout is read through a 256 KiB ceiling so a runaway Orca
    endpoint cannot exhaust memory before JSON parsing.  Terminal count
    and per-field sizes are also capped.

    `timeout` is one wall-clock budget for the whole invocation — spawn,
    read and exit — not a wait() applied after an unbounded read, so a
    stalled runtime that holds stdout open without writing cannot park this
    collector. The budget is measured from before Popen, except for Popen's
    own fork/exec step, which cannot be interrupted from this thread.

    A FAILED call (timeout, cap, non-zero exit) loses its whole process GROUP
    while this collector is alive (the CLI leads its own session), which is
    what reaches the helpers it may have forked — including a CLI that already
    exited with a helper holding the pipe. A clean poll kills nothing: whatever
    the CLI leaves in its own session then belongs to the runtime (an
    auto-started daemon that did not detach), not to this probe.

    The CLI process itself carries PR_SET_PDEATHSIG, so it dies even when the
    panel SIGKILLs this collector; its fork()ed helpers are covered only by the
    in-band group kill above. The orphan journal closes that gap: each probe
    records its own process group (keyed by its pid) once the CLI is spawned and
    clears it only on a verified clean exit, and the next probe reaps the groups
    of collectors that are dead — never those of a live, in-flight sibling
    probe. Repeated failed retries therefore cannot accumulate Orca processes,
    and a SIGKILLed collector costs a lost reply and nothing more.

    Inside a status build the call is also clamped to what is left of the tick
    budget, minus the time its own teardown needs: a probe that cannot finish
    its group kill before Panel.qml's watchdog fires is never started, and one
    whose spawn overran the deadline is cleaned up in-band, so the watchdog is
    never what ends a probe. One step is not bounded from inside this process:
    Popen's fork/exec is uninterruptible, and between the child's exec and the
    record write below there are a few bytecodes in which the CLI could fork a
    helper. Closing that would need a supervisor process of its own — more
    attack surface than the microseconds are worth — so it is stated here
    instead of being claimed away.

    Known trade-off: if the CLI auto-starts a runtime daemon that stays in this
    session (does not double-fork into its own), a FAILED call takes that daemon
    down too, and so does a reap of a record left by a collector killed between
    spawn and the verified-clean clear (the record is held through EOF and the
    exit wait precisely to cover a helper forked at EOF). That is deliberate —
    the alternative is leaving, on every retry, exactly the helper processes
    this scan was blocked for — and it can only happen on a call that already
    failed or was killed mid-drain.

    A failure is remembered for the rest of the tick (a tick calls this twice —
    the roster scan and the `orca_connected` probe) and for _ORCA_CACHE_TTL
    seconds of wall clock, so a wedged runtime cannot spend two full budgets
    plus kill overhead inside Panel.qml's stall timer. The tick identity is
    bumped by fetch_all_agents(), so a tick whose other stages overrun the TTL
    still does not re-probe what already failed. The success stamp is taken when
    the call completes, so a slow success is not re-probed by the second call
    either.

    On success the result is cached for _ORCA_CACHE_TTL seconds.  On
    failure (CLI missing, timeout, non-JSON) we do NOT poison the roster —
    the most recent good result (or [] on the very first call) is returned
    and its timestamp is left alone, so a transient Orca CLI hang can't blank
    out the roster for the whole TTL. Only the failure back-off is recorded.
    """
    # Once per tick: records left by collectors that died mid-probe are this
    # probe's to clean up. Gated on the tick (not on wall clock) so a degraded
    # tick cannot pay for the /proc sweep twice. Groups whose owner is still
    # alive are skipped by the reaper — they belong to an in-flight sibling
    # probe in the same tick.
    if _ORCA_CACHE["reap_tick"] != _ORCA_CACHE["tick"]:
        _ORCA_CACHE["reap_tick"] = _ORCA_CACHE["tick"]
        _orca_reap_orphan_orca_groups()

    now = time.monotonic()
    if now - _ORCA_CACHE["ts"] < _ORCA_CACHE_TTL:
        return _ORCA_CACHE["terminals"]
    if (_ORCA_CACHE["failed_tick"] == _ORCA_CACHE["tick"]
            or now - _ORCA_CACHE["failed_ts"] < _ORCA_CACHE_TTL):
        # This tick (or the last few seconds) already failed: serve
        # last-known-good instead of paying the budget twice. The roster is
        # never blanked by this. The tick arm is released only by the bump in
        # fetch_all_agents(), so a caller outside a status build must not rely
        # on it — the wall-clock arm is the always-available release.
        return _ORCA_CACHE["terminals"]

    cli, cli_refusal = _orca_cli_for_spawn()
    if not cli:
        print(f"agent_ctl: orca CLI refused ({cli_refusal}); skipping Orca terminal scan",
              file=sys.stderr)
        _orca_cli_refusal(cli_refusal or "no trusted orca executable")
        _ORCA_CACHE["failed_ts"] = time.monotonic()
        _ORCA_CACHE["failed_tick"] = _ORCA_CACHE["tick"]
        return _ORCA_CACHE["terminals"]
    # A resolved CLI is a clean probe start; clear a refusal left by an earlier
    # tick so the footer does not keep claiming the roster is missing.
    _orca_cli_refusal("")

    # Clamp to the tick, then hold back what the teardown needs. A probe
    # admitted below the floor could reach the panel's watchdog while still
    # inside its finally block, which is the exact kill this guards against.
    budget = _tick_budget(timeout)
    if _TICK_DEADLINE is not None:
        if budget < _ORCA_MIN_BUDGET + _ORCA_CLEANUP_RESERVE:
            _ORCA_CACHE["failed_ts"] = time.monotonic()
            _ORCA_CACHE["failed_tick"] = _ORCA_CACHE["tick"]
            return _ORCA_CACHE["terminals"]
        budget -= _ORCA_CLEANUP_RESERVE

    terminals: List[Dict[str, Any]] = []
    failure = True  # only a clean, parseable reply flips this
    usable = False  # a successful roster may also be cached
    proc: Optional["subprocess.Popen[bytes]"] = None
    reason = ""
    try:
        deadline = time.monotonic() + budget
        parent_pid = os.getpid()
        proc = subprocess.Popen(
            [cli, "terminal", "list", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_orca_cli_exec_env(),
            start_new_session=True,
            preexec_fn=_orca_child_preexec(parent_pid),
        )
        try:
            # From here until the call is proven clean this record is the only
            # evidence a later process would have of the group if this one dies.
            _orca_record_orphan(proc.pid)
            # Popen returns once the child has execed, but a paused scheduler
            # or a slow exec can spend the whole budget before we get here. The
            # admission check above cannot see that, so re-check now that the
            # pid is known: an overrun is cleaned up in-band instead of left
            # running under a watchdog that is about to fire.
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(proc.args, budget)
            stdout_bytes, reason = _drain_orca_stdout(proc, deadline)
            if reason == "eof":
                # stdout closed: the CLI is done or about to exit, and the
                # only thing left to spend the budget on is its exit status.
                # The record stays through this wait on purpose: EOF says
                # nothing about the group (a leader can close stdout, fork a
                # helper and keep running), so only a verified clean exit may
                # clear it.
                try:
                    proc.wait(timeout=max(0.01, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    reason = "timeout"
            if reason == "eof" and proc.returncode == 0:
                stdout = stdout_bytes.decode("utf-8", errors="replace")
                if stdout.strip():
                    try:
                        payload = json.loads(stdout)
                    except ValueError:
                        payload = None  # unusable output: still a failed call
                    if isinstance(payload, dict):
                        # A well-formed reply — even {"ok": false} — proves the
                        # CLI closed stdout and exited 0 on purpose. That is a
                        # clean teardown; only unparseable/empty output can be
                        # the wedged-helper case the group kill exists for.
                        failure = False
                        if payload.get("ok"):
                            result = payload.get("result") or {}
                            raw = result.get("terminals")
                            if isinstance(raw, list):
                                terminals = [
                                    _cap_fields(t)
                                    for t in raw
                                    if isinstance(t, dict)
                                ][:_ORCA_MAX_TERMINALS]
                                usable = True
        finally:
            # A FAILED call loses its whole group, and this is NOT gated on the
            # leader being alive: a CLI that already exited while a helper kept
            # stdout open must still lose that helper. A zero exit whose output
            # is empty or unparseable is a failure too — it is not a clean
            # teardown — so its helpers die here as well. A parseable reply
            # signals nothing: leftovers in the CLI's session are the runtime's,
            # not this probe's — and its leader is already reaped above, so no
            # pgid is signalled after its pid could have been recycled.
            if failure and proc is not None:
                _kill_orca_process_group(proc)
                # Zombies still answer killpg(0) until their parent reaps them;
                # only a live member can hold the pipe open for the next probe.
                if not _orca_group_member_pids(proc.pid):
                    _orca_clear_orphan()
            if proc is not None and proc.stdout is not None:
                proc.stdout.close()

        if failure:
            if reason == "timeout":
                raise subprocess.TimeoutExpired(proc.args, budget)
            if reason == "overflow":
                raise ValueError(f"orca terminal list exceeded {_ORCA_MAX_BYTES} bytes")
            raise ValueError("orca terminal list returned an unusable payload")
        # Only a clean, parseable call clears its record: the CLI exited 0 and
        # answered, so anything left in its session is the runtime's own daemon,
        # not this probe's. A parseable non-success ({"ok": false}) clears the
        # record too but serves last-known-good — it must not poison the cache.
        _orca_clear_orphan()
        if usable:
            # Stamped at completion, not at entry: a 4 s success must not be
            # re-probed by the second call in the same tick just because the
            # TTL ran out meanwhile.
            _ORCA_CACHE["ts"] = time.monotonic()
            _ORCA_CACHE["terminals"] = terminals
            return terminals
        print("agent_ctl: orca runtime not connected; serving last-known-good",
              file=sys.stderr)
        _ORCA_CACHE["failed_ts"] = time.monotonic()
        _ORCA_CACHE["failed_tick"] = _ORCA_CACHE["tick"]
        return _ORCA_CACHE["terminals"]
    except FileNotFoundError:
        print("agent_ctl: orca CLI not found; skipping Orca terminal scan", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print("agent_ctl: orca terminal list timed out; serving last-known-good", file=sys.stderr)
    except Exception as e:
        # Non-JSON output, transient runtime errors, etc. -> treat as no data.
        print(f"agent_ctl: orca terminal list failed ({e}); serving last-known-good", file=sys.stderr)

    # Failure path: return the last good roster (may be [] on first call) and
    # never refresh its timestamp, but do record the failure so the second call
    # in this tick serves the roster instead of re-paying the deadline.
    # Stamped at failure time, not at entry: the back-off must not shrink by
    # however long the failed call took.
    _ORCA_CACHE["failed_ts"] = time.monotonic()
    _ORCA_CACHE["failed_tick"] = _ORCA_CACHE["tick"]
    return _ORCA_CACHE["terminals"]


def _orca_terminal_pid(term: Dict[str, Any]) -> Optional[int]:
    """Best-effort process id for one Orca terminal roster row, or None.

    The roster shape is version-dependent, so accept the flat and nested
    spellings. None means "no pid on the roster side", which lets the merge
    fall back to the workspace prefix only when the DB card has no pid either.
    """
    for key in ("pid", "processId", "agentPid", "foregroundPid"):
        value = term.get(key)
        if isinstance(value, int) and value > 0:
            return value
    for container_key in ("foreground", "process", "agent"):
        container = term.get(container_key)
        if isinstance(container, dict):
            value = container.get("pid")
            if isinstance(value, int) and value > 0:
                return value
    return None


def scan_orca_agents(claimed_sessions: Set[str]) -> List[Dict[str, Any]]:
    """Discover AI agents running in Orca-managed terminals and native sessions.

    Two sources, merged rather than run blind:

    * ``agent-session-domain.db`` (read-only) is authoritative for state,
      prompt and identity. It yields exactly one card per ``session_id``.
    * ``orca terminal list`` is only for terminal-only sessions. It has no
      reliable handle<->session key, so a terminal whose worktree path is
      already described by a DB card is skipped: the DB card wins.

    Excludes bare shells, disconnected and orphaned terminals; dedupes against
    other sources via claimed_sessions when session enrichment applies.
    """
    global _ORCA_DB_READABLE
    db_readable, db_cards = read_orca_sessions()
    _ORCA_DB_READABLE = db_readable

    orca_agents: List[Dict[str, Any]] = []
    db_workspace_paths: Set[str] = set()
    db_by_prefix: Dict[str, List[Optional[int]]] = {}
    for card in db_cards:
        ws_path = str(card.pop("_workspace_path", "") or "")
        if ws_path:
            db_workspace_paths.add(ws_path)
        ws_prefix = str(card.pop("_workspace_prefix", "") or "")
        ws_pid = card.pop("_workspace_pid", None)
        if not isinstance(ws_pid, int) or ws_pid <= 0:
            ws_pid = None
        if ws_prefix:
            db_by_prefix.setdefault(ws_prefix, []).append(ws_pid)
        orca_agents.append(card)

    for term in query_orca_terminals():
        try:
            # Skip orphaned (runtime lost the pty) and dead terminals; keep a
            # little slack for connected=false flaps on freshly spawned tabs.
            if term.get("orphaned"):
                continue
            if not term.get("connected", True) and not term.get("lastOutputAt"):
                continue

            agent_type = classify_orca_terminal(term)
            if not agent_type:
                continue

            cwd = str(term.get("worktreePath") or "")
            # The DB card is authoritative when both sources describe the same
            # workspace. There is no handle<->session id, so:
            #   * a worktree is narrowed by its path (second signal);
            #   * a folder has no path, so its 1:1 key is the process id. The
            #     prefix is used only when NEITHER side has a pid; otherwise a
            #     different agent in the same folder would lose its card.
            term_workspace_id = str(term.get("worktreeId") or term.get("workspaceId") or "")
            term_workspace_prefix = term_workspace_id.split("::", 1)[0].strip()
            if (db_readable
                    and term_workspace_prefix
                    and term_workspace_prefix in db_by_prefix):
                card_pids = [pid for pid in db_by_prefix[term_workspace_prefix]
                             if pid is not None]
                term_pid = _orca_terminal_pid(term)
                if term_pid is not None and card_pids and term_pid in card_pids:
                    continue
                if term_pid is None and not card_pids:
                    continue
                # Residual, deliberate: on this Orca build
                # `orca terminal list --json` carries no pid at all (`handle`,
                # `ptyId`, `incarnationId`, `worktreeId`, `worktreePath`, ...),
                # so _orca_terminal_pid() returns None for every roster row.
                # `providerHandleChain[].handle` is a provider session
                # descriptor, not a terminal handle, so it cannot serve as the
                # join key either. Keeping the terminal card is therefore the
                # intended outcome: a visible duplicate is safer than a
                # silently hidden agent.
            if db_readable and cwd and os.path.normpath(cwd) in db_workspace_paths:
                continue
            repo_name = os.path.basename(cwd.rstrip("/")) if cwd else ""
            clean_cwd = shorten_path(cwd)

            branch_raw = str(term.get("branch") or "")
            branch_name = branch_raw.split("/")[-1] if branch_raw else ""

            handle = str(term.get("handle") or "")
            pane_id = f"orca:term:{handle}"

            # Enrich from the same transcript sessions other sources use, so
            # prompt/model/status match the rest of the roster. Claimed
            # sessions are shared to avoid double-counting one transcript.
            session_path = find_latest_session_for_cwd(agent_type, cwd, claimed_sessions)
            user_goal = None
            detail_text = None
            model_name = None
            status_override = None
            has_question = False

            if session_path:
                claimed_sessions.add(session_path)
                if agent_type == "omp" and os.path.exists(session_path):
                    user_goal, detail_text, model_name, status_override, has_question = extract_omp_task_from_session(session_path)
                elif agent_type == "pi" and os.path.exists(session_path):
                    user_goal, detail_text, model_name, status_override, has_question = extract_pi_task_from_session(session_path)
                elif agent_type == "grok":
                    user_goal, detail_text, model_name, status_override, has_question = extract_grok_task_from_session(session_path)
                elif agent_type == "hermes":
                    _, model_name, _, _, detail_text, status_override, has_question = extract_hermes_session_info(source_preference=HERMES_TUI_SOURCES)
            elif agent_type == "omp":
                model_name = get_omp_default_model()

            # Fall back to Orca's own preview snippet for the detail line:
            # ANSI-stripped, secret-redacted, first meaningful line only.
            preview_line = extract_first_line(clean_ansi(str(term.get("preview") or "")))
            detail_display = detail_text or user_goal or preview_line or clean_cwd

            title_candidates = [
                user_goal,
                clean_title(str(term.get("title") or "")),
                f"{agent_display_name(agent_type)} in {repo_name}" if repo_name else "",
            ]
            effective_title = next((t for t in title_candidates if t),
                                   agent_title(agent_type, in_orca=True))

            # Status: live session inference wins, then recency of output.
            # A terminal that produced output within the last 30s while we
            # could not prove otherwise is treated as working.
            if status_override:
                effective_status = status_override
                if has_question and status_override != "waiting":
                    effective_status = "waiting"
            else:
                last_out_ms = term.get("lastOutputAt")
                recent = bool(last_out_ms) and (time.time() * 1000 - float(last_out_ms)) < 30000
                effective_status = "working" if recent else "idle"

            workspace_label = f"Orca · {repo_name}" if repo_name else "Orca"

            orca_agents.append({
                "pane_id": pane_id,
                "pid": None,
                "origin": "orca",
                "origin_label": "Orca Terminal",
                "agent": agent_type,
                "agent_display": agent_display_name(agent_type),
                "status": effective_status,
                "title": effective_title,
                "detail": detail_display,
                "cwd": clean_cwd,
                "repo": repo_name,
                "workspace": workspace_label,
                "tab": str(term.get("title") or "").strip() or "Orca terminal",
                "pane_label": branch_name or "Orca worktree",
                "focused": False,
                "model": clean_model_name(model_name) if model_name else "",
                "session_path": session_path or "",
                "has_question": has_question,
                # No Orca focus/kill target exists in the DB or the CLI roster.
                # An orca: target refuses in focus_pane()/kill_target(); hide
                # both controls instead of offering an action that cannot work.
                "can_focus": False,
                "can_control": False,
            })
        except Exception:
            continue
    return orca_agents


def _hermes_executable_token(cmd: str, argv: Optional[List[str]]) -> str:
    """Executable identity for one process: argv[0] wins, else first cmd token."""
    if argv:
        first_arg = (argv[0] or "").strip()
        if first_arg:
            return first_arg
    tokens = (cmd or "").split()
    return tokens[0] if tokens else ""


def is_hermes_desktop_gui_process(cmd: str, argv: Optional[List[str]] = None) -> bool:
    """True for Hermes Desktop Electron app/launcher processes (issue #24).

    Crashpad matches a bare "/Hermes" substring via its
    --database=.../Hermes/Crashpad argument but is a crash reporter, never a
    window or session — so the check is on the executable token, not the whole
    argument line. A missing/empty executable identity fails OPEN (not excluded).
    """
    text = cmd or ""
    if "--type=" in text:
        return False
    if "/Hermes" not in text:
        return False
    exe_name = os.path.basename(_hermes_executable_token(text, argv)).lower()
    if exe_name and "crashpad" in exe_name:
        return False
    return True


def hermes_desktop_gui_child_pids(pid: int) -> List[int]:
    """Direct children of one PID via a ppid-only /proc walk.

    Fail-OPEN by design: any error returns [] and the caller keeps the process
    instead of dropping it. Never raises.
    """
    try:
        entries = glob.glob("/proc/[0-9]*")
    except Exception:
        return []
    kids: List[int] = []
    for entry in entries:
        try:
            child = int(os.path.basename(entry))
            if child <= 0 or child == pid:
                continue
            with open(os.path.join(entry, "stat"), "r") as sf:
                content = sf.read()
            # comm may itself contain spaces/parens: ppid follows the last ")".
            tail = content[content.rfind(")") + 1:].split()
            if len(tail) < 2:
                continue
            if int(tail[1]) == pid:
                kids.append(child)
        except Exception:
            continue
    return kids


def is_t3_process(cmd: str, argv: Optional[List[str]] = None) -> bool:
    """True when a process belongs to T3 Code (desktop app, AppImage, server, or launcher)."""
    text = cmd or ""
    if not text and not argv:
        return False
    exe_name = os.path.basename(_hermes_executable_token(text, argv)).lower()
    if exe_name in ("t3code", "t3-code", "t3-code.appimage"):
        return True
    if exe_name.startswith("t3-code") and exe_name.endswith(".appimage"):
        return True
    lowered = text.lower()
    if "user-data-dir=" in lowered:
        # Only a real T3 executable may claim a --user-data-dir profile: bare
        # substring matching made `/usr/lib/electron/electron
        # --user-data-dir=.../t3code` and `code --user-data-dir=/tmp/t3code-x`
        # look like T3, and a false *server* match diverts their agent
        # descendants into the T3 bucket.
        if exe_name in ("t3code", "t3-code", "t3-code.appimage") or exe_name.startswith("t3-code"):
            return True
    if any(marker in lowered for marker in ("com.t3tools.t3code", ".mount_t3-cod", "/t3code/t3code")):
        if "t3code" in lowered or "t3-cod" in lowered:
            return True
    if ("apps/server/dist/bin.mjs" in lowered or "apps/server/dist/process-launcher.mjs" in lowered) and (
        "t3code" in lowered or "/.t3/" in lowered or "t3-cod" in lowered
    ):
        return True
    return False


def is_t3_server_process(cmd: str, argv: Optional[List[str]] = None) -> bool:
    """True for a live T3 Code desktop app or server root process (not helpers/renderers)."""
    if not is_t3_process(cmd, argv):
        return False
    lowered = (cmd or "").lower()
    if "--type=" in lowered:
        return False
    if any(skip in lowered for skip in ("acp-mcp-bridge", "acp-mcp-call", "crashpad", "process-launcher.mjs", "t3-resource-monitor")):
        return False
    return True


def is_orca_process(cmd: str, argv: Optional[List[str]] = None) -> bool:
    """True when a process belongs to the Orca desktop app (window, daemon, or ACP host).

    Orca spawns native/ACP provider sessions under its own process tree
    (`orca-ide` -> `orca-provider-exec` -> bwrap -> provider). Those are not
    terminal-window agents, so the standalone scan must not label them as a
    generic ``Terminal (Orca)`` card. The executable tokens are matched, not a
    bare "orca" substring: a terminal running a command that merely mentions
    Orca is not Orca's own process.
    """
    text = cmd or ""
    if not text and not argv:
        return False
    exe_name = os.path.basename(_hermes_executable_token(text, argv)).lower()
    if exe_name in ("orca-ide", "orca", "orca-provider-exec", "orca-sidecar"):
        return True
    lowered = text.lower()
    if "/stably-orca/" in lowered or "resources/bin/orca-provider-exec" in lowered:
        return True
    return False


def find_t3_hypr_window(clients: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return the Hyprland window for T3 Code, if one is open.

    Matched on class only. A title prefix is not identity: a Firefox window
    opened on "T3 Code documentation" or a Ghostty window titled "T3 Code
    (Beta)" reported the same initialTitle and would have been focused as T3.
    """
    for c in clients:
        cls = (c.get("class") or "").lower()
        init_cls = (c.get("initialClass") or "").lower()
        if cls in ("com.t3tools.t3code", "t3code", "t3-code") or init_cls in ("com.t3tools.t3code", "t3code", "t3-code"):
            return c
    return None


def _validate_t3_db_file(
    path: str,
    trust_root: str,
    uid: Optional[int] = None,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Optional[str]:
    """Validate that a T3 SQLite DB path is a regular, non-symlink, owner-trusted file."""
    if not path or not os.path.isabs(path) or not trust_root or not os.path.isabs(trust_root):
        return None
    own = os.getuid() if uid is None else uid
    trusted_uids: Sequence[int] = (own, 0) if ancestor_uids is None else tuple(ancestor_uids)
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if st.st_uid != own:
        return None
    if stat.S_IMODE(st.st_mode) & HERMES_CONFINE_MODE:
        return None
    real = os.path.realpath(path)
    real_root = os.path.realpath(trust_root)
    if not _within(real, real_root):
        return None
    if not _chain_trusted(real, trusted_uids, real_root):
        return None
    return real


def t3_state_db_path(
    uid: Optional[int] = None,
    home: Optional[str] = None,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Optional[str]:
    """Return the validated path to T3 Code's statev2.sqlite, or None if absent/untrusted."""
    own = os.getuid() if uid is None else uid
    base = validated_home(own, ancestor_uids) if home is None else home
    if not base:
        return None
    candidates: List[str] = []
    declared = os.environ.get(T3_HOME_ENV) or ""
    if declared and os.path.isabs(declared):
        real_decl = os.path.realpath(declared)
        if real_decl != base and _within(real_decl, base):
            candidates.append(os.path.join(real_decl, "userdata", "statev2.sqlite"))
            candidates.append(os.path.join(real_decl, "statev2.sqlite"))
    candidates.append(os.path.join(base, ".t3", "userdata", "statev2.sqlite"))
    for cand in candidates:
        valid = _validate_t3_db_file(cand, base, own, ancestor_uids)
        if valid:
            return valid
    return None


def _parse_iso_timestamp(value: Any) -> Optional[float]:
    """Parse an ISO-8601 timestamp string into a UTC POSIX epoch float."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _safe_json_dict(raw: Any) -> Dict[str, Any]:
    """Parse a JSON string into a dict, returning {} on any failure."""
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def normalize_t3_provider(provider: Any, driver: Any = None) -> Tuple[str, str]:
    """Map a T3 Code provider/driver name to (agent_key, display_name)."""
    for candidate in (provider, driver):
        raw = str(candidate or "").strip().lower()
        if not raw:
            continue
        if raw in ("antigravity", "agy"):
            return "agy", "Agy"
        if raw == "opencode":
            return "opencode", "OpenCode"
        if raw in ("claude", "claude-code", "claude_code", "claudeagent", "anthropic"):
            return "claude", "Claude"
        if raw in ("codex", "openai"):
            return "codex", "Codex"
        if raw == "omp":
            return "omp", "OMP"
        if raw == "pi":
            return "pi", "Pi"
        if raw == "hermes":
            return "hermes", "Hermes"
        if raw == "grok":
            return "grok", "Grok"
        if raw == "cursor":
            return "cursor", "Cursor"
        if raw in ("gemini", "gemini-cli"):
            return "gemini", "Gemini"
        sanitized = re.sub(r"[^a-z0-9_-]", "", raw)[:32]
        if sanitized:
            return sanitized, sanitized.capitalize()
    return "agent", "Agent"


def _t3_text(value: Any) -> str:
    """Coerce an agent-written payload field to display text.

    Payload leaves are untrusted JSON: a number or object where a string is
    expected must degrade to "", not raise AttributeError on .strip() and take
    the whole card down with it.
    """
    return value.strip() if isinstance(value, str) else ""


def _t3_waiting_detail(req_row: Optional[Dict[str, Any]], waiting_items: List[Dict[str, Any]]) -> str:
    """Build a concise waiting prompt detail line from T3 runtime request / turn item."""
    for item in waiting_items:
        itype = (item.get("type") or "").lower()
        payload = _safe_json_dict(item.get("payload_json"))
        if itype == "user_input_request":
            questions = payload.get("questions")
            if isinstance(questions, list) and questions:
                q0 = questions[0] if isinstance(questions[0], dict) else {}
                header = _t3_text(q0.get("header"))
                qtext = extract_first_line(str(q0.get("question") or ""), 120)
                if header and qtext:
                    return f"{header}: {qtext}"
                if qtext:
                    return qtext
                if header:
                    return f"Input needed: {header}"
            return "Waiting for your input"
        if itype == "secret_request":
            label = _t3_text(payload.get("label")) or _t3_text(payload.get("title"))
            return f"Secret required: {label}" if label else "Waiting for secret"
        if itype == "link_request":
            title = _t3_text(payload.get("title"))
            return title or "Waiting to link environment"
        title = _t3_text(payload.get("title"))
        if title:
            return title

    if req_row:
        kind = (req_row.get("kind") or "").lower()
        if "approval" in kind:
            return "Approval required"
        if "secret" in kind:
            return "Waiting for secret"
        if "input" in kind:
            return "Waiting for your input"
    return "Waiting for your input"


def _t3_working_detail(run_status: str, running_items: List[Dict[str, Any]]) -> str:
    """Build a concise active tool/activity detail line for a running T3 turn."""
    for item in running_items:
        itype = (item.get("type") or "").lower()
        payload = _safe_json_dict(item.get("payload_json"))
        title = _t3_text(payload.get("title"))
        if itype == "command_execution":
            if title and title.lower() not in ("ran command", "command", "run command"):
                return title
            cmd_in = payload.get("input")
            if isinstance(cmd_in, str) and cmd_in.strip():
                return f"Running: {extract_first_line(cmd_in, 100)}"
            if isinstance(cmd_in, dict):
                cmd_str = cmd_in.get("command") or cmd_in.get("CommandLine") or ""
                if isinstance(cmd_str, str) and cmd_str.strip():
                    return f"Running: {extract_first_line(cmd_str, 100)}"
            return "Running command…"
        if itype == "file_change":
            fname = payload.get("fileName") or payload.get("path") or ""
            if isinstance(fname, str) and fname.strip():
                return f"Editing {os.path.basename(fname.strip())}"
            return title or "Editing file…"
        if itype == "file_search":
            return title or "Searching files…"
        if itype == "web_search":
            return title or "Searching web…"
        if itype == "dynamic_tool":
            if title:
                return title
            tname = payload.get("toolName") or ""
            return f"Running {tname}…" if tname else "Running tool…"
        if itype == "subagent":
            return f"Subagent: {title}" if title else "Running subagent…"
        if itype == "assistant_message":
            text = payload.get("text")
            if isinstance(text, str) and text.strip():
                return extract_first_line(text, 120)
            return "Responding…"
        if itype == "reasoning":
            return "Thinking…"

    if run_status == "queued":
        return "Queued"
    if run_status == "preparing":
        return "Preparing workspace…"
    if run_status == "starting":
        return "Starting agent…"
    return "Working…"


def _t3_error_fallback(ps_payload: Dict[str, Any]) -> str:
    """Error detail from the provider session when the turn item has none."""
    last_err = ps_payload.get("lastError")
    if isinstance(last_err, str) and last_err.strip():
        return extract_first_line(last_err, 120)
    return "Run failed"


def _t3_latest_turn_texts(
    cur: sqlite3.Cursor, threads: Sequence[Tuple[str, Optional[str]]],
) -> Dict[str, Dict[str, str]]:
    """Fetch the latest assistant/error text for MANY threads in ONE query.

    Asking per thread meant one unindexed scan + temp sort per card, so cost was
    (cards x table size): a 483 MiB honest install blew the 4 s budget and lost
    every card to the fallback. One window function ranks rows for the whole
    candidate set, so a 483 MiB install now reads in 0.63 s instead of aborting
    (measured 36 ms where 32 per-thread queries took 1000 ms on one table). The
    query still SCANs the item table once — cost is O(rows) with the 32x
    constant removed, not O(cards) — which is why the deadline still matters.

    Each entry is (thread_id, run_id). The run id scopes the pick to the thread's
    CURRENT run: without it, a thread whose newest run produced no message would
    show the previous run's text as if it were current.
    """
    wanted = [(t, r) for (t, r) in threads if t]
    if not wanted:
        return {}
    # One OR-term per thread: either "this thread AND its run", or just the
    # thread when the run is unknown.
    clauses: List[str] = []
    params: List[Any] = []
    unknown_run = False
    for tid, run_id in wanted:
        if run_id:
            clauses.append("(thread_id = ? AND run_id = ?)")
            params.extend([tid, run_id])
        else:
            clauses.append("(thread_id = ?)")
            params.append(tid)
            unknown_run = True
    # T3 resets `ordinal` per run, so ordering by ordinal alone across runs picks
    # an arbitrary (in practice the OLDEST) run. When any thread has no run id,
    # break ties by the newest row timestamp so a degraded lookup cannot surface
    # a stale message as if it were current.
    order = "ordinal DESC" + (", updated_at DESC" if unknown_run else "")
    query = (
        "SELECT thread_id, type, substr(payload_json, 1, %d) AS payload_json FROM ("
        "  SELECT thread_id, type, payload_json, ordinal, updated_at,"
        "         ROW_NUMBER() OVER (PARTITION BY thread_id, type ORDER BY %s) AS rn"
        "  FROM orchestration_v2_projection_turn_items"
        "  WHERE type IN ('assistant_message', 'error') AND (%s)"
        ") WHERE rn = 1;"
    ) % (T3_MAX_ROW_BYTES, order, " OR ".join(clauses))
    out: Dict[str, Dict[str, str]] = {}
    try:
        rows = cur.execute(query, tuple(params)).fetchall()
    except Exception:
        return {}
    for row in rows:
        payload = _safe_json_dict(row["payload_json"])
        slot = out.setdefault(row["thread_id"], {})
        if row["type"] == "assistant_message":
            text = payload.get("text")
            if isinstance(text, str) and text.strip():
                line = extract_first_line(text, 120)
                if line:
                    slot["assistant"] = line
        else:
            failure = payload.get("failure") if isinstance(payload.get("failure"), dict) else {}
            msg = failure.get("message") or payload.get("title") or ""
            if isinstance(msg, str) and msg.strip():
                line = extract_first_line(msg, 120)
                if line:
                    slot["error"] = line
    return out


class _T3Refused(Exception):
    """Internal: a descriptor failed a confinement check."""


def _open_validated_t3_file(
    path: str,
    root_real: str,
    own: int,
    trusted_uids: Sequence[int],
) -> Optional[int]:
    """Open one T3 file (main DB or a sidecar) and validate its DESCRIPTOR.

    Validating a path and then reopening it is a swap window: a same-uid writer
    can replace the name after the check, so the file read would not be the file
    validated. Every check runs on the opened descriptor instead — regular file,
    owner, mode via fstat, containment and ancestor chain via /proc/self/fd.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _T3Refused("not a regular file")
        if info.st_uid != own:
            raise _T3Refused("not owned by this user")
        if stat.S_IMODE(info.st_mode) & HERMES_CONFINE_MODE:
            raise _T3Refused("group/other writable")
        descriptor = os.path.realpath(f"/proc/self/fd/{fd}")
        # A name swapped before the open lands on the planted file here and is
        # judged where it really lives. Do NOT string-match on " (deleted)":
        # that is a legitimate file name, and a deleted-but-open inode is a case
        # SQLite refuses on its own.
        if not _within(descriptor, root_real):
            raise _T3Refused("outside the trust root")
        if not _chain_trusted(descriptor, trusted_uids, root_real):
            raise _T3Refused("unsafe directory chain")
        return fd
    except (_T3Refused, OSError):
        try:
            os.close(fd)
        except OSError:
            pass
        return None
    except BaseException:
        # Never leak the descriptor on an unexpected error either.
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def open_t3_db_fd(
    candidate: str,
    root: str,
    uid: Optional[int] = None,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Optional[int]:
    """Open the T3 DB main file and validate its DESCRIPTOR, or refuse (None).

    The caller owns the returned descriptor. This guards the MAIN file; see
    t3_readable_db for why the -wal/-shm sidecars are the caller's problem too.
    """
    own = os.getuid() if uid is None else uid
    trusted_uids: Sequence[int] = (own, 0) if ancestor_uids is None else tuple(ancestor_uids)
    if not candidate or not root:
        return None
    return _open_validated_t3_file(candidate, os.path.realpath(root), own, trusted_uids)


def t3_sidecars_trusted(real_db: str, root: str) -> bool:
    """True when every EXISTING -wal/-shm sibling of the DB passes validation.

    SQLite derives those sidecars from the database's resolved path, so they are
    part of what a read will consult. A missing sidecar is normal (no WAL, or
    already checkpointed); one that exists but is untrusted (outside the root,
    foreign-owned, or group/other-writable) refuses the whole read.

    THREAT MODEL, stated honestly: this is defence-in-depth, not a boundary. Any
    process running as this user can rewrite T3's own database in its 0700 dir —
    a same-uid attacker who can plant a 0600 -wal can equally replace the main
    file with a 0600 DB, and neither is detectable or preventable from here
    (both are accepted: verified). What these checks DO stop is a read being
    redirected from a directory the attacker does not own: a world-writable
    sidecar, a symlink or hardlink out of the root, or a foreign-owned file. The
    collector's job is to read T3's data, not to authenticate it against its own
    user.
    """
    root_real = os.path.realpath(root)
    own = os.getuid()
    trusted_uids: Sequence[int] = (own, 0)
    for suffix in ("-wal", "-shm", "-journal"):
        path = real_db + suffix
        fd = _open_validated_t3_file(path, root_real, own, trusted_uids)
        if fd is None:
            if os.path.lexists(path):
                return False
            continue
        try:
            os.close(fd)
        except OSError:
            pass
    return True


class _OrcaRefused(Exception):
    """Internal: an Orca DB descriptor failed a confinement check."""


def _orca_validate_fd(
    fd: int,
    root_real: str,
    own: int,
    trusted_uids: Sequence[int],
    want_dir: bool = False,
) -> str:
    """Validate an open descriptor and return its real path under the root.

    Every check runs on the descriptor, never on a name that could have been
    swapped since it was opened. The caller keeps the descriptor open for the
    read, so this is the file that is actually consulted.
    """
    info = os.fstat(fd)
    if want_dir:
        if not stat.S_ISDIR(info.st_mode):
            raise _OrcaRefused("not a directory")
    else:
        if not stat.S_ISREG(info.st_mode):
            raise _OrcaRefused("not a regular file")
    if info.st_uid != own:
        raise _OrcaRefused("not owned by this user")
    if stat.S_IMODE(info.st_mode) & HERMES_CONFINE_MODE:
        raise _OrcaRefused("group/other writable")
    descriptor = os.path.realpath(f"/proc/self/fd/{fd}")
    if not _within(descriptor, root_real):
        raise _OrcaRefused("outside the trust root")
    if not _chain_trusted(descriptor, trusted_uids, root_real):
        raise _OrcaRefused("unsafe directory chain")
    return descriptor


def _orca_open_dir(path: str, root_real: str, own: int, trusted_uids: Sequence[int]) -> Optional[int]:
    """Open and validate one directory descriptor (no symlink at the final name)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        _orca_validate_fd(fd, root_real, own, trusted_uids, want_dir=True)
        return fd
    except (_OrcaRefused, OSError):
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _orca_open_dir_at(
    parent_fd: int, name: str, root_real: str, own: int, trusted_uids: Sequence[int]
) -> Optional[int]:
    """Open a child directory through a held parent descriptor, then validate it."""
    if not name or name in (".", "..") or os.sep in name:
        return None
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
    except OSError:
        return None
    try:
        _orca_validate_fd(fd, root_real, own, trusted_uids, want_dir=True)
        return fd
    except (_OrcaRefused, OSError):
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _orca_open_file_at(
    parent_fd: int,
    name: str,
    root_real: str,
    own: int,
    trusted_uids: Sequence[int],
) -> Optional[int]:
    """Open a DB file through a held directory descriptor and validate that fd.

    O_NONBLOCK is load-bearing: a FIFO planted under the DB name would otherwise
    block sqlite3.connect() forever. O_NOFOLLOW refuses a symlink at the name.
    """
    if not name or name in (".", "..") or os.sep in name:
        return None
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=parent_fd,
        )
    except OSError:
        return None
    try:
        _orca_validate_fd(fd, root_real, own, trusted_uids, want_dir=False)
        return fd
    except (_OrcaRefused, OSError):
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _pi_session_dir_name(cwd: str) -> Optional[str]:
    """Directory component Pi uses for one cwd (`/home/alberto/Work`).

    Pi wraps the slash-to-dash encoded path in `--`: `--home-alberto-Work--`.
    Matching that full component, rather than the final path component, keeps
    `~/a/work` and `~/b/work` from sharing a session.
    """
    value = str(cwd or "")
    if not value:
        return None
    normal = os.path.normpath(value)
    if normal == "/":
        return "--"
    if not normal or normal == ".":
        return None
    return "--" + normal.strip("/").replace("/", "-") + "--"


def _pi_trusted_uids(ancestor_uids: Optional[Sequence[int]]) -> Tuple[int, ...]:
    """Owners accepted by the Pi trust walk, or the injected sandbox anchor."""
    return ((os.geteuid(), 0)
            if ancestor_uids is None else tuple(ancestor_uids))


def _pi_sessions_root_fd(
    sessions_dir: Optional[str] = None,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Optional[Tuple[int, str, str]]:
    """Open and HOLD Pi's session root through its validated home chain.

    Returns ``(root_fd, home_real, sessions_rel)`` or None. Every component
    below the validated home is opened O_DIRECTORY|O_NOFOLLOW through its
    parent, so a symlinked root or ancestor is refused rather than followed.
    `ancestor_uids` is the injectable trust anchor (same contract as the Orca
    CLI): a bwrap user namespace maps root to another uid, and a caller that
    knows the sandbox shape can pass that uid instead of weakening the guard.
    """
    own = os.getuid()
    trusted_uids = _pi_trusted_uids(ancestor_uids)
    home = validated_home(own, trusted_uids)
    if not home:
        return None
    root_real = os.path.realpath(home)
    raw = sessions_dir if sessions_dir is not None else PI_SESSIONS_DIR
    if not raw or not os.path.isabs(raw):
        return None
    if ".." in raw.split(os.sep):
        return None
    candidate = os.path.normpath(raw)
    rel = os.path.relpath(candidate, root_real)
    if rel == ".." or rel.startswith(".." + os.sep):
        return None
    parts = [] if rel == "." else [part for part in rel.split(os.sep) if part]
    fd = _orca_open_dir(root_real, root_real, own, trusted_uids)
    if fd is None:
        return None
    for part in parts:
        child = _orca_open_dir_at(fd, part, root_real, own, trusted_uids)
        try:
            os.close(fd)
        except OSError:
            pass
        if child is None:
            return None
        fd = child
    return fd, root_real, rel


def _pi_entries_in_dir(
    dir_fd: int,
    rel_dir: str,
    root_real: str,
    own: int,
    trusted_uids: Sequence[int],
) -> List[Tuple[float, str]]:
    """Valid `.jsonl` files in one held Pi session directory, newest first."""
    entries: List[Tuple[float, str]] = []
    try:
        names = os.listdir(dir_fd)
    except OSError:
        return entries
    for name in names:
        if not name.endswith(".jsonl") or os.sep in name or name in (".", ".."):
            continue
        fd = _orca_open_file_at(dir_fd, name, root_real, own, trusted_uids)
        if fd is None:
            continue
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        entries.append((info.st_mtime, os.path.join(root_real, rel_dir, name)))
    entries.sort(key=lambda item: item[0], reverse=True)
    return entries


def _pi_session_candidates(
    cwd: str,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> List[Tuple[float, str]]:
    """Pi sessions for one cwd, from the exact encoded directory only."""
    held = _pi_sessions_root_fd(ancestor_uids=ancestor_uids)
    if held is None:
        return []
    root_fd, root_real, rel = held
    own = os.getuid()
    trusted_uids = _pi_trusted_uids(ancestor_uids)
    entries: List[Tuple[float, str]] = []
    try:
        cwd_dir = _pi_session_dir_name(cwd)
        if cwd_dir:
            dir_fd = _orca_open_dir_at(root_fd, cwd_dir, root_real, own, trusted_uids)
            if dir_fd is not None:
                try:
                    entries = _pi_entries_in_dir(
                        dir_fd, os.path.join(rel, cwd_dir), root_real, own, trusted_uids)
                finally:
                    os.close(dir_fd)
    finally:
        try:
            os.close(root_fd)
        except OSError:
            pass
    entries.sort(key=lambda item: item[0], reverse=True)
    return entries


def _pi_session_file_fd(
    session_path: str,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Optional[int]:
    """Open one Pi session file through held root/directory descriptors."""
    held = _pi_sessions_root_fd(ancestor_uids=ancestor_uids)
    if held is None:
        return None
    root_fd, root_real, rel = held
    own = os.getuid()
    trusted_uids = _pi_trusted_uids(ancestor_uids)
    base = os.path.join(root_real, rel)
    try:
        relative = os.path.relpath(os.path.abspath(session_path), base)
    except (TypeError, ValueError):
        os.close(root_fd)
        return None
    if relative == ".." or relative.startswith(".." + os.sep) or relative == ".":
        os.close(root_fd)
        return None
    parts = [part for part in relative.split(os.sep) if part]
    if not parts:
        os.close(root_fd)
        return None
    cur: Optional[int] = root_fd
    try:
        for part in parts[:-1]:
            child = _orca_open_dir_at(cur, part, root_real, own, trusted_uids)
            if cur != root_fd:
                os.close(cur)
                cur = None
            if child is None:
                return None
            cur = child
        return _orca_open_file_at(cur, parts[-1], root_real, own, trusted_uids)
    finally:
        if cur is not None:
            try:
                os.close(cur)
            except OSError:
                pass
        if cur != root_fd:
            try:
                os.close(root_fd)
            except OSError:
                pass


def _pi_open_session_reader(
    session_path: str,
    ancestor_uids: Optional[Sequence[int]] = None,
):
    """Text reader on the validated Pi descriptor; refuses a swapped path."""
    fd = _pi_session_file_fd(session_path, ancestor_uids=ancestor_uids)
    if fd is None:
        raise OSError("pi session refused")
    return os.fdopen(fd, "r", encoding="utf-8", errors="replace")


def _pi_latest_session_for_cwd(
    cwd: str,
    claimed: Optional[Set[str]] = None,
    *,
    min_mtime: Optional[float] = None,
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Optional[str]:
    """Newest unclaimed Pi session for `cwd`, or None."""
    claimed = claimed or set()
    for mtime, path in _pi_session_candidates(cwd, ancestor_uids=ancestor_uids):
        if path in claimed:
            continue
        if min_mtime is not None and mtime < min_mtime:
            continue
        return path
    return None


def _pi_session_for_process(
    pid: int,
    cwd: str,
    claimed_sessions: Set[str],
    ancestor_uids: Optional[Sequence[int]] = None,
) -> Optional[str]:
    """Pi session owned by one process: its open descriptor, else its cwd."""
    open_session = get_process_open_session(pid)
    if open_session and open_session not in claimed_sessions:
        fd = _pi_session_file_fd(open_session, ancestor_uids=ancestor_uids)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            return open_session
    p_start = get_process_start_time(pid)
    if p_start <= 0:
        return None
    return _pi_latest_session_for_cwd(
        cwd, claimed_sessions, min_mtime=p_start - 5.0, ancestor_uids=ancestor_uids)


def _orca_hold_db_dir(
    db_path: Optional[str],
    trust_root: Optional[str],
    own: int,
    trusted_uids: Sequence[int],
) -> Optional[Tuple[int, str, str]]:
    """Resolve, open and HOLD every directory level down to the Orca DB.

    Returns ``(dir_fd, db_name, root_real)`` or None. The default path is
    ``$HOME/.config/orca/agent-session-domain.db``; each level is opened through
    its parent descriptor so no component is re-resolved after it was proven.
    An explicit ``db_path`` is a test/debug seam and still has to live under
    ``trust_root`` (default: the validated home).
    """
    home = validated_home(own, trusted_uids)
    root = trust_root if trust_root is not None else home
    if not root or not os.path.isabs(root):
        return None
    root_real = os.path.realpath(root)
    if db_path is not None:
        if not db_path or not os.path.isabs(db_path):
            return None
        db_dir = os.path.dirname(os.path.abspath(db_path))
        db_name = os.path.basename(db_path)
    else:
        db_dir = os.path.join(root_real, ".config", "orca")
        db_name = ORCA_STATE_DB_NAME
    if not db_name or db_name in (".", ".."):
        return None
    rel = os.path.relpath(db_dir, root_real)
    if rel == ".." or rel.startswith(".." + os.sep):
        return None
    parts = [] if rel == "." else [p for p in rel.split(os.sep) if p]
    fd = _orca_open_dir(root_real, root_real, own, trusted_uids)
    if fd is None:
        return None
    for part in parts:
        child = _orca_open_dir_at(fd, part, root_real, own, trusted_uids)
        try:
            os.close(fd)
        except OSError:
            pass
        if child is None:
            return None
        fd = child
    return fd, db_name, root_real


def _orca_sidecars_trusted(
    dir_fd: int, db_name: str, root_real: str, own: int, trusted_uids: Sequence[int]
) -> bool:
    """True when every EXISTING -wal/-shm sibling passes the same descriptor checks.

    SQLite resolves those sidecars from the database's real path, so a
    world-writable or foreign-owned sidecar beside an honest DB could replace
    the rows this read returns. A missing sidecar is normal; one that exists but
    cannot be validated (including a symlink, which O_NOFOLLOW refuses) refuses
    the whole read rather than reading a half-trusted pair.
    """
    for suffix in ("-wal", "-shm"):
        name = db_name + suffix
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
        except FileNotFoundError:
            # Distinguish "absent" from "present but unopenable". A symlink is
            # present but O_NOFOLLOW made the open fail, and must refuse.
            try:
                os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                return False
            return False
        except OSError:
            return False
        try:
            _orca_validate_fd(fd, root_real, own, trusted_uids, want_dir=False)
        except (_OrcaRefused, OSError):
            return False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return True


def _orca_prompt_from_payload(payload_json: Any) -> str:
    """Extract the human prompt text from a journal_items payload, capped/redacted.

    Prompt rows carry ``payload_json.body.blocks[]``; joining the text blocks and
    passing the result through clean_user_prompt() applies the same ANSI strip,
    secret redaction and 400-char display cap every other prompt path uses.
    """
    payload = _safe_json_dict(payload_json)
    body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
    blocks = body.get("blocks") if isinstance(body.get("blocks"), list) else []
    texts: List[str] = []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            texts.append(text)
    if not texts:
        for container in (body, payload):
            text = container.get("text") or container.get("prompt")
            if isinstance(text, str) and text.strip():
                texts.append(text)
                break
    return clean_user_prompt("\n".join(texts))


def normalize_orca_provider(provider: Any) -> Tuple[str, str]:
    """Map ``record_json.provider`` to the panel's existing agent vocabulary."""
    raw = str(provider or "").strip().lower()
    if raw == "opencode2":
        raw = "opencode"
    elif raw == "antigravity":
        raw = "agy"
    # `pi` is its own provider in Orca's records. Do NOT collapse it into
    # `omp`: the two are separate tools, and an owner-reported roster showed
    # 19 live `pi` sessions wearing the OMP label next to 12 older real `omp`
    # sessions. The display vocabulary lives in agent_display_name() so a
    # provider record, a terminal title and a card cannot drift apart.
    if not raw:
        return "unknown", "Unknown"
    return raw, redact_secrets(agent_display_name(raw))[:40]


def _orca_name_present(parent_fd: int, name: str) -> bool:
    """True when a directory entry exists, including a symlink or a FIFO."""
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _orca_bounded_count(cur: sqlite3.Cursor, sql: str, params: Tuple[Any, ...]) -> Tuple[int, bool]:
    """Run one diagnostic COUNT with LIMIT ?+1; report (count, capped).

    A capped result returns ``ORCA_MAX_COUNT_ROWS + 1`` and marks the caller's
    count as a lower bound, so the panel says "at least N" instead of printing
    a sentinel as if it were the truth.
    """
    raw = int(cur.execute(sql, params + (ORCA_MAX_COUNT_ROWS + 1,)).fetchone()[0] or 0)
    if raw > ORCA_MAX_COUNT_ROWS:
        return ORCA_MAX_COUNT_ROWS + 1, True
    return raw, False


def _orca_set_read_degraded(reason: str) -> None:
    """Record why a read produced no/partial data (empty reason clears it)."""
    global _ORCA_READ_DEGRADED
    _ORCA_READ_DEGRADED = str(reason or "")[:120]


def _orca_db_candidate_present(
    db_path: Optional[str],
    trust_root: Optional[str],
    own: int,
    trusted_uids: Sequence[int],
) -> bool:
    """Diagnostic only: is there a DB name to refuse?

    A missing Orca install is not a degraded read, so an absent name must stay
    silent; a name that exists but cannot be validated is a refusal and gets a
    reason. This never decides trust — the descriptor checks still do that.
    """
    home = validated_home(own, trusted_uids)
    root = trust_root if trust_root is not None else home
    if not root:
        return False
    if db_path is not None:
        if not db_path or not os.path.isabs(db_path):
            return False
        candidate = os.path.abspath(db_path)
    else:
        candidate = os.path.join(os.path.realpath(root), ".config", "orca", ORCA_STATE_DB_NAME)
    try:
        return os.path.lexists(candidate)
    except OSError:
        return False


def read_orca_sessions(
    db_path: Optional[str] = None,
    now: Optional[float] = None,
    trust_root: Optional[str] = None,
    uid: Optional[int] = None,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Read live Orca agent sessions from agent-session-domain.db (read-only).

    Returns ``(db_readable, cards)``. ``db_readable`` is True only when the
    validated domain DB was opened and queried cleanly; a missing/untrusted DB
    or a deadline that fires reports False with no cards and no stderr noise.

    The lease is on DESCRIPTORS: the root, ``.config``, ``.config/orca`` and the
    DB are each opened relative to the validated parent, then every check —
    regular file, owner, mode, realpath containment, ancestor chain — runs on the
    open fd. The connection uses ``file:/proc/self/fd/<fd>?mode=ro`` so SQLite
    reads the same inode that was validated. ``-wal``/``-shm`` are opened through
    the same held directory descriptor and validated the same way. ``immutable=1``
    is never used: the writer keeps its live state in the WAL.
    """
    own = os.getuid() if uid is None else uid
    trusted_uids: Sequence[int] = (own, 0)
    global _ORCA_DB_SKIPPED, _ORCA_READ_DEGRADED, _ORCA_RECORD_COUNT_CAPPED
    _ORCA_DB_SKIPPED = 0
    _ORCA_READ_DEGRADED = ""
    _ORCA_RECORD_COUNT_CAPPED = False
    held = _orca_hold_db_dir(db_path, trust_root, own, trusted_uids)
    if held is None:
        # Absent is normal (no Orca install); present-but-refused is a degraded
        # read and must not look like "nothing was dropped".
        if _orca_db_candidate_present(db_path, trust_root, own, trusted_uids):
            _orca_set_read_degraded("state DB refused")
        return False, []
    dir_fd, db_name, root_real = held
    db_fd: Optional[int] = None
    conn: Optional[sqlite3.Connection] = None
    try:
        db_fd = _orca_open_file_at(dir_fd, db_name, root_real, own, trusted_uids)
        if db_fd is None:
            # The directory may be fine and the DB simply absent (no Orca
            # install): that is not a degraded read. A name that exists but
            # cannot be validated is.
            if _orca_name_present(dir_fd, db_name):
                _orca_set_read_degraded("state DB refused")
            return False, []
        if not _orca_sidecars_trusted(dir_fd, db_name, root_real, own, trusted_uids):
            _orca_set_read_degraded("state DB sidecar refused")
            return False, []

        db_uri = f"file:/proc/self/fd/{db_fd}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("PRAGMA query_only = ON;")
        cur.execute("PRAGMA busy_timeout = 300;")
        cur.execute("PRAGMA trusted_schema = OFF;")

        budget = _tick_budget(ORCA_QUERY_SECONDS)
        if budget <= 0:
            _orca_set_read_degraded("read budget exhausted")
            return False, []
        deadline = time.monotonic() + budget
        aborted = {"hit": False}

        def _abort_on_deadline() -> int:
            if time.monotonic() > deadline:
                aborted["hit"] = True
                return 1
            return 0

        conn.set_progress_handler(_abort_on_deadline, ORCA_QUERY_STEP_BUDGET)

        required = ("agent_session_records", "journal_chat_state", "journal_items")
        try:
            present = {
                r["name"]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?, ?);",
                    required,
                )
            }
        except Exception:
            _orca_set_read_degraded("schema query failed")
            return False, []
        if present != set(required):
            _orca_set_read_degraded("state DB schema missing")
            return False, []

        now_ts = time.time() if now is None else float(now)
        now_ms = int(now_ts * 1000)
        cutoff_ms = now_ms - ORCA_RECENT_ACTIVE_SEC * 1000
        # Bounded live slice: a live lease OR a recent update, newest first.
        # Select ONLY the fields the card needs. The old reader pulled a 4 MiB
        # substr of record_json and dropped the session when a large pasted
        # lastTurn.prompt truncated the JSON; the bound is now applied to the
        # whole record BEFORE extraction, and a non-text prompt is never
        # serialised (objects/arrays would otherwise materialise first).
        #
        # Scan-cost assumption: the WHERE clause materialises a decoded blob per
        # examined row (length(CAST(... AS BLOB)) plus the JSON predicates) and
        # the ORDER BY over json_extract has no index, so LIMIT is a slice of
        # the result, not a bound on the scan. That is acceptable only because
        # agent_session_records is assumed small (a per-user Orca state DB); on
        # a huge table the cost would scale with the table, not with
        # ORCA_MAX_CANDIDATES.
        try:
            candidate_rows = cur.execute(
                "SELECT session_id, "
                "  json_extract(record_json, '$.sessionId') AS record_session_id, "
                "  json_extract(record_json, '$.provider') AS provider, "
                "  json_extract(record_json, '$.location.workspaceId') AS workspace_id, "
                "  json_extract(record_json, '$.location.workspaceKind') AS workspace_kind, "
                "  COALESCE(json_extract(record_json, '$.updatedAt'), 0) AS updated_ms, "
                "  json_extract(record_json, '$.lastTurn.state') AS last_state, "
                "  json_extract(record_json, '$.lastTurn.at') AS last_turn_at, "
                "  json_extract(record_json, '$.lastTurn.outcome') AS last_outcome, "
                "  CASE json_type(record_json, '$.lastTurn.prompt') "
                "    WHEN 'text' THEN substr(json_extract(record_json, '$.lastTurn.prompt'), 1, ?) "
                "    ELSE '' END AS last_prompt, "
                "  json_extract(record_json, '$.options.model') AS model, "
                "  json_extract(record_json, '$.lease.claimStatus') AS claim_status, "
                "  json_extract(record_json, '$.lease.ownerProcess.pid') AS owner_pid, "
                "  json_extract(record_json, '$.lastRunPlacement.agent.pid') AS placement_pid "
                "FROM agent_session_records "
                "WHERE length(CAST(record_json AS BLOB)) <= ? "
                "  AND json_valid(record_json) "
                "  AND (json_extract(record_json, '$.lease.claimStatus') = 'live' "
                "       OR COALESCE(json_extract(record_json, '$.updatedAt'), 0) >= ?) "
                "ORDER BY COALESCE(json_extract(record_json, '$.updatedAt'), 0) DESC "
                "LIMIT ?;",
                (ORCA_MAX_PROMPT_BYTES, ORCA_MAX_RECORD_BYTES, cutoff_ms, ORCA_MAX_CANDIDATES),
            ).fetchall()
        except Exception:
            _orca_set_read_degraded("record query failed")
            return False, []

        # Count what the bounded slice leaves out, so the snapshot can show a
        # degraded read/record count instead of quietly rendering fewer cards.
        # Each COUNT is itself bounded (a lower bound is enough for a warning),
        # runs under the same progress-handler deadline as the candidate query,
        # and an abort is NEVER swallowed into a clean read.
        skipped_records = 0
        try:
            counted, capped = _orca_bounded_count(
                cur,
                "SELECT COUNT(*) FROM (SELECT 1 FROM agent_session_records "
                "WHERE length(CAST(record_json AS BLOB)) <= ? "
                "  AND NOT json_valid(record_json) LIMIT ?);",
                (ORCA_MAX_RECORD_BYTES,),
            )
            skipped_records += counted
            _ORCA_RECORD_COUNT_CAPPED = _ORCA_RECORD_COUNT_CAPPED or capped
        except Exception:
            # Counting is diagnostic; an abort is caught once after the block,
            # never converted into a clean empty read here.
            pass
        try:
            counted, capped = _orca_bounded_count(
                cur,
                "SELECT COUNT(*) FROM (SELECT 1 FROM agent_session_records "
                "WHERE length(CAST(record_json AS BLOB)) > ? LIMIT ?);",
                (ORCA_MAX_RECORD_BYTES,),
            )
            skipped_records += counted
            _ORCA_RECORD_COUNT_CAPPED = _ORCA_RECORD_COUNT_CAPPED or capped
            live_total, capped = _orca_bounded_count(
                cur,
                "SELECT COUNT(*) FROM (SELECT 1 FROM agent_session_records "
                "WHERE length(CAST(record_json AS BLOB)) <= ? "
                "  AND json_valid(record_json) "
                "  AND (json_extract(record_json, '$.lease.claimStatus') = 'live' "
                "       OR COALESCE(json_extract(record_json, '$.updatedAt'), 0) >= ?) "
                "  LIMIT ?);",
                (ORCA_MAX_RECORD_BYTES, cutoff_ms),
            )
            skipped_records += max(0, live_total - len(candidate_rows))
            _ORCA_RECORD_COUNT_CAPPED = _ORCA_RECORD_COUNT_CAPPED or capped
        except Exception:
            # Counting is diagnostic; an abort is caught once after the block,
            # never converted into a clean empty read here.
            pass
        if aborted["hit"]:
            _orca_set_read_degraded("query deadline")
            _ORCA_DB_SKIPPED = skipped_records
            return False, []

        candidates: List[Dict[str, Any]] = []
        seen_ids: Set[str] = set()
        for row in candidate_rows:
            row_session_id = str(row["session_id"] or "").strip()
            record_session_id = str(row["record_session_id"] or "").strip()
            # Identity is the record's own session_id, never a re-derived or
            # name-based key. The row key is only a fallback for an old record
            # that predates the embedded id.
            session_id = record_session_id or row_session_id
            if not session_id or session_id in seen_ids:
                skipped_records += 1
                continue
            seen_ids.add(session_id)
            record = {
                "sessionId": record_session_id or row_session_id,
                "provider": row["provider"],
                "location": {
                    "workspaceId": row["workspace_id"],
                    "workspaceKind": row["workspace_kind"],
                },
                "updatedAt": row["updated_ms"],
                "lastTurn": {
                    "state": row["last_state"],
                    "at": row["last_turn_at"],
                    "outcome": row["last_outcome"],
                    "prompt": row["last_prompt"] or "",
                },
                "options": ({"model": row["model"]} if row["model"] is not None else {}),
                "lease": {
                    "claimStatus": row["claim_status"],
                    "ownerProcess": {"pid": row["owner_pid"]},
                },
                "lastRunPlacement": {
                    "agent": {"pid": row["placement_pid"]},
                },
            }
            candidates.append({"session_id": session_id, "record": record})
        if not candidates:
            _ORCA_DB_SKIPPED = skipped_records
            return True, []

        ids = [c["session_id"] for c in candidates]
        placeholders = ",".join("?" for _ in ids)
        # ONE aggregate for every candidate session: running turn / live work /
        # pending approval-question, plus the latest prompt row as a correlated
        # subquery. journal_chat_state is joined by session_id. No journal_events
        # or journal_text_tail payloads are selected.
        aggregate: Dict[str, sqlite3.Row] = {}
        try:
            for row in cur.execute(
                "SELECT j.session_id, "
                "  MAX(CASE WHEN j.kind = 'turn' AND j.lifecycle_state = 'running' "
                "      THEN 1 ELSE 0 END) AS running_turn, "
                "  MAX(CASE WHEN j.live_work = 1 THEN 1 ELSE 0 END) AS live_work, "
                "  MAX(CASE WHEN j.kind IN ('approval', 'question') "
                "      AND j.lifecycle_state = 'pending' THEN 1 ELSE 0 END) AS pending_item, "
                "  MAX(CASE WHEN j.kind = 'approval' AND j.lifecycle_state = 'pending' "
                "      THEN 1 ELSE 0 END) AS pending_approval, "
                "  MAX(CASE WHEN j.kind = 'question' AND j.lifecycle_state = 'pending' "
                "      THEN 1 ELSE 0 END) AS pending_question, "
                "  c.last_activity_at AS last_activity_at, "
                "  (SELECT substr(p.payload_json, 1, %d) FROM journal_items p "
                "     WHERE p.session_id = j.session_id AND p.hidden = 0 AND p.prompt = 1 "
                "     ORDER BY p.sequence DESC, p.ordinal DESC LIMIT 1) AS prompt_payload "
                "FROM journal_items j "
                "LEFT JOIN journal_chat_state c ON c.session_id = j.session_id "
                "WHERE j.hidden = 0 AND j.session_id IN (%s) "
                "GROUP BY j.session_id;" % (ORCA_MAX_PROMPT_BYTES, placeholders),
                tuple(ids),
            ):
                aggregate[str(row["session_id"])] = row
        except Exception:
            if aborted["hit"]:
                _orca_set_read_degraded("query deadline")
            else:
                _orca_set_read_degraded("journal query failed")
            _ORCA_DB_SKIPPED = skipped_records
            return False, []

        cards: List[Dict[str, Any]] = []
        for candidate in candidates:
            if aborted["hit"]:
                _orca_set_read_degraded("query deadline")
                _ORCA_DB_SKIPPED = skipped_records + max(0, len(candidates) - len(cards))
                return False, []
            session_id = candidate["session_id"]
            record = candidate["record"]
            agg = aggregate.get(session_id)
            try:
                lease = record.get("lease") if isinstance(record.get("lease"), dict) else {}
                location = record.get("location") if isinstance(record.get("location"), dict) else {}
                last_turn = record.get("lastTurn") if isinstance(record.get("lastTurn"), dict) else {}
                options = record.get("options") if isinstance(record.get("options"), dict) else {}

                agent, agent_display = normalize_orca_provider(record.get("provider"))

                running_turn = bool(agg["running_turn"]) if agg is not None else False
                live_work = bool(agg["live_work"]) if agg is not None else False
                pending_item = bool(agg["pending_item"]) if agg is not None else False
                pending_approval = bool(agg["pending_approval"]) if agg is not None else False
                pending_question = bool(agg["pending_question"]) if agg is not None else False

                last_state = str(last_turn.get("state") or "").strip().lower()
                outcome = str(last_turn.get("outcome") or "").strip().lower()
                updated_ms = record.get("updatedAt")
                if not isinstance(updated_ms, (int, float)):
                    updated_ms = last_turn.get("at")
                updated_ts = (float(updated_ms) / 1000.0
                              if isinstance(updated_ms, (int, float)) else None)
                turn_ms = last_turn.get("at")
                completed_ts = (float(turn_ms) / 1000.0
                                if isinstance(turn_ms, (int, float)) else updated_ts)
                recent = (
                    completed_ts is not None
                    and (now_ts - completed_ts) <= ORCA_RECENT_COMPLETED_SEC
                    and (now_ts - completed_ts) >= -60
                )

                has_question = False
                waiting_kind = None
                if running_turn or live_work:
                    status = "working"
                    detail = "Live work" if live_work and not running_turn else "Turn running"
                elif pending_item:
                    status = "waiting"
                    # Only a real question row carries the question affordance;
                    # an approval row says "Waiting for approval" in detail.
                    has_question = pending_question
                    waiting_kind = ("approval" if pending_approval
                                    else "question" if pending_question
                                    else None)
                    detail = ("Waiting for approval" if pending_approval
                              else "Waiting for input" if pending_question
                              else "Waiting for input")
                elif outcome in ("failure", "cancellation"):
                    status = "error"
                    detail = ("Last turn failed" if outcome == "failure"
                              else "Last turn cancelled")
                elif last_state == "settled" and outcome == "success" and recent:
                    status = "completed"
                    detail = "Completed"
                else:
                    status = "idle"
                    detail = "Ready for prompt"

                # Settled sessions read lastTurn.prompt; live sessions read the
                # latest journal prompt row. Both go through the same redaction
                # and 400-char cap, and an empty result falls back once.
                prompt_text = ""
                if last_state == "settled":
                    raw_prompt = last_turn.get("prompt")
                    if isinstance(raw_prompt, str):
                        prompt_text = clean_user_prompt(raw_prompt)
                if not prompt_text and agg is not None:
                    prompt_text = _orca_prompt_from_payload(agg["prompt_payload"])
                if not prompt_text:
                    raw_prompt = last_turn.get("prompt")
                    if isinstance(raw_prompt, str):
                        prompt_text = clean_user_prompt(raw_prompt)

                workspace_id = str(location.get("workspaceId") or "").strip()
                workspace_kind = str(location.get("workspaceKind") or "").strip()
                worktree_path = ""
                if "::" in workspace_id:
                    worktree_path = workspace_id.split("::", 1)[1].strip()
                repo_name = ""
                clean_cwd = ""
                if worktree_path:
                    repo_name = redact_secrets(
                        os.path.basename(worktree_path.rstrip("/"))
                    )[:80]
                    clean_cwd = redact_secrets(shorten_path(worktree_path))[:200]
                if repo_name:
                    workspace_label = f"Orca · {repo_name}"
                elif workspace_kind == "folder":
                    workspace_label = "Orca · folder"
                else:
                    workspace_label = "Orca"

                if prompt_text:
                    title = prompt_text
                elif repo_name:
                    title = f"{agent_display} in {repo_name}"
                else:
                    title = f"{agent_display} session"

                model_name = options.get("model")
                model_name = clean_model_name(model_name) if isinstance(model_name, str) else ""
                model_name = redact_secrets(model_name)[:80]

                owner = lease.get("ownerProcess") if isinstance(lease.get("ownerProcess"), dict) else {}
                owner_pid = owner.get("pid")
                if not isinstance(owner_pid, int) or owner_pid <= 0:
                    owner_pid = None
                if owner_pid is None:
                    placement = (record.get("lastRunPlacement")
                                 if isinstance(record.get("lastRunPlacement"), dict) else {})
                    placement_agent = (placement.get("agent")
                                       if isinstance(placement.get("agent"), dict) else {})
                    placement_pid = placement_agent.get("pid")
                    if isinstance(placement_pid, int) and placement_pid > 0:
                        owner_pid = placement_pid

                cards.append({
                    "pane_id": f"orca:session:{session_id}",
                    "pid": owner_pid,
                    "origin": "orca",
                    "origin_label": "Orca Session",
                    "agent": agent,
                    "agent_display": agent_display,
                    "status": status,
                    "title": title,
                    "detail": detail,
                    "cwd": clean_cwd,
                    "repo": repo_name,
                    "workspace": workspace_label,
                    "tab": "Orca session",
                    "pane_label": (workspace_kind.replace("-", " ")
                                   if workspace_kind else "Orca session"),
                    "focused": False,
                    "model": model_name,
                    "session_path": "",
                    "has_question": has_question,
                    # The panel keys its badge/affordance off this, not off the
                    # generic `waiting` status: an approval is not a question.
                    "waiting_kind": waiting_kind,
                    "can_focus": False,
                    "can_control": False,
                    "_workspace_path": os.path.normpath(worktree_path) if worktree_path else "",
                    # The join key that works for BOTH workspace kinds: the
                    # `<repo-id>` / `folder:<uuid>` prefix before `::`. A
                    # folder record has no path half, so path-only dedupe used
                    # to miss it and let the terminal roster emit a second card.
                    "_workspace_prefix": workspace_id.split("::", 1)[0],
                    # 1:1 key for folder workspaces: a same-folder agent is only
                    # suppressed when the roster terminal's process id matches
                    # this. Prefix alone would collapse two agents in one folder.
                    "_workspace_pid": owner_pid,
                })
                if len(cards) >= ORCA_MAX_CARDS:
                    break
            except Exception:
                continue

        _ORCA_DB_SKIPPED = skipped_records + max(0, len(candidates) - len(cards))
        if aborted["hit"]:
            _orca_set_read_degraded("query deadline")
            return False, []
        return True, cards
    except Exception:
        # Content-free by design: never echo DB bytes/prompt text, but do not
        # let an unexpected read failure look like a clean empty read either.
        _orca_set_read_degraded("state DB read failed")
        return False, []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if db_fd is not None:
            try:
                os.close(db_fd)
            except OSError:
                pass
        try:
            os.close(dir_fd)
        except OSError:
            pass


def read_t3_agents(
    db_path: Optional[str] = None,
    t3_win: Optional[Dict[str, Any]] = None,
    t3_pid: Optional[int] = None,
    now: Optional[float] = None,
    trust_root: Optional[str] = None,
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Read live T3 Code thread status from statev2.sqlite (read-only).

    Returns ``(db_readable, cards)``. ``db_readable`` is True only when a
    validated v2 database was opened and queried cleanly, which lets the
    standalone scanner drop raw T3 child processes without duplicating them.
    A read that hit the query deadline, or whose thread loop raised for every
    candidate, reports False so the caller falls back to raw process cards
    rather than rendering a partial snapshot.

    The lease is taken on the DESCRIPTOR, not the path. Validating a name and
    then reopening it is a swap window: a same-uid writer can replace the name
    after the check, so the file read is not the file validated. Instead the
    candidate is opened once with O_NOFOLLOW|O_NONBLOCK, and every check —
    regular file, owner, mode, realpath containment, ancestor chain — runs on
    that open descriptor via fstat and /proc/self/fd. The connection then uses
    `file:/proc/self/fd/<fd>?mode=ro`, so SQLite reads that same inode.
    O_NONBLOCK is load-bearing: a FIFO planted in the window would otherwise
    block sqlite3.connect() forever.

    Validating the main file is NOT enough on its own: SQLite resolves the
    database to its real path and derives `-wal`/`-shm` from it, so a
    world-writable sidecar dropped beside an honest DB would be consulted and
    could replace the validated rows. t3_sidecars_trusted() validates each
    existing sibling the same way (see its docstring for the honest limit of
    that check) — an existing but untrusted sidecar refuses the read.
    """
    own = os.getuid()
    trusted_uids: Sequence[int] = (own, 0)
    if db_path is not None:
        # An explicit path is a test/debug seam. Defaulting the root to the
        # file's own parent would make "inside a root" mean "inside a directory
        # I can write", so require the anchor from the caller.
        root = trust_root if trust_root is not None else validated_home(own, trusted_uids)
        candidate = db_path
    else:
        root = validated_home(own, trusted_uids)
        candidate = t3_state_db_path()
    if not candidate or not root:
        return False, []
    conn: Optional[sqlite3.Connection] = None
    db_fd = open_t3_db_fd(candidate, root, own, trusted_uids)
    if db_fd is None:
        return False, []
    try:
        now_ts = time.time() if now is None else float(now)
        cutoff_iso = datetime.fromtimestamp(now_ts - T3_RECENT_COMPLETED_SEC, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        # The URI is the descriptor, never the name, so the main file cannot be
        # swapped between validation and read; the sidecars SQLite will resolve
        # from that descriptor's realpath are validated first.
        real_db = os.path.realpath(f"/proc/self/fd/{db_fd}")
        if not t3_sidecars_trusted(real_db, root):
            return False, []
        db_uri = f"file:/proc/self/fd/{db_fd}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("PRAGMA query_only = ON;")
        cur.execute("PRAGMA busy_timeout = 300;")
        # Data-only hardening: a crafted DB owns its schema, so refuse to let
        # an attacker-defined view or trigger participate in our queries.
        cur.execute("PRAGMA trusted_schema = OFF;")
        # Hard deadline. Byte caps bound what we ALLOCATE; this bounds what SQLite
        # is allowed to COMPUTE, so a recursive view or a pathological join aborts
        # instead of running past the panel's stall timer and blanking every card.
        # Clamp to what is left of the whole status build's budget: T3 runs late
        # in scan_standalone_agents, and a tick that already spent 14s elsewhere
        # must not add a fresh 4s and blow the panel's 18s stall timer.
        budget = _tick_budget(T3_QUERY_SECONDS)
        if budget <= 0:
            return False, []
        deadline = time.monotonic() + budget
        aborted = {"hit": False}

        def _abort_on_deadline() -> int:
            if time.monotonic() > deadline:
                aborted["hit"] = True
                return 1
            return 0

        conn.set_progress_handler(_abort_on_deadline, T3_QUERY_STEP_BUDGET)

        has_v2 = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'orchestration_v2_projection_threads' LIMIT 1;"
        ).fetchone()
        if not has_v2:
            return False, []

        # Ordered list, in query order: a set would lose it and the card subset
        # would flap tick to tick. ORDER BY makes truncation deterministic.
        active_run_tids: List[str] = [
            r["thread_id"]
            for r in cur.execute(
                "SELECT thread_id, MAX(requested_at) AS latest FROM orchestration_v2_projection_runs "
                "WHERE status IN ('queued', 'preparing', 'starting', 'running', 'waiting') "
                "GROUP BY thread_id ORDER BY latest DESC LIMIT 64;"
            )
            if r["thread_id"]
        ]

        # Rows are charged against one shared budget as they are read, so a DB
        # full of maximal rows degrades to "fewer items described this tick",
        # never to hundreds of megabytes allocated.
        # Per-category budgets: a single shared counter let one busy category
        # (e.g. 40 running threads' turn items) consume the whole allowance and
        # silently drop another category's remainder — which could hide an
        # awaiting-input card. Each category gets its own slice instead.
        bytes_read = 0
        pending_reqs: Dict[str, Dict[str, Any]] = {}
        try:
            for r in cur.execute(
                ("SELECT thread_id, kind, created_at, substr(payload_json, 1, %d) AS payload_json "
                 "FROM orchestration_v2_projection_runtime_requests "
                 "WHERE status = 'pending' AND resolved_at IS NULL "
                 "ORDER BY created_at DESC LIMIT 64;") % T3_MAX_ROW_BYTES,
            ):
                row_bytes = len((r["payload_json"] or "").encode("utf-8", "replace"))
                if bytes_read + row_bytes > T3_MAX_REQS_BYTES:
                    continue
                bytes_read += row_bytes
                tid = r["thread_id"]
                if tid and tid not in pending_reqs:
                    pending_reqs[tid] = dict(r)
        except Exception:
            pass

        # A pending request belongs to the run that created it. Keep the newest
        # per thread so a stale request (older than the latest run) can be told
        # apart from a live one below.
        pending_req_ts: Dict[str, float] = {}
        for tid, req in pending_reqs.items():
            ts = _parse_iso_timestamp(req.get("created_at"))
            if ts is not None:
                pending_req_ts[tid] = ts

        bytes_read = 0
        active_items_by_tid: Dict[str, List[Dict[str, Any]]] = {}
        try:
            for r in cur.execute(
                ("SELECT thread_id, run_id, ordinal, type, status, substr(payload_json, 1, %d) AS payload_json "
                 "FROM orchestration_v2_projection_turn_items "
                 "WHERE status IN ('pending', 'running', 'waiting') "
                 "ORDER BY thread_id, ordinal DESC LIMIT 128;") % T3_MAX_ROW_BYTES,
            ):
                row_bytes = len((r["payload_json"] or "").encode("utf-8", "replace"))
                if bytes_read + row_bytes > T3_MAX_ITEMS_BYTES:
                    continue
                bytes_read += row_bytes
                tid = r["thread_id"]
                if tid:
                    active_items_by_tid.setdefault(tid, []).append(dict(r))
        except Exception:
            pass

        bytes_read = 0
        live_ps_by_tid: Dict[str, Dict[str, Any]] = {}
        try:
            for r in cur.execute(
                ("SELECT provider_session_id, thread_id, provider, driver, status, updated_at, "
                 "substr(payload_json, 1, %d) AS payload_json "
                 "FROM orchestration_v2_projection_provider_sessions "
                 "WHERE status != 'stopped' ORDER BY updated_at DESC LIMIT 64;") % T3_MAX_ROW_BYTES,
            ):
                row_bytes = len((r["payload_json"] or "").encode("utf-8", "replace"))
                if bytes_read + row_bytes > T3_MAX_SESSIONS_BYTES:
                    continue
                bytes_read += row_bytes
                tid = r["thread_id"]
                if tid and tid not in live_ps_by_tid:
                    live_ps_by_tid[tid] = dict(r)
        except Exception:
            pass

        recent_tids: List[str] = [
            r["thread_id"]
            for r in cur.execute(
                "SELECT thread_id FROM orchestration_v2_projection_threads "
                "WHERE deleted_at IS NULL AND archived_at IS NULL AND updated_at >= ? "
                "ORDER BY updated_at DESC LIMIT 32;",
                (cutoff_iso,),
            )
            if r["thread_id"]
        ]

        # Deterministic, priority-ordered: a set union iterated in hash order made
        # the visible 32-card subset change every tick (PYTHONHASHSEED), so the
        # one thread awaiting input could flicker in and out. Order by signal
        # strength, then thread id for a stable tiebreak, and cut once.
        candidate_tids: List[str] = []
        seen_tids: Set[str] = set()
        for bucket in (list(pending_reqs), list(active_items_by_tid), active_run_tids,
                       list(live_ps_by_tid), recent_tids):
            for tid in bucket:
                if not tid or str(tid).startswith("thread:subagent:") or tid in seen_tids:
                    continue
                seen_tids.add(tid)
                candidate_tids.append(tid)
        candidate_tids = candidate_tids[:64]

        if not candidate_tids:
            return True, []

        if t3_win:
            ws_obj = t3_win.get("workspace") if isinstance(t3_win.get("workspace"), dict) else {}
            ws_id = str(ws_obj.get("name") or ws_obj.get("id") or "1")
            workspace_name = f"Desktop {ws_id}"
            win_title = str(t3_win.get("title") or "")
            win_is_focused = t3_win.get("focusHistoryID") == 0
            can_focus = True
        else:
            workspace_name = "T3 Code"
            win_title = ""
            win_is_focused = False
            can_focus = False

        # One grouped fetch for every candidate's latest message/error text,
        # instead of one unindexed scan per card inside the loop. The latest
        # run id per thread is fetched in bulk first so each thread's detail is
        # scoped to ITS current run, not a stale message from an earlier one.
        try:
            _ph = ",".join("?" for _ in candidate_tids)
            latest_run_by_tid: Dict[str, str] = {
                r["thread_id"]: r["run_id"]
                for r in cur.execute(
                    "SELECT thread_id, run_id FROM ("
                    "  SELECT thread_id, run_id,"
                    "         ROW_NUMBER() OVER (PARTITION BY thread_id ORDER BY ordinal DESC) AS rn"
                    "  FROM orchestration_v2_projection_runs"
                    "  WHERE thread_id IN (%s)"
                    ") WHERE rn = 1;" % _ph,
                    tuple(candidate_tids),
                )
                if r["thread_id"] and r["run_id"]
            }
        except Exception:
            latest_run_by_tid = {}
        detail_texts = _t3_latest_turn_texts(
            cur, [(tid, latest_run_by_tid.get(tid)) for tid in candidate_tids]
        )

        cards: List[Dict[str, Any]] = []
        thread_errors = 0
        for tid in candidate_tids:
            try:
                t_row = cur.execute(
                    "SELECT t.thread_id, t.project_id, "
                    "       substr(t.title, 1, %d) AS title, " % T3_MAX_TEXT_CHARS +
                    "       t.default_provider, t.updated_at, "
                    "       t.archived_at, t.deleted_at, "
                    "       substr(t.payload_json, 1, %d) AS payload_json, " % T3_MAX_ROW_BYTES +
                    "       substr(p.title, 1, %d) AS project_title, " % T3_MAX_TEXT_CHARS +
                    "       substr(p.workspace_root, 1, %d) AS project_root " % T3_MAX_TEXT_CHARS +
                    "FROM orchestration_v2_projection_threads t "
                    "LEFT JOIN projection_projects p ON p.project_id = t.project_id "
                    "WHERE t.thread_id = ? LIMIT 1;",
                    (tid,),
                ).fetchone()
                if not t_row or t_row["deleted_at"] is not None or t_row["archived_at"] is not None:
                    continue

                t_payload = _safe_json_dict(t_row["payload_json"])
                lineage = t_payload.get("lineage") if isinstance(t_payload.get("lineage"), dict) else {}
                if lineage.get("relationshipToParent") == "subagent" or lineage.get("parentThreadId"):
                    continue

                settled_at = t_payload.get("settledAt")
                snoozed_until = _parse_iso_timestamp(t_payload.get("snoozedUntil"))
                is_snoozed = bool(snoozed_until and snoozed_until > now_ts)

                run_row = cur.execute(
                    ("SELECT run_id, ordinal, provider, status, requested_at, completed_at, "
                     "substr(payload_json, 1, %d) AS payload_json "
                     "FROM orchestration_v2_projection_runs "
                     "WHERE thread_id = ? ORDER BY ordinal DESC LIMIT 1;") % T3_MAX_ROW_BYTES,
                    (tid,),
                ).fetchone()
                run_status = (run_row["status"] or "").lower() if run_row else ""
                run_id = run_row["run_id"] if run_row else None
                run_completed_ts = _parse_iso_timestamp(run_row["completed_at"]) if run_row else None
                run_payload = _safe_json_dict(run_row["payload_json"]) if run_row else {}

                pending_req = pending_reqs.get(tid)
                t_items = active_items_by_tid.get(tid, [])
                # Scope every wait signal to the CURRENT run. A pending request
                # or waiting turn item left over from an earlier run would
                # otherwise latch the card to 'waiting' forever while the
                # thread has moved on — the exact wrong-state the plugin
                # exists to avoid. Items from a prior run are ignored.
                def _same_run(item: Dict[str, Any]) -> bool:
                    if not run_id:
                        return True
                    return (item.get("run_id") or None) == run_id

                waiting_items = [
                    it for it in t_items
                    if (it.get("status") or "").lower() == "waiting" and _same_run(it)
                ]
                running_items = [
                    it for it in t_items
                    if (it.get("status") or "").lower() in ("running", "pending") and _same_run(it)
                ]

                ps_row = live_ps_by_tid.get(tid)
                ps_payload = _safe_json_dict(ps_row.get("payload_json")) if ps_row else {}
                ps_status = (ps_row.get("status") or "").lower() if ps_row else ""
                ps_is_shared = (":shared" in str(ps_row.get("provider_session_id") or "")) if ps_row else False

                is_run_active = run_status in ("queued", "preparing", "starting", "running", "waiting")
                # A pending request only means "waiting" if it belongs to the
                # current run (or no run started after it), the thread is not
                # settled/snoozed, and it is not older than the completion
                # window. Otherwise a 3-day-old approval would pin a running
                # thread to 'waiting' forever.
                req_is_live = bool(pending_req)
                req_ts = pending_req_ts.get(tid)
                if req_is_live and req_ts is not None:
                    if run_row is not None:
                        run_started = _parse_iso_timestamp(run_row["requested_at"])
                        if run_started is not None and req_ts < run_started - 60:
                            req_is_live = False
                    if (now_ts - req_ts) > T3_RECENT_COMPLETED_SEC:
                        req_is_live = False
                is_waiting = bool(
                    (req_is_live or waiting_items or run_status == "waiting" or ps_status == "waiting")
                    and not settled_at
                    and not is_snoozed
                )
                is_recent_completion = (
                    run_completed_ts is not None
                    and (now_ts - run_completed_ts) <= T3_RECENT_COMPLETED_SEC
                    and (now_ts - run_completed_ts) >= -60
                )

                has_question = False
                if is_waiting:
                    status = "waiting"
                    # Only a real question/approval row makes this a prompt; a
                    # bare run/provider status must not claim the user's input.
                    has_question = bool(req_is_live or waiting_items)
                    detail_raw = _t3_waiting_detail(pending_req if req_is_live else None, waiting_items)
                elif is_run_active:
                    status = "working"
                    detail_raw = _t3_working_detail(run_status, running_items)
                elif run_status == "failed" and not settled_at and not is_snoozed and is_recent_completion:
                    status = "error"
                    detail_raw = (detail_texts.get(tid) or {}).get("error") or _t3_error_fallback(ps_payload)
                elif run_status == "completed" and not settled_at and not is_snoozed and is_recent_completion:
                    status = "completed"
                    detail_raw = (detail_texts.get(tid) or {}).get("assistant") or "Task completed"
                elif ps_row and not ps_is_shared and not is_snoozed:
                    # "Warm" means recently touched. An install that crashed
                    # without writing a 'stopped' row would otherwise leave a
                    # permanent idle card.
                    ps_updated = _parse_iso_timestamp(ps_row.get("updated_at"))
                    if ps_updated is not None and (now_ts - ps_updated) > T3_RECENT_COMPLETED_SEC:
                        continue
                    status = "idle"
                    detail_raw = "Ready for prompt"
                else:
                    continue

                provider_name = (
                    (run_row["provider"] if run_row and run_row["provider"] else None)
                    or t_row["default_provider"]
                    or (ps_row.get("provider") if ps_row else None)
                )
                driver_name = ps_row.get("driver") if ps_row else None
                agent_type, agent_display = normalize_t3_provider(provider_name, driver_name)
                agent_display = redact_secrets(agent_display)

                run_ms = run_payload.get("modelSelection") if isinstance(run_payload.get("modelSelection"), dict) else {}
                t_ms = t_payload.get("modelSelection") if isinstance(t_payload.get("modelSelection"), dict) else {}
                raw_model = run_ms.get("model") or t_ms.get("model") or ps_payload.get("model") or ""
                model_name = clean_model_name(raw_model)

                worktree_path = t_payload.get("worktreePath") or ""
                cwd = (
                    (worktree_path if isinstance(worktree_path, str) else "")
                    or (t_row["project_root"] or "")
                    or (ps_payload.get("cwd") if isinstance(ps_payload.get("cwd"), str) else "")
                )
                proj_title = (t_row["project_title"] or "").strip()
                # Every free-text field below is agent/model-controlled (it comes
                # from another app's database), so each one is redacted before it
                # can reach the panel — not just title and detail.
                repo_name = redact_secrets(
                    proj_title if proj_title and proj_title.lower() != "no project"
                    else (os.path.basename(cwd.rstrip("/")) if cwd else "")
                )
                clean_cwd = redact_secrets(shorten_path(cwd))

                raw_title = (t_row["title"] or "").strip()
                effective_title = redact_secrets(raw_title) if raw_title else (
                    f"{agent_display} in {repo_name}" if repo_name else f"{agent_display} session"
                )
                detail_display = redact_secrets(detail_raw) if detail_raw else clean_cwd

                branch = t_payload.get("branch") if isinstance(t_payload.get("branch"), str) else ""
                tab_name = redact_secrets(branch.strip()) if branch.strip() else "T3 Code"
                model_name = redact_secrets(model_name)
                focused = bool(win_is_focused and raw_title and raw_title in win_title)

                cards.append({
                    "pane_id": f"t3:{tid}",
                    "pid": t3_pid,
                    "origin": "t3",
                    "origin_label": "T3 Code",
                    "agent": agent_type,
                    "agent_display": agent_display,
                    "status": status,
                    "title": effective_title,
                    "detail": detail_display,
                    "cwd": clean_cwd,
                    "repo": repo_name,
                    "workspace": workspace_name,
                    "tab": tab_name,
                    "pane_label": "",
                    "focused": focused,
                    "model": model_name,
                    "session_path": "",
                    "has_question": has_question,
                    "can_focus": can_focus,
                    "can_control": False,
                })
                if len(cards) >= T3_MAX_CARDS:
                    break
            except Exception:
                thread_errors += 1
                continue

        # A clean read means the threads we looked at were actually readable. If
        # every candidate raised (schema drift, a dropped table), report failure
        # so the caller falls back to raw T3 processes instead of silently
        # showing nothing while claiming the DB was fine.
        if thread_errors and not cards:
            return False, []
        # A deadline that fires MID-LOOP leaves a partial card set. Reporting
        # that as a clean read renders a silently truncated bar (measured: 9-14
        # of 32 cards) with no fallback, which is exactly what the deadline exists
        # to prevent. A partial snapshot is not a snapshot: fall back instead.
        if aborted["hit"]:
            return False, []
        return True, cards
    except Exception:
        return False, []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        try:
            os.close(db_fd)
        except OSError:
            pass


def classify_standalone_agent(cmd: str, argv: Optional[List[str]] = None) -> Optional[str]:
    """Agent type owned by a standalone process from its argv0.

    argv0 is the basename only: a mise install path such as
    `/home/alberto/.local/share/mise/installs/pi/latest/pi/pi` is Pi, and an
    `omp` directory anywhere in the parents must not change that. `pi` and
    `omp` are separate keys on purpose; collapsing them here is the original
    OMP-label bug. OpenCode's `serve --service` helper is not a session and
    classifies as None (issue #44).
    """
    tokens = cmd.split()
    first = os.path.basename(tokens[0]) if tokens else ""
    if first == "omp":
        return "omp"
    if first == "pi":
        return "pi"
    if first == "agy":
        # Google Antigravity CLI - no JSONL transcripts; generic enrichment
        return "agy"
    if first == "grok":
        return "grok"
    if first in ("claude", "codex", "opencode", "cline", "cursor"):
        if first == "opencode" and is_opencode_service_process(cmd, argv):
            return None
        return first
    if first in ("python", "python3") and is_hermes_cli_process(cmd):
        return "hermes"
    return None


def scan_standalone_agents(herdr_server_pids: List[int], seen_cwds: Set[str], claimed_sessions: Set[str]) -> List[Dict[str, Any]]:
    """Discover AI agents running in normal terminal windows outside of Herdr."""
    standalone = []
    t3_fallback_standalone = []
    orca_fallback_standalone = []
    t3_server_pid: Optional[int] = None

    for p in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(p))
            info = get_process_info(pid)
            if not info or not info["cmd"]:
                continue
            cmd = info["cmd"]

            if is_t3_server_process(cmd, info.get("argv")):
                if t3_server_pid is None:
                    t3_server_pid = pid
                continue

            ancestors = get_process_ancestors(pid)
            ancestor_pids = [a["pid"] for a in ancestors]

            is_in_herdr = any(hp in ancestor_pids for hp in herdr_server_pids)
            is_in_t3 = any(is_t3_process(a["cmd"], a.get("argv")) for a in ancestors)
            is_in_orca = any(is_orca_process(a["cmd"], a.get("argv")) for a in ancestors)
            is_broker_child = any(
                "daemon_broker" in a["cmd"] or "__omp_worker" in a["cmd"] or "runner-" in a["cmd"]
                for a in ancestors
            )

            # Skip anything running inside Herdr, spawned as an internal background worker, or system usage script
            if is_in_herdr or is_broker_child or is_claude_helper_process(cmd, info.get("argv")) or is_grok_helper_process(cmd, info.get("argv")) or is_opencode_service_process(cmd, info.get("argv")) or "omarchy-agent-usage" in cmd or "__omp_worker" in cmd or "gateway run" in cmd or "zygote" in cmd or "agent_ctl.py" in cmd:
                continue

            # Hermes CLI servers are local instance roots. They have no Hyprland
            # window, so keep them as process cards instead of dropping them.
            is_hermes_desktop_child = any(
                is_hermes_desktop_gui_process(a["cmd"], a.get("argv"))
                for a in ancestors
            )

            # Check if this is a Hermes Desktop GUI process
            if is_hermes_desktop_gui_process(cmd, info.get("argv")):
                if "hermes_desktop" in seen_cwds or is_in_herdr:
                    continue

                # Wayland launchers stay alive above the real app (issue #24):
                # a match with a matching child is the launcher, not a session.
                is_launcher = False
                try:
                    gui_kids = hermes_desktop_gui_child_pids(pid)
                except Exception:
                    gui_kids = []
                for kid in gui_kids:
                    try:
                        kinfo = get_process_info(kid)
                    except Exception:
                        continue
                    if kinfo and is_hermes_desktop_gui_process(kinfo["cmd"], kinfo.get("argv")):
                        is_launcher = True
                        break
                if is_launcher:
                    continue

                hermes_title, hermes_model, hermes_provider, hermes_profile, hermes_detail, hermes_status, hermes_has_q = extract_hermes_session_info(
                    source_preference="desktop", hermes_home=get_process_hermes_home(pid), hermes_profile=hermes_profile_from_argv(info.get("argv"))
                )
                standalone.append({
                    "pane_id": f"desktop:hermes:{pid}",
                    "pid": pid,
                    "origin": "desktop",
                    "origin_label": "Hermes Desktop",
                    "agent": "hermes",
                    "agent_display": "Hermes Desktop",
                    "status": hermes_status or "idle",
                    "title": hermes_title or "Hermes Desktop Workspace",
                    "detail": hermes_detail or f"Profile: {hermes_profile or 'Default'}",
                    "cwd": "~/.hermes",
                    "repo": "Hermes Desktop",
                    "workspace": "Desktop App",
                    "tab": f"Hermes GUI (PID {pid})",
                    "pane_label": "Electron Window",
                    "focused": False,
                    "model": hermes_model or "ox-alpha-free",
                    "session_path": "",
                    "has_question": hermes_has_q,
                })
                continue

            tokens = cmd.split()
            first = os.path.basename(tokens[0])

            # A Hermes `serve` process is an independent local instance but has
            # no terminal window. Keep one card per PID/profile.
            if first in ("python", "python3") and is_hermes_cli_process(cmd) and "serve --host" in cmd:
                profile = hermes_profile_from_argv(info.get("argv")) or "Default"
                hermes_home = get_process_hermes_home(pid)
                goal, model, _provider, _db_profile, detail, detected_status, has_question = extract_hermes_session_info(
                    source_preference=None,
                    min_start_time=get_process_start_time(pid),
                    hermes_home=hermes_home,
                    hermes_profile=profile,
                )
                process_status = detected_status or ("working" if info.get("state") in ("R", "D") else "idle")
                standalone.append({
                    "pane_id": f"process:hermes:{pid}",
                    "pid": pid,
                    "origin": "desktop" if is_hermes_desktop_child else "process",
                    "origin_label": "Hermes Desktop" if is_hermes_desktop_child else "Hermes CLI",
                    "agent": "hermes",
                    "agent_display": "Hermes Desktop" if is_hermes_desktop_child else "Hermes CLI",
                    "status": process_status,
                    "title": goal or f"Hermes {profile}",
                    "detail": detail or "Hermes server",
                    "cwd": shorten_path(info.get("cwd", "")),
                    "repo": "",
                    "workspace": "Local process",
                    "tab": f"{'Hermes Desktop' if is_hermes_desktop_child else 'Hermes CLI'} (PID {pid})",
                    "pane_label": f"Profile: {profile}",
                    "focused": False,
                    "model": "",
                    "session_path": "",
                    "has_question": False,
                    "can_focus": False,
                    "can_control": False,
                })
                continue

            agent_type = classify_standalone_agent(cmd, info.get("argv"))

            if agent_type:
                cwd = info.get("cwd", "")
                repo_name = os.path.basename(cwd.rstrip("/")) if cwd else ""
                clean_cwd = shorten_path(cwd)

                # Orca native/ACP provider processes are children of the Orca
                # window, not terminal windows. They must never surface as a
                # generic "Terminal (Orca)" card: the DB reader owns them. If
                # the DB is unreadable, keep an inert Orca card (origin and
                # identity preserved, both controls hidden) exactly like T3's
                # fallback, never a terminal card carrying the Orca window.
                if is_in_orca:
                    if not _ORCA_DB_READABLE:
                        orca_fallback_standalone.append({
                            "pane_id": f"orca:proc:{pid}",
                            "pid": pid,
                            "origin": "orca",
                            "origin_label": "Orca Session",
                            "agent": agent_type,
                            "agent_display": agent_display_name(agent_type),
                            "status": "working" if info.get("state") in ("R", "D") else "idle",
                            "title": agent_title(agent_type, repo_name),
                            "detail": "Orca native session",
                            "cwd": clean_cwd,
                            "repo": repo_name,
                            "workspace": f"Orca · {repo_name}" if repo_name else "Orca",
                            "tab": "Orca session",
                            "pane_label": f"PID {pid}",
                            "focused": False,
                            "model": "",
                            "session_path": "",
                            "has_question": False,
                            "can_focus": False,
                            "can_control": False,
                        })
                    continue

                term_name = None
                for anc in ancestors:
                    anc_cmd = anc["cmd"].lower()
                    for t in KNOWN_TERMINALS:
                        if t in anc_cmd:
                            term_name = t
                            break
                    if term_name:
                        break

                matched_client = match_hypr_client_for_terminal(ancestor_pids, cwd, agent_type)
                if not matched_client:
                    # Process is headless, orphaned, or terminal was closed -> skip it
                    continue

                window_addr = matched_client.get("address", "")
                if not window_addr:
                    continue

                if not term_name:
                    client_class = matched_client.get("class") or matched_client.get("initialClass") or ""
                    if client_class:
                        term_name = client_class.split(".")[-1].lower()
                term_name = term_name or "terminal"

                ws_id = str(matched_client.get("workspace", {}).get("name", matched_client.get("workspace", {}).get("id", "1")))
                workspace_name = f"Desktop {ws_id}"
                tab_name = f"{term_name.capitalize()} (Desktop {ws_id})"
                # Capture the identity NOW, while this scan is looking at the
                # exact process it is describing. Stop later re-resolves this
                # number instead of walking the terminal GUI's descendants.
                agent_starttime = _proc_starttime(pid)
                terminal_pid = matched_client.get("pid")
                terminal_starttime = (_proc_starttime(terminal_pid)
                                      if isinstance(terminal_pid, int) and terminal_pid > 1 else None)
                pane_id = encode_terminal_session_id(pid, agent_starttime, window_addr,
                                                     terminal_pid, terminal_starttime)
                # A hook-reported Claude status is authoritative: it comes from
                # the session itself, so it wins over transcript inference and
                # over the process-state guess further down.
                claude_hook_status = read_claude_hook_status(pid) if agent_type == "claude" else None
                session_path = None if claude_hook_status else find_session_for_process(agent_type, pid, cwd, claimed_sessions, info.get("argv"))
                if agent_type == "grok" and session_path:
                    # Only a real `.cwd` marker (long-path slug+hash groups) may
                    # override the breadcrumb: falling back to the decoded group
                    # name here would print a slug+hash as if it were a path.
                    session_cwd = grok_group_cwd_marker(os.path.dirname(session_path))
                    if session_cwd:
                        cwd = session_cwd
                        repo_name = os.path.basename(cwd.rstrip("/")) if cwd else ""
                        clean_cwd = shorten_path(cwd)
                user_goal = None
                detail_text = None
                model_name = None
                status_override = None
                has_question = False

                if claude_hook_status:
                    status_override = claude_hook_status["status"]
                    detail_text = claude_hook_status["detail"] or "Ready for prompt"
                    has_question = status_override == "waiting"
                elif session_path:
                    claimed_sessions.add(session_path)
                    if agent_type == "omp":
                        if os.path.exists(session_path):
                            user_goal, detail_text, model_name, status_override, has_question = extract_omp_task_from_session(session_path)
                        else:
                            model_name = get_omp_default_model()
                    elif agent_type == "pi":
                        # Pi owns its session's model. There is no Pi default,
                        # and the OMP default must never leak onto this card.
                        if os.path.exists(session_path):
                            user_goal, detail_text, model_name, status_override, has_question = extract_pi_task_from_session(session_path)
                    elif agent_type == "grok":
                        user_goal, detail_text, model_name, status_override, has_question = extract_grok_task_from_session(session_path)
                    elif agent_type == "opencode":
                        user_goal, detail_text, model_name, status_override, has_question = extract_opencode_task_from_session(session_path)
                    elif agent_type == "hermes":
                        p_st = get_process_start_time(pid)
                        user_goal, model_name, _, _, detail_text, status_override, has_question = extract_hermes_session_info(
                            source_preference=HERMES_TUI_SOURCES, min_start_time=p_st, hermes_home=get_process_hermes_home(pid)
                        )
                else:
                    if agent_type == "omp":
                        model_name = get_omp_default_model()
                    # No session data: leave the override unset so the
                    # R/D process-state heuristic below still decides. A
                    # forced "idle" here made that fallback unreachable
                    # (issue #44).
                    if agent_type == "opencode":
                        # Nothing this process wrote proves which OpenCode
                        # session it runs, so no row is borrowed. The card says
                        # so, and it loses Stop below: a refused binding must
                        # never invite a stranger's kill.
                        detail_text = ("Session unknown · this process named "
                                       "no session")
                    else:
                        detail_text = "Ready for prompt"

                if not model_name and agent_type == "omp":
                    model_name = get_omp_default_model()
                if user_goal:
                    effective_title = user_goal
                elif repo_name and repo_name not in ("tmp", "~"):
                    effective_title = agent_title(agent_type, repo_name)
                else:
                    effective_title = agent_title(agent_type, repo_name, parenthetical=True)

                detail_display = detail_text or clean_cwd
                effective_status = status_override or ("working" if info.get("state") in ("R", "D") else "idle")

                target_bucket = t3_fallback_standalone if is_in_t3 else standalone
                if is_in_t3 and t3_server_pid is None:
                    t3_anc = next((a for a in ancestors if is_t3_process(a["cmd"], a.get("argv"))), None)
                    if t3_anc:
                        t3_server_pid = t3_anc["pid"]

                if is_in_t3:
                    # T3 agents have no per-thread target when the DB is
                    # unreadable, and T3 must never be killable: a 'terminal'
                    # card here would carry the T3 window's address, so one ✕
                    # would SIGTERM every agent under T3 and close the app.
                    # Keep T3 identity and hide both controls instead.
                    target_bucket.append({
                        "pane_id": f"t3:proc:{pid}",
                        "pid": pid,
                        "origin": "t3",
                        "origin_label": "T3 Code",
                        "agent": agent_type,
                        "agent_display": agent_display_name(agent_type),
                        "status": effective_status,
                        "title": effective_title,
                        "detail": detail_display,
                        "cwd": clean_cwd,
                        "repo": repo_name,
                        "workspace": workspace_name,
                        "tab": tab_name,
                        "pane_label": f"PID {pid}",
                        "focused": False,
                        "model": model_name or "",
                        "session_path": session_path or "",
                        "has_question": has_question,
                        "can_focus": False,
                        "can_control": False,
                    })
                    continue

                card = {
                    "pane_id": pane_id,
                    "kill_id": pane_id,
                    "pid": pid,
                    "process_starttime": agent_starttime,
                    "window_address": window_addr,
                    "terminal_pid": terminal_pid,
                    "terminal_starttime": terminal_starttime,
                    "origin": "terminal",
                    "origin_label": f"Terminal ({term_name.capitalize()})",
                    "agent": agent_type,
                    "agent_display": agent_display_name(agent_type),
                    "status": effective_status,
                    "title": effective_title,
                    "detail": detail_display,
                    "cwd": clean_cwd,
                    "repo": repo_name,
                    "workspace": workspace_name,
                    "tab": tab_name,
                    "pane_label": f"PID {pid}",
                    "focused": False,
                    "model": model_name or "",
                    "session_path": session_path or "",
                    "has_question": has_question,
                }
                if agent_type == "opencode" and not session_path:
                    # No proven session: the card shows an unknown state and
                    # Panel.qml hides the ✕, so a card that cannot say which
                    # session it is cannot stop a session it does not own.
                    card["can_control"] = False
                target_bucket.append(card)
        except Exception:
            continue

    if t3_server_pid is not None:
        t3_win = find_t3_hypr_window(get_hypr_clients())
        effective_t3_pid = (
            t3_win.get("pid")
            if isinstance(t3_win, dict) and isinstance(t3_win.get("pid"), int)
            else t3_server_pid
        )
        t3_db_ok, t3_cards = read_t3_agents(t3_win=t3_win, t3_pid=effective_t3_pid)
        if t3_db_ok:
            standalone.extend(t3_cards)
        else:
            standalone.extend(t3_fallback_standalone)
    else:
        standalone.extend(t3_fallback_standalone)

    standalone.extend(orca_fallback_standalone)
    return standalone


def _collect_peer_cards() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Probe registered remote Hermes peers, in parallel, under a hard budget.

    An empty roster is the common case (nobody registered a peer) and costs two
    confined reads only. Peers are queried concurrently with at most
    PEER_MAX_PEERS_PROBED of them, in config order; the rest are reported as
    skipped rather than dropped silently.
    """
    try:
        peers = load_peer_registry()
    except Exception:
        return [], []
    if not peers:
        return [], []
    selected = peers[:PEER_MAX_PEERS_PROBED]
    now = time.time()
    results: List[Optional[Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]]] = [None] * len(selected)
    # NOT a `with` block: __exit__ calls shutdown(wait=True), which joins every
    # worker BEFORE the results are read, making the per-future timeout
    # decorative (a peer ignoring its deadline measured 16 s against a 3 s budget).
    # shutdown(wait=False, cancel_futures=True) lets the caller's timeout govern,
    # but ThreadPoolExecutor workers are NON-daemon: the interpreter joins them at
    # exit, so a parked peer used to hold the process (and its stdout pipe, which
    # Quickshell reads with waitForEnd:true) open long past the payload — measured
    # 25 s of process wall time AFTER all collector work was finished, which the
    # 18 s stall timer then killed, discarding the LOCAL cards too. main() now
    # exits explicitly, so nothing parked can delay or truncate the reply.
    tick_deadline = time.monotonic() + PEER_PEER_BUDGET + 1.0
    pool = ThreadPoolExecutor(max_workers=min(PEER_MAX_PEERS_PROBED, len(selected)))
    try:
        futures = {
            pool.submit(build_peer_agents, [entry], now): index
            for index, entry in enumerate(selected)
        }
        # ONE wall-clock deadline for the whole loop. Reading each future with
        # its own timeout serialised into N x 4 s (measured: 4 uncooperative peers
        # spent 16 s of the tick, against Panel.qml's 18 s stall timer), so one
        # slow peer was enough to lose the tick entirely.
        for future, index in futures.items():
            try:
                results[index] = future.result(timeout=max(0.0, tick_deadline - time.monotonic()))
            except Exception:
                results[index] = None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    cards: List[Dict[str, Any]] = []
    status_rows: List[Dict[str, Any]] = []
    for index, entry in enumerate(selected):
        result = results[index]
        if result is None:
            status_rows.append({
                "name": entry["name"][:64], "url": entry["url"][:PEER_URL_MAX],
                "reachable": False, "sessions": 0, "error": "probe did not finish in budget",
            })
            continue
        cards.extend(result[0])
        status_rows.extend(result[1])
    for entry in peers[PEER_MAX_PEERS_PROBED:]:
        status_rows.append({
            "name": entry["name"][:64], "url": entry["url"][:PEER_URL_MAX], "reachable": False,
            # NOT a failure: this peer was never probed, so the UI must not call it
            # unreachable. `reachable` alone cannot carry three meanings
            # (ok / failed / not-probed) without the footer lying about healthy peers.
            "state": "skipped",
            "sessions": 0, "error": f"skipped: over the {PEER_MAX_PEERS_PROBED}-peer per-tick budget",
        })
    return cards[:PEER_MAX_PEERS_PROBED * PEER_MAX_PEER_CARDS], status_rows


def fetch_all_agents() -> Dict[str, Any]:
    """Fetch all agent data, combining Herdr snapshot, session enrichment, and standalone processes."""
    global _TICK_DEADLINE
    # One status build is one tick: publish the deadline here, once, so every
    # stage that can need in-band cleanup clamps itself against the same
    # wall clock (query_orca_terminals minus its teardown reserve). The panel
    # kills the collector at Panel.qml's interval, and a kill would skip that
    # cleanup entirely — hence a budget strictly inside it.
    _TICK_DEADLINE = time.monotonic() + _TICK_WALL_BUDGET
    # Grok session reads are budgeted per fetch cycle, so a large or hostile
    # $GROK_HOME cannot turn one tick into unbounded work.
    _GROK_BUDGET.reset()
    # One status build is one tick: the Orca back-off is scoped to it, so a
    # runtime that failed earlier in this tick is never probed again here.
    _ORCA_CACHE["tick"] += 1
    herdr_pids = get_herdr_server_pids()

    agents_list = []
    working_count = 0
    completed_count = 0
    idle_count = 0
    waiting_count = 0
    unknown_count = 0
    active_agent_types = set()
    top_working_task = ""
    top_completed_task = ""
    seen_cwds: Set[str] = set()
    claimed_sessions: Set[str] = set()
    herdr_connected = False
    all_workspaces: List[str] = []

    def consume_herdr_snapshot(
        snap: Dict[str, Any],
        sess_name: str,
        sess_sock: str,
        remote_machine: Optional[Dict[str, str]] = None,
    ) -> None:
        """Parse one Herdr session snapshot and merge its agents into the results.

        Each Herdr session is an independent server with its own socket and
        ID namespace, so pane/tab/workspace maps are per-snapshot and every
        agent records the session it came from.
        """
        nonlocal working_count, completed_count, idle_count, waiting_count, unknown_count, top_working_task, top_completed_task

        workspaces_map = {}
        tabs_map = {}
        panes_map = {}

        for ws in snap.get("workspaces", []):
            workspaces_map[ws.get("workspace_id")] = ws.get("label") or f"Workspace {ws.get('number', 1)}"
        for ws_label in workspaces_map.values():
            display = ws_label if sess_name == "default" else f"{sess_name}: {ws_label}"
            if display not in all_workspaces:
                all_workspaces.append(display)

        for tab in snap.get("tabs", []):
            tabs_map[tab.get("tab_id")] = tab.get("label") or f"Tab {tab.get('number', 1)}"

        for pane in snap.get("panes", []):
            panes_map[pane.get("pane_id")] = pane

        raw_agents = snap.get("agents", [])
        screen_status_by_pane: Dict[str, Optional[str]] = {}
        if remote_machine:
            hermes_panes = [
                str(a.get("pane_id")) for a in raw_agents
                if normalize_hermes_agent(a.get("agent"))
            ]
            with ThreadPoolExecutor(max_workers=min(4, len(hermes_panes) or 1)) as screen_pool:
                reads = screen_pool.map(
                    lambda pane: (pane, query_remote_herdr_agent_read(remote_machine, pane)),
                    hermes_panes,
                )
                screen_status_by_pane = {
                    pane: hermes_screen_status(text) for pane, text in reads
                }
        for a in raw_agents:
            pane_id = a.get("pane_id")
            pane_info = panes_map.get(pane_id, {})

            raw_agent = (a.get("agent") or "agent").lower()
            agent_type = normalize_hermes_agent(raw_agent) or raw_agent
            raw_status = normalize_herdr_status(a.get("agent_status"))
            screen_status = None
            if agent_type == "hermes":
                screen_status = (
                    screen_status_by_pane.get(str(pane_id))
                    if remote_machine
                    else hermes_screen_status(query_herdr_pane_detection(str(pane_id), sess_sock))
                )

            cwd = a.get("foreground_cwd") or a.get("cwd") or pane_info.get("foreground_cwd") or pane_info.get("cwd") or ""
            repo_name = os.path.basename(cwd.rstrip("/")) if cwd else ""
            clean_cwd = shorten_path(cwd)

            title_raw = a.get("terminal_title_stripped") or a.get("terminal_title") or pane_info.get("terminal_title_stripped") or ""
            cleaned_title = clean_title(title_raw)

            tab_id = a.get("tab_id") or pane_info.get("tab_id")
            workspace_id = a.get("workspace_id") or pane_info.get("workspace_id")

            tab_name = tabs_map.get(tab_id, "")
            workspace_name = workspaces_map.get(workspace_id, "")
            if workspace_name and sess_name != "default":
                workspace_name = f"{sess_name}: {workspace_name}"
            pane_label = pane_info.get("label") or a.get("label") or ""

            is_hermes_desktop = False
            agent_launch = pane_info.get("agent_launch") or a.get("agent_launch") or {}
            if agent_type == "hermes" and (agent_launch.get("args") == ["desktop"] or "desktop" in tab_name.lower()):
                is_hermes_desktop = True
                seen_cwds.add("hermes_desktop")

            agent_session = a.get("agent_session", {})
            session_path = agent_session.get("value") if isinstance(agent_session, dict) else None

            if remote_machine:
                # Remote paths are not local paths. Never read them or select a local transcript.
                session_path = None
            elif not session_path or not os.path.exists(session_path):
                session_path = find_latest_session_for_cwd(agent_type, cwd, claimed_sessions)

            if session_path:
                claimed_sessions.add(session_path)

            user_goal = None
            detail_text = None
            model_name = None
            status_override = None
            has_question = False

            if agent_type == "omp" and session_path:
                user_goal, detail_text, model_name, status_override, has_question = extract_omp_task_from_session(session_path)
            elif agent_type == "pi" and session_path:
                user_goal, detail_text, model_name, status_override, has_question = extract_pi_task_from_session(session_path)
            elif agent_type == "grok" and session_path:
                user_goal, detail_text, model_name, status_override, has_question = extract_grok_task_from_session(session_path)
            elif agent_type == "hermes" and not remote_machine:
                hermes_p_start = None
                hermes_profile = None
                for hp in glob.glob("/proc/[0-9]*"):
                    try:
                        hpid = int(os.path.basename(hp))
                        hinfo = get_process_info(hpid)
                        if hinfo and "hermes" in hinfo["cmd"].lower() and "gateway" not in hinfo["cmd"] and "zygote" not in hinfo["cmd"]:
                            if is_hermes_desktop and (is_hermes_desktop_gui_process(hinfo["cmd"], hinfo.get("argv")) or "hermes desktop" in hinfo["cmd"]):
                                hermes_p_start = get_process_start_time(hpid)
                                hermes_profile = hermes_profile_from_argv(hinfo.get("argv"))
                                break
                            elif not is_hermes_desktop and is_hermes_cli_process(hinfo["cmd"]):
                                hermes_p_start = get_process_start_time(hpid)
                                hermes_profile = hermes_profile_from_argv(hinfo.get("argv"))
                                break
                    except Exception:
                        pass
                if is_hermes_desktop:
                    user_goal, model_name, _, _, detail_text, status_override, has_question = extract_hermes_session_info(source_preference="desktop", min_start_time=hermes_p_start, hermes_profile=hermes_profile)
                else:
                    user_goal, model_name, _, _, detail_text, status_override, has_question = extract_hermes_session_info(source_preference=HERMES_TUI_SOURCES, min_start_time=hermes_p_start, hermes_profile=hermes_profile)
            is_generic_title = cleaned_title in (repo_name, "~", "tmp", "/tmp", "") or cleaned_title.startswith("/tmp") or cleaned_title.startswith("alberto@")

            if user_goal:
                effective_title = user_goal
            elif cleaned_title and not is_generic_title:
                effective_title = cleaned_title
            elif pane_label:
                effective_title = pane_label
            elif repo_name and repo_name not in ("tmp", "~"):
                effective_title = f"Working in {repo_name}"
            else:
                effective_title = agent_title(agent_type)
            # Hermes screen evidence outranks stale detector state; Herdr's agent_status remains fallback.
            if agent_type == "hermes" and screen_status:
                status_override = screen_status

            # Determine effective status. Herdr's live agent_status is authoritative;
            # session-file inference only fills gaps and must NEVER downgrade a
            # live "working" report (see resolve_agent_status()).
            status = resolve_agent_status(raw_status, status_override, title_raw)

            origin = "herdr_remote" if remote_machine else ("herdr_desktop" if is_hermes_desktop else "herdr")
            origin_label = (
                f"Herdr · {remote_machine['label']}"
                if remote_machine
                else ("Herdr (Desktop)" if is_hermes_desktop else "Herdr")
            )
            display_name = "Hermes Desktop" if is_hermes_desktop else agent_display_name(agent_type)

            if status == "working":
                working_count += 1
                active_agent_types.add(agent_type)
                if not top_working_task:
                    top_working_task = f"{display_name}: {effective_title}"
            elif status == "waiting":
                waiting_count += 1
                active_agent_types.add(agent_type)
            elif status == "completed":
                completed_count += 1
                if not top_completed_task:
                    top_completed_task = f"{display_name}: ✓ {effective_title}"
            elif status == "unknown":
                unknown_count += 1
            else:
                idle_count += 1
            detail_display = detail_text or (user_goal if user_goal and user_goal != effective_title else "") or clean_cwd

            agents_list.append(
                {
                    "pane_id": (
                        remote_herdr_target_id(remote_machine["id"], sess_name, str(pane_id))
                        if remote_machine
                        else f"herdr:{sess_name}|{pane_id}"
                    ),
                    "raw_pane_id": pane_id,
                    "herdr_session": sess_name,
                    "origin": origin,
                    "origin_label": origin_label,
                    "agent": agent_type,
                    "agent_display": display_name,
                    "status": status,
                    "title": effective_title,
                    "detail": detail_display,
                    "cwd": clean_cwd,
                    "repo": repo_name,
                    "workspace": workspace_name,
                    "tab": tab_name,
                    "pane_label": pane_label,
                    "focused": bool(a.get("focused")),
                    "model": model_name or (get_omp_default_model() if agent_type == "omp" else ""),
                    "session_path": session_path or "",
                    "has_question": has_question,
                    "can_focus": not bool(remote_machine),
                    "can_control": not bool(remote_machine),
                }
            )

    def consume_herdr_core_terminals(terminals: List[Dict[str, Any]], core_key: str = "") -> None:
        """Merge herdr-core (0.1.x) terminals that host a recognized agent.

        The 0.1 generation has no workspace/pane graph in its roster: a
        terminal carries its own footprint in `labels` (`where`, `herdr.space`,
        `herdr.tab`) and its live state in `status` (the OSC 7501 report).
        Session inference only fills a missing or idle report. ``core_key`` is
        the socket the roster came from: addresses are allocated per core, so
        the card must carry it or a later focus/kill cannot address this
        terminal.
        """
        nonlocal working_count, completed_count, idle_count, waiting_count, unknown_count, top_working_task, top_completed_task

        for term in terminals:
            try:
                address = str(term.get("address") or "")
                if not address or term.get("state") != "live":
                    continue
                agent_type = herdr_core_agent_type(term)
                if not agent_type:
                    continue

                foreground = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
                foreground_pid = foreground.get("pid") if isinstance(foreground.get("pid"), int) else None
                foreground_argv = foreground.get("argv") if isinstance(foreground.get("argv"), list) else []
                cwd = foreground.get("cwd") or term.get("cwd") or ""
                repo_name = os.path.basename(cwd.rstrip("/")) if cwd else ""
                clean_cwd = shorten_path(cwd)

                labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
                where = str(labels.get("where") or "")
                space_name, _, tab_name = where.partition(" / ")

                title_raw = str(term.get("title") or "")
                cleaned_title = clean_title(title_raw)
                # A shell prompt title ("user@host:~/dir") is generic for ANY
                # user; a hardcoded username made the fallback disappear for
                # everyone else.
                is_generic_title = (cleaned_title in (repo_name, "~", "tmp", "/tmp", "")
                                    or cleaned_title.startswith("/tmp")
                                    or re.match(r"^[^@\s]+@[^:\s]+:", cleaned_title) is not None)

                user_goal = None
                detail_text = None
                model_name = None
                status_override = None
                has_question = False
                session_path = None
                is_hermes_desktop = agent_type == "hermes" and "desktop" in foreground_argv

                if agent_type in ("omp", "pi", "grok") and foreground_pid:
                    # A core terminal names the agent's PID, so the session is the
                    # one that process actually runs: no "latest in this cwd"
                    # fallback, which would hand one agent another's transcript.
                    session_path = find_session_for_process(agent_type, foreground_pid, cwd, claimed_sessions, foreground_argv)
                    if session_path:
                        claimed_sessions.add(session_path)
                        if agent_type == "omp":
                            user_goal, detail_text, model_name, status_override, has_question = extract_omp_task_from_session(session_path)
                        elif agent_type == "pi":
                            user_goal, detail_text, model_name, status_override, has_question = extract_pi_task_from_session(session_path)
                        else:
                            user_goal, detail_text, model_name, status_override, has_question = extract_grok_task_from_session(session_path)
                    if agent_type == "omp":
                        model_name = model_name or get_omp_default_model()
                elif agent_type == "hermes":
                    user_goal, model_name, _, _, detail_text, status_override, has_question = extract_hermes_session_info(
                        source_preference="desktop" if is_hermes_desktop else HERMES_TUI_SOURCES,
                        min_start_time=get_process_start_time(foreground_pid) if foreground_pid else None,
                        hermes_profile=hermes_profile_from_argv(foreground_argv),
                        # Same contract as the other Hermes call sites: the
                        # profile home keeps another profile's newest session
                        # from being captioned onto this terminal.
                        hermes_home=get_process_hermes_home(foreground_pid) if foreground_pid else None,
                    )
                elif agent_type == "claude" and foreground_pid:
                    # Same contract as the standalone scan: a hook-reported state
                    # comes from the session itself and outranks inference.
                    claude_hook_status = read_claude_hook_status(foreground_pid)
                    if claude_hook_status:
                        status_override = claude_hook_status["status"]
                        detail_text = claude_hook_status["detail"] or "Ready for prompt"
                        has_question = status_override == "waiting"

                status_record = term.get("status") if isinstance(term.get("status"), dict) else {}
                raw_status = normalize_herdr_status(status_record.get("state")) if status_record else ""
                status = resolve_agent_status(raw_status, status_override, title_raw)

                if user_goal:
                    effective_title = user_goal
                elif cleaned_title and not is_generic_title:
                    effective_title = cleaned_title
                elif repo_name and repo_name not in ("tmp", "~"):
                    effective_title = f"Working in {repo_name}"
                else:
                    effective_title = agent_title(agent_type)

                origin = "herdr_desktop" if is_hermes_desktop else "herdr"
                origin_label = "Herdr (Desktop)" if is_hermes_desktop else "Herdr"
                display_name = "Hermes Desktop" if is_hermes_desktop else agent_display_name(agent_type)

                if status == "working":
                    working_count += 1
                    active_agent_types.add(agent_type)
                    if not top_working_task:
                        top_working_task = f"{display_name}: {effective_title}"
                elif status == "waiting":
                    waiting_count += 1
                    active_agent_types.add(agent_type)
                elif status == "completed":
                    completed_count += 1
                    if not top_completed_task:
                        top_completed_task = f"{display_name}: ✓ {effective_title}"
                elif status == "unknown":
                    unknown_count += 1
                else:
                    idle_count += 1

                detail_display = detail_text or (user_goal if user_goal and user_goal != effective_title else "") or clean_cwd
                agents_list.append(
                    {
                        "pane_id": f"herdr-core:{core_key}:{address}" if core_key else f"herdr-core:{address}",
                        "raw_pane_id": address,
                        "herdr_session": core_key or "default",
                        "origin": origin,
                        "origin_label": origin_label,
                        "agent": agent_type,
                        "agent_display": display_name,
                        "status": status,
                        "title": effective_title,
                        "detail": detail_display,
                        "cwd": clean_cwd,
                        "repo": repo_name,
                        "workspace": space_name or "Herdr",
                        "tab": tab_name,
                        "pane_label": where or address,
                        "focused": False,
                        "model": model_name or "",
                        "session_path": session_path or "",
                        "has_question": has_question,
                        "can_focus": True,
                        "can_control": True,
                    }
                )
            except Exception:
                # One malformed roster row must not abort the whole tick: the
                # panel would keep showing the previous snapshot instead.
                continue


    for sess_name, sess_sock in herdr_session_sockets():
        resp = query_herdr_socket("session.snapshot", sock_path=sess_sock)
        if resp and "result" in resp and "snapshot" in resp["result"]:
            herdr_connected = True
            consume_herdr_snapshot(resp["result"]["snapshot"], sess_name, sess_sock)

    for core_sock in herdr_core_sockets():
        core_terminals = query_herdr_core_terminals(core_sock)
        if core_terminals is None:
            continue
        herdr_connected = True
        consume_herdr_core_terminals(core_terminals, herdr_core_key(core_sock))

    remote_machines = herdr_machine_list()
    # ponytail: eight concurrent SSH probes; add persistent async transports only
    # if fleet size makes one-shot polling measurably slow.
    with ThreadPoolExecutor(max_workers=min(8, len(remote_machines) or 1)) as pool:
        remote_results = list(pool.map(
            lambda machine: (machine, query_remote_herdr_snapshot(machine)),
            remote_machines,
        ))

    remote_machine_status = []
    for machine, response in remote_results:
        snapshot = response.get("result", {}).get("snapshot") if isinstance(response, dict) else None
        reachable = isinstance(snapshot, dict)
        remote_machine_status.append({
            "id": machine["id"],
            "label": machine["label"],
            "session": machine["session"],
            "reachable": reachable,
        })
        if reachable:
            herdr_connected = True
            consume_herdr_snapshot(snapshot, machine["session"], "", machine)

    # Orca-managed terminals run before the standalone process scan so they
    # can claim transcript sessions first; the standalone scan skips anything
    # whose session was claimed here, which dedupes agents visible to both.
    orca_agents = scan_orca_agents(claimed_sessions)

    # Remote Hermes peers run AFTER the local scans so a loopback peer's sessions
    # cannot be claimed here first (loopback peers are skipped anyway), and their
    # ids live in their own "hermes-peer:" namespace, so there is nothing to
    # dedupe against the local transcript claims.
    peer_cards, peer_status = _collect_peer_cards()

    standalone_agents = scan_standalone_agents(herdr_pids, seen_cwds, claimed_sessions)
    for sa in standalone_agents:
        if sa["status"] == "working":
            working_count += 1
            active_agent_types.add(sa["agent"])
            if not top_working_task:
                top_working_task = f"{sa['agent_display']}: {sa['title']}"
        elif sa["status"] == "waiting":
            waiting_count += 1
            active_agent_types.add(sa["agent"])
        elif sa["status"] == "completed":
            completed_count += 1
            if not top_completed_task:
                top_completed_task = f"{sa['agent_display']}: ✓ {sa['title']}"
        else:
            idle_count += 1
        agents_list.append(sa)

    for oa in orca_agents:
        if oa["status"] == "working":
            working_count += 1
            active_agent_types.add(oa["agent"])
            if not top_working_task:
                top_working_task = f"{oa['agent_display']}: {oa['title']}"
        elif oa["status"] == "waiting":
            waiting_count += 1
            active_agent_types.add(oa["agent"])
        elif oa["status"] == "completed":
            completed_count += 1
            if not top_completed_task:
                top_completed_task = f"{oa['agent_display']}: ✓ {oa['title']}"
        else:
            idle_count += 1
        agents_list.append(oa)

    for pc in peer_cards:
        if pc["status"] == "working":
            working_count += 1
            active_agent_types.add(pc["agent"])
            if not top_working_task:
                top_working_task = f"{pc['origin_label']}: {pc['title']}"
        elif pc["status"] == "waiting":
            waiting_count += 1
            active_agent_types.add(pc["agent"])
        elif pc["status"] == "completed":
            completed_count += 1
            if not top_completed_task:
                top_completed_task = f"{pc['origin_label']}: ✓ {pc['title']}"
        else:
            idle_count += 1
        agents_list.append(pc)

    def agent_sort_key(item: Dict[str, Any]) -> Tuple[int, int, str]:
        status_order = {"working": 0, "waiting": 1, "completed": 2, "error": 3, "unknown": 4, "idle": 5}
        # Peer cards carry agent "hermes", the same value as a local Hermes CLI
        # card, so without an origin tiebreaker they interleave with no grouping
        # cue. Remote sessions sort last within a status bucket.
        remote = 1 if item.get("origin") == "hermes_peer" else 0
        return (status_order.get(item["status"], 5), remote, item["agent"])

    agents_list.sort(key=agent_sort_key)

    total = len(agents_list)
    if waiting_count > 0:
        waiting_agent = next((a for a in agents_list if a["status"] == "waiting"), None)
        if waiting_agent and waiting_agent.get("detail"):
            headline = f"{waiting_agent['agent_display']}: {waiting_agent['detail']}"
        else:
            headline = f"{waiting_count} agent{'s' if waiting_count > 1 else ''} awaiting input"
    elif working_count > 0:
        headline = top_working_task or f"{working_count} agent{'s' if working_count > 1 else ''} busy"
    elif completed_count > 0:
        headline = top_completed_task or f"{completed_count} agent{'s' if completed_count > 1 else ''} completed"
    elif total > 0:
        headline = f"{total} agent{'s' if total > 1 else ''} idle"
    else:
        headline = "No active agents"
    all_workspaces_dedup: List[str] = []
    for ws in all_workspaces:
        if ws and ws not in all_workspaces_dedup:
            all_workspaces_dedup.append(ws)
    for sa in standalone_agents + orca_agents:
        ws = sa.get("workspace")
        if ws and ws not in all_workspaces_dedup:
            all_workspaces_dedup.append(ws)

    return {
        "ok": True,
        "connected": herdr_connected,
        "herdr_sessions": [{"name": n, "socket": s} for n, s in herdr_session_sockets()],
        "herdr_remote_machines": remote_machine_status,
        "hermes_gateways": annotate_gateways_with_peers(
            sanitize_hermes_registry_connections(read_hermes_registry()), peer_status
        ),
        "hermes_peers": peer_status,
        "orca_connected": bool(query_orca_terminals()),
        "orca_skipped_records": _ORCA_DB_SKIPPED,
        "orca_skipped_capped": _ORCA_RECORD_COUNT_CAPPED,
        "orca_read_degraded": _ORCA_READ_DEGRADED,
        "orca_cli_refusal": _ORCA_CLI_REFUSAL,
        "summary": {
            "total": total,
            "working": working_count,
            "completed": completed_count,
            "idle": idle_count,
            "waiting": waiting_count,
            "unknown": unknown_count,
            "active_agents": sorted(list(active_agent_types)),
            "headline": headline,
        },
        "agents": agents_list,
        "workspaces": all_workspaces_dedup,
    }


def find_herdr_window_for_session(clients: List[Dict[str, Any]], session_name: str) -> Optional[Dict[str, Any]]:
    """Find the Hyprland window whose terminal client is attached to a Herdr session.

    Terminal clients run `herdr` (default session) or `herdr --session <name>`
    as a direct child process, so pair a window to a session by reading that
    child process's command line.
    """
    for c in clients:
        client_pid = c.get("pid")
        if not client_pid:
            continue
        for p in glob.glob("/proc/[0-9]*"):
            try:
                child = get_process_info(int(os.path.basename(p)))
                if not child or child["ppid"] != client_pid:
                    continue
                cmd = child["cmd"]
                if f"herdr --session {session_name}" in cmd:
                    return c
                if session_name == "default" and (cmd == "herdr" or cmd.endswith("/herdr")):
                    return c
            except Exception:
                continue
    return None


def herdr_app_window(clients: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The Hyprland window of the Herdr desktop app (0.1 generation)."""
    return next(
        (c for c in clients if c.get("class") == "herdr-app" or c.get("initialClass") == "herdr-app"),
        None,
    )


def focus_herdr_core_terminal(address: str, core_key: str = "") -> Dict[str, Any]:
    """Show a herdr-core terminal (its space, tab and pane) and focus the window.

    pane.focus is an app-side command: the core keeps terminals alive without
    the window, but only the window can put one on screen. The app switches
    space and tab itself, so no core socket call is involved. The value is
    passed as one `--terminal=<address>` argument so it can never be read as an
    option.
    """
    target = f"herdr-core:{core_key}:{address}" if core_key else f"herdr-core:{address}"
    try:
        proc = subprocess.run(
            ["herdr-app", "do", "pane.focus", f"--terminal={address}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
    except Exception:
        return {"ok": False, "error": "Herdr window unavailable", "pane_id": target}
    if proc.returncode != 0:
        return {"ok": False, "error": "Herdr window refused the focus request", "pane_id": target}
    win = herdr_app_window(get_hypr_clients())
    if not win:
        return {"ok": False, "error": "Herdr window not found", "pane_id": target}
    focus_hypr_window(win)
    return {
        "ok": True,
        "pane_id": target,
        "focused_window": win.get("title", ""),
        "workspace": win.get("workspace", {}).get("id"),
    }


def kill_herdr_core_terminal(address: str, core_key: str = "") -> Dict[str, Any]:
    """End the program of a herdr-core terminal through `terminal.kill`.

    The request goes to the ONE core the card came from. Terminal addresses are
    allocated per core ('t7' exists in every core), so trying the other sockets
    killed an unrelated agent whose address happened to match, and reported it
    as success for the card the user clicked.
    """
    target = f"herdr-core:{core_key}:{address}" if core_key else f"herdr-core:{address}"
    core_sock = herdr_core_socket_for_key(core_key)
    if not core_sock:
        return {"ok": False,
                "error": "The herdr-core that owns this terminal is gone; "
                         "refusing to kill another core's terminal",
                "pane_id": target}
    res = query_herdr_socket("terminal.kill", {"terminal": address}, sock_path=core_sock)
    err = herdr_error_message(res)
    if err is None and isinstance(res, dict) and "result" in res:
        return {"ok": True, "pane_id": target}
    return {"ok": False, "error": err or "Herdr core refused the request", "pane_id": target}


def focus_pane(target_id: str) -> Dict[str, Any]:
    """Focus a specific pane in Herdr, Hermes Desktop window, or standalone terminal and switch desktops."""
    if not target_id:
        return {"ok": False, "error": "No target_id provided"}
    if target_id.startswith("hermes-peer:"):
        # A remote peer's session has no window on this desktop to switch to.
        return {"ok": False, "error": "Remote Hermes peer sessions are read-only"}
    if target_id.startswith("herdr-remote:"):
        return {"ok": False, "error": "Remote Herdr targets are read-only"}
    if target_id.startswith("orca:"):
        # The read-only Orca state DB carries no window, pane or terminal
        # handle, so there is nothing safe to focus. Refuse explicitly instead
        # of falling through to the Herdr socket and focusing an unrelated
        # window (or reporting ok:true having focused nothing).
        return {
            "ok": False,
            "target": target_id,
            "error": ("Orca sessions have no focus target: the read-only state DB "
                      "does not contain a window or pane handle"),
        }

    clients = get_hypr_clients()

    # 0. T3 Code desktop window
    if target_id.startswith("t3:"):
        t3_win = find_t3_hypr_window(clients)
        if t3_win:
            focused = focus_hypr_window(t3_win)
            if focused is False:
                return {"ok": False, "target": target_id, "error": "T3 Code refused the focus request"}
            # Hyprland can report "workspace": null, so .get() with a default
            # only guards a MISSING key — `or {}` guards a present null.
            return {
                "ok": True,
                "target": target_id,
                "focused_window": t3_win.get("title") or "T3 Code",
                "workspace": (t3_win.get("workspace") or {}).get("id"),
            }
        return {"ok": False, "error": "T3 Code window not found"}

    # 1. Hermes Desktop GUI window
    if target_id.startswith("desktop:hermes:") or target_id.startswith("desktop:") or target_id == "w1:p4":
        hermes_win = next(
            (c for c in clients if c.get("class") == "Hermes" or c.get("initialClass") == "Hermes"),
            None,
        )
        if hermes_win:
            focus_hypr_window(hermes_win)
            return {
                "ok": True,
                "target": target_id,
                "focused_window": "Hermes Desktop",
                "workspace": hermes_win.get("workspace", {}).get("id"),
            }
        if target_id.startswith("desktop:"):
            return {"ok": False, "error": "Hermes GUI window not found"}
    # 2. Standalone terminal window
    if target_id.startswith(TERMINAL_SESSION_PREFIX):
        identity = parse_terminal_session_id(target_id)
        if not identity:
            return {"ok": False, "error": "Malformed session identity"}
        addr = identity.get("window_address") or ""
        target_pid = identity.get("pid")
        try:
            ancestors = get_process_ancestors(target_pid)
            anc_pids = [target_pid] + [a["pid"] for a in ancestors]
        except Exception:
            anc_pids = []
        if addr:
            target_win = next((c for c in clients if c.get("address") == addr), None)
            # An address alone is not an identity: require the recorded
            # terminal pid + start time, then fall back to ancestry.
            if target_win and _terminal_identity_matches(
                    target_win, identity.get("terminal_pid"), identity.get("terminal_starttime")):
                focus_hypr_window(target_win)
                return {
                    "ok": True,
                    "target": target_id,
                    "focused_window": target_win.get("title", ""),
                    "workspace": target_win.get("workspace", {}).get("id"),
                }
        try:
            standalone_win = match_hypr_client_for_terminal(anc_pids, "", "") if anc_pids else None
            if standalone_win:
                focus_hypr_window(standalone_win)
                return {
                    "ok": True,
                    "target": target_id,
                    "focused_window": standalone_win.get("title", ""),
                    "workspace": standalone_win.get("workspace", {}).get("id"),
                }
        except Exception:
            pass
        return {"ok": False, "error": "Standalone terminal window not found"}

    if target_id.startswith("terminal:addr:"):
        addr = target_id.split("terminal:addr:")[1]
        if not re.fullmatch(r"(?:0x)?[0-9a-fA-F]+", addr):
            return {"ok": False, "error": "Invalid window address format"}
        target_win = next((c for c in clients if c.get("address") == addr), None)
        if target_win:
            focus_hypr_window(target_win)
            return {
                "ok": True,
                "target": target_id,
                "focused_window": target_win.get("title", ""),
                "workspace": target_win.get("workspace", {}).get("id"),
            }

    if target_id.startswith("terminal:pid:"):
        pid_str = target_id.split("terminal:pid:")[1]
        try:
            target_pid = int(pid_str)
            ancestors = get_process_ancestors(target_pid)
            anc_pids = [target_pid] + [a["pid"] for a in ancestors]
            standalone_win = match_hypr_client_for_terminal(anc_pids, "", "")
            if standalone_win:
                focus_hypr_window(standalone_win)
                return {
                    "ok": True,
                    "target": target_id,
                    "focused_window": standalone_win.get("title", ""),
                    "workspace": standalone_win.get("workspace", {}).get("id"),
                }
        except Exception:
            pass
        return {"ok": False, "error": "Standalone terminal window not found"}
    # 3. herdr-core (0.1.x) terminal, addressed as herdr-core:<core>:<address>
    if target_id.startswith("herdr-core:"):
        core_key, address = split_herdr_core_target(target_id)
        if not re.fullmatch(r"[A-Za-z0-9_.:-]+", address):
            return {"ok": False, "error": "Invalid herdr-core terminal address"}
        if not core_key:
            return {"ok": False,
                    "error": "Several herdr-cores are live: the target must name its core"}
        return focus_herdr_core_terminal(address, core_key)

    # 4. Herdr pane (session-qualified targets look like herdr:<session>|<pane_id>)
    sess_name = "default"
    pane_target = target_id
    if target_id.startswith("herdr:"):
        parts = target_id.split("|", 1)
        sess_name = parts[0][len("herdr:"):]
        pane_target = parts[1] if len(parts) > 1 else target_id
    sock_path = herdr_socket_for_session(sess_name)
    if os.path.exists(sock_path):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(sock_path)
            req = {"jsonrpc": "2.0", "id": "focus:exec", "method": "pane.focus", "params": {"pane_id": pane_target}}
            s.sendall((json.dumps(req) + "\n").encode())
            try:
                s.recv(4096)
            except Exception:
                pass
            s.close()
        except Exception:
            pass
    herdr_win = find_herdr_window_for_session(clients, sess_name)
    if not herdr_win:
        herdr_win = next(
            (c for c in clients if "MAIN" in c.get("title", "") or "herdr" in c.get("title", "").lower()),
            None,
        )
    if not herdr_win:
        herdr_win = next(
            (c for c in clients if c.get("class") in ("com.mitchellh.ghostty", "org.omarchy.terminal", "foot", "alacritty", "kitty")),
            None,
        )

    if herdr_win:
        focus_hypr_window(herdr_win)
        return {
            "ok": True,
            "pane_id": pane_target,
            "herdr_session": sess_name,
            "focused_window": herdr_win.get("title", ""),
            "workspace": herdr_win.get("workspace", {}).get("id"),
        }

    return {"ok": True, "pane_id": pane_target, "herdr_session": sess_name}


def close_hypr_window(addr: str, env: Optional[Dict[str, str]] = None) -> bool:
    """Close the Hyprland client at a validated address."""
    if not addr or not re.fullmatch(r"(?:0x)?[0-9a-fA-F]+", str(addr)):
        return False
    try:
        subprocess.run(
            ["hyprctl", "dispatch", f'hl.dsp.window.close({{ window = "address:{addr}" }})'],
            env=env or get_hypr_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=0.5,
        )
        return True
    except Exception:
        return False


TERMINAL_SESSION_PREFIX = "terminal:session:"


def encode_terminal_session_id(pid: int, starttime: Optional[int], window_address: str = "",
                               terminal_pid: Optional[int] = None,
                               terminal_starttime: Optional[int] = None) -> str:
    """The card's Stop identity: the agent process itself, not its GUI parent.

    `starttime` is /proc/<pid>/stat field 22 in clock ticks since boot. When
    the terminal window's own identity is known it is carried too, so the
    close/focus path can prove the window still belongs to this session
    instead of trusting a reusable Hyprland address. A card that has not
    captured a start time still gets a well-formed id carrying 0, which the
    resolver refuses rather than guessing.
    """
    try:
        pid_part = int(pid)
    except (TypeError, ValueError):
        pid_part = 0
    try:
        start_part = int(starttime) if starttime is not None else 0
    except (TypeError, ValueError):
        start_part = 0
    addr = window_address if isinstance(window_address, str) else ""
    if isinstance(terminal_pid, int) and terminal_pid > 1 \
            and isinstance(terminal_starttime, int) and terminal_starttime > 0:
        return (f"{TERMINAL_SESSION_PREFIX}{pid_part}:{start_part}:"
                f"{terminal_pid}:{terminal_starttime}:{addr}")
    return f"{TERMINAL_SESSION_PREFIX}{pid_part}:{start_part}:{addr}"


def parse_terminal_session_id(target_id: str) -> Optional[Dict[str, Any]]:
    """Parse both session identity forms.

    Current:  `terminal:session:<pid>:<start>:<tpid>:<tstart>:<window>`
    Legacy:   `terminal:session:<pid>:<start>[:<window>]`

    The terminal pid/start pair is optional only for ids minted before the
    window identity was carried; when absent the close/focus path refuses to
    trust the address alone.
    """
    if not isinstance(target_id, str) or not target_id.startswith(TERMINAL_SESSION_PREFIX):
        return None
    rest = target_id[len(TERMINAL_SESSION_PREFIX):]
    parts = rest.split(":")
    if len(parts) not in (2, 3, 5):
        return None
    try:
        pid = int(parts[0])
        starttime = int(parts[1])
    except (TypeError, ValueError):
        return None
    terminal_pid = 0
    terminal_starttime = 0
    if len(parts) == 5:
        try:
            terminal_pid = int(parts[2])
            terminal_starttime = int(parts[3])
        except (TypeError, ValueError):
            return None
        window_address = parts[4]
    else:
        window_address = parts[2] if len(parts) == 3 else ""
    if window_address and not re.fullmatch(r"(?:0x)?[0-9a-fA-F]+", window_address):
        return None
    return {"pid": pid, "starttime": starttime, "window_address": window_address,
            "terminal_pid": terminal_pid, "terminal_starttime": terminal_starttime}


def _terminal_identity_matches(client: Optional[Dict[str, Any]],
                               terminal_pid: Any, terminal_starttime: Any) -> bool:
    """True when a live client is still the window the session was found in.

    An address is reusable, so it is never enough on its own. The recorded
    terminal pid must still be the client's pid AND that pid must still have
    the recorded start time (no PID reuse).
    """
    if not isinstance(client, dict):
        return False
    if not isinstance(terminal_pid, int) or terminal_pid <= 1:
        return False
    if not isinstance(terminal_starttime, int) or terminal_starttime <= 0:
        return False
    if client.get("pid") != terminal_pid:
        return False
    return _proc_starttime(terminal_pid) == terminal_starttime


def process_identity(pid: int) -> Optional[Dict[str, Any]]:
    """The stable identity of a live pid: pid plus start time (field 22).

    The start time is what makes the identity survive PID reuse: a different
    process that later receives the same pid has a different start time.
    """
    starttime = _proc_starttime(pid)
    if starttime is None:
        return None
    return {"pid": pid, "starttime": starttime}


def _identity_candidates(pid: int, starttime: int) -> List[int]:
    """Live pids that exactly match the stored (pid, start time) pair.

    Because the pid is part of the identity, production returns exactly one
    entry or none; the /proc scan is a re-read, not a search by name/class/
    window. The `len(candidates) != 1` check in the resolver is therefore a
    DEFENSIVE guard against a corrupted or inconsistent /proc read (and a test
    seam); the ambiguity that occurs in production is the legacy
    `terminal:addr:` case, where two agents really do share one window.
    """
    matches = []
    for entry in glob.glob("/proc/[0-9]*"):
        try:
            candidate = int(os.path.basename(entry))
        except (TypeError, ValueError):
            continue
        if candidate != pid:
            continue
        if _proc_starttime(candidate) == starttime:
            matches.append(candidate)
    return matches


def resolve_session_identity(identity: Dict[str, Any]) -> Tuple[List[int], Optional[Dict[str, Any]]]:
    """Resolve a stored session identity to exactly one pid, or refuse.

    The refusal is structured and is the whole safety property: a missing pid,
    a missing/zero start time, a dead process, a reused pid, a non-agent root
    or (defensively) an inconsistent match all return `( [], error )`. There
    is no fallback to "every descendant of the terminal GUI process". The
    duplicate-candidate branch is defensive: a pid plus start time names one
    process, so production ambiguity is refused in the legacy `terminal:addr:`
    path, where several agents can share a window.
    """
    pid = identity.get("pid") if isinstance(identity, dict) else None
    starttime = identity.get("starttime") if isinstance(identity, dict) else None
    if not isinstance(pid, int) or pid <= 1:
        return [], {"code": "invalid-identity",
                    "error": "Stop refused: no valid agent PID was recorded for this session"}
    if not isinstance(starttime, int) or starttime <= 0:
        return [], {"code": "invalid-identity",
                    "error": "Stop refused: this session has no recorded process start time"}
    live_start = _proc_starttime(pid)
    if live_start is None:
        return [], {"code": "session-gone",
                    "error": f"Stop refused: session process {pid} is no longer running"}
    fields = _proc_stat_fields(pid)
    if fields and fields[0] in (b"Z", b"X", b"x"):
        return [], {"code": "session-gone",
                    "error": f"Stop refused: session process {pid} has already exited"}
    if live_start != starttime:
        return [], {"code": "identity-mismatch",
                    "error": (f"Stop refused: PID {pid} now belongs to a different process "
                              f"(start time {live_start} != recorded {starttime})")}
    candidates = _identity_candidates(pid, starttime)
    if len(candidates) != 1:
        return [], {"code": "ambiguous-identity",
                    "error": (f"Stop refused: {len(candidates)} processes match the recorded "
                              f"identity for PID {pid}; refusing an ambiguous target")}
    # Require a POSITIVE agent identity at the root: the argv/binary shape
    # this plugin actually launches. A terminal GUI (or any same-uid process
    # behind a wrapper) would otherwise hand its whole subtree to the signal.
    if not is_valid_agent_process(pid):
        return [], {"code": "ambiguous-identity",
                    "error": (f"Stop refused: PID {pid} is not a recognized agent process; "
                              "refusing to signal it or its subtree")}
    return candidates, None


def process_tree_identities(root_pid: int, root_starttime: Optional[int] = None,
                            max_depth: int = 64) -> List[Dict[str, Any]]:
    """`root_pid` plus every descendant, each with its own (pid, start) identity.

    The tree is walked through /proc ppid only: no process name, class or
    terminal-GUI walk. The root keeps the CALLER's recorded start time (so a
    recycled root is caught), while every child's start time and captured
    ppid are recorded. `signal_agent_identities()` re-checks each pair after
    opening its pidfd, before any signal is sent.
    """
    if not isinstance(root_pid, int) or root_pid <= 1:
        return []
    children: Dict[int, List[int]] = {}
    for entry in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(entry))
        except (TypeError, ValueError):
            continue
        if pid == root_pid:
            continue
        fields = _proc_stat_fields(pid)
        if not fields or fields[0] in (b"Z", b"X", b"x"):
            continue
        try:
            ppid = int(fields[1])
        except (TypeError, ValueError):
            continue
        children.setdefault(ppid, []).append(pid)
    tree = [root_pid]
    seen = {root_pid}
    frontier = [root_pid]
    depth = 0
    while frontier and depth < max_depth:
        nxt = []
        for parent in frontier:
            for child in children.get(parent, []):
                if child in seen:
                    continue
                seen.add(child)
                tree.append(child)
                nxt.append(child)
        frontier = nxt
        depth += 1
    identities = []
    parent_by_pid = {child: parent for parent, kids in children.items() for child in kids}
    for pid in tree:
        if pid == root_pid and isinstance(root_starttime, int) and root_starttime > 0:
            starttime = root_starttime
        else:
            starttime = _proc_starttime(pid)
        if starttime is not None:
            identities.append({"pid": pid, "starttime": starttime,
                               "root": pid == root_pid,
                               "parent": None if pid == root_pid else parent_by_pid.get(pid)})
    return identities


def process_tree_pids(root_pid: int, max_depth: int = 64) -> List[int]:
    """Pid view of `process_tree_identities()` (kept for existing callers)."""
    return [i["pid"] for i in process_tree_identities(root_pid, max_depth=max_depth)]


def agent_pids_in_window(win_pid: int) -> List[int]:
    """Recognized agent processes running under a terminal window's process.

    This legacy resolver is only used for `terminal:addr:` targets and for
    read-only display; the per-card Stop encodes the agent's own identity and
    never calls it. Every candidate still has to clear
    is_valid_agent_process(), which keeps the legacy gate identical to the
    PID-addressed path.
    """
    if not isinstance(win_pid, int) or win_pid <= 1:
        return []
    pids = []
    for p in glob.glob("/proc/[0-9]*"):
        try:
            pid = int(os.path.basename(p))
        except ValueError:
            continue
        if pid == win_pid or not is_valid_agent_process(pid):
            continue
        if any(a["pid"] == win_pid for a in get_process_ancestors(pid)):
            pids.append(pid)
    return pids


def _window_process_inventory(terminal_pid: Any,
                             terminal_starttime: Any) -> Optional[List[Dict[str, Any]]]:
    """Every live non-zombie descendant of the terminal process, or None.

    This is the window's *whole* inventory, not a search for known agents: an
    unrelated shell, editor or background job counts exactly as much as
    another agent. `None` means the inventory could not be read (a failed or
    empty /proc scan, or a terminal whose identity no longer matches); an
    empty list is a real, proven-empty inventory and must stay distinct from
    "unknown".

    The terminal GUI is the root of the inventory and is not part of the
    session tree, so it is filtered out.
    """
    if not isinstance(terminal_pid, int) or terminal_pid <= 1:
        return None
    if not isinstance(terminal_starttime, int) or terminal_starttime <= 0:
        return None
    if _proc_starttime(terminal_pid) != terminal_starttime:
        return None
    try:
        entries = glob.glob("/proc/[0-9]*")
    except Exception:
        return None
    if not entries:
        # /proc is never empty on a live host: an empty scan is a failed scan,
        # never proof that the window holds nothing.
        return None
    try:
        identities = process_tree_identities(terminal_pid, terminal_starttime)
    except Exception:
        return None
    return [i for i in identities if i.get("pid") != terminal_pid]


def _foreign_process_reason(items: List[Dict[str, Any]]) -> str:
    """Name the first process outside the session tree; count the rest."""
    first = items[0]
    pid = first.get("pid")
    info = (get_process_info(pid) if isinstance(pid, int) else None) or {}
    tokens = (info.get("cmd") or "").split()
    name = os.path.basename(tokens[0]) if tokens else "unknown process"
    kind = ("another agent session" if isinstance(pid, int) and is_valid_agent_process(pid)
            else "an unrelated process")
    more = f" and {len(items) - 1} more" if len(items) > 1 else ""
    return f"{kind} is present (PID {pid}, {name}){more}"


def prove_window_owns_session(terminal_pid: Any, terminal_starttime: Any,
                              root_pid: Any, root_starttime: Any,
                              tree: List[Dict[str, Any]]) -> Tuple[bool, Optional[str]]:
    """Positive proof that the terminal window belongs exclusively to `root_pid`.

    This runs BEFORE the signal, while the session tree is still whole. The
    close gate is a positive one, never "no other recognized agent was
    found":

    * the recorded terminal process is still the same process (pid + start);
    * the session root is still the recorded process;
    * the session root is the terminal's **direct** payload, which is the
      provenance the plugin can establish from outside the terminal: the
      window was created to run this session, not an unknown shell or a
      reused window;
    * every live descendant of the terminal process is in the session's
      verified tree, with the same start time. A shell, editor, job, or
      another agent anywhere in the window is a foreign process and blocks
      the close;
    * the inventory could be read at all. A failed /proc scan is unproven,
      not empty.

    The Hyprland window identity is checked again after the signal in
    `verify_window_exclusive_for_close()`; doing it here would put a mutable
    window lookup before the pidfd signal.
    """
    if not isinstance(terminal_pid, int) or terminal_pid <= 1:
        return False, "window provenance is unknown: no terminal identity was recorded"
    if not isinstance(terminal_starttime, int) or terminal_starttime <= 0:
        return False, "window provenance is unknown: no terminal identity was recorded"
    if _proc_starttime(terminal_pid) != terminal_starttime:
        return False, "window provenance is unknown: the recorded terminal identity is stale"
    if not isinstance(root_pid, int) or root_pid <= 1 \
            or _proc_starttime(root_pid) != root_starttime:
        return False, "window provenance is unknown: the recorded session identity is stale"
    fields = _proc_stat_fields(root_pid)
    if not fields or fields[0] in (b"Z", b"X", b"x"):
        return False, "window provenance is unknown: the session is no longer running"
    try:
        parent = int(fields[1])
    except (TypeError, ValueError):
        parent = None
    if parent != terminal_pid:
        return False, ("window provenance is unknown: the session is not the window's "
                       "direct payload")
    inventory = _window_process_inventory(terminal_pid, terminal_starttime)
    if inventory is None:
        return False, ("window provenance is unknown: the window's process inventory "
                       "could not be read")
    allowed = {i.get("pid"): i.get("starttime") for i in tree if isinstance(i, dict)}
    foreign = [i for i in inventory if allowed.get(i.get("pid")) != i.get("starttime")]
    if foreign:
        return False, "window is not exclusive: " + _foreign_process_reason(foreign)
    return True, None


def verify_window_exclusive_for_close(window_address: Any, terminal_pid: Any,
                                      terminal_starttime: Any,
                                      tree: List[Dict[str, Any]]) -> Tuple[bool, Optional[str]]:
    """Re-prove exclusive ownership on the live window right before closing it.

    `tree` is the verified session tree captured before the signal, so the
    session root dying (and taking children with it) is expected: the check is
    that nothing NEW appeared. The Hyprland client must still be the recorded
    terminal (pid + start time), and that process must own exactly one window:
    when a terminal process serves several windows, this address's inventory
    cannot be attributed to it, so the window stays open.
    """
    if not isinstance(window_address, str) or not window_address \
            or not re.fullmatch(r"(?:0x)?[0-9a-fA-F]+", window_address):
        return False, "no usable window address was recorded"
    if not isinstance(terminal_pid, int) or terminal_pid <= 1:
        return False, "window provenance is unknown: no terminal identity was recorded"
    if not isinstance(terminal_starttime, int) or terminal_starttime <= 0:
        return False, "window provenance is unknown: no terminal identity was recorded"
    if _proc_starttime(terminal_pid) != terminal_starttime:
        return False, "window provenance is unknown: the recorded terminal identity is stale"
    try:
        clients = get_hypr_clients()
    except Exception:
        clients = []
    target_win = next((c for c in clients if c.get("address") == window_address), None)
    if not target_win:
        return False, "the recorded window is no longer present"
    if not _terminal_identity_matches(target_win, terminal_pid, terminal_starttime):
        return False, ("window provenance is unknown: the recorded terminal identity does "
                       "not match the window at this address")
    owned = [c for c in clients if c.get("pid") == terminal_pid]
    if len(owned) != 1:
        return False, ("window provenance is unknown: the terminal process owns "
                       f"{len(owned)} windows, so this window's inventory cannot be "
                       "attributed to the session")
    inventory = _window_process_inventory(terminal_pid, terminal_starttime)
    if inventory is None:
        return False, ("window provenance is unknown: the window's process inventory "
                       "could not be read")
    allowed = {i.get("pid"): i.get("starttime") for i in tree if isinstance(i, dict)}
    foreign = [i for i in inventory if allowed.get(i.get("pid")) != i.get("starttime")]
    if foreign:
        return False, ("window is not exclusive: another process appeared in it — "
                       + _foreign_process_reason(foreign))
    return True, None


def _stop_status(refusal: Dict[str, Any]) -> str:
    """The card-facing outcome for a refused signal: gone vs skipped."""
    return "gone" if refusal.get("code") == "session-gone" else "skipped"


def signal_agent_pids(pids: List[int]) -> Tuple[List[int], Optional[str]]:
    """SIGTERM each pid, reporting the first refusal."""
    killed = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            killed.append(pid)
        except ProcessLookupError:
            continue
        except Exception as e:
            return killed, f"Cannot signal PID {pid}: {e}"
    return killed, None


def signal_agent_identities(identities: List[Dict[str, Any]]) -> Tuple[List[int], List[int], Optional[Dict[str, Any]]]:
    """SIGTERM verified (pid, start time) pairs through pidfds.

    Every pidfd is opened and every identity re-read BEFORE the first signal:
    a process that exited and had its pid recycled between resolution and this
    point fails the start-time (and, for descendants, the captured-ppid) check
    and is skipped. The fd pins the process, so the later
    `pidfd_send_signal` cannot land on a recycled pid. pidfd support is
    REQUIRED (Linux 5.3+, Python 3.9+): without it nothing is signalled,
    exactly as `_signal_orca_group_member` does for Orca probes. The ordering
    relative to the Hyprland close is not the guard: this pidfd re-read is.

    Returns `(killed, skipped, refusal)`. A failure on the ROOT aborts the
    whole stop (refusal); a failure on a descendant only skips that member.
    """
    if not identities:
        return [], [], {"code": "session-gone",
                        "error": "Stop refused: no live process matched the session identity"}
    if _PIDFD_OPEN is None or _PIDFD_SEND is None:
        return [], [i.get("pid") for i in identities], {
            "code": "pidfd-unavailable",
            "error": ("Stop refused: pidfd support is required to signal a verified "
                      "process without a PID-reuse race"),
        }
    root = next((i for i in identities if i.get("root")), identities[0])
    opened: List[Tuple[Dict[str, Any], int]] = []
    skipped: List[int] = []
    try:
        # Open first, root first. Opening pins the exact process the numeric
        # pid names at this instant; the start time below proves it is ours.
        for ident in identities:
            try:
                pid = int(ident.get("pid"))
            except (TypeError, ValueError):
                continue
            try:
                fd = _PIDFD_OPEN(pid)
            except ProcessLookupError:
                skipped.append(pid)
                if ident is root:
                    return [], skipped, {
                        "code": "session-gone",
                        "error": f"Stop refused: session process {pid} is no longer running",
                    }
                continue
            except OSError as e:
                skipped.append(pid)
                if ident is root:
                    return [], skipped, {
                        "code": "pidfd-unavailable",
                        "error": f"Stop refused: cannot pin PID {pid}: {e}",
                    }
                continue
            opened.append((ident, fd))

        # Re-read every identity AFTER all fds exist and before any signal.
        verified: List[Tuple[Dict[str, Any], int]] = []
        for ident, fd in opened:
            pid = int(ident.get("pid"))
            starttime = ident.get("starttime")
            current = _proc_starttime(pid)
            fields = _proc_stat_fields(pid)
            reason = None
            if current is None or fields is None:
                reason = "gone"
            elif current != starttime:
                reason = "identity-mismatch"
            elif fields[0] in (b"Z", b"X", b"x"):
                reason = "gone"
            else:
                expected_parent = ident.get("parent")
                if expected_parent is not None:
                    try:
                        actual_parent = int(fields[1])
                    except (TypeError, ValueError):
                        actual_parent = None
                    if actual_parent != expected_parent:
                        reason = "parent-changed"
            if reason is not None:
                skipped.append(pid)
                if ident is root:
                    return [], skipped, {
                        "code": "session-gone" if reason == "gone" else "identity-mismatch",
                        "error": (f"Stop refused: PID {pid} failed re-verification "
                                  f"({reason}) before signalling"),
                    }
                continue
            verified.append((ident, fd))

        killed: List[int] = []
        for ident, fd in verified:
            pid = int(ident.get("pid"))
            try:
                _PIDFD_SEND(fd, signal.SIGTERM, None, 0)
                killed.append(pid)
            except (ProcessLookupError, PermissionError, OSError):
                skipped.append(pid)
        return killed, skipped, None
    finally:
        for _ident, fd in opened:
            try:
                os.close(fd)
            except OSError:
                pass


def kill_target(target_id: str) -> Dict[str, Any]:
    """Gracefully terminate an agent process or close a Herdr pane."""
    if not target_id:
        return {"ok": False, "error": "No target_id provided"}
    if target_id.startswith("hermes-peer:"):
        # Never signal anything for a remote peer's session: the id is a peer-
        # qualified string, and a crafted one must not reach os.kill via a
        # pid-bearing branch. Read-only by contract.
        return {"ok": False, "error": "Remote Hermes peer sessions are read-only"}
    if target_id.startswith("herdr-remote:"):
        return {"ok": False, "error": "Remote Herdr targets are read-only"}
    if target_id.startswith("t3:"):
        return {"ok": False, "error": "T3 Code threads are managed inside T3 Code"}
    if target_id.startswith("orca:"):
        # Never forward an Orca target to a Herdr socket: the id belongs to a
        # session the collector only reads from Orca's DB, and there is no
        # resolved process/window identity to signal. Report the refusal as a
        # skipped stop so the panel cannot show a silent success.
        return {
            "ok": False,
            "target_id": target_id,
            "code": "orca-read-only",
            "error": "Orca sessions are managed inside Orca and cannot be stopped from the panel",
            "signalled": False,
            "status": "skipped",
            "signal_skipped": "Orca sessions have no verifiable process identity here",
            "window_closed": False,
            "window_close_skipped": "signalling was skipped; not closing any window",
            "killed_pids": [],
            "skipped_pids": [],
        }

    env = get_hypr_env()

    # 0. Per-card Stop: the identity scan_standalone_agents() recorded for THIS
    # agent session. Resolve and re-verify the exact process before signalling;
    # never widen to the terminal GUI's descendants (they may be shared by
    # other windows and other agent sessions).
    if target_id.startswith(TERMINAL_SESSION_PREFIX):
        identity = parse_terminal_session_id(target_id)
        if not identity:
            return {"ok": False, "code": "invalid-identity",
                    "error": "Stop refused: malformed session identity",
                    "signalled": False, "status": "skipped",
                    "signal_skipped": "malformed session identity",
                    "window_closed": False,
                    "window_close_skipped": "signalling was skipped; not closing the window"}
        pids, refusal = resolve_session_identity(identity)
        if refusal:
            return {"ok": False, "target_id": target_id, **refusal,
                    "signalled": False, "status": _stop_status(refusal),
                    "signal_skipped": refusal.get("error"),
                    "window_closed": False,
                    "window_close_skipped": "signalling was skipped; not closing the window",
                    "killed_pids": [], "skipped_pids": [identity.get("pid")],
                    "root_pid": identity.get("pid")}
        root_pid = pids[0]
        # Signal the verified tree. The protection is the pidfd re-read in
        # signal_agent_identities(): each fd pins the process and its start
        # time (and captured parent) is re-checked before the send.
        tree = process_tree_identities(root_pid, identity.get("starttime"))
        # Prove exclusive ownership while the tree is still whole. The signal
        # below legitimately removes parts of it, so this positive inventory
        # check cannot be done afterwards; the post-signal check only looks
        # for processes that are not in this captured tree.
        owns_window, window_ownership = prove_window_owns_session(
            identity.get("terminal_pid"), identity.get("terminal_starttime"),
            root_pid, identity.get("starttime"), tree)
        killed, skipped, refusal = signal_agent_identities(tree)
        if refusal:
            # A refusal is not a partial success: nothing may be closed, or
            # the Hyprland close becomes the kill the signal gate just refused.
            return {"ok": False, "target_id": target_id, **refusal,
                    "signalled": False, "status": _stop_status(refusal),
                    "signal_skipped": refusal.get("error"),
                    "window_closed": False,
                    "window_close_skipped": "signalling was skipped; not closing the window",
                    "killed_pids": killed, "skipped_pids": skipped,
                    "root_pid": root_pid}
        if root_pid not in killed:
            # The root was verified but its pidfd send failed (for example it
            # exited in between). Children may have been signalled; the agent
            # itself was not, so report a skip and leave the window alone.
            skipped_reason = (f"Stop skipped: PID {root_pid} was verified but the signal "
                              "did not reach it")
            return {"ok": False, "target_id": target_id,
                    "code": "signal-skipped", "error": skipped_reason,
                    "signalled": False, "status": "skipped",
                    "signal_skipped": skipped_reason,
                    "window_closed": False,
                    "window_close_skipped": "signalling was skipped; not closing the window",
                    "killed_pids": killed, "skipped_pids": skipped,
                    "root_pid": root_pid}
        # Close only after the signal, and only on POSITIVE exclusivity: the
        # window must be the recorded terminal's one window, the session must
        # have been its direct payload, and its whole process inventory must
        # have been exactly this session's tree (proved above). After the
        # signal only NEW processes can make the window non-exclusive; the
        # session's own processes are allowed to disappear.
        window_closed = False
        window_close_skipped = None
        addr = identity.get("window_address") or ""
        if not owns_window:
            window_close_skipped = window_ownership
        else:
            exclusive, close_reason = verify_window_exclusive_for_close(
                addr, identity.get("terminal_pid"),
                identity.get("terminal_starttime"), tree)
            if not exclusive:
                window_close_skipped = close_reason
            elif not close_hypr_window(addr, env):
                window_close_skipped = "the window close request was not delivered"
            else:
                window_closed = True
        result = {"ok": True, "pane_id": target_id, "root_pid": root_pid,
                  "killed_pids": killed, "killed_pid": root_pid,
                  "skipped_pids": skipped, "signalled": True, "status": "signalled",
                  "window_closed": window_closed}
        if window_close_skipped:
            result["window_close_skipped"] = window_close_skipped
        return result

    # 1. Legacy standalone terminal window, addressed by Hyprland address only.
    # Kept for focus compatibility and for older cards, but a kill here is
    # accepted ONLY when the window resolves to exactly one recognized agent.
    # Two candidates is an ambiguity: refuse, never "kill everything".
    if target_id.startswith("terminal:addr:"):
        addr = target_id[len("terminal:addr:"):]
        if not re.fullmatch(r"(?:0x)?[0-9a-fA-F]+", addr):
            return {"ok": False, "error": "Invalid window address format"}
        target_win = next((c for c in get_hypr_clients() if c.get("address") == addr), None)
        if not target_win:
            return {"ok": False, "error": "Standalone terminal window not found"}
        pids = agent_pids_in_window(target_win.get("pid"))
        if not pids:
            return {"ok": False, "code": "session-gone",
                    "error": "No recognized agent process in that terminal window",
                    "signalled": False, "status": "gone", "window_closed": False,
                    "window_close_skipped": "signalling was skipped; not closing the window"}
        if len(pids) > 1:
            return {"ok": False, "code": "ambiguous-target",
                    "error": (f"Stop refused: {len(pids)} agent processes share this terminal "
                              "window; the card has no process identity to disambiguate them"),
                    "candidate_pids": pids, "signalled": False, "status": "skipped",
                    "window_closed": False,
                    "window_close_skipped": "signalling was skipped; not closing the window"}
        # Legacy address-only path: no pidfd identity is available here, so
        # signal FIRST and close only when this one agent accepted it. Closing
        # before the signal turned a failed os.kill into a window kill. This
        # form records no terminal or session identity at all, so it can never
        # prove the window was created for this session: it signals and leaves
        # the window open. Only the identity-bearing per-card path can close.
        killed, err = signal_agent_pids(pids)
        if err or pids[0] not in killed:
            return {"ok": False, "error": err or f"PID {pids[0]} did not accept the signal",
                    "killed_pids": killed, "signalled": False,
                    "status": "skipped" if err else "gone",
                    "signal_skipped": err or "the agent process was already gone",
                    "window_closed": False,
                    "window_close_skipped": "signalling was skipped; not closing the window"}
        return {"ok": True, "pane_id": target_id, "killed_pids": killed,
                "signalled": True, "status": "signalled", "window_closed": False,
                "window_close_skipped": ("no recorded terminal identity; the plugin cannot "
                                         "prove it created this window")}

    # 2. Standalone terminal addressed by agent PID (legacy single-pid form;
    # `terminal:pid:<pid>:<starttime>[:<addr>]` is the identity-bearing form).
    if target_id.startswith("terminal:pid:"):
        pid_str = target_id.replace("terminal:pid:", "")
        pid_parts = pid_str.split(":", 2)
        try:
            pid = int(pid_parts[0])
            if len(pid_parts) >= 2 and pid_parts[1] != "":
                identity = {"pid": pid, "starttime": int(pid_parts[1]),
                            "window_address": pid_parts[2] if len(pid_parts) > 2 else ""}
                resolved, refusal = resolve_session_identity(identity)
                if refusal:
                    return {"ok": False, "target_id": target_id, **refusal,
                            "signalled": False, "status": _stop_status(refusal),
                            "signal_skipped": refusal.get("error"),
                            "window_closed": False,
                            "window_close_skipped": ("signalling was skipped; "
                                                     "not closing the window")}
                pid = resolved[0]
            if not is_valid_agent_process(pid):
                return {"ok": False, "error": f"PID {pid} is not a recognized agent process",
                        "signalled": False, "status": "skipped",
                        "window_closed": False,
                        "window_close_skipped": "signalling was skipped; not closing the window"}
            killed, err = signal_agent_pids([pid])
            if err:
                return {"ok": False, "error": err, "killed_pids": killed,
                        "signalled": False, "status": "skipped",
                        "window_closed": False,
                        "window_close_skipped": "signalling was skipped; not closing the window"}
            # This legacy form carries no terminal identity, so a window
            # close cannot be proven to hit only this session. Signal the
            # agent, leave the window open: the card uses the session form,
            # which records (and re-verifies) the terminal.
            return {"ok": True, "killed_pid": pid, "killed_pids": killed,
                    "signalled": True, "status": "signalled",
                    "window_closed": False,
                    "window_close_skipped": "no recorded terminal identity; leaving the window open"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # 3. Hermes Desktop window
    if target_id.startswith("desktop:hermes:"):
        pid_str = target_id.replace("desktop:hermes:", "")
        try:
            pid = int(pid_str)
            if not is_valid_agent_process(pid):
                return {"ok": False, "error": f"PID {pid} is not a recognized Hermes process"}
            try:
                subprocess.run(
                    ["hyprctl", "dispatch", 'hl.dsp.window.close({ window = "class:Hermes" })'],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=0.5,
                )
            except Exception:
                pass
            killed, err = signal_agent_pids([pid])
            if err:
                return {"ok": False, "error": err}
            return {"ok": True, "killed_pid": pid, "killed_pids": killed}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # 4. herdr-core (0.1.x) terminal, addressed as herdr-core:<core>:<address>
    if target_id.startswith("herdr-core:"):
        core_key, address = split_herdr_core_target(target_id)
        if not address or not re.fullmatch(r"[A-Za-z0-9_.-]+", address):
            return {"ok": False, "error": "Invalid herdr-core terminal address"}
        if not core_key:
            return {"ok": False,
                    "error": "Several herdr-cores are live: the target must name its core"}
        return kill_herdr_core_terminal(address, core_key)

    # 5. Herdr pane (session-qualified targets look like herdr:<session>|<pane_id>)
    if target_id.startswith("herdr:"):
        parts = target_id.split("|", 1)
        sess_name = parts[0][len("herdr:"):]
        pane_target = parts[1] if len(parts) > 1 else target_id
        res = query_herdr_socket("pane.close", {"pane_id": pane_target}, sock_path=herdr_socket_for_session(sess_name))
        err = herdr_error_message(res)
        if err:
            return {"ok": False, "error": err, "pane_id": pane_target, "herdr_session": sess_name, "socket_res": res}
        return {"ok": True, "pane_id": pane_target, "herdr_session": sess_name, "socket_res": res}

    res = query_herdr_socket("pane.close", {"pane_id": target_id})
    err = herdr_error_message(res)
    if err:
        return {"ok": False, "error": err, "pane_id": target_id, "socket_res": res}
    return {"ok": True, "pane_id": target_id, "socket_res": res}


def launch_agent(agent_name: Optional[str] = None) -> Dict[str, Any]:
    """Launch agent in Omarchy or open agent selector."""
    if agent_name is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", agent_name):
        # A name beginning with '-' would be read by omarchy-agent as an option.
        return {"ok": False, "error": f"Invalid agent name: {agent_name!r}"}
    cmd = ["omarchy-agent", "--pick"] if not agent_name else ["omarchy-agent", "--", agent_name]
    try:
        subprocess.Popen(cmd)
        return {"ok": True, "command": cmd}
    except Exception as e:
        return {"ok": False, "error": str(e)}


STATUS_MAX_AGENTS = 256      # agent cards kept in one status payload
STATUS_MAX_WORKSPACES = 128  # workspace labels kept in one status payload
STATUS_MAX_BYTES = 262144    # hard ceiling on the serialized status payload


_STATUS_TEXT_MAX = 400       # per-string clip applied to agent-supplied fields
_STATUS_NUMBER_BOUND = 10 ** 12


def _clip_text(value: Any, limit: int = _STATUS_TEXT_MAX) -> str:
    """Coerce a display string to a whitespace-flattened, clipped form."""
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    return " ".join(text.split())[:limit]


def _bounded_number(value: Any) -> Any:
    """Bound numeric payload fields so a pathological int cannot break json.dumps.

    Python refuses to serialize ints past ~4300 digits; this is not reachable from
    session files today (every file-sourced value is str()-coerced or a bounded
    count) but the serializer is the last line of defence, so it is clamped here.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    try:
        if isinstance(value, float):
            return value if value == value and abs(value) != float("inf") else 0.0
        return max(-_STATUS_NUMBER_BOUND, min(_STATUS_NUMBER_BOUND, int(value)))
    except Exception:
        return 0


def _dumps(payload: Dict[str, Any]) -> str:
    """json.dumps that never raises: unencodable values fall back to their str()."""
    try:
        return json.dumps(payload, indent=2)
    except Exception:
        try:
            return json.dumps(payload, indent=2, default=str)
        except Exception:
            return ""


def dump_status_json(data: Dict[str, Any]) -> str:
    """Serialize the status payload inside a hard, structural size bound.

    The panel reads this through a StdioCollector with no cap of its own and then
    slices whatever arrives to 262144 characters before JSON.parse, so the reply
    has to be valid JSON *within* that bound — truncating mid-JSON would just
    freeze the widget on stale data. Every agent-supplied string is clipped first
    (a single hostile session file must not be able to inflate the reply), then the
    agent list is capped, and only if the result still exceeds the ceiling is the
    payload reduced to numeric counts.
    """
    payload = dict(data)
    agents = payload.get("agents")
    if isinstance(agents, list):
        clipped: List[Any] = []
        for agent in agents[:STATUS_MAX_AGENTS]:
            if isinstance(agent, dict):
                clipped.append({k: (_clip_text(v) if isinstance(v, str) else _bounded_number(v)) for k, v in agent.items()})
        payload["agents"] = clipped
    summary = payload.get("summary")
    if isinstance(summary, dict):
        payload["summary"] = {
            k: (_clip_text(v, 300) if isinstance(v, str) else _bounded_number(v))
            for k, v in summary.items()
        }
    workspaces = payload.get("workspaces")
    if isinstance(workspaces, list):
        payload["workspaces"] = [_clip_text(w, 200) for w in workspaces[:STATUS_MAX_WORKSPACES]]
    text = _dumps(payload)
    if text and len(text) <= STATUS_MAX_BYTES:
        return text

    # Still oversized (or unserializable): keep the counts, drop every free-text
    # field, and bound the numbers so this reply cannot grow with any input.
    counts: Dict[str, Any] = {}
    for key, value in (summary if isinstance(summary, dict) else {}).items():
        if isinstance(value, (bool, int, float)):
            counts[key] = _bounded_number(value)
        elif key == "active_agents" and isinstance(value, list):
            counts[key] = [_clip_text(item, 40) for item in value[:32]]
    trimmed = {
        "ok": bool(payload.get("ok", True)),
        "connected": bool(payload.get("connected", False)),
        "herdr_sessions": [],
        "herdr_remote_machines": [],
        "hermes_gateways": [],
        "hermes_peers": [
            {
                "name": _clip_text(row.get("name"), 64),
                "url": _clip_text(row.get("url"), 300),
                "reachable": bool(row.get("reachable")),
                # Carried explicitly: the footer tells a skipped peer from a failed
                # one by this field, so dropping it here (the fallback rebuilds
                # each row field by field) would make healthy peers look broken.
                "state": _clip_text(row.get("state") or "", 16),
                "sessions": _bounded_number(row.get("sessions") or 0),
                "error": _clip_text(row.get("error"), 120),
            }
            for row in (payload.get("hermes_peers") or [])[:PEER_MAX_PEERS_PARSED]
            if isinstance(row, dict)
        ],
        "orca_connected": bool(payload.get("orca_connected", False)),
        "orca_skipped_records": _bounded_number(payload.get("orca_skipped_records") or 0),
        "orca_skipped_capped": bool(payload.get("orca_skipped_capped", False)),
        "orca_read_degraded": _clip_text(payload.get("orca_read_degraded"), 120),
        "orca_cli_refusal": _clip_text(payload.get("orca_cli_refusal"), 160),
        "summary": counts,
        "agents": [],
        "workspaces": [],
        "truncated": True,
    }
    text = _dumps(trimmed)
    if not text or len(text) > STATUS_MAX_BYTES:
        text = _dumps({
            "ok": True,
            "connected": False,
            "summary": {"total": _bounded_number(counts.get("total") or 0)},
            "agents": [],
            "workspaces": [],
            "truncated": True,
        })
    return text


def _flush_and_exit(code: int = 0) -> None:
    """Flush stdout/stderr and leave immediately, skipping interpreter teardown.

    A peer probe can leave a ThreadPoolExecutor worker parked in a blocking
    resolver or socket read, and those workers are NON-daemon: the interpreter
    joins them at exit, so the process (and its stdout pipe, which Quickshell
    reads with waitForEnd:true) stays open long after the payload was written.
    The widget's 18 s stall timer then killed the tick and DISCARDED the reply,
    so a slow remote peer cost the local agents' cards as well (measured: 25 s of
    process wall time after all work had finished). Every guard has already run
    and the payload is on stdout by here, so teardown buys nothing.
    """
    try:
        sys.stdout.flush()
    except Exception:
        pass
    try:
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in ("fetch", "status", "--json", "-j"):
        try:
            data = fetch_all_agents()
        except Exception as e:  # noqa: BLE001 — the panel needs a valid object
            # A traceback leaves the panel parsing nothing, so it keeps showing
            # the previous snapshot (statuses and kill targets included) with no
            # sign that the tick failed.
            print(json.dumps({"ok": False, "error": f"status collection failed: {e}"}))
            _flush_and_exit(1)
            return
        print(dump_status_json(data))
        _flush_and_exit(0)
        return

    cmd = sys.argv[1]
    if cmd in ("focus", "--focus", "-f"):
        if len(sys.argv) < 3:
            print(json.dumps({"ok": False, "error": "Missing pane_id/target_id"}))
            sys.exit(1)
        target_id = sys.argv[2]
        result = focus_pane(target_id)
        print(json.dumps(result))
        return

    if cmd in ("kill", "--kill", "stop", "--stop", "-k"):
        if len(sys.argv) < 3:
            print(json.dumps({"ok": False, "error": "Missing pane_id/target_id"}))
            sys.exit(1)
        target_id = sys.argv[2]
        result = kill_target(target_id)
        print(json.dumps(result))
        return

    if cmd in ("launch", "--launch", "-l"):
        agent_name = sys.argv[2] if len(sys.argv) > 2 else None
        result = launch_agent(agent_name)
        print(json.dumps(result))
        return

    print(json.dumps({"ok": False, "error": f"Unknown command {cmd}"}))
    sys.exit(1)


if __name__ == "__main__":
    main()
