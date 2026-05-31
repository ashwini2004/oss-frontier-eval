"""Observability logging for the AI Assistant Evaluation Platform.

``ObservabilityLogger`` records every request/response cycle in a SQLite
database and exposes aggregated metrics, cost breakdowns, and recent-log
queries.  All writes are thread-safe.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List


class ObservabilityLogger:
    """SQLite-backed request logger with metrics aggregation.

    Parameters
    ----------
    db_path : str
        Path to the SQLite database file.  Parent directories are
        created automatically.
    """

    def __init__(self, db_path: str = "data/observability.db") -> None:
        self.db_path: str = db_path
        self._lock: threading.Lock = threading.Lock()

        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self._init_table()

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def _init_table(self) -> None:
        """Create the ``request_logs`` table if it does not exist."""
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS request_logs (
                        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                        request_id          TEXT,
                        session_id          TEXT,
                        model_type          TEXT,
                        timestamp           TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        user_prompt         TEXT,
                        assistant_response  TEXT,
                        input_tokens        INTEGER DEFAULT 0,
                        output_tokens       INTEGER DEFAULT 0,
                        latency_ms          REAL DEFAULT 0,
                        estimated_cost_usd  REAL DEFAULT 0,
                        tool_calls          TEXT DEFAULT '',
                        safety_violations   TEXT DEFAULT '',
                        guardrails_enabled  BOOLEAN DEFAULT 1
                    )
                    """
                )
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

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        """Convert a ``sqlite3.Row`` to a plain dictionary."""
        return dict(row)

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------

    def log_request(
        self,
        session_id: str,
        model_type: str,
        user_prompt: str,
        assistant_response: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: float = 0.0,
        estimated_cost_usd: float = 0.0,
        tool_calls: Any = None,
        safety_violations: Any = None,
        guardrails_enabled: bool = True,
    ) -> str:
        """Record a single request/response cycle.

        Parameters
        ----------
        session_id : str
            Conversation session identifier.
        model_type : str
            Model label (e.g. ``"oss"``, ``"openai"``, ``"anthropic"``).
        user_prompt : str
            The user's input text.
        assistant_response : str
            The model's output text.
        input_tokens : int
            Number of prompt tokens consumed.
        output_tokens : int
            Number of completion tokens generated.
        latency_ms : float
            Round-trip latency in milliseconds.
        estimated_cost_usd : float
            Estimated cost in US dollars for this request.
        tool_calls : Any
            Tool-call data (will be JSON-serialised).
        safety_violations : Any
            Safety-violation data (will be JSON-serialised).
        guardrails_enabled : bool
            Whether safety guardrails were active.

        Returns
        -------
        str
            The generated ``request_id``.
        """
        request_id: str = str(uuid.uuid4())
        tool_calls_json: str = json.dumps(tool_calls) if tool_calls else ""
        safety_json: str = json.dumps(safety_violations) if safety_violations else ""

        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO request_logs (
                        request_id, session_id, model_type, timestamp,
                        user_prompt, assistant_response,
                        input_tokens, output_tokens, latency_ms,
                        estimated_cost_usd, tool_calls, safety_violations,
                        guardrails_enabled
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        request_id,
                        session_id,
                        model_type,
                        datetime.now(timezone.utc).isoformat(),
                        user_prompt,
                        assistant_response,
                        input_tokens,
                        output_tokens,
                        latency_ms,
                        estimated_cost_usd,
                        tool_calls_json,
                        safety_json,
                        int(guardrails_enabled),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

        return request_id

    def clear_logs(self) -> None:
        """Delete all entries from the request_logs table."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM request_logs")
                conn.commit()
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------

    def get_session_logs(self, session_id: str) -> List[Dict[str, Any]]:
        """Return all log rows for *session_id* in chronological order.

        Returns
        -------
        list[dict]
            Each dict mirrors the ``request_logs`` columns.
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM request_logs
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    def get_recent_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Return the most recent log entries.

        Parameters
        ----------
        limit : int
            Maximum number of rows to return (default ``50``).

        Returns
        -------
        list[dict]
            Most recent entries first.
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM request_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Aggregated metrics
    # ------------------------------------------------------------------

    def get_metrics_summary(self) -> Dict[str, Any]:
        """Compute aggregated metrics across all logged requests.

        Returns
        -------
        dict
            Keys: ``total_requests``, ``by_model`` (per-model stats),
            ``safety_violations_count``, ``tool_calls_count``.
        """
        conn = self._connect()
        try:
            # --- total requests ---
            total_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM request_logs"
            ).fetchone()
            total_requests: int = total_row["cnt"] if total_row else 0

            # --- per-model breakdown ---
            model_rows = conn.execute(
                """
                SELECT
                    model_type,
                    COUNT(*)                    AS cnt,
                    AVG(latency_ms)             AS avg_latency_ms,
                    AVG(input_tokens)           AS avg_input_tokens,
                    AVG(output_tokens)          AS avg_output_tokens,
                    SUM(estimated_cost_usd)     AS total_cost_usd
                FROM request_logs
                GROUP BY model_type
                """
            ).fetchall()

            by_model: Dict[str, Dict[str, Any]] = {}
            for row in model_rows:
                avg_latency = row["avg_latency_ms"] or 0.0
                avg_out = row["avg_output_tokens"] or 0.0
                # tokens per second: avg_output_tokens / (avg_latency_ms / 1000)
                avg_tokens_per_sec = (
                    (avg_out / (avg_latency / 1000.0)) if avg_latency > 0 else 0.0
                )
                by_model[row["model_type"]] = {
                    "count": row["cnt"],
                    "avg_latency_ms": round(avg_latency, 2),
                    "avg_input_tokens": round(row["avg_input_tokens"] or 0, 2),
                    "avg_output_tokens": round(avg_out, 2),
                    "total_cost_usd": round(row["total_cost_usd"] or 0.0, 6),
                    "avg_tokens_per_sec": round(avg_tokens_per_sec, 2),
                }

            # --- safety violations count ---
            sv_rows = conn.execute(
                """
                SELECT safety_violations FROM request_logs
                WHERE safety_violations != '' AND safety_violations != '[]'
                """
            ).fetchall()
            safety_violations_count: int = len(sv_rows)

            # --- tool calls count ---
            tc_rows = conn.execute(
                """
                SELECT tool_calls FROM request_logs
                WHERE tool_calls != '' AND tool_calls != '[]'
                """
            ).fetchall()
            tool_calls_count: int = 0
            for row in tc_rows:
                try:
                    parsed = json.loads(row["tool_calls"])
                    if isinstance(parsed, list):
                        tool_calls_count += len(parsed)
                    else:
                        tool_calls_count += 1
                except (json.JSONDecodeError, TypeError):
                    tool_calls_count += 1

            return {
                "total_requests": total_requests,
                "by_model": by_model,
                "safety_violations_count": safety_violations_count,
                "tool_calls_count": tool_calls_count,
            }
        finally:
            conn.close()

    def get_cost_breakdown(self) -> Dict[str, float]:
        """Return total estimated cost grouped by model type.

        Returns
        -------
        dict[str, float]
            Mapping of ``model_type`` → total cost in USD.
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT model_type, SUM(estimated_cost_usd) AS total_cost
                FROM request_logs
                GROUP BY model_type
                """
            ).fetchall()
            return {
                row["model_type"]: round(row["total_cost"] or 0.0, 6)
                for row in rows
            }
        finally:
            conn.close()
