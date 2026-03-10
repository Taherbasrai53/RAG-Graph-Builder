"""
graph/store.py

SQLite persistence for the codebase graph.
All reads and writes go through this module.
"""

import sqlite3
import os
from pathlib import Path
from dataclasses import dataclass


@dataclass
class MethodNode:
    id: int | None
    class_name: str
    method_name: str
    file_path: str
    line_start: int
    line_end: int
    namespace: str


@dataclass
class CallEdge:
    caller_id: int
    callee_class: str
    callee_method: str
    resolved_id: int | None = None


@dataclass
class DIBinding:
    interface_name: str
    concrete_class: str
    file_path: str


def _field_variants(raw_name: str) -> list[str]:
    """
    Generate name variants for a field so we can match across naming styles.
    "_statusRepo" -> ["_statusRepo", "statusRepo", "StatusRepo"]
    """
    stripped = raw_name.lstrip("_")
    capitalised = stripped[0].upper() + stripped[1:] if stripped else stripped
    return list({raw_name, stripped, capitalised})


SCHEMA = """
CREATE TABLE IF NOT EXISTS methods (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    class_name   TEXT NOT NULL,
    method_name  TEXT NOT NULL,
    file_path    TEXT NOT NULL,
    line_start   INTEGER NOT NULL,
    line_end     INTEGER NOT NULL,
    namespace    TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    caller_id       INTEGER NOT NULL REFERENCES methods(id),
    callee_class    TEXT NOT NULL,
    callee_method   TEXT NOT NULL,
    resolved_id     INTEGER REFERENCES methods(id)
);

CREATE TABLE IF NOT EXISTS di_bindings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    interface_name  TEXT NOT NULL,
    concrete_class  TEXT NOT NULL,
    file_path       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS build_meta (
    key     TEXT PRIMARY KEY,
    value   TEXT
);

CREATE INDEX IF NOT EXISTS idx_methods_class
    ON methods(class_name);

CREATE INDEX IF NOT EXISTS idx_methods_class_method
    ON methods(class_name, method_name);

CREATE INDEX IF NOT EXISTS idx_calls_caller
    ON calls(caller_id);

CREATE INDEX IF NOT EXISTS idx_calls_callee_class
    ON calls(callee_class, callee_method);

CREATE INDEX IF NOT EXISTS idx_di_interface
    ON di_bindings(interface_name);

-- Maps field names to their declared types within a class
-- e.g. SampleConsolidationService._statusRepo -> IGroupStatusRepository
CREATE TABLE IF NOT EXISTS field_types (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    class_name  TEXT NOT NULL,
    field_name  TEXT NOT NULL,   -- raw name as in source: "_statusRepo"
    type_name   TEXT NOT NULL    -- declared type: "IGroupStatusRepository"
);

CREATE INDEX IF NOT EXISTS idx_field_types_class
    ON field_types(class_name, field_name);
"""


class GraphStore:

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def connect(self):
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.close()

    # ------------------------------------------------------------------ write

    def clear(self):
        """Drop all data. Called before a full rebuild."""
        self._conn.executescript("""
            DELETE FROM calls;
            DELETE FROM methods;
            DELETE FROM di_bindings;
            DELETE FROM build_meta;
        """)
        self._conn.commit()

    def insert_method(self, m: MethodNode) -> int:
        cur = self._conn.execute(
            """INSERT INTO methods
               (class_name, method_name, file_path, line_start, line_end, namespace)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (m.class_name, m.method_name, m.file_path,
             m.line_start, m.line_end, m.namespace),
        )
        self._conn.commit()
        return cur.lastrowid

    def insert_methods_bulk(self, methods: list[MethodNode]) -> dict[tuple, int]:
        """Insert many methods at once. Returns {(class, method, file) -> id}."""
        cur = self._conn.executemany(
            """INSERT INTO methods
               (class_name, method_name, file_path, line_start, line_end, namespace)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [(m.class_name, m.method_name, m.file_path,
              m.line_start, m.line_end, m.namespace)
             for m in methods],
        )
        self._conn.commit()

        # Rebuild id map
        rows = self._conn.execute(
            "SELECT id, class_name, method_name, file_path FROM methods"
        ).fetchall()
        return {(r["class_name"], r["method_name"], r["file_path"]): r["id"]
                for r in rows}

    def insert_calls_bulk(self, calls: list[CallEdge]):
        self._conn.executemany(
            """INSERT INTO calls (caller_id, callee_class, callee_method, resolved_id)
               VALUES (?, ?, ?, ?)""",
            [(c.caller_id, c.callee_class, c.callee_method, c.resolved_id)
             for c in calls],
        )
        self._conn.commit()

    def insert_field_types_bulk(self, field_types: list[dict]):
        """Store field name -> declared type mappings extracted from constructors."""
        self._conn.executemany(
            """INSERT INTO field_types (class_name, field_name, type_name)
               VALUES (?, ?, ?)""",
            [(f["class_name"], f["field_name"], f["type_name"])
             for f in field_types],
        )
        self._conn.commit()

    def insert_di_bindings_bulk(self, bindings: list[DIBinding]):
        self._conn.executemany(
            """INSERT INTO di_bindings (interface_name, concrete_class, file_path)
               VALUES (?, ?, ?)""",
            [(b.interface_name, b.concrete_class, b.file_path)
             for b in bindings],
        )
        self._conn.commit()

    def resolve_calls(self):
        """
        Pass 2: resolve call edges to concrete method IDs.

        Resolution chain:
          field_name (_statusRepo)
            -> field_types table -> interface name (IGroupStatusRepository)
            -> di_bindings table -> concrete class (GroupStatusRepository)
            -> methods table     -> method id
        """
        # Build interface -> concrete map from DI bindings
        bindings = self._conn.execute(
            "SELECT interface_name, concrete_class FROM di_bindings"
        ).fetchall()
        iface_map = {r["interface_name"]: r["concrete_class"] for r in bindings}

        # Build (class_name, field_name) -> type_name map from constructor params
        field_rows = self._conn.execute(
            "SELECT class_name, field_name, type_name FROM field_types"
        ).fetchall()
        # Key: (class_name, field_name_variants) -> type_name
        # Store multiple variants: "_statusRepo", "statusRepo", "StatusRepo"
        field_map: dict[tuple, str] = {}
        for r in field_rows:
            cls = r["class_name"]
            raw = r["field_name"]
            type_name = r["type_name"]
            for variant in _field_variants(raw):
                field_map[(cls, variant)] = type_name

        # Get all calls with their caller class context
        unresolved = self._conn.execute(
            """SELECT c.id, c.callee_class, c.callee_method, m.class_name as caller_class
               FROM calls c
               JOIN methods m ON m.id = c.caller_id
               WHERE c.resolved_id IS NULL"""
        ).fetchall()

        updates = []
        for row in unresolved:
            callee_class = row["callee_class"]
            caller_class = row["caller_class"]
            callee_method = row["callee_method"]

            # Case 1: empty callee_class = same-class call (AcquireLock(), FinalizeStatus())
            # Resolve directly within the caller's own class
            if not callee_class:
                method = self._conn.execute(
                    """SELECT id FROM methods
                       WHERE class_name = ? AND method_name = ?
                       LIMIT 1""",
                    (caller_class, callee_method),
                ).fetchone()
                if method:
                    updates.append((method["id"], row["id"]))
                continue

            # Case 2: field call (_statusRepo.SetStatus, _elimService.RunElimination)
            # Resolution chain: field_name -> interface -> concrete -> method id

            # Step 1: field name -> interface type (from constructor params)
            interface_name = field_map.get((caller_class, callee_class), callee_class)

            # Step 2: interface -> concrete class (from DI bindings)
            concrete = iface_map.get(interface_name, interface_name)

            # Step 3: concrete class + method name -> method id
            method = self._conn.execute(
                """SELECT id FROM methods
                   WHERE class_name = ? AND method_name = ?
                   LIMIT 1""",
                (concrete, callee_method),
            ).fetchone()

            if method:
                updates.append((method["id"], row["id"]))

        if updates:
            self._conn.executemany(
                "UPDATE calls SET resolved_id = ? WHERE id = ?",
                updates,
            )
            self._conn.commit()

        resolved_count = len(updates)
        total_count = len(unresolved)
        print(f"Resolver: {resolved_count}/{total_count} calls resolved")

    def set_meta(self, key: str, value: str):
        self._conn.execute(
            "INSERT OR REPLACE INTO build_meta (key, value) VALUES (?, ?)",
            (key, value),
        )
        self._conn.commit()

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM build_meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    # ------------------------------------------------------------------ read

    def get_method(self, class_name: str, method_name: str) -> MethodNode | None:
        row = self._conn.execute(
            """SELECT * FROM methods
               WHERE class_name = ? AND method_name = ?
               LIMIT 1""",
            (class_name, method_name),
        ).fetchone()
        if not row:
            return None
        return MethodNode(**dict(row))

    def get_callees(self, method_id: int) -> list[dict]:
        rows = self._conn.execute(
            """SELECT c.callee_class, c.callee_method, c.resolved_id,
                      m.file_path, m.line_start, m.line_end,
                      m.class_name as resolved_class_name,
                      m.method_name as resolved_method_name
               FROM calls c
               LEFT JOIN methods m ON m.id = c.resolved_id
               WHERE c.caller_id = ?""",
            (method_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_callers(self, method_id: int) -> list[dict]:
        rows = self._conn.execute(
            """SELECT m.class_name, m.method_name, m.file_path,
                      m.line_start, m.line_end, m.id
               FROM calls c
               JOIN methods m ON m.id = c.caller_id
               WHERE c.resolved_id = ?""",
            (method_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def find_methods_by_class(self, class_name: str) -> list[MethodNode]:
        rows = self._conn.execute(
            "SELECT * FROM methods WHERE class_name = ?",
            (class_name,),
        ).fetchall()
        return [MethodNode(**dict(r)) for r in rows]

    def find_class_fuzzy(self, partial_name: str) -> list[str]:
        """Find class names containing a substring. Used when exact name unknown."""
        rows = self._conn.execute(
            "SELECT DISTINCT class_name FROM methods WHERE class_name LIKE ?",
            (f"%{partial_name}%",),
        ).fetchall()
        return [r["class_name"] for r in rows]

    def stats(self) -> dict:
        return {
            "methods": self._conn.execute("SELECT COUNT(*) FROM methods").fetchone()[0],
            "calls": self._conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0],
            "resolved_calls": self._conn.execute(
                "SELECT COUNT(*) FROM calls WHERE resolved_id IS NOT NULL"
            ).fetchone()[0],
            "di_bindings": self._conn.execute(
                "SELECT COUNT(*) FROM di_bindings"
            ).fetchone()[0],
        }