"""
build_graph.py

CLI to build or inspect the codebase graph.

Usage:
    python build_graph.py                    # build from SOURCE_ROOT in .env
    python build_graph.py --stats            # show graph statistics
    python build_graph.py --query ClassName  # inspect a class
    python build_graph.py --source C:/path   # override source root
"""

import argparse
import os
import sys
from dotenv import load_dotenv

load_dotenv()


def cmd_build(source_root: str, db_path: str):
    from graph.builder import build
    ok = build(source_root, db_path)
    if not ok:
        sys.exit(1)


def cmd_stats(db_path: str):
    from graph.store import GraphStore
    with GraphStore(db_path) as store:
        stats = store.stats()
        built_at = store.get_meta("built_at") or "unknown"
        source = store.get_meta("source_root") or "unknown"
        duration = store.get_meta("duration_seconds") or "unknown"

    print(f"\nGraph statistics")
    print(f"  Built at    : {built_at}")
    print(f"  Source      : {source}")
    print(f"  Duration    : {duration}s")
    print(f"  Methods     : {stats['methods']}")
    print(f"  Call edges  : {stats['calls']}")
    print(f"  Resolved    : {stats['resolved_calls']}")
    print(f"  DI bindings : {stats['di_bindings']}")
    if stats['calls'] > 0:
        rate = round(stats['resolved_calls'] / stats['calls'] * 100)
        print(f"  Resolution  : {rate}%")


def cmd_query(class_name: str, db_path: str):
    """
    Inspect a class: show its methods and their callees.
    This is the Phase 1 acceptance test.
    """
    from graph.query import GraphQuery

    with GraphQuery(db_path) as q:
        methods = q.find_entry_point(class_name)

        if not methods:
            print(f"No class found matching: {class_name}")
            return

        actual_class = methods[0]["class_name"]
        print(f"\nClass: {actual_class}")
        print(f"  {len(methods)} methods found\n")

        for m in methods:
            print(f"  {m['method_name']}()  [lines {m['line_start']}-{m['line_end']}]")
            callees = q.get_callees(actual_class, m["method_name"])
            if callees:
                for c in callees:
                    resolved = "resolved" if c["resolved"] else "unresolved"
                    print(f"    -> {c['callee_class']}.{c['callee_method']}()  [{resolved}]")
            print()


def cmd_body(class_name: str, method_name: str, db_path: str):
    """Show the actual source of a specific method."""
    from graph.query import GraphQuery

    with GraphQuery(db_path) as q:
        body = q.get_method_body(class_name, method_name)
        if not body:
            print(f"Method not found: {class_name}.{method_name}")
            return

        print(f"\n{body['class_name']}.{body['method_name']}()")
        print(f"  File: {body['file_path']}")
        print(f"  Lines: {body['line_start']}-{body['line_end']}")
        print(f"\n{body['source_lines']}")


def main():
    parser = argparse.ArgumentParser(description="Codebase graph builder")
    parser.add_argument("--source", type=str, help="Override SOURCE_ROOT")
    parser.add_argument("--db", type=str, help="Override GRAPH_DB_PATH")
    parser.add_argument("--stats", action="store_true", help="Show graph stats")
    parser.add_argument("--query", type=str, metavar="CLASS", help="Inspect a class")
    parser.add_argument("--body", nargs=2, metavar=("CLASS", "METHOD"),
                        help="Show method body")
    args = parser.parse_args()

    source_root = args.source or os.getenv("SOURCE_ROOT", "")
    db_path = args.db or os.getenv("GRAPH_DB_PATH", "./graph.db")

    if args.stats:
        cmd_stats(db_path)
    elif args.query:
        cmd_query(args.query, db_path)
    elif args.body:
        cmd_body(args.body[0], args.body[1], db_path)
    else:
        if not source_root:
            print("SOURCE_ROOT not set. Use --source or set it in .env")
            sys.exit(1)
        cmd_build(source_root, db_path)


if __name__ == "__main__":
    main()