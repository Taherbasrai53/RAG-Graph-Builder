"""
agent/traversal_agent.py

A test traversal agent that answers flow questions by navigating the codebase graph.

The agent runs a tool-use loop:
  1. LLM decides which tool to call next
  2. System executes the tool and returns results
  3. LLM updates its scratchpad and decides next step
  4. Repeat until LLM says it has enough to answer

Tools available to the LLM:
  - read_method(class, method)         → returns source lines of that method
  - get_callees(class, method)         → returns what that method calls
  - find_implementations(interface)    → returns all concrete classes implementing an interface
  - find_class(partial_name)           → fuzzy find a class by partial name
  - done(answer)                       → finish with a structured answer

Usage:
  python agent/traversal_agent.py --question "trace the flow from Execute to CTA calculation"
  python agent/traversal_agent.py  (uses default CTA question)
"""

import json
import os
import sys
import time
import argparse
from dotenv import load_dotenv

load_dotenv()
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from graph.query import GraphQuery

try:
    from groq import Groq
    GROQ_AVAILABLE = True
except ImportError:
    GROQ_AVAILABLE = False
    print("groq not installed. Run: pip install groq")


# ── Tool definitions sent to the LLM ─────────────────────────────────────────

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_method",
            "description": (
                "Read the source code of a specific method. "
                "Use this to understand what a method does, what conditions it checks, "
                "and what it calls. Only call this when you need to read the actual code."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "class_name": {"type": "string", "description": "Exact class name"},
                    "method_name": {"type": "string", "description": "Exact method name"},
                },
                "required": ["class_name", "method_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_callees",
            "description": (
                "Get the list of methods called by a specific method, without reading "
                "the full source. Use this to navigate the call graph efficiently — "
                "you can decide which callee to follow without reading everything."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "class_name": {"type": "string"},
                    "method_name": {"type": "string"},
                },
                "required": ["class_name", "method_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_implementations",
            "description": (
                "Find all concrete classes that implement a given interface. "
                "Use this when you encounter an interface type and need to know "
                "which concrete classes could be executing at runtime."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "interface_name": {
                        "type": "string",
                        "description": "The interface name, e.g. ISubConsolStepExecutor",
                    },
                },
                "required": ["interface_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_class",
            "description": (
                "Find a class by partial name when you don't know the exact name. "
                "Returns matching class names and their methods."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "partial_name": {
                        "type": "string",
                        "description": "Partial class name to search for, e.g. 'CTA' or 'Elimination'",
                    },
                },
                "required": ["partial_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resolve_field",
            "description": (
                "Resolve a field name (e.g. '_planBuilder', 'strategy') to its concrete class "
                "via the field_types and DI bindings tables. Use this when get_callees shows "
                "an [unresolved] call like 'fieldName.Method()' and you need the real class."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "class_name": {
                        "type": "string",
                        "description": "The class that owns the field",
                    },
                    "field_name": {
                        "type": "string",
                        "description": "The field name as it appears in source, e.g. '_statusRepo' or 'strategy'",
                    },
                },
                "required": ["class_name", "field_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_step_executors",
            "description": (
                "Find all concrete classes that implement a step executor interface "
                "(e.g. IConsolStepExecutor, ISubConsolStepExecutor). "
                "Use this when the flow goes through a strategy pattern where steps are "
                "registered implementations of an executor interface — the step type enum "
                "value (e.g. CTA, Journal, Reclass) tells you what each class does. "
                "Call this when you see strategy.BuildSteps() or a dictionary of step executors."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "interface_partial": {
                        "type": "string",
                        "description": "Partial interface name to search for, e.g. 'StepExecutor' or 'ConsolStep'",
                    },
                },
                "required": ["interface_partial"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "done",
            "description": (
                "Call this when you have enough information to answer the question. "
                "Provide a structured answer with the full flow you traced."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "flow_summary": {
                        "type": "string",
                        "description": "Clear prose summary of the flow traced",
                    },
                    "call_chain_json": {
                        "type": "string",
                        "description": 'JSON array of call chain steps e.g. ["ClassA.MethodA()", "ClassB.MethodB()"]',
                    },
                    "cta_locations_json": {
                        "type": "string",
                        "description": 'JSON array of CTA locations e.g. [{"class": "Foo", "method": "Bar", "notes": "..."}]',
                    },
                    "confidence": {
                        "type": "string",
                        "enum": ["high", "medium", "low"],
                    },
                    "gaps": {
                        "type": "string",
                        "description": "Comma-separated list of unresolved parts, or empty string",
                    },
                },
                "required": ["flow_summary", "call_chain_json", "confidence"],
            },
        },
    },
]


# ── Tool execution ────────────────────────────────────────────────────────────

def execute_tool(tool_name: str, args: dict, graph: GraphQuery) -> str:
    """Execute a tool call and return the result as a string for the LLM."""

    if tool_name == "read_method":
        result = graph.get_method_body(args["class_name"], args["method_name"])
        if not result:
            # Try fuzzy class match
            candidates = graph.find_entry_point(args["class_name"])
            if candidates:
                actual_class = candidates[0]["class_name"]
                result = graph.get_method_body(actual_class, args["method_name"])

        if not result:
            return f"Method not found: {args['class_name']}.{args['method_name']}()"

        return (
            f"// {result['class_name']}.{result['method_name']}() "
            f"[{result['file_path']} lines {result['line_start']}-{result['line_end']}]\n\n"
            f"{result['source_lines']}"
        )

    elif tool_name == "get_callees":
        callees = graph.get_callees(args["class_name"], args["method_name"])
        if not callees:
            return f"No callees found for {args['class_name']}.{args['method_name']}()"

        lines = [f"Methods called by {args['class_name']}.{args['method_name']}():"]
        for c in callees:
            receiver = c["callee_class"] or f"[same class: {args['class_name']}]"
            if c["resolved"] and c.get("resolved_class_name"):
                # Show both the field name AND the resolved concrete class
                # This is the key info the agent needs to follow the chain
                resolved_cls = c["resolved_class_name"]
                resolved_mth = c["resolved_method_name"] or c["callee_method"]
                lines.append(
                    f"  [RESOLVED] {receiver}.{c['callee_method']}()"
                    f"  =>  use get_callees({resolved_cls!r}, {resolved_mth!r})"
                )
            else:
                lines.append(f"  [unresolved] {receiver}.{c['callee_method']}()"
                             f"  =>  use resolve_field to find concrete class")
        return "\n".join(lines)

    elif tool_name == "find_implementations":
        iface = args["interface_name"]
        # Query DI bindings for this interface
        from graph.store import GraphStore
        db_path = os.getenv("GRAPH_DB_PATH", "./graph.db")
        with GraphStore(db_path) as store:
            rows = store._conn.execute(
                "SELECT concrete_class, file_path FROM di_bindings WHERE interface_name = ?",
                (iface,)
            ).fetchall()

        if not rows:
            # Try fuzzy match on interface name
            with GraphStore(db_path) as store:
                rows = store._conn.execute(
                    "SELECT concrete_class, file_path FROM di_bindings WHERE interface_name LIKE ?",
                    (f"%{iface}%",)
                ).fetchall()

        if not rows:
            return (
                f"No DI bindings found for {iface}.\n"
                f"This interface may not be registered in Autofac, or the registration "
                f"uses a pattern the scanner didn't capture.\n"
                f"Try find_class() with a partial name to locate implementors directly."
            )

        lines = [f"Concrete implementations of {iface}:"]
        for r in rows:
            # Get methods for this class
            methods = graph.find_entry_point(r["concrete_class"])
            method_names = [m["method_name"] for m in methods[:5]]
            lines.append(f"  {r['concrete_class']}")
            lines.append(f"    File: {r['file_path']}")
            lines.append(f"    Methods: {', '.join(method_names)}")
        return "\n".join(lines)

    elif tool_name == "find_class":
        partial = args["partial_name"]
        results = graph.find_entry_point(partial)
        if not results:
            return f"No class found matching: {partial}"

        # Group by class
        classes: dict[str, list] = {}
        for r in results:
            classes.setdefault(r["class_name"], []).append(r["method_name"])

        lines = [f"Classes matching '{partial}':"]
        for class_name, methods in list(classes.items())[:10]:
            lines.append(f"  {class_name}")
            lines.append(f"    Methods: {', '.join(methods[:6])}")
        return "\n".join(lines)

    elif tool_name == "find_step_executors":
        partial = args["interface_partial"]
        from graph.store import GraphStore
        db_path = os.getenv("GRAPH_DB_PATH", "./graph.db")

        with GraphStore(db_path) as store:
            # Find all interfaces matching the partial name
            iface_rows = store._conn.execute(
                "SELECT DISTINCT interface_name, concrete_class, file_path FROM di_bindings "
                "WHERE interface_name LIKE ?",
                (f"%{partial}%",)
            ).fetchall()

            # Also search by concrete class name in case interface isn't registered
            class_rows = store._conn.execute(
                "SELECT DISTINCT class_name FROM methods WHERE class_name LIKE ?",
                (f"%{partial.replace('I', '')}%",)
            ).fetchall()

        if not iface_rows and not class_rows:
            return (
                f"No step executor implementations found for '{partial}'.\n"
                f"Try find_class() with keywords like 'Executor', 'Step', 'Consol'."
            )

        lines = [f"Step executor implementations matching '{partial}':"]
        seen = set()
        for r in iface_rows:
            concrete = r["concrete_class"]
            if concrete in seen:
                continue
            seen.add(concrete)
            methods = graph.find_entry_point(concrete)
            method_names = [m["method_name"] for m in methods[:8]]
            lines.append(f"\n  [{r['interface_name']}]")
            lines.append(f"  Concrete: {concrete}")
            lines.append(f"  File    : {r['file_path']}")
            lines.append(f"  Methods : {', '.join(method_names)}")

        if class_rows and not seen:
            lines.append("\n  (Found by class name search, no DI binding):")
            for r in class_rows[:10]:
                cls = r["class_name"]
                methods = graph.find_entry_point(cls)
                method_names = [m["method_name"] for m in methods[:6]]
                lines.append(f"  {cls} → Methods: {', '.join(method_names)}")

        return "\n".join(lines)

    elif tool_name == "resolve_field":
        # Given a class and field name, find what interface/concrete type it resolves to
        class_name = args["class_name"]
        field_name = args["field_name"]
        from graph.store import GraphStore
        db_path = os.getenv("GRAPH_DB_PATH", "./graph.db")

        with GraphStore(db_path) as store:
            # Try exact and variant matches
            from graph.store import _field_variants
            variants = _field_variants(field_name)
            rows = []
            for v in variants:
                rows = store._conn.execute(
                    "SELECT field_name, type_name FROM field_types WHERE class_name=? AND field_name=?",
                    (class_name, v)
                ).fetchall()
                if rows:
                    break

            if not rows:
                # Try without class restriction — field might be in a parent
                rows = store._conn.execute(
                    "SELECT class_name, field_name, type_name FROM field_types WHERE field_name LIKE ?",
                    (f"%{field_name.lstrip('_')}%",)
                ).fetchall()

            if not rows:
                return (
                    f"Field '{field_name}' not found in class '{class_name}'.\n"
                    f"Hint: check the constructor of {class_name} using read_method."
                )

            interface_name = rows[0]["type_name"] if "type_name" in rows[0].keys() else rows[0][2]

            # Now find concrete implementation
            concrete_rows = store._conn.execute(
                "SELECT concrete_class, file_path FROM di_bindings WHERE interface_name=?",
                (interface_name,)
            ).fetchall()

            if not concrete_rows:
                return (
                    f"Field '{field_name}' is of type '{interface_name}'\n"
                    f"No DI binding found for {interface_name}.\n"
                    f"Try: find_class with a partial name from '{interface_name}'"
                )

            lines = [f"Field '{field_name}' in {class_name}:"]
            lines.append(f"  Interface : {interface_name}")
            for r in concrete_rows:
                lines.append(f"  Concrete  : {r['concrete_class']}")
                lines.append(f"  File      : {r['file_path']}")
                # Show methods of concrete class
                methods = graph.find_entry_point(r["concrete_class"])
                method_names = [m["method_name"] for m in methods[:8]]
                lines.append(f"  Methods   : {', '.join(method_names)}")
            return "\n".join(lines)

    elif tool_name == "done":
        return "__DONE__"

    return f"Unknown tool: {tool_name}"


# ── System prompt ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a codebase traversal agent for a C# EPM application (HostAnalytics EPM SubConsolidation).
You have a pre-built call graph. Each response must be ONLY a valid JSON object — no prose, no markdown.

═══════════════════════════════════════════════════════
TOOLS
═══════════════════════════════════════════════════════

{"tool": "get_callees", "args": {"class_name": "Foo", "method_name": "Bar"}}
  → What does Foo.Bar() call? Use this to navigate without reading code.
  → Returns [RESOLVED] (concrete class known) or [unresolved] (field name only).

{"tool": "read_method", "args": {"class_name": "Foo", "method_name": "Bar"}}
  → Read actual source of a method. Use ONLY when you need to understand logic, not just structure.

{"tool": "resolve_field", "args": {"class_name": "Foo", "field_name": "_repo"}}
  → Resolves a field name → interface → concrete class via DI bindings.
  → Always call this when get_callees shows "[unresolved] fieldName.Method()".

{"tool": "find_implementations", "args": {"interface_name": "IConsolStepExecutor"}}
  → Returns all concrete classes registered for an interface in Autofac.

{"tool": "find_step_executors", "args": {"interface_partial": "StepExecutor"}}
  → Finds all IConsolStepExecutor implementations by partial interface name.

{"tool": "find_class", "args": {"partial_name": "Journal"}}
  → Fuzzy class name search. Use when you don't know the exact class name.

{"tool": "done", "args": {"flow_summary": "...", "call_chain_json": "[\"A.B()\"]", "cta_locations_json": "[{\"class\": \"X\", \"method\": \"Y\", \"notes\": \"...\"}]", "confidence": "high", "gaps": ""}}
  → Finish and return your answer.

═══════════════════════════════════════════════════════
CODEBASE FACTS — READ THIS CAREFULLY
═══════════════════════════════════════════════════════

The SubConsolidation process works like this:

  SubConsolProcessExecutionService.Execute()
    └─ planBuilder.Build(context)              [planBuilder = ISubConsolExecutionPlanBuilder]
         └─ SubConsolExecutionPlanBuilder.Build()
              ├─ GetStrategy(context)
              │    ├─ if standalone  → StandaloneConsolExecutorPlanStrategy
              │    └─ if premium     → SubConsolPremiumExecutorPlanStrategy
              └─ strategy.BuildSteps(context)
                   └─ returns ordered list of IConsolStepExecutor objects
                        └─ each executor's Execute() does one step of the process

ALL STEPS are implementations of IConsolStepExecutor. The full registered list is:
  ExecutionPlanLogStepExecutor, ValidationPlanStepExecutor, CalcCubePartitionClearStepExecutor,
  DynamicJournalLCPostingStepExecutor, DynamicJournalCCPostingStepExecutor,
  StandaloneRollforwardStepExecutor, CopiedStandaloneRollforwardStepExecutor,
  StandaloneNonCcCalcStepExecutor, CurrencyConversionStepExecutor,
  ReportingCurrencyConversionStepExecutor, InterimCurrencyConversionStepExecutor,
  StandaloneCcCalcStepExecutor, EliminationStepExecutor, DataPullStepExecutor,
  PostProcessStepExecutor, ClearGroupDataStepExecutor, ClearGroupDataSCPremiumStepExecutor,
  ClearNoGroupDataStepExecutor, DataPushComputationStepExecutor, StandaloneDataCopyStepExecutor,
  StandaloneDataCopyNonCcCalcStepExecutor, StandaloneDataCopyCcCalcStepExecutor,
  DataPushStepExecutor, GroupRollforwardStepExecutor, StandaloneDataCopyCcStepExecutor,
  StandaloneDataCopyRcStepExecutor, EliminationPremiumStepExecutor

IMPORTANT: There is NO class named "CTA" or "CtaExecutor". 
CTA (Consolidation Trial Adjustment) logic is INSIDE one of the executors above.
It will appear as a downstream call from one of their Execute() methods.

═══════════════════════════════════════════════════════
EXACT ALGORITHM TO FOLLOW FOR CTA QUESTIONS
═══════════════════════════════════════════════════════

PHASE 1 — Trace the top-level flow (3 steps):
  Step 1: get_callees('SubConsolProcessExecutionService', 'Execute')
  Step 2: get_callees('SubConsolExecutionPlanBuilder', 'Build')
  Step 3: read_method('StandaloneConsolExecutorPlanStrategy', 'BuildSteps')
          AND read_method('SubConsolPremiumExecutorPlanStrategy', 'BuildSteps')
          → This tells you WHICH executors run and in WHAT ORDER for each strategy.

PHASE 2 — Find CTA (systematic, not guessing):
  For each executor that sounds relevant (Elimination, Calc, CurrencyConversion, PostProcess):
    Step A: get_callees('<ExecutorClass>', 'Execute')
    Step B: If a callee is [unresolved], call resolve_field to get the concrete class
    Step C: If a callee's name contains 'Cta', 'TrialAdjust', 'Adjust', 'Elimination', 'Calc'
            → call get_callees on THAT class too, then read_method if needed

PHASE 3 — Report:
  Once you find the class/method doing CTA calculation, call done() with:
  - The full call chain from Execute() down to CTA
  - Which strategy (Standalone vs Premium) includes it
  - All locations where CTA is computed

═══════════════════════════════════════════════════════
RULES
═══════════════════════════════════════════════════════
1. NEVER guess or invent class/method names. Only use names from tool results.
2. For [unresolved] calls: always call resolve_field before proceeding.
3. Skip obviously unrelated executors: DataPull, DataPush, ClearGroupData, Log, Validation.
4. get_callees before read_method — only read source when you need to understand logic.
5. Call done() by step 25 even if incomplete — report gaps honestly.
"""


def _call_llm_with_retry(client, model: str, messages: list, max_tokens: int, temperature: float, max_retries: int = 4):
    """Call the LLM with exponential backoff on rate limit errors."""
    import groq
    delay = 30
    for attempt in range(max_retries):
        try:
            return client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        except groq.RateLimitError as e:
            if attempt == max_retries - 1:
                raise
            # Parse wait time from error message if available
            msg = str(e)
            wait = delay
            if "Please try again in" in msg:
                try:
                    # e.g. "Please try again in 30m20.447999999s"
                    part = msg.split("Please try again in")[1].split(".")[0]
                    minutes = 0
                    seconds = 0
                    if "m" in part:
                        minutes = int(part.split("m")[0].strip())
                        seconds = int(part.split("m")[1].replace("s", "").strip() or "0")
                    elif "s" in part:
                        seconds = int(part.replace("s", "").strip())
                    wait = min(minutes * 60 + seconds + 5, 300)  # cap at 5 min
                except Exception:
                    pass
            print(f"\n  ⚠ Rate limit hit. Waiting {wait}s before retry (attempt {attempt+1}/{max_retries})...")
            time.sleep(wait)
            delay *= 2


# ── Main agent loop ───────────────────────────────────────────────────────────

def run_agent(question: str, db_path: str, max_steps: int = 20, verbose: bool = True):
    if not GROQ_AVAILABLE:
        print("Groq not installed. Run: pip install groq")
        return

    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        print("GROQ_API_KEY not set in .env")
        return

    client = Groq(api_key=api_key)
    model = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")

    with GraphQuery(db_path) as graph:
        messages = [
            {"role": "user", "content": question}
        ]

        print(f"\n{'='*60}")
        print(f"Question: {question}")
        print(f"{'='*60}\n")

        step = 0
        final_answer = None

        last_tools = []  # track recent tool calls to detect loops

        while step < max_steps:
            step += 1

            if verbose:
                print(f"[Step {step}] Thinking...", end=" ", flush=True)

            # If agent seems stuck in a loop, nudge it
            nudge = ""
            if len(last_tools) >= 3 and len(set(last_tools[-3:])) == 1:
                nudge = "\n\nYou seem to be repeating the same tool. Try a different approach or call done() with what you have so far."

            if nudge and messages and messages[-1]["role"] == "user":
                messages[-1]["content"] += nudge

            response = _call_llm_with_retry(
                client,
                model=model,
                messages=[{"role": "system", "content": SYSTEM_PROMPT}] + messages,
                max_tokens=1000,
                temperature=0.1,
            )

            raw = response.choices[0].message.content.strip()
            messages.append({"role": "assistant", "content": raw})

            # Parse the JSON action the LLM returned
            try:
                # Strip markdown code fences if present
                cleaned = raw
                if "```" in cleaned:
                    cleaned = cleaned.split("```")[1]
                    if cleaned.startswith("json"):
                        cleaned = cleaned[4:]
                action = json.loads(cleaned.strip())
            except Exception:
                if verbose:
                    print(f"\n  [parse error] Raw response:\n{raw[:400]}")
                # Ask LLM to retry with correct format
                messages.append({
                    "role": "user",
                    "content": "Your response was not valid JSON. Please respond with ONLY a JSON object in the exact format specified."
                })
                continue

            tool_name = action.get("tool")
            args = action.get("args", {})
            last_tools.append(tool_name)
            if len(last_tools) > 6:
                last_tools.pop(0)

            if verbose:
                arg_str = ", ".join(f"{k}={repr(v)}" for k, v in args.items())
                print(f"{tool_name}({arg_str})")

            if tool_name == "done":
                final_answer = args
                break

            result = execute_tool(tool_name, args, graph)

            if verbose:
                preview = result[:400] + "..." if len(result) > 400 else result
                print(f"  → {preview}\n")

            # Feed result back as user message
            messages.append({
                "role": "user",
                "content": f"Tool result for {tool_name}:\n{result}"
            })

            if final_answer:
                break

        # ── Print final answer ────────────────────────────────────
        print(f"\n{'='*60}")
        print("TRAVERSAL RESULT")
        print(f"{'='*60}\n")

        if final_answer:
            print(f"Confidence: {final_answer.get('confidence', 'unknown').upper()}\n")

            print("Flow Summary:")
            print(f"  {final_answer.get('flow_summary', 'No summary')}\n")

            try:
                call_chain = json.loads(final_answer.get("call_chain_json", "[]"))
            except Exception:
                call_chain = []
            if call_chain:
                print("Call Chain:")
                for i, step_name in enumerate(call_chain):
                    prefix = "  └─" if i == len(call_chain) - 1 else "  ├─"
                    print(f"{prefix} {step_name}")
                print()

            try:
                cta_locations = json.loads(final_answer.get("cta_locations_json", "[]"))
            except Exception:
                cta_locations = []
            if cta_locations:
                print("CTA Calculation Locations:")
                for loc in cta_locations:
                    cls = loc.get("class") or loc.get("class_name", "?")
                    mth = loc.get("method") or loc.get("method_name", "?")
                    print(f"  • {cls}.{mth}()")
                    if loc.get("notes"):
                        print(f"    {loc['notes']}")
                print()

            gaps_str = final_answer.get("gaps", "")
            if gaps_str:
                print("Gaps / Unresolved:")
                for gap in gaps_str.split(","):
                    gap = gap.strip()
                    if gap:
                        print(f"  ⚠ {gap}")
        else:
            print("Agent did not produce a final answer within the step limit.")
            print("Last agent message:")
            for m in reversed(messages):
                if m["role"] == "assistant" and m.get("content"):
                    print(m["content"])
                    break

        print(f"\nSteps used: {step}/{max_steps}")
        return final_answer


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Codebase traversal agent")
    parser.add_argument(
        "--question", "-q",
        default=(
            "Trace the complete flow of the SubConsolidation consolidation process "
            "starting from SubConsolProcessExecutionService.Execute(). "
            "I want to know: what steps are executed, and specifically where does "
            "CTA (Consolidation Trial Adjustment) calculation happen? "
            "List all the places in the code where CTA is calculated."
        ),
        help="The flow question to answer"
    )
    parser.add_argument("--db", default=os.getenv("GRAPH_DB_PATH", "./graph.db"))
    parser.add_argument("--max-steps", type=int, default=30)
    parser.add_argument("--quiet", action="store_true", help="Only show final answer")
    args = parser.parse_args()

    run_agent(
        question=args.question,
        db_path=args.db,
        max_steps=args.max_steps,
        verbose=not args.quiet,
    )


if __name__ == "__main__":
    main()