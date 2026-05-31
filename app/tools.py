"""Lightweight tool registry for the AI Assistant Evaluation Platform.

``ToolRegistry`` manages a small set of built-in tools (to-do list,
calendar, web search) backed by a SQLite database.  Tool definitions are
exposed as ``ToolDefinition`` objects ready for the model backend, and
execution is dispatched through a single ``execute_tool`` entry-point.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List

from app.models.base import ToolDefinition


class ToolRegistry:
    """Thread-safe tool registry with SQLite persistence.

    Parameters
    ----------
    db_path : str
        Path to the SQLite database.  Parent directories are created
        automatically.
    """

    def __init__(self, db_path: str = "data/tools.db") -> None:
        self.db_path: str = db_path
        self._lock: threading.Lock = threading.Lock()

        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init_tables()

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def _init_tables(self) -> None:
        """Create ``todos`` and ``calendar_events`` tables if missing."""
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                cur = conn.cursor()
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS todos (
                        id              INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id      TEXT NOT NULL,
                        session_task_id INTEGER,
                        task            TEXT NOT NULL,
                        completed       BOOLEAN DEFAULT 0,
                        created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
                
                # Migrate existing databases to include session_task_id
                cur.execute("PRAGMA table_info(todos)")
                columns = [info[1] for info in cur.fetchall()]
                if "session_task_id" not in columns:
                    cur.execute("ALTER TABLE todos ADD COLUMN session_task_id INTEGER")
                    cur.execute("UPDATE todos SET session_task_id = id")
                
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Helper
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        """Return a new connection with ``Row`` factory enabled."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------------
    # To-do tools
    # ------------------------------------------------------------------

    def todo_add(self, session_id: str, task: str) -> str:
        """Add a new task to the to-do list.

        Returns
        -------
        str
            Confirmation message including the new task ID.
        """
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT COALESCE(MAX(session_task_id), 0) + 1 FROM todos WHERE session_id = ?",
                    (session_id,)
                )
                next_id = cur.fetchone()[0]
                
                cur.execute(
                    """
                    INSERT INTO todos (session_id, session_task_id, task, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (session_id, next_id, task, datetime.now(timezone.utc).isoformat()),
                )
                conn.commit()
                return f"✅ Task added (ID: {next_id}): {task}"
            finally:
                conn.close()

    def todo_list(self, session_id: str) -> str:
        """List all tasks for *session_id*.

        Returns
        -------
        str
            Formatted task list or a notice that the list is empty.
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT session_task_id, task, completed
                FROM todos
                WHERE session_id = ?
                ORDER BY session_task_id ASC
                """,
                (session_id,),
            ).fetchall()

            if not rows:
                return "📋 Your to-do list is empty."

            lines: List[str] = ["📋 **Your To-Do List:**"]
            for row in rows:
                status = "✓" if row["completed"] else "✗"
                lines.append(f"  [{status}] ID {row['session_task_id']}: {row['task']}")
            return "\n".join(lines)
        finally:
            conn.close()

    def todo_complete(self, session_id: str, task_id: int) -> str:
        """Mark a task as completed.

        Returns
        -------
        str
            Confirmation or error message.
        """
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    UPDATE todos SET completed = 1
                    WHERE session_task_id = ? AND session_id = ?
                    """,
                    (task_id, session_id),
                )
                conn.commit()
                if cur.rowcount == 0:
                    return f"❌ Task ID {task_id} not found."
                return f"✅ Task ID {task_id} marked as completed."
            finally:
                conn.close()

    def todo_delete(self, session_id: str, task_id: int) -> str:
        """Delete a task from the to-do list.

        Returns
        -------
        str
            Confirmation or error message.
        """
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    DELETE FROM todos
                    WHERE session_task_id = ? AND session_id = ?
                    """,
                    (task_id, session_id),
                )
                conn.commit()
                if cur.rowcount == 0:
                    return f"❌ Task ID {task_id} not found."
                return f"🗑️ Task ID {task_id} deleted."
            finally:
                conn.close()

    def cleanup_session_todos(self, session_ids: List[str]) -> None:
        """Delete all todos for the given session IDs."""
        if not session_ids:
            return
        with self._lock:
            conn = self._connect()
            try:
                placeholders = ",".join("?" for _ in session_ids)
                conn.execute(
                    f"DELETE FROM todos WHERE session_id IN ({placeholders})",
                    session_ids
                )
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Web search tool
    # ------------------------------------------------------------------

    @staticmethod
    def web_search(session_id: str, query: str) -> str:
        """Run a lightweight web search using DuckDuckGo.

        Parameters
        ----------
        query : str
            Search query string.

        Returns
        -------
        str
            Formatted search results or an error message.
        """
        try:
            from ddgs import DDGS  # type: ignore[import-untyped]

            results = DDGS().text(query, max_results=3)

            if not results:
                return f"🔍 No results found for '{query}'."

            lines: List[str] = [f"🔍 **Search results for '{query}':**"]
            for i, result in enumerate(results, start=1):
                title = result.get("title", "No title")
                href = result.get("href", "")
                body = result.get("body", "")
                lines.append(f"\n{i}. **{title}**\n   {href}\n   {body}")
            return "\n".join(lines)

        except Exception as exc:  # noqa: BLE001
            return f"⚠️ Web search failed: {exc}"

    # ------------------------------------------------------------------
    # Tool definitions for model backends
    # ------------------------------------------------------------------

    def get_tool_definitions(self) -> List[ToolDefinition]:
        """Return JSON-Schema tool definitions for all registered tools.

        Returns
        -------
        list[ToolDefinition]
            Ready to be passed to ``BaseModelBackend.generate()``.
        """
        return [
            ToolDefinition(
                name="todo_add",
                description="Add a new task to your todo list",
                parameters={
                    "type": "object",
                    "properties": {
                        "task": {
                            "type": "string",
                            "description": "The task to add",
                        },
                    },
                    "required": ["task"],
                },
            ),
            ToolDefinition(
                name="todo_list",
                description="List all tasks in your todo list",
                parameters={
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            ),
            ToolDefinition(
                name="todo_complete",
                description="Mark a task as completed",
                parameters={
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "integer",
                            "description": "The ID of the task to mark as completed",
                        },
                    },
                    "required": ["task_id"],
                },
            ),
            ToolDefinition(
                name="todo_delete",
                description="Delete a task from your todo list",
                parameters={
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "integer",
                            "description": "The ID of the task to delete",
                        },
                    },
                    "required": ["task_id"],
                },
            ),
            ToolDefinition(
                name="web_search",
                description="Search the web for information",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "The search query",
                        },
                    },
                    "required": ["query"],
                },
            ),
        ]

    # ------------------------------------------------------------------
    # Execution dispatcher
    # ------------------------------------------------------------------

    def execute_tool(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> str:
        """Dispatch a tool call and return the result string.

        Parameters
        ----------
        session_id : str
            Active session identifier (passed to every tool function).
        tool_name : str
            Name of the tool to execute.
        arguments : dict
            Keyword arguments forwarded to the tool function.

        Returns
        -------
        str
            Tool output or an error message.
        """
        dispatch: Dict[str, Any] = {
            "todo_add": self.todo_add,
            "todo_list": self.todo_list,
            "todo_complete": self.todo_complete,
            "todo_delete": self.todo_delete,
            "web_search": self.web_search,
        }

        func = dispatch.get(tool_name)
        if func is None:
            return f"❌ Unknown tool: '{tool_name}'"

        try:
            return func(session_id, **arguments)
        except Exception as exc:  # noqa: BLE001
            return f"⚠️ Error executing '{tool_name}': {exc}"
