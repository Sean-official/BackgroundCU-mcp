"""Persistent single-session contract shared by simulation and native input."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from .authorization import DIRECT_APP_PREFIX, chat_request, target_identity
from .simulated import APPLICATION_ID, HEIGHT, WIDTH, SimulatedForm


SIMULATED_CATALOG = {APPLICATION_ID: {"name": "Simulated form (no native application)"}}
OPERATOR_REVIEW_SCHEMA = """
    CREATE TABLE IF NOT EXISTS operator_reviews (
        action_id TEXT PRIMARY KEY NOT NULL REFERENCES actions(id),
        reviewed_at TEXT NOT NULL,
        note TEXT NOT NULL
    )
"""
PENDING_ACTION = """
    state='IN_FLIGHT' OR (
        state='UNKNOWN' AND NOT EXISTS (
            SELECT 1 FROM operator_reviews WHERE action_id=actions.id
        )
    )
"""


def token(prefix: str) -> str:
    return prefix + uuid.uuid4().hex


def canonical(value: dict) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class ToolFailure(Exception):
    def __init__(self, code: str, next_step: str = "stop", details=None):
        self.code, self.next_step = code, next_step
        self.details = details
        super().__init__(code)


class NotDispatched(ToolFailure):
    """Only a trusted worker can confirm rejection before any input effect."""


class UnavailableBeforeLaunch(ToolFailure):
    def __init__(self, code, cleanup, next_step="foreground_fallback"):
        super().__init__(code, next_step)
        self.cleanup = cleanup


class LockedConnection:
    def __init__(self, path):
        self.connection = sqlite3.connect(path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.RLock()

    def execute(self, *args):
        with self.lock:
            cursor = self.connection.execute(*args)
            # Materialize reads under the same lock as execution. No SQLite
            # cursor may be stepped concurrently with another thread's commit.
            return BufferedRows(cursor.fetchall()) if cursor.description else cursor

    def executescript(self, script):
        with self.lock:
            return self.connection.executescript(script)

    def __enter__(self):
        self.lock.acquire()
        return self

    def __exit__(self, *args):
        try:
            return self.connection.__exit__(*args)
        finally:
            self.lock.release()

    def close(self):
        with self.lock:
            self.connection.close()


class BufferedRows:
    def __init__(self, rows):
        self.rows = rows
        self.index = 0

    def fetchone(self):
        if self.index >= len(self.rows):
            return None
        row = self.rows[self.index]
        self.index += 1
        return row

    def fetchall(self):
        rows = self.rows[self.index:]
        self.index = len(self.rows)
        return rows

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row


@dataclass
class Reply:
    metadata: dict
    png: bytes | None = None


def empty_metadata(execution_kind: str) -> dict:
    return {"execution_kind": execution_kind, "session_id": None, "session_state": None,
            "windows": [], "observation": None, "last_action": None, "error": None}


def failure_reply(metadata: dict, code: str, next_step: str) -> Reply:
    metadata["error"] = {"code": code, "message": code.replace("_", " ").lower(), "next_step": next_step}
    metadata["dispatch_state"] = "NOT_SENT"
    if code in {"ACTION_UNKNOWN", "POST_CAPTURE_FAILED"} and metadata["last_action"]:
        metadata["dispatch_state"] = metadata["last_action"]["dispatch_state"]
    return Reply(metadata)


@contextmanager
def exclusive_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ToolFailure("RUNTIME_BUSY") from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


@contextmanager
def exclusive_runtime(directory: Path):
    with exclusive_file(directory / "server.lock"):
        yield


class SessionRuntime:
    """One live surface; durable records never recreate an interrupted GUI."""

    execution_kind = "simulated"
    profile_mode = None

    def __init__(self, directory: Path, *, codex_host: str | None = None):
        self.codex_host = codex_host
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "frames").mkdir(exist_ok=True)
        self.db = LockedConnection(self.directory / "runtime.sqlite3")
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, app TEXT NOT NULL, window TEXT NOT NULL,
                state TEXT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS actions (
                id TEXT PRIMARY KEY, session TEXT NOT NULL, frame TEXT NOT NULL UNIQUE,
                request TEXT NOT NULL, state TEXT NOT NULL, record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS frames (
                id TEXT PRIMARY KEY, session TEXT NOT NULL, path TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cleanup (
                session TEXT PRIMARY KEY, record TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_sessions (
                session TEXT PRIMARY KEY REFERENCES sessions(id), thread_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_program_grants (
                thread_id TEXT NOT NULL, application_id TEXT NOT NULL, target TEXT NOT NULL,
                PRIMARY KEY (thread_id, application_id)
            );
        """)
        self.db.execute(OPERATOR_REVIEW_SCHEMA)
        previous = self.db.execute("SELECT value FROM settings WHERE key='execution_kind'").fetchone()
        legacy = previous is None and self.db.execute("SELECT 1 FROM sessions LIMIT 1").fetchone() is not None
        if (previous is not None and previous["value"] != self.execution_kind) or (legacy and self.execution_kind != "simulated"):
            self.db.close()
            raise ToolFailure("MODE_CONFLICT")
        pin = self.db.execute("SELECT value FROM settings WHERE key='codex_host'").fetchone()
        if pin is not None and pin["value"] != codex_host:
            self.db.close()
            raise ToolFailure("CODEX_HOST_REQUIRED")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO settings VALUES('execution_kind',?)", (self.execution_kind,))
            if codex_host is not None:
                self.db.execute("INSERT OR IGNORE INTO settings VALUES('codex_host',?)", (codex_host,))
        with self.db:
            self.db.execute("UPDATE sessions SET state='NEEDS_REVIEW' WHERE state!='CLOSED'")
            rows = self.db.execute("SELECT id, record FROM actions WHERE state='IN_FLIGHT'").fetchall()
            for row in rows:
                record = json.loads(row["record"])
                record.update(dispatch_state="UNKNOWN", observation_state="UNAVAILABLE", error_code="SESSION_LOST")
                self.db.execute("UPDATE actions SET state='UNKNOWN', record=? WHERE id=?", (canonical(record), row["id"]))
        self.live_id: str | None = None
        self.form: SimulatedForm | None = None
        self.current: dict | None = None
        self.current_png: bytes | None = None
        self.current_focus: str | None = None
        self.current_geometry = None
        self.frame_created = 0.0
        self.operation = threading.RLock()
        self.window_refs = {}
        self.last_activity = time.monotonic()

    def applications(self):
        return SIMULATED_CATALOG

    def create_surface(self, application, session_id):
        return SimulatedForm()

    def _current_session(self):
        scope = self._thread_id()
        owner = "(? IS NULL OR id IN (SELECT session FROM chat_sessions WHERE thread_id=?))"
        params = (scope, scope)
        row = self.db.execute(f"SELECT * FROM sessions WHERE {owner} AND state!='CLOSED' ORDER BY rowid DESC LIMIT 1",
                              params).fetchone()
        if row is not None:
            return row
        return self.db.execute(f"""
            SELECT * FROM sessions WHERE {owner} AND id IN (SELECT session FROM actions WHERE {PENDING_ACTION})
            ORDER BY rowid DESC LIMIT 1
        """, params).fetchone()

    def _thread_id(self) -> str | None:
        request = chat_request.get()
        return request.thread_id if request is not None and self.codex_host is not None else None

    def _session(self, session_id: str | None = None):
        row = (self._current_session() if session_id is None
               else self.db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone())
        if row is None:
            raise ToolFailure("SESSION_NOT_FOUND")
        scope = self._thread_id()
        if scope is not None and not self.db.execute(
            "SELECT 1 FROM chat_sessions WHERE session=? AND thread_id=?", (row["id"], scope)
        ).fetchone():
            raise ToolFailure("OUT_OF_SCOPE")
        if row["id"] == self.live_id:
            self.last_activity = time.monotonic()
        return row

    def _last_action(self, session_id):
        row = self.db.execute("SELECT record FROM actions WHERE session=? ORDER BY rowid DESC LIMIT 1", (session_id,)).fetchone()
        return json.loads(row["record"]) if row else None

    def metadata(self, session_id: str | None = None) -> dict:
        result = empty_metadata(self.execution_kind)
        row = self._current_session() if session_id is None else self._session(session_id)
        if row is None:
            return result
        result.update(session_id=row["id"], session_state=row["state"], last_action=self._last_action(row["id"]))
        if row["state"] != "CLOSED":
            title = self.form.title if row["id"] == self.live_id and self.form is not None else "Owned session (not live)"
            result["windows"] = [{"window_id": row["window"], "title": title[:200], "enabled": True}]
        return result

    def failure(self, code: str, next_step: str = "stop", session_id: str | None = None) -> Reply:
        return failure_reply(self.metadata(session_id), code, next_step)

    def list_apps(self) -> Reply:
        result = self.metadata()
        scope = self._thread_id()
        grants = {}
        if scope is not None:
            rows = self.db.execute(
                "SELECT application_id,target FROM chat_program_grants WHERE thread_id=?", (scope,))
            grants = {row["application_id"]: row["target"] for row in rows}
        result["applications"] = []
        for key, value in self.applications().items():
            item = {"application_id": key, "name": value["name"]}
            if self.codex_host is not None:
                item["authorization"] = ("allowed_in_chat" if grants.get(key) == target_identity(value)
                                         else "approval_required")
            result["applications"].append(item)
        for key, target in grants.items():
            if key.startswith(DIRECT_APP_PREFIX):
                stored = json.loads(target)
                executable = stored["executable"]
                result["applications"].append({"executable": executable, "name": Path(executable).name,
                                               "authorization": ("allowed_in_chat" if stored.get("profile_mode") == self.profile_mode
                                                                 else "approval_required")})
        return Reply(result)

    def open_session(self, application_id: str, *, proposal=None) -> Reply:
        if not self.operation.acquire(blocking=False):
            raise ToolFailure("BUSY", "observe")
        try:
            return self._open_session(application_id, proposal)
        finally:
            self.operation.release()

    def _open_session(self, application_id, proposal):
        scope = self._thread_id()
        if scope is None and (self.codex_host is not None or proposal is not None):
            raise ToolFailure("CODEX_THREAD_REQUIRED")
        application = proposal if proposal is not None else self.applications().get(application_id)
        if application is None:
            raise ToolFailure("OUT_OF_SCOPE")
        if self.db.execute(f"SELECT 1 FROM actions WHERE {PENDING_ACTION} LIMIT 1").fetchone():
            raise ToolFailure("ACTION_UNKNOWN", "request_review")
        active = self.db.execute("SELECT * FROM sessions WHERE state!='CLOSED'").fetchone()
        if active:
            if scope is not None and not self.db.execute(
                "SELECT 1 FROM chat_sessions WHERE session=? AND thread_id=?", (active["id"], scope)
            ).fetchone():
                raise ToolFailure("RUNTIME_BUSY", "observe")
            if active["app"] != application_id:
                raise ToolFailure("RUNTIME_BUSY", "observe")
            if active["cancelled"]:
                raise ToolFailure("CANCELLED")
            if active["id"] != self.live_id or active["state"] != "READY":
                raise ToolFailure("SESSION_LOST", "request_review")
            return self.get_state(active["id"])
        persist_grant = False
        if scope is not None:
            target = target_identity(application)
            request = chat_request.get()
            approved = (request.approved_app == application_id and request.approved_target == target
                        and request.scope in {"once", "chat"})
            grant = self.db.execute(
                "SELECT target FROM chat_program_grants WHERE thread_id=? AND application_id=?",
                (scope, application_id)).fetchone()
            if not approved and (grant is None or grant["target"] != target):
                raise ToolFailure("APP_APPROVAL_REQUIRED", "observe")
            persist_grant = approved and request.scope == "chat"
        session_id, window_id = token("s_"), token("w_")
        with self.db:
            self.db.execute("INSERT INTO sessions(id,app,window,state) VALUES(?,?,?,'IN_FLIGHT')", (session_id, application_id, window_id))
            if scope is not None:
                self.db.execute("INSERT INTO chat_sessions VALUES(?,?)", (session_id, scope))
            if persist_grant:
                self.db.execute("""
                    INSERT INTO chat_program_grants VALUES(?,?,?)
                    ON CONFLICT(thread_id, application_id) DO UPDATE SET target=excluded.target
                """, (scope, application_id, target))
        self.last_activity = time.monotonic()
        self.live_id = session_id
        self.window_refs = {}
        try:
            self.form = self.create_surface(application, session_id)
        except UnavailableBeforeLaunch as error:
            with self.db:
                self.db.execute("UPDATE sessions SET state='CLOSED' WHERE id=?", (session_id,))
                self.db.execute("INSERT INTO cleanup VALUES(?,?)", (session_id, canonical(error.cleanup)))
            self.live_id = None
            reply = self.failure(error.code, error.next_step, session_id)
            reply.metadata["cleanup"] = error.cleanup
            return reply
        except BaseException:
            with self.db:
                self.db.execute("UPDATE sessions SET state='NEEDS_REVIEW' WHERE id=?", (session_id,))
            raise
        with self.db:
            self.db.execute("UPDATE sessions SET state='READY' WHERE id=?", (session_id,))
        return self.get_state(session_id)

    def _capture(self, session_id: str) -> Reply:
        row = self._session(session_id)
        if session_id != self.live_id or self.form is None:
            raise ToolFailure("SESSION_LOST", "request_review")
        self.current = None
        try:
            png = self.form.capture()
        except ToolFailure:
            raise
        except Exception:
            raise ToolFailure("CAPTURE_FAILED", "observe") from None
        key = self.form.native_key
        if key not in self.window_refs:
            self.window_refs[key] = row["window"] if not self.window_refs else token("w_")
        window_id = self.window_refs[key]
        if window_id != row["window"]:
            with self.db:
                self.db.execute("UPDATE sessions SET window=? WHERE id=?", (window_id, session_id))
        frame_id = token("f_")
        relative = "frames/" + frame_id + ".png"
        with (self.directory / relative).open("xb") as stream:
            stream.write(png)
            stream.flush()
            os.fsync(stream.fileno())
        with self.db:
            self.db.execute("INSERT INTO frames VALUES(?,?,?)", (frame_id, session_id, relative))
        self.current = {"window_id": window_id, "frame_id": frame_id, "width": self.form.width, "height": self.form.height,
                        "coordinate_space": "window_image_physical_pixels", "input_ready": row["state"] == "READY"}
        if self.execution_kind == "background_win32" and hasattr(self.form, "capture_method"):
            self.current["capture_method"] = self.form.capture_method
        self.current_png, self.current_focus = png, self.form.focus
        self.current_geometry = self.form.geometry
        self.frame_created = time.monotonic()
        result = self.metadata(session_id)
        result["observation"] = dict(self.current)
        return Reply(result, png)

    def get_state(self, session_id: str | None = None, window_id: str | None = None,
                  include_image: bool = True, wait_ms: int = 0) -> Reply:
        # The async server handles wait_ms before entering this synchronous runtime.
        if session_id is None and self.metadata()["session_id"] is None:
            if window_id is not None:
                raise ToolFailure("OUT_OF_SCOPE")
            return Reply(self.metadata())
        row = self._session(session_id)
        if window_id is not None and window_id != row["window"]:
            raise ToolFailure("OUT_OF_SCOPE")
        recheck_cleanup = False
        if self.execution_kind == "background_win32" and row["state"] == "NEEDS_REVIEW":
            saved = self.db.execute("SELECT record FROM cleanup WHERE session=?", (row["id"],)).fetchone()
            recheck_cleanup = saved is not None and json.loads(saved["record"]).get("worker_released") is True
        if row["state"] == "CLOSED" or not (include_image or recheck_cleanup):
            return Reply(self.metadata(row["id"]))
        if not self.operation.acquire(blocking=False):
            return Reply(self.metadata(row["id"]))
        try:
            if recheck_cleanup:
                # The worker is already gone. Re-read its prior close receipt and resources.
                return self._close_session(row["id"])
            return self._capture(row["id"])
        finally:
            self.operation.release()

    @staticmethod
    def _request(kind: str, args: dict) -> str:
        value = {"kind": kind, **args}
        if "text" in value:
            text = value.pop("text")
            value.update(text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(), characters=len(text))
        return canonical(value)

    def action(self, kind: str, args: dict) -> Reply:
        if not self.operation.acquire(blocking=False):
            raise ToolFailure("BUSY", "observe")
        try:
            return self._action(kind, args)
        finally:
            self.operation.release()

    def _action(self, kind, args):
        request = self._request(kind, args)
        saved = self.db.execute("SELECT * FROM actions WHERE frame=?", (args["frame_id"],)).fetchone()
        if saved:
            self._session(saved["session"])
            if saved["request"] != request:
                raise ToolFailure("FRAME_CONSUMED", "observe")
            record = json.loads(saved["record"])
            result = self.metadata(saved["session"])
            result.update(replayed=True, action=record)
            if saved["state"] not in {"COMPLETE", "NOT_SENT"}:
                return self.failure("ACTION_UNKNOWN", "request_review", saved["session"])
            if saved["state"] == "NOT_SENT":
                failed = self.failure(record["error_code"], "observe", saved["session"])
                failed.metadata.update(replayed=True, action=record)
                return failed
            # Replay reports the saved receipt, never recreates an actionable frame.
            return Reply(result)
        row = self.db.execute("SELECT * FROM sessions WHERE window=?", (args["window_id"],)).fetchone()
        if row is None:
            raise ToolFailure("OUT_OF_SCOPE")
        self._session(row["id"])
        if row["cancelled"]:
            raise ToolFailure("CANCELLED")
        if row["state"] != "READY" or row["id"] != self.live_id:
            raise ToolFailure("ACTION_UNKNOWN", "request_review")
        if self.current is None or args["frame_id"] != self.current["frame_id"] or time.monotonic() - self.frame_created > 120:
            raise ToolFailure("STALE_FRAME", "observe")
        expected_png, expected_focus, expected_geometry = self.current_png, self.current_focus, self.current_geometry
        expected_window = self.form.native_key
        fresh_png = self.form.capture()
        if self.form.native_key != expected_window:
            raise ToolFailure("FRAME_CHANGED", "observe")
        if self.form.focus != expected_focus:
            raise ToolFailure("FOCUS_CHANGED", "observe")
        if fresh_png != expected_png or self.form.geometry != expected_geometry:
            raise ToolFailure("FRAME_CHANGED", "observe")
        failure = self.form.preflight(kind, args)
        if failure:
            raise ToolFailure(failure, "observe" if failure == "FOCUS_CHANGED" else "stop")
        if self._session(row["id"])["cancelled"]:
            raise ToolFailure("CANCELLED")
        record = {"action_id": token("a_"), "kind": kind, "before_frame_id": args["frame_id"],
                  "dispatch_state": "UNKNOWN", "observation_state": "UNAVAILABLE", "effect_state": "NOT_EVALUATED",
                  "method": self.form.action_method(kind)}
        with self.db:
            self.db.execute("INSERT INTO actions VALUES(?,?,?,?,?,?)", (record["action_id"], row["id"], args["frame_id"], request, "IN_FLIGHT", canonical(record)))
            self.db.execute("UPDATE sessions SET state='IN_FLIGHT' WHERE id=?", (row["id"],))
        self.current = None
        dispatched = False
        try:
            self.form.apply(kind, args)
            dispatched = True
            reply = self._capture(row["id"])
            record.update(dispatch_state="SENT", observation_state="CAPTURED", after_frame_id=reply.metadata["observation"]["frame_id"])
            with self.db:
                self.db.execute("UPDATE actions SET state='COMPLETE', record=? WHERE id=?", (canonical(record), record["action_id"]))
                self.db.execute("UPDATE sessions SET state=CASE WHEN cancelled=1 THEN 'CANCELLED' ELSE 'READY' END WHERE id=?", (row["id"],))
            state = self._session(row["id"])["state"]
            if self.current is not None:
                self.current["input_ready"] = state == "READY"
            reply.metadata.update(session_state=state, last_action=record, action=record)
            reply.metadata["observation"]["input_ready"] = state == "READY"
            return reply
        except NotDispatched as error:
            record.update(dispatch_state="NOT_SENT", error_code=error.code)
            with self.db:
                self.db.execute("UPDATE actions SET state='NOT_SENT', record=? WHERE id=?", (canonical(record), record["action_id"]))
                self.db.execute("UPDATE sessions SET state=CASE WHEN cancelled=1 THEN 'CANCELLED' ELSE 'READY' END WHERE id=?", (row["id"],))
            reply = self.failure(error.code, "observe", row["id"])
            if error.details:
                reply.metadata["error"]["details"] = error.details
            return reply
        except BaseException as error:
            code = "POST_CAPTURE_FAILED" if dispatched else "ACTION_UNKNOWN"
            record.update(dispatch_state="SENT" if dispatched else "UNKNOWN", error_code=code)
            details = None
            if isinstance(error, ToolFailure):
                details = {"cause_code": error.code, **(error.details or {})} if dispatched else error.details
                if dispatched:
                    record["observation_failure"] = details
            with self.db:
                self.db.execute("UPDATE actions SET state='UNKNOWN', record=? WHERE id=?", (canonical(record), record["action_id"]))
                self.db.execute("UPDATE sessions SET state='NEEDS_REVIEW' WHERE id=?", (row["id"],))
            self.current = None
            if not isinstance(error, Exception):
                raise
            reply = self.failure(code, "request_review", row["id"])
            if details:
                reply.metadata["error"]["details"] = details
            return reply

    def cancel(self, session_id: str) -> Reply:
        row = self._session(session_id)
        if row["state"] == "CLOSED":
            return Reply(self.metadata(session_id))
        with self.db:
            self.db.execute("UPDATE sessions SET state='CANCELLED', cancelled=1 WHERE id=? AND state!='CLOSED'",
                            (session_id,))
        form = self.form
        if row["id"] == self.live_id and form is not None:
            form.cancel()
        return Reply(self.metadata(session_id))

    def close_session(self, session_id: str) -> Reply:
        if not self.operation.acquire(blocking=False):
            raise ToolFailure("BUSY", "observe")
        try:
            return self._close_session(session_id)
        finally:
            self.operation.release()

    def _close_session(self, session_id):
        row = self._session(session_id)
        saved = self.db.execute("SELECT record FROM cleanup WHERE session=?", (session_id,)).fetchone()
        if row["state"] == "CLOSED" and saved:
            result = self.metadata(session_id)
            result["cleanup"] = json.loads(saved["record"])
            return Reply(result)
        with self.db:
            self.db.execute("UPDATE sessions SET state='CLOSING' WHERE id=?", (session_id,))
        if self.live_id == session_id and self.form is not None:
            cleanup = self.form.close()
        elif self.execution_kind == "simulated":
            cleanup = {"confirmed": True, "simulated_session_released": True, "native_resources": "NOT_CREATED"}
        else:
            from .worker import observe_cleanup
            previous = json.loads(saved["record"]) if saved else {"confirmed": False, "error_code": "SESSION_LOST"}
            cleanup = observe_cleanup(self.directory / "sessions" / session_id, previous)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO cleanup VALUES(?,?)", (session_id, canonical(cleanup)))
            self.db.execute("UPDATE sessions SET state=? WHERE id=?", ("CLOSED" if cleanup["confirmed"] else "NEEDS_REVIEW", session_id))
        if self.live_id == session_id:
            if cleanup["confirmed"]:
                self.form, self.live_id, self.current = None, None, None
                self.current_png, self.current_focus = None, None
        result = self.metadata(session_id)
        result["cleanup"] = cleanup
        if not cleanup["confirmed"]:
            result["error"] = {"code": "CLEANUP_REQUIRED", "next_step": "request_review", "message": "owned resources are not confirmed released"}
        return Reply(result)

    def shutdown(self) -> None:
        try:
            if self.live_id:
                self.close_session(self.live_id)
        finally:
            self.db.close()


class SimulatedRuntime(SessionRuntime):
    pass


class NativeRuntime(SessionRuntime):
    execution_kind = "background_win32"

    def __init__(self, directory, catalog, execution_lock, *, codex_host=None, profile_mode=None):
        self.catalog = catalog
        self.execution_lock = execution_lock
        self.profile_mode = profile_mode
        super().__init__(directory, codex_host=codex_host)

    def applications(self):
        return self.catalog

    def create_surface(self, application, session_id):
        from .worker import NativeSurface
        return NativeSurface(application, self.directory / "sessions" / session_id, self.execution_lock)
