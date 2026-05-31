"""Hybrid memory manager for the AI Assistant Evaluation Platform.

``MemoryManager`` persists conversation history in a SQLite database and
exposes a sliding-window view of recent messages together with an
incrementally updated summary for older context.  All write operations
are guarded by a threading lock for safe concurrent access.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple


class MemoryManager:
    """SQLite-backed conversation memory with windowed context.

    Parameters
    ----------
    db_path : str
        Path to the SQLite database file.  Parent directories are
        created automatically.
    window_size : int
        Number of recent user–assistant *pairs* to keep in the context
        window.  The actual message count in the window is
        ``window_size * 2``.
    """

    def __init__(
        self,
        db_path: str = "data/memory.db",
        window_size: int = 6,
    ) -> None:
        self.db_path: str = db_path
        self.window_size: int = window_size
        self._lock: threading.Lock = threading.Lock()

        # Ensure parent directory exists.
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)

        self._init_tables()

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def _init_tables(self) -> None:
        """Create the ``sessions`` and ``messages`` tables if missing."""
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        session_id  TEXT PRIMARY KEY,
                        summary     TEXT DEFAULT '',
                        created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        model_type  TEXT DEFAULT ''
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id  TEXT NOT NULL,
                        role        TEXT NOT NULL,
                        content     TEXT NOT NULL,
                        timestamp   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Helper — connection factory
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        """Return a new SQLite connection with row-factory enabled."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def create_session(self, session_id: str, model_type: str) -> None:
        """Create a new session row.

        Parameters
        ----------
        session_id : str
            Unique identifier for the conversation session.
        model_type : str
            Label for the model being used (e.g. ``"oss"`` or ``"frontier"``).
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO sessions (session_id, model_type, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (session_id, model_type, datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
            finally:
                conn.close()

    def get_recent_sessions(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Return the most recent sessions.
        
        Returns
        -------
        list[dict]
            Each dict has keys 'session_id', 'created_at', 'model_type', 'summary'.
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT session_id, created_at, model_type, summary
                FROM sessions
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def enforce_session_limit(self, limit: int = 10) -> List[str]:
        """Keep only the 'limit' most recent sessions, delete the rest.
        
        Returns
        -------
        list[str]
            A list of deleted session_ids.
        """
        with self._lock:
            conn = self._connect()
            try:
                # Find sessions to keep
                keep_rows = conn.execute(
                    "SELECT session_id FROM sessions ORDER BY created_at DESC LIMIT ?",
                    (limit,)
                ).fetchall()
                keep_ids = [row["session_id"] for row in keep_rows]
                
                if not keep_ids:
                    return []
                
                # Find sessions to delete
                placeholders = ",".join("?" for _ in keep_ids)
                del_rows = conn.execute(
                    f"SELECT session_id FROM sessions WHERE session_id NOT IN ({placeholders})",
                    keep_ids
                ).fetchall()
                del_ids = [row["session_id"] for row in del_rows]
                
                if del_ids:
                    del_placeholders = ",".join("?" for _ in del_ids)
                    conn.execute(f"DELETE FROM messages WHERE session_id IN ({del_placeholders})", del_ids)
                    conn.execute(f"DELETE FROM sessions WHERE session_id IN ({del_placeholders})", del_ids)
                    conn.commit()
                
                return del_ids
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Message operations
    # ------------------------------------------------------------------

    def add_message(self, session_id: str, role: str, content: str) -> None:
        """Insert a new message into the conversation history.

        Parameters
        ----------
        session_id : str
            Session the message belongs to.
        role : str
            Message role — typically ``"user"`` or ``"assistant"``.
        content : str
            The message body.
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO messages (session_id, role, content, timestamp)
                    VALUES (?, ?, ?, ?)
                    """,
                    (session_id, role, content, datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
            finally:
                conn.close()

    def get_all_messages(self, session_id: str) -> List[Dict[str, str]]:
        """Return every message for *session_id* in chronological order.

        Returns
        -------
        list[dict]
            Each dict has keys ``"role"`` and ``"content"``.
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT role, content
                FROM messages
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
            return [{"role": row["role"], "content": row["content"]} for row in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Context window
    # ------------------------------------------------------------------

    def get_context(self, session_id: str) -> Tuple[str, List[Dict[str, str]]]:
        """Return the running summary and the recent message window.

        Parameters
        ----------
        session_id : str
            Target session.

        Returns
        -------
        tuple[str, list[dict]]
            ``(summary, recent_messages)`` where *recent_messages*
            contains at most ``window_size * 2`` messages.
        """
        summary = self.get_summary(session_id)
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT role, content
                FROM messages
                WHERE session_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, self.window_size * 2),
            ).fetchall()
            # Reverse so the oldest of the recent messages comes first.
            recent = [
                {"role": row["role"], "content": row["content"]}
                for row in reversed(rows)
            ]
            return summary, recent
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Summarisation helpers
    # ------------------------------------------------------------------

    def update_summary(self, session_id: str, new_summary: str) -> None:
        """Overwrite the running summary for *session_id*.

        Parameters
        ----------
        session_id : str
            Target session.
        new_summary : str
            The new summary text.
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE sessions SET summary = ? WHERE session_id = ?",
                    (new_summary, session_id),
                )
                conn.commit()
            finally:
                conn.close()

    def get_summary(self, session_id: str) -> str:
        """Return the current summary string (may be empty).

        Parameters
        ----------
        session_id : str
            Target session.

        Returns
        -------
        str
            The stored summary, or ``""`` if the session does not exist.
        """
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT summary FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return row["summary"] if row else ""
        finally:
            conn.close()

    def should_summarize(self, session_id: str) -> bool:
        """Check whether the session has enough messages to warrant summarisation.

        Returns ``True`` when the total message count exceeds the context
        window (i.e. ``> window_size * 2``).
        """
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            total: int = row["cnt"] if row else 0
            return total > self.window_size * 2
        finally:
            conn.close()

    def get_messages_to_summarize(self, session_id: str) -> List[Dict[str, str]]:
        """Return messages *outside* the recent window — i.e. older messages.

        These are the messages that should be fed to the summariser so
        that the running summary can be updated.

        Returns
        -------
        list[dict]
            Each dict has keys ``"role"`` and ``"content"``.
        """
        conn = self._connect()
        try:
            # Total number of messages for the session.
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            total: int = count_row["cnt"] if count_row else 0

            window = self.window_size * 2
            if total <= window:
                return []

            # Fetch the oldest (total - window) messages.
            rows = conn.execute(
                """
                SELECT role, content
                FROM messages
                WHERE session_id = ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (session_id, total - window),
            ).fetchall()
            return [{"role": row["role"], "content": row["content"]} for row in rows]
        finally:
            conn.close()

    def delete_oldest_messages(self, session_id: str, count: int) -> None:
        """Delete the oldest *count* messages for *session_id*.

        Call this after successfully summarising messages to prevent
        them from being summarised again.
        """
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    DELETE FROM messages
                    WHERE id IN (
                        SELECT id FROM messages
                        WHERE session_id = ?
                        ORDER BY id ASC
                        LIMIT ?
                    )
                    """,
                    (session_id, count),
                )
                conn.commit()
            finally:
                conn.close()
