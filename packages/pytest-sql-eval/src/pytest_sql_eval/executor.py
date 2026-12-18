# Copyright 2026 Moutasem Akkad
# SPDX-License-Identifier: Apache-2.0
"""Bring-your-own DB-API 2.0 connection adapter for contextlift's Executor protocol.

Lets teams pass their existing Snowflake, Postgres, Databricks, DuckDB, BigQuery,
or SQLite connection directly from `conftest.py` with their own driver and auth,
while still enforcing contextlift's dialect-aware read-only SQL lexer and row cap.

Security note: on a bring-your-own connection, read-only enforcement is performed
by the SQL lexer (`read_only_violation`) before `cursor.execute()`. Always connect
using a read-only database role in CI.
"""
from __future__ import annotations

from typing import Any

from context_lift.executor import (
    DEFAULT_ROW_CAP,
    ExecResult,
    apply_row_cap,
    read_only_violation,
)


def infer_dialect(conn: Any) -> str:
    """Best-effort SQL dialect inference from a DB-API connection's module name."""
    mod = f"{type(conn).__module__}.{type(conn).__name__}".lower()
    if "duckdb" in mod:
        return "duckdb"
    if "bigquery" in mod:
        return "bigquery"
    if "snowflake" in mod:
        return "snowflake"
    if "psycopg" in mod or "postgres" in mod or "pg8000" in mod:
        return "postgres"
    if "databricks" in mod:
        return "databricks"
    return "sqlite"


class DBAPIExecutor:
    """Thin read-only `context_lift.executor.Executor` wrapping any DB-API 2.0 connection."""

    def __init__(
        self,
        conn: Any,
        *,
        dialect: str | None = None,
        row_cap: int | None = DEFAULT_ROW_CAP,
    ) -> None:
        self._conn = conn
        self.dialect = (dialect or infer_dialect(conn)).strip().lower()
        self.row_cap = row_cap

    def execute(self, sql: str) -> ExecResult:
        violation = read_only_violation(sql or "", dialect=self.dialect)
        if violation is not None:
            return ExecResult(error=violation)

        cursor = None
        close_cursor = False
        try:
            if hasattr(self._conn, "cursor") and callable(self._conn.cursor):
                cursor = self._conn.cursor()
                close_cursor = True
                cursor.execute(sql)
                desc = getattr(cursor, "description", None)
                if not desc:
                    return ExecResult(rows=[], columns=(), positional_rows=())
                columns = tuple(str(col[0]) for col in desc)
                if self.row_cap is None:
                    raw = list(cursor.fetchall())
                else:
                    raw = list(cursor.fetchmany(self.row_cap + 1))
            elif hasattr(self._conn, "execute") and callable(self._conn.execute):
                rel = self._conn.execute(sql)
                desc = getattr(rel, "description", None)
                if not desc:
                    return ExecResult(rows=[], columns=(), positional_rows=())
                columns = tuple(str(col[0]) for col in desc)
                if self.row_cap is None:
                    raw = list(rel.fetchall())
                else:
                    raw = list(rel.fetchmany(self.row_cap + 1))
            else:
                return ExecResult(
                    error=f"unsupported connection object {type(self._conn).__name__}: expected DB-API .cursor() or .execute()"
                )
        except Exception as exc:  # noqa: BLE001 - surface warehouse error cleanly
            return ExecResult(error=f"{type(exc).__name__}: {exc}")
        finally:
            if close_cursor and cursor is not None and hasattr(cursor, "close"):
                try:
                    cursor.close()
                except Exception:  # noqa: BLE001
                    pass

        capped, truncated = apply_row_cap(raw, self.row_cap)
        positional = tuple(tuple(row) for row in capped)
        dict_rows = [dict(zip(columns, row)) for row in positional]
        return ExecResult(
            rows=dict_rows,
            truncated=truncated,
            columns=columns,
            positional_rows=positional,
        )
