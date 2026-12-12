"""Hermes Kanban for the Whiteboard page: list the boards, make cards from notes, read a board.

A card made here is parked: it lands in Blocked with no assignee, which Hermes leaves alone until a
person unblocks it on the Kanban board. Triage is not a parking place. Hermes reads Triage on its own,
splits a card into tasks and starts them (``kanban.auto_decompose``, on by default), so a card goes
there only when the person ticks "Let Hermes start on them".

Live activity and linked notes use read-only snapshots of registered Kanban boards.
This module runs only ``hermes kanban``: ``boards list``, ``create`` and (for legacy boards)
``list``, each with ``--json``. It never runs a shell, and no text from a note is used as a flag:
the title follows ``--`` and the body goes in on standard input.

Every function returns ``{"ok": True, ...}`` or ``{"ok": False, "error": "..."}`` and never raises.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

MAX_CARDS = 24
MAX_TITLE = 120
MAX_BODY = 4000
MAX_READ = 200
TIMEOUT = 20
#: The columns a board from Kanban is laid out in, in the order Kanban shows them.
STATUSES = ("triage", "todo", "ready", "running", "blocked", "review", "done")
UNAVAILABLE = "Hermes Kanban is not available in this Hermes."


def _hermes(args: list[str], stdin: str | None = None) -> tuple[int, str, str]:
    """Run ``hermes kanban <args>`` and give back its exit code, output and error text."""
    command = shutil.which("hermes")
    if not command:
        raise FileNotFoundError("hermes")
    done = subprocess.run([command, "kanban", *args], input=stdin, capture_output=True, text=True, timeout=TIMEOUT, check=False)  # noqa: S603
    return done.returncode, done.stdout, done.stderr


def _json(run, args: list[str], stdin: str | None = None):
    """The JSON a ``hermes kanban`` call printed. Raises ``RuntimeError`` with Kanban's own words."""
    code, out, err = run(args, stdin)
    if code != 0:
        raise RuntimeError(" ".join(str(err or out or "").split())[:200] or f"hermes kanban exited with {code}")
    return json.loads(out)


def _clean(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit].strip() if limit <= MAX_TITLE else str(value or "").strip()[:limit]


# Cache only CLI-discovered paths, not task data. Isolate profiles and pinned workers.
_registry = None


def _scope():
    return tuple(os.environ.get(key) for key in (
        "HOME", "HERMES_HOME", "HERMES_PROFILE", "HERMES_KANBAN_DB", "HERMES_KANBAN_ROOT",
    ))


def _boards(run, *, cached=False) -> list[dict]:
    """Resolve active boards through Hermes. Never accept a database path from the page."""
    global _registry
    scope = _scope()
    previous = _registry if cached and run is _hermes else None
    if previous and previous[0] == scope and time.monotonic() - previous[1] < 30:
        return previous[2]
    listed = _json(run, ["boards", "list", "--json"])
    found = []
    for board in listed if isinstance(listed, list) else []:
        if isinstance(board, dict) and board.get("slug") and not board.get("archived"):
            found.append({
                "current": bool(board.get("is_current")), "slug": str(board["slug"]),
                "name": str(board.get("name") or board["slug"]), "path": board.get("db_path"),
            })
    if run is _hermes:
        _registry = (scope, time.monotonic(), found)
    return found


def _snapshot(path, sql, limit):
    path = Path(path)
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("Kanban board database unavailable.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute(sql, (limit,)).fetchall()


def boards(run=None) -> dict:
    """The Kanban boards a card can go to, and which one is open in Kanban now."""
    try:
        found = _boards(run or _hermes)
    except (FileNotFoundError, OSError):
        return {"ok": False, "error": UNAVAILABLE}
    except Exception as exc:
        return {"ok": False, "error": f"Kanban could not list its boards: {exc}"}
    return {"ok": True, "boards": [{"name": board["name"], "slug": board["slug"]} for board in found], "current": next((board["slug"] for board in found if board["current"]), "")}


def create_cards(board, cards, run=None, start=False) -> dict:
    """Create one card per entry, parked in Blocked, or in Triage when ``start`` is true. ``cards`` are
    ``{"key", "title", "body"}``; ``key`` makes a second click return the card already made instead of
    a duplicate."""
    run = run or _hermes
    if not isinstance(cards, list) or not cards:
        return {"ok": False, "error": "There is nothing to send to Kanban."}
    if len(cards) > MAX_CARDS:
        return {"ok": False, "error": f"Send at most {MAX_CARDS} notes to Kanban at a time."}
    try:
        slug = next((entry["slug"] for entry in _boards(run) if entry["slug"] == str(board or "").strip()), None)
        if slug is None:
            return {"ok": False, "error": "That Kanban board does not exist any more."}
        made = []
        for card in cards:
            if not isinstance(card, dict):
                continue
            title = _clean(card.get("title"), MAX_TITLE)
            if not title:
                continue
            key = _clean(card.get("key"), 100)
            args = ["--board", slug, "create", *(["--triage"] if start is True else ["--initial-status", "blocked"]),
                    "--created-by", "whiteboard", "--body-file", "-", "--json"]
            if key:
                args += ["--idempotency-key", f"whiteboard:{key}"]
            task = _json(run, [*args, "--", title], _clean(card.get("body"), MAX_BODY))
            task_id = str(task.get("id") or "") if isinstance(task, dict) else ""
            if not task_id:
                raise RuntimeError("Kanban did not say which card it made")
            made.append({"id": task_id, "key": key, "title": title})
        if not made:
            return {"ok": False, "error": "Those notes have no text to make a card from."}
        return {"ok": True, "board": slug, "cards": made, "started": start is True}
    except (FileNotFoundError, OSError):
        return {"ok": False, "error": UNAVAILABLE}
    except Exception as exc:
        return {"ok": False, "error": f"Kanban could not create the cards: {exc}"}


def read_board(board, run=None) -> dict:
    """The cards of one Kanban board, grouped by status, for laying out as a whiteboard."""
    run = run or _hermes
    try:
        entry = next((entry for entry in _boards(run) if entry["slug"] == str(board or "").strip()), None)
        if entry is None:
            return {"ok": False, "error": "That Kanban board does not exist any more."}
        if entry["path"]:
            # Even the slower linked-note refresh must not recompute ready work.
            rows = _snapshot(entry["path"], "SELECT id, title, status FROM tasks WHERE status != 'archived' "
                             "ORDER BY priority DESC, created_at ASC LIMIT ?", MAX_READ)
            tasks = [dict(row) for row in rows]
        else:
            # Older Hermes versions did not publish db_path in the board registry.
            tasks = _json(run, ["--board", entry["slug"], "list", "--json"])
        columns = {status: [] for status in STATUSES}
        for task in (tasks if isinstance(tasks, list) else [])[:MAX_READ]:
            if not isinstance(task, dict):
                continue
            status = str(task.get("status") or "")
            title = _clean(task.get("title"), MAX_TITLE)
            if status in columns and title:
                columns[status].append({"id": str(task.get("id") or ""), "title": title})
        return {"ok": True, "board": entry["slug"], "name": entry["name"], "columns": [{"status": status, "cards": found} for status, found in columns.items() if found]}
    except (FileNotFoundError, OSError):
        return {"ok": False, "error": UNAVAILABLE}
    except Exception as exc:
        return {"ok": False, "error": f"Kanban could not read that board: {exc}"}


# Unlike `kanban list`, a live read must not promote ready work. Resolve only
# known boards via Hermes, then read one consistent snapshot without a writer.
ACTIVITY_LIMIT = 5000  # maximum table accepted by both Folio receivers
_ACTIVITY_SQL = """
SELECT t.id, substr(t.title,1,240) AS title, t.status,
       coalesce(nullif(r.profile,''), t.assignee, '') AS agent,
       coalesce(r.started_at,t.started_at) AS started, t.completed_at AS finished,
       coalesce(r.step_key,t.current_step_key,'') AS step,
       coalesce(r.last_heartbeat_at,t.last_heartbeat_at) AS beat,
       t.claim_expires AS expires,
       CASE WHEN t.status = 'running' THEN (
           SELECT e.payload FROM task_events e
           WHERE e.task_id = t.id AND e.run_id = t.current_run_id
             AND e.kind = 'heartbeat' AND length(e.payload) < 4096
             AND CASE WHEN json_valid(e.payload) THEN json_type(e.payload,'$.note') = 'text'
                 AND trim(json_extract(e.payload,'$.note')) != '' ELSE 0 END
           ORDER BY e.id DESC LIMIT 1
       ) END AS checkpoint
FROM tasks t LEFT JOIN task_runs r ON r.id = t.current_run_id AND r.task_id = t.id
WHERE t.status <> 'archived'
ORDER BY CASE t.status WHEN 'running' THEN 0 WHEN 'blocked' THEN 1
         WHEN 'review' THEN 2 WHEN 'done' THEN 4 ELSE 3 END, t.created_at DESC, t.id
LIMIT ?
"""


def _activity_card(row, now):
    running = row['status'] == 'running'
    note = json.loads(row['checkpoint'])['note'] if row['checkpoint'] else ''
    started = row['started']
    finish = now if running else row['finished']
    return {
        'id': row['id'], 'title': _clean(row['title'], 240), 'status': row['status'],
        'agent': _clean(row['agent'], 100), 'step': _clean(row['step'], 80),
        'note': _clean(note, 180) if isinstance(note, str) else '',
        'elapsed': max(0, finish - started) if started and finish else None,
        'heartbeat': max(0, now - row['beat']) if running and row['beat'] else None,
        'expired': bool(running and row['expires'] and row['expires'] <= now),
    }


def activity(board, run=None) -> dict:
    """No chat transcripts, task bodies, results, raw events or claim tokens."""
    try:
        entries = _boards(run or _hermes, cached=True)
        entry = next((b for b in entries if b["slug"] == board), None)
        if not entry:
            return {"ok": False, "error": "Unknown or archived Kanban board."}
        if not entry["path"]:
            return {"ok": False, "error": "This version of Hermes does not expose Kanban board paths."}
        rows = _snapshot(entry["path"], _ACTIVITY_SQL, ACTIVITY_LIMIT + 1)
        now = int(time.time())
        return {'ok': True, 'board': board, 'at': now, 'partial': len(rows) > ACTIVITY_LIMIT,
                'cards': [_activity_card(r, now) for r in rows[:ACTIVITY_LIMIT]]}
    except (RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return {'ok': False, 'error': 'Cannot read Kanban activity. Check the board and Hermes version.'}
