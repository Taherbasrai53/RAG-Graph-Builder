"""
tests/test_graph.py

Phase 1 acceptance test.

Run after building the graph:
    python build_graph.py
    python tests/test_graph.py --class SubConsolProcessExecutionService

This test validates that the graph accurately reflects the real codebase.
You verify the output manually against the actual source file.
Do not move to Phase 2 until this passes with >80% accuracy.
"""

import argparse
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from dotenv import load_dotenv
load_dotenv()

from graph.query import GraphQuery


def run_test(class_name: str, db_path: str, method_name: str | None = None):
    print(f"\nPhase 1 acceptance test")
    print(f"  Class  : {class_name}")
    print(f"  Method : {method_name or '(all)'}")
    print(f"  DB     : {db_path}\n")

    with GraphQuery(db_path) as q:
        if not q.is_ready():
            print("Graph is empty. Run: python build_graph.py")
            return

        # Find the class
        methods = q.find_entry_point(class_name)
        if not methods:
            print(f"Class not found: {class_name}")
            print("Try a partial name — the query supports fuzzy matching.")
            return

        actual_class = methods[0]["class_name"]
        print(f"Found class: {actual_class} ({len(methods)} methods)\n")

        if method_name:
            # Test one specific method in detail
            _test_method(q, actual_class, method_name)
        else:
            # Show all methods with their callees
            for m in methods:
                _test_method(q, actual_class, m["method_name"])
                print()


def _test_method(q: GraphQuery, class_name: str, method_name: str):
    print(f"  {class_name}.{method_name}()")

    # Get method body
    body = q.get_method_body(class_name, method_name)
    if body:
        print(f"    Lines    : {body['line_start']}-{body['line_end']} "
              f"({body['line_count']} lines)")
        print(f"    File     : {body['file_path']}")
        # Show first 5 lines as a preview
        preview_lines = body["source_lines"].splitlines()[:5]
        for line in preview_lines:
            print(f"    | {line}")
        if body["line_count"] > 5:
            print(f"    | ... ({body['line_count'] - 5} more lines)")
    else:
        print(f"    [body not found]")

    # Get callees
    callees = q.get_callees(class_name, method_name)
    resolved = [c for c in callees if c["resolved"]]
    unresolved = [c for c in callees if not c["resolved"]]

    print(f"    Callees  : {len(callees)} total, "
          f"{len(resolved)} resolved, {len(unresolved)} unresolved")

    for c in callees[:10]:  # show up to 10
        status = "ok" if c["resolved"] else "?"
        print(f"    [{status}] {c['callee_class']}.{c['callee_method']}()")

    if len(callees) > 10:
        print(f"    ... and {len(callees) - 10} more")

    # Get callers
    callers = q.get_callers(class_name, method_name)
    print(f"    Callers  : {len(callers)}")
    for c in callers[:5]:
        print(f"    <- {c['class_name']}.{c['method_name']}()")


def main():
    parser = argparse.ArgumentParser(description="Phase 1 acceptance test")
    parser.add_argument("--class", dest="class_name", required=True,
                        help="Class to inspect (exact or partial name)")
    parser.add_argument("--method", dest="method_name",
                        help="Specific method to test (optional)")
    parser.add_argument("--db", default=os.getenv("GRAPH_DB_PATH", "./graph.db"))
    args = parser.parse_args()

    run_test(args.class_name, args.db, args.method_name)


if __name__ == "__main__":
    main()