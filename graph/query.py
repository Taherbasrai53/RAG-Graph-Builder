from pathlib import Path
from graph.store import GraphStore, MethodNode


class GraphQuery:

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._store: GraphStore | None = None

    def connect(self):
        self._store = GraphStore(self.db_path)
        self._store.connect()

    def close(self):
        if self._store:
            self._store.close()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.close()


    def get_method_body(self, class_name: str, method_name: str) -> dict | None:

        method = self._store.get_method(class_name, method_name)
        if not method:
            return None

        source = self._read_lines(method.file_path, method.line_start, method.line_end)
        return {
            "class_name": method.class_name,
            "method_name": method.method_name,
            "file_path": method.file_path,
            "line_start": method.line_start,
            "line_end": method.line_end,
            "source_lines": source,
            "line_count": method.line_end - method.line_start + 1,
        }

    def get_callees(self, class_name: str, method_name: str) -> list[dict]:

        method = self._store.get_method(class_name, method_name)
        if not method:
            return []

        raw = self._store.get_callees(method.id)
        return [
            {
                "callee_class": r["callee_class"],
                "callee_method": r["callee_method"],
                "resolved": r["resolved_id"] is not None,
                "resolved_class_name": r["resolved_class_name"],
                "resolved_method_name": r["resolved_method_name"],
                "file_path": r["file_path"],
                "line_start": r["line_start"],
            }
            for r in raw
        ]

    def get_callers(self, class_name: str, method_name: str) -> list[dict]:
        method = self._store.get_method(class_name, method_name)
        if not method:
            return []

        raw = self._store.get_callers(method.id)
        return [
            {
                "class_name": r["class_name"],
                "method_name": r["method_name"],
                "file_path": r["file_path"],
                "line_start": r["line_start"],
            }
            for r in raw
        ]

    def find_entry_point(self, class_name: str) -> list[dict]:

        methods = self._store.find_methods_by_class(class_name)

        if not methods:
            candidates = self._store.find_class_fuzzy(class_name)
            if candidates:
                methods = self._store.find_methods_by_class(candidates[0])

        return [
            {
                "class_name": m.class_name,
                "method_name": m.method_name,
                "file_path": m.file_path,
                "line_start": m.line_start,
                "line_end": m.line_end,
            }
            for m in methods
        ]

    def get_spanning_tree(
        self,
        class_name: str,
        method_name: str,
        depth: int = 3,
    ) -> dict:

        method = self._store.get_method(class_name, method_name)
        if not method:
            return {}

        return {
            "root": {
                "class_name": method.class_name,
                "method_name": method.method_name,
                "file_path": method.file_path,
            },
            "callees": self._expand_callees(method.id, depth, visited=set()),
            "callers": self.get_callers(class_name, method_name),
        }

    def is_ready(self) -> bool:
        try:
            stats = self._store.stats()
            return stats["methods"] > 0
        except Exception:
            return False

    def stats(self) -> dict:
        return self._store.stats()


    def _expand_callees(self, method_id: int, depth: int, visited: set) -> list[dict]:
        if depth == 0 or method_id in visited:
            return []
        visited.add(method_id)

        raw = self._store.get_callees(method_id)
        result = []
        for r in raw:
            entry = {
                "callee_class": r["callee_class"],
                "callee_method": r["callee_method"],
                "resolved": r["resolved_id"] is not None,
                "file_path": r["file_path"],
            }
            if r["resolved_id"] and r["resolved_id"] not in visited:
                entry["callees"] = self._expand_callees(
                    r["resolved_id"], depth - 1, visited
                )
            result.append(entry)
        return result

    @staticmethod
    def _read_lines(file_path: str, line_start: int, line_end: int) -> str:
        """Read specific lines from a file. line numbers are 1-based."""
        try:
            path = Path(file_path)
            if not path.exists():
                return f"[File not found: {file_path}]"

            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(0, line_start - 1)
            end = min(len(lines), line_end)
            extracted = lines[start:end]
            return "\n".join(extracted)

        except Exception as e:
            return f"[Read error: {e}]"