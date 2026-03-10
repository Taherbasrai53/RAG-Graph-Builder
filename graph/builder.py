import time
from datetime import datetime
from graph.store import GraphStore, MethodNode, CallEdge, DIBinding
from graph.parser import parse_directory, TREE_SITTER_AVAILABLE


def _phase(label: str, step: int, total_steps: int = 5):
    print(f"\n[{step}/{total_steps}] {label}")
    print(f"      {'─' * 50}")


def _tick(message: str):
    print(f"      ✓ {message}")


def build(source_root: str, db_path: str, incremental: bool = False):
    started = time.time()

    with GraphStore(db_path) as store:

        _phase("Clearing existing graph", 1)
        store.clear()
        _tick("Database cleared")

        # ── Phase 2: Parse ────────────────────────────────────────
        _phase("Parsing .cs files (tree-sitter)", 2)
        t = time.time()
        methods, raw_calls, di_bindings, field_types = parse_directory(source_root)
        parse_elapsed = round(time.time() - t, 1)

        if not methods:
            print("\n  ERROR: No methods extracted.")
            print("  Check SOURCE_ROOT is correct and tree-sitter is installed.")
            return False

        _tick(f"Parsed in {parse_elapsed}s")
        _tick(f"{len(methods):,} methods found")
        _tick(f"{len(raw_calls):,} raw call edges found")
        _tick(f"{len(di_bindings):,} DI registrations found")
        _tick(f"{len(field_types):,} field type mappings found")

        # ── Phase 3: Seed SQLite ──────────────────────────────────
        _phase("Seeding SQLite database", 3)
        t = time.time()

        print(f"      → Inserting {len(di_bindings):,} DI bindings...", end=" ", flush=True)
        store.insert_di_bindings_bulk(di_bindings)
        print("done")

        print(f"      → Inserting {len(field_types):,} field type mappings...", end=" ", flush=True)
        store.insert_field_types_bulk(field_types)
        print("done")

        print(f"      → Inserting {len(methods):,} methods...", end=" ", flush=True)
        id_map = store.insert_methods_bulk(methods)
        print("done")

        # Convert raw calls to CallEdge using id map
        call_edges = []
        skipped = 0
        for rc in raw_calls:
            key = (rc["class_name"], rc["method_name"], rc["file_path"])
            caller_id = id_map.get(key)
            if caller_id is None:
                skipped += 1
                continue
            call_edges.append(CallEdge(
                caller_id=caller_id,
                callee_class=rc["callee_class"],
                callee_method=rc["callee_method"],
            ))

        print(f"      → Inserting {len(call_edges):,} call edges...", end=" ", flush=True)
        store.insert_calls_bulk(call_edges)
        print("done")

        if skipped:
            print(f"      ⚠ Skipped {skipped} calls (caller method not in id_map)")

        seed_elapsed = round(time.time() - t, 1)
        _tick(f"Database seeded in {seed_elapsed}s")

        # ── Phase 4: Resolve ──────────────────────────────────────
        _phase("Resolving interface calls to concrete methods", 4)
        t = time.time()
        store.resolve_calls()
        resolve_elapsed = round(time.time() - t, 1)
        _tick(f"Resolution complete in {resolve_elapsed}s")

        # ── Phase 5: Summary ──────────────────────────────────────
        _phase("Build summary", 5)
        store.set_meta("built_at", datetime.utcnow().isoformat())
        store.set_meta("source_root", source_root)
        store.set_meta("duration_seconds", str(round(time.time() - started, 1)))

        stats = store.stats()
        elapsed = round(time.time() - started, 1)
        resolution_rate = (
            round(stats['resolved_calls'] / stats['calls'] * 100)
            if stats['calls'] > 0 else 0
        )

        print(f"      {'─' * 50}")
        print(f"      Methods       : {stats['methods']:,}")
        print(f"      Call edges    : {stats['calls']:,}")
        print(f"      Resolved      : {stats['resolved_calls']:,}  ({resolution_rate}%)")
        print(f"      DI bindings   : {stats['di_bindings']:,}")
        print(f"      Total time    : {elapsed}s")
        print(f"      DB location   : {db_path}")
        print(f"      {'─' * 50}")

        if resolution_rate < 40:
            print(f"\n  ⚠  Resolution rate is {resolution_rate}%.")
            print(f"     This is normal if DI registrations are sparse or")
            print(f"     many calls go to external libraries (Entity Framework,")
            print(f"     AutoMapper, etc). Internal call chains will still work.")

        print(f"\n  Graph ready. Next step:")
        print(f"  python build_graph.py --query <ClassName>")
        print()

    return True