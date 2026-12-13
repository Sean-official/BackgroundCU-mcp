"""Offline operator review of one closed native session action."""

import argparse
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import sys

from .session import OPERATOR_REVIEW_SCHEMA, ToolFailure, exclusive_runtime


def review_action(directory: Path, action_id: str, *, operator_note: str | None = None) -> bool:
    """Record a human decision. Trusted hosts may supply a note already provided by the operator."""
    directory = directory.resolve(strict=True)
    ledger = (directory / "runtime.sqlite3").as_uri() + "?mode=rw"
    with exclusive_runtime(directory), closing(sqlite3.connect(ledger, uri=True)) as db:
        db.row_factory = sqlite3.Row
        mode = db.execute("SELECT value FROM settings WHERE key='execution_kind'").fetchone()
        if mode is None or mode["value"] != "background_win32":
            raise ToolFailure("NATIVE_LEDGER_REQUIRED")
        action = db.execute("""
            SELECT a.id, a.session, a.state, a.record, s.app, s.state AS session_state,
                   c.record AS cleanup
            FROM actions a JOIN sessions s ON s.id = a.session
            LEFT JOIN cleanup c ON c.session = s.id
            WHERE a.id = ?
        """, (action_id,)).fetchone()
        if action is None or action["state"] != "UNKNOWN":
            raise ToolFailure("UNKNOWN_ACTION_REQUIRED")
        cleanup = json.loads(action["cleanup"]) if action["cleanup"] else {}
        release_keys = ("confirmed", "application_released", "worker_released", "desktop_released")
        if action["session_state"] != "CLOSED" or not all(cleanup.get(key) is True for key in release_keys):
            raise ToolFailure("CLEANUP_REQUIRED")
        db.execute(OPERATOR_REVIEW_SCHEMA)
        if db.execute("SELECT 1 FROM operator_reviews WHERE action_id=?", (action_id,)).fetchone():
            print(f"Review already recorded for {action_id}.")
            return True
        if operator_note is None:
            record = json.loads(action["record"])
            print(f"Closed session {action['session']} ({action['app']})")
            print(f"Action {action_id} ({record['kind']}, {record['error_code']})")
            print("Application, worker and private Desktop release are confirmed.")
            print(f"Saved before-frame {directory / 'frames' / (record['before_frame_id'] + '.png')}")
            operator_note = input("Enter your verification to allow a new session (blank cancels): ")
        note = operator_note.strip()
        if not note:
            return False
        if not note.isprintable() or len(note) > 500:
            raise ToolFailure("INVALID_REVIEW_NOTE")
        with db:
            db.execute("INSERT INTO operator_reviews VALUES (?, ?, ?)",
                       (action_id, datetime.now(UTC).isoformat(), note))
        print(f"Review recorded for {action_id}. The original action remains UNKNOWN.")
        return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--action-id", required=True)
    options = parser.parse_args(argv)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Run the review directly in an interactive local terminal.", file=sys.stderr)
        return 2
    try:
        return 0 if review_action(options.state_dir, options.action_id) else 1
    except (EOFError, KeyboardInterrupt):
        return 1
    except ToolFailure as error:
        print(error.code, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError):
        print("The local review ledger could not be read or updated.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
