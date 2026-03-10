"""
tests/test_parser_local.py

Validates the parser against the sample .cs file included in this repo.
Run this FIRST before pointing the parser at your real codebase.

    python tests/test_parser_local.py

Expected output:
  - SampleConsolidationService found with 4 methods
  - Execute() has callees: AcquireLock, RunElimination, FinalizeStatus, LogCompletion, LogFailure
  - FinalizeStatus() has callee: SetStatus
  - DI bindings: none in sample (registrations would be in a Module file)
"""

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from pathlib import Path
from graph.parser import parse_file, TREE_SITTER_AVAILABLE


def main():
    if not TREE_SITTER_AVAILABLE:
        print("tree-sitter not installed.")
        print("Run: pip install tree-sitter tree-sitter-c-sharp")
        print("Then re-run this test.")
        sys.exit(1)

    sample_path = Path(__file__).parent.parent / "sample" / "SampleConsolidationService.cs"
    if not sample_path.exists():
        print(f"Sample file not found: {sample_path}")
        sys.exit(1)

    print(f"Parsing: {sample_path}\n")
    methods, calls, bindings, field_types = parse_file(str(sample_path))

    print(f"Methods extracted: {len(methods)}")
    for m in methods:
        print(f"  {m.class_name}.{m.method_name}()  "
              f"[lines {m.line_start}-{m.line_end}]")

    print(f"\nCall edges extracted: {len(calls)}")
    for c in calls:
        print(f"  {c['class_name']}.{c['method_name']}  "
              f"-> {c['callee_class']}.{c['callee_method']}")

    print(f"\nDI bindings extracted: {len(bindings)}")
    for b in bindings:
        print(f"  {b.interface_name} -> {b.concrete_class}")

    print(f"\nField type mappings extracted: {len(field_types)}")
    for f in field_types:
        print(f"  {f['class_name']}.{f['field_name']} : {f['type_name']}")

    # Basic assertions
    errors = []

    method_names = {m.method_name for m in methods}
    expected_methods = {"Execute", "FinalizeStatus", "AcquireLock"}
    missing = expected_methods - method_names
    if missing:
        errors.append(f"Missing methods: {missing}")

    callee_methods = {c["callee_method"] for c in calls}
    expected_calls = {"RunElimination", "SetStatus", "LogCompletion", "AcquireLock"}
    missing_calls = expected_calls - callee_methods
    if missing_calls:
        errors.append(f"Missing call edges: {missing_calls}")

    print("\n" + "-" * 40)
    if errors:
        print("FAIL")
        for e in errors:
            print(f"  {e}")
        sys.exit(1)
    else:
        print("PASS - parser is working correctly")
        print("Next step: python build_graph.py")


if __name__ == "__main__":
    main()