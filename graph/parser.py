"""
graph/parser.py

Parses C# source files using tree-sitter.
Extracts method nodes, call edges, and DI bindings.

Two passes:
  Pass 1 (this file): parse every .cs file, extract raw data
  Pass 2 (store.resolve_calls): resolve interface calls to concrete methods
"""

from pathlib import Path
from graph.store import MethodNode, CallEdge, DIBinding

try:
    import tree_sitter_c_sharp as tscsharp
    from tree_sitter import Language, Parser
    CSHARP_LANGUAGE = Language(tscsharp.language())
    _parser = Parser(CSHARP_LANGUAGE)
    TREE_SITTER_AVAILABLE = True
except ImportError:
    TREE_SITTER_AVAILABLE = False
    print("Warning: tree-sitter not installed. Run: pip install tree-sitter tree-sitter-c-sharp")


# Files and directories to skip during parsing
SKIP_DIRS = {
    "bin", "obj", ".git", "node_modules", "packages",
    ".vs", "TestResults", "Migrations", "Generated",
}
SKIP_FILES = {
    ".Designer.cs", ".g.cs", ".g.i.cs",  # auto-generated
}


# ------------------------------------------------------------------ public API

def parse_file(file_path: str) -> tuple[list[MethodNode], list[dict], list[DIBinding]]:
    """
    Parse one .cs file.

    Returns:
        methods     : list of MethodNode (no IDs yet)
        raw_calls   : list of {class_name, method_name, callee_class, callee_method}
        di_bindings : list of DIBinding
        field_types : list of {class_name, field_name, type_name}
    """
    if not TREE_SITTER_AVAILABLE:
        return [], [], []

    path = Path(file_path)
    if not path.exists():
        return [], [], []

    source = path.read_bytes()
    tree = _parser.parse(source)
    source_str = source.decode("utf-8", errors="replace")
    lines = source_str.splitlines()

    extractor = _FileExtractor(file_path, lines, tree.root_node)
    methods, calls, bindings, field_types = extractor.extract()
    return methods, calls, bindings, field_types


def parse_directory(
    source_root: str,
    progress: bool = True,
) -> tuple[list[MethodNode], list[dict], list[DIBinding]]:
    """
    Walk source_root recursively and parse all .cs files.
    Returns accumulated methods, raw_calls, di_bindings across all files.
    """
    root = Path(source_root)
    all_methods: list[MethodNode] = []
    all_calls: list[dict] = []
    all_bindings: list[DIBinding] = []
    all_field_types: list[dict] = []

    cs_files = _collect_cs_files(root)
    total = len(cs_files)
    print(f"Parser: found {total} .cs files to parse")

    for i, file_path in enumerate(cs_files):
        if progress and i % 50 == 0:
            print(f"  Parsing {i}/{total}...")

        try:
            methods, calls, bindings, field_types = parse_file(str(file_path))
            all_methods.extend(methods)
            all_calls.extend(calls)
            all_bindings.extend(bindings)
            all_field_types.extend(field_types)
        except Exception as e:
            print(f"  Parse error in {file_path.name}: {e}")
            continue

    print(f"Parser: extracted {len(all_methods)} methods, "
          f"{len(all_calls)} calls, {len(all_bindings)} DI bindings, "
          f"{len(all_field_types)} field type mappings")

    return all_methods, all_calls, all_bindings, all_field_types


# ------------------------------------------------------------------ internals

def _collect_cs_files(root: Path) -> list[Path]:
    files = []
    for f in root.rglob("*.cs"):
        # Skip ignored directories
        if any(skip in f.parts for skip in SKIP_DIRS):
            continue
        # Skip auto-generated files
        if any(f.name.endswith(suffix) for suffix in SKIP_FILES):
            continue
        files.append(f)
    return sorted(files)


class _FileExtractor:
    """
    Walks the AST of one file and extracts methods, calls, DI bindings.
    """

    def __init__(self, file_path: str, lines: list[str], root_node):
        self.file_path = file_path
        self.lines = lines
        self.root = root_node
        self.namespace = ""
        self.methods: list[MethodNode] = []
        self.raw_calls: list[dict] = []
        self.di_bindings: list[DIBinding] = []
        self.field_types: list[dict] = []  # {class_name, field_name, type_name}

    def extract(self):
        self.namespace = self._extract_namespace(self.root)
        self._walk_classes(self.root)
        return self.methods, self.raw_calls, self.di_bindings, self.field_types

    def _extract_namespace(self, node) -> str:
        for child in node.children:
            if child.type in ("namespace_declaration", "file_scoped_namespace_declaration"):
                for c in child.children:
                    if c.type in ("qualified_name", "identifier"):
                        return self._node_text(c)
        return ""

    def _walk_classes(self, node):
        for child in node.children:
            if child.type in ("class_declaration", "struct_declaration"):
                class_name = self._get_identifier(child)
                if class_name:
                    self._walk_methods(child, class_name)
            elif child.type == "namespace_declaration":
                self._walk_classes(child)
            elif child.type == "declaration_list":
                self._walk_classes(child)

    def _walk_methods(self, class_node, class_name: str):
        for child in class_node.children:
            if child.type == "declaration_list":
                for member in child.children:
                    if member.type in (
                        "method_declaration",
                        "constructor_declaration",
                        "local_function_statement",
                    ):
                        self._extract_method(member, class_name)
                    # Scan for DI registrations in any method
                    self._scan_di_registrations(member, class_name)

    def _extract_method(self, node, class_name: str):
        method_name = self._get_identifier(node)
        if not method_name:
            return

        line_start = node.start_point[0] + 1
        line_end = node.end_point[0] + 1

        m = MethodNode(
            id=None,
            class_name=class_name,
            method_name=method_name,
            file_path=self.file_path,
            line_start=line_start,
            line_end=line_end,
            namespace=self.namespace,
        )
        self.methods.append(m)

        # For constructors: extract parameter types to build field->type map
        if node.type == "constructor_declaration":
            self._extract_constructor_params(node, class_name)

        # Extract calls within this method body
        body = self._find_child_by_type(node, "block")
        if body:
            calls = self._extract_calls(body)
            for callee_class, callee_method in calls:
                self.raw_calls.append({
                    "class_name": class_name,
                    "method_name": method_name,
                    "file_path": self.file_path,
                    "callee_class": callee_class,
                    "callee_method": callee_method,
                })

    def _extract_constructor_params(self, node, class_name: str):
        """
        Extract constructor parameter types and map them to field names.
        
        For a constructor like:
            public MyService(IStatusRepo statusRepo, IElimService elimService)
        
        We store:
            class_name=MyService, field_name=_statusRepo, type_name=IStatusRepo
            class_name=MyService, field_name=statusRepo,  type_name=IStatusRepo
        
        Then within the constructor body we also look for assignments like:
            _statusRepo = statusRepo;  -- maps field name to param name/type
        """
        param_list = self._find_child_by_type(node, "parameter_list")
        if not param_list:
            return

        # Extract (type, name) pairs from parameters
        params = []
        for child in param_list.children:
            if child.type == "parameter":
                type_node = None
                name_node = None
                for c in child.children:
                    if c.type in ("identifier", "generic_name", "qualified_name",
                                  "predefined_type", "nullable_type"):
                        if type_node is None:
                            type_node = c
                        else:
                            name_node = c
                    elif c.type == "identifier" and name_node is None and type_node is not None:
                        name_node = c

                # Simpler: first identifier = type, last identifier = name
                identifiers = [c for c in child.children if c.type == "identifier"]
                if len(identifiers) >= 2:
                    type_name = self._node_text(identifiers[0])
                    param_name = self._node_text(identifiers[-1])
                    params.append((type_name, param_name))
                    # Store both param name and underscore-prefixed field name
                    self.field_types.append({
                        "class_name": class_name,
                        "field_name": param_name,
                        "type_name": type_name,
                    })
                    self.field_types.append({
                        "class_name": class_name,
                        "field_name": f"_{param_name}",
                        "type_name": type_name,
                    })

    def _extract_calls(self, node) -> list[tuple[str, str]]:
        """
        Recursively find all invocation_expression nodes.
        Returns list of (callee_class, callee_method) tuples.
        callee_class may be empty if we can not determine the receiver.
        """
        calls = []
        self._find_invocations(node, calls)
        return calls

    def _find_invocations(self, node, result: list):
        if node.type == "invocation_expression":
            callee_class, callee_method = self._parse_invocation(node)
            if callee_method:
                result.append((callee_class, callee_method))

        for child in node.children:
            self._find_invocations(child, result)

    def _parse_invocation(self, node) -> tuple[str, str]:
        """
        Parse an invocation_expression node.
        Handles: obj.Method(), _field.Method(), this.Method(), Method()

        Returns (receiver_raw, method_name) where receiver_raw is the
        field/variable name exactly as written in source (e.g. "_statusRepo").
        The resolver pass maps these to concrete types via constructor params.
        """
        func_node = node.children[0] if node.children else None
        if not func_node:
            return "", ""

        if func_node.type == "member_access_expression":
            parts = [c for c in func_node.children if c.type != "."]
            if len(parts) >= 2:
                receiver_node = parts[0]
                method_node = parts[-1]
                receiver = self._node_text(receiver_node)
                method = self._node_text(method_node)
                # Skip: this.X (treat as same-class call), base.X
                if receiver in ("this", "base", ""):
                    return "", method
                return receiver, method

        elif func_node.type == "identifier":
            return "", self._node_text(func_node)

        return "", ""

    def _scan_di_registrations(self, node, class_name: str):
        """
        Scan for Autofac-style DI registrations:
          builder.RegisterType<Concrete>().As<IInterface>()
        Walks the full subtree looking for this pattern.
        """
        if node.type == "invocation_expression":
            text = self._node_text(node)
            if "RegisterType" in text and ".As<" in text:
                binding = self._parse_di_registration(text)
                if binding:
                    self.di_bindings.append(
                        DIBinding(
                            interface_name=binding[1],
                            concrete_class=binding[0],
                            file_path=self.file_path,
                        )
                    )

        for child in node.children:
            self._scan_di_registrations(child, class_name)

    def _parse_di_registration(self, text: str) -> tuple[str, str] | None:
        """
        Extract (ConcreteClass, IInterface) from registration text.
        Handles: RegisterType<Concrete>().As<IInterface>()
                 RegisterType<Concrete>().As<IInterface>().SingleInstance()
        """
        import re
        concrete_match = re.search(r"RegisterType<([^>]+)>", text)
        interface_match = re.search(r"\.As<([^>]+)>", text)

        if concrete_match and interface_match:
            concrete = concrete_match.group(1).strip()
            interface = interface_match.group(1).strip()
            # Strip namespace prefixes if present
            concrete = concrete.split(".")[-1]
            interface = interface.split(".")[-1]
            return concrete, interface

        return None

    # ---------------------------------------------------------------- helpers

    def _get_identifier(self, node) -> str:
        """
        Get the name identifier from a declaration node.
        For method declarations, the return type comes before the name,
        so we skip non-name identifiers (return types, modifiers).
        """
        if node.type in ("method_declaration", "local_function_statement"):
            # In a method_declaration the structure is roughly:
            # [modifiers] [return_type] [identifier] [parameter_list] [body]
            # We want the identifier that is NOT part of the return type.
            # The safest way: find the identifier that directly precedes
            # the parameter_list.
            children = list(node.children)
            for i, child in enumerate(children):
                if child.type == "parameter_list":
                    # Walk backwards to find the identifier just before params
                    for j in range(i - 1, -1, -1):
                        if children[j].type == "identifier":
                            return self._node_text(children[j])
                    break
            return ""

        # For class, constructor, and other declarations:
        # first identifier is the name
        for child in node.children:
            if child.type == "identifier":
                return self._node_text(child)
        return ""

    def _find_child_by_type(self, node, type_name: str):
        for child in node.children:
            if child.type == type_name:
                return child
        return None

    def _node_text(self, node) -> str:
        start = node.start_byte
        end = node.end_byte
        # Reconstruct from lines to avoid encoding issues
        start_line = node.start_point[0]
        start_col = node.start_point[1]
        end_line = node.end_point[0]
        end_col = node.end_point[1]

        if start_line == end_line:
            return self.lines[start_line][start_col:end_col] if start_line < len(self.lines) else ""

        parts = []
        for i in range(start_line, end_line + 1):
            if i >= len(self.lines):
                break
            line = self.lines[i]
            if i == start_line:
                parts.append(line[start_col:])
            elif i == end_line:
                parts.append(line[:end_col])
            else:
                parts.append(line)
        return " ".join(parts)