"""AL (Microsoft Dynamics 365 Business Central) extractor.

Parses .al files with tree-sitter-al (optional [al] extra). Emits object
declarations (codeunit/table/page/...), their procedures and triggers, and
same-file call edges. AL resolves objects by NAME across the whole app, not
by file path or import, so every cross-object reference (Record variables,
extends/implements clauses, SourceTable/TableRelation/RunObject properties,
Codeunit::"X" references, permission entries, event subscriptions) is
recorded under the private ``_al_refs`` result key and bound corpus-wide by
``resolve_al_references()``, which extract() runs after all files are parsed
and node ids are final. References to objects outside the corpus (the BC
base application, other extensions) become sourceless external stub nodes so
an extension's coupling to its platform stays visible in the graph.

Node identity across the id-remap/disambiguation passes is carried by
private marker keys (``_al_obj`` / ``_al_proc`` / ``_al_ext``), same
mechanism as the ``_callable`` marker: the marker travels with the node dict
no matter how its id is rewritten, so the resolver never trusts a stale id.

Known limitations (v1): AL namespaces are ignored for resolution (objects
bind by bare name, correct for any app without duplicate names across
namespaces); report/query column lineage, page actions hierarchy, and table
keys are not modelled; incremental re-extraction re-binds only refs from the
re-extracted files.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from graphify.extractors.base import _file_stem, _make_id, _read_text

# Object kinds that produce graph nodes, keyed by the grammar's
# `<kind>_declaration` node-type prefix.
_AL_OBJECT_KINDS = frozenset({
    "codeunit", "table", "tableextension", "page", "pageextension",
    "pagecustomization", "report", "reportextension", "query", "xmlport",
    "enum", "enumextension", "interface", "permissionset",
    "permissionsetextension", "profile", "controladdin", "entitlement",
})

# Extension kind -> kind of the base object its `extends` clause names.
_AL_EXTENDS_BASE = {
    "tableextension": "table",
    "pageextension": "page",
    "pagecustomization": "page",
    "enumextension": "enum",
    "reportextension": "report",
    "permissionsetextension": "permissionset",
}

# Keyword text (casefolded) -> referenced object kind, shared by
# object_reference_type / object_reference_value / database_reference /
# tabledata_permission and the EventSubscriber ObjectType argument.
# Database::"X" and tabledata "X" both address table data -> "table".
_AL_KIND_BY_KEYWORD = {
    "record": "table", "table": "table", "tabledata": "table",
    "database": "table", "codeunit": "codeunit", "page": "page",
    "report": "report", "query": "query", "xmlport": "xmlport",
    "enum": "enum", "interface": "interface", "controladdin": "controladdin",
    "permissionset": "permissionset",
}

# Property names (casefolded) whose value names a page even though the value
# node carries no object keyword of its own.
_AL_PAGE_PROPERTIES = frozenset({
    "cardpageid", "lookuppageid", "drilldownpageid", "navigationpageid",
})


def _al_name(text: str) -> str:
    """Unquote an AL object name: ``"Sales Header"`` -> ``Sales Header``."""
    text = text.strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        return text[1:-1].replace('""', '"')
    return text


def _al_kind_of(node, source: bytes) -> str | None:
    """Object kind named by the first `*_keyword` child, or None."""
    for c in node.children:
        if c.type.endswith("_keyword") or c.type == "object_type_keyword":
            return _AL_KIND_BY_KEYWORD.get(_read_text(c, source).casefold())
    return None


def _al_names_in(node, source: bytes) -> list[str]:
    """All direct identifier/quoted_identifier children, unquoted, in order."""
    out = []
    for c in node.children:
        if c.type == "quoted_identifier":
            out.append(_al_name(_read_text(c, source)))
        elif c.type == "identifier":
            out.append(_read_text(c, source))
    return out


def extract_al(path: Path) -> dict:
    """Extract AL objects, procedures, triggers, and object references."""
    try:
        import tree_sitter_al as tsal
        from tree_sitter import Language, Parser
    except ImportError:
        return {"nodes": [], "edges": [], "error": "tree-sitter-al not installed"}
    try:
        language = Language(tsal.language())
        parser = Parser(language)
        source = path.read_bytes()
        tree = parser.parse(source)
        root = tree.root_node
    except Exception as e:
        return {"nodes": [], "edges": [], "error": str(e)}

    stem = _file_stem(path)
    str_path = str(path)
    nodes: list[dict] = []
    edges: list[dict] = []
    refs: list[dict] = []
    seen_ids: set[str] = set()
    seen_refs: set[tuple] = set()

    def add_node(nid: str, label: str, line: int, **extra: Any) -> dict:
        node = {"id": nid, "label": label, "file_type": "code",
                "source_file": str_path, "source_location": f"L{line}"}
        node.update(extra)
        if nid and nid not in seen_ids:
            seen_ids.add(nid)
            nodes.append(node)
        return node

    def add_edge(src: str, tgt: str, relation: str, line: int,
                 context: str | None = None) -> None:
        if not src or not tgt or src == tgt:
            return
        edge: dict = {"source": src, "target": tgt, "relation": relation,
                      "confidence": "EXTRACTED", "source_file": str_path,
                      "source_location": f"L{line}", "weight": 1.0}
        if context:
            edge["context"] = context
        edges.append(edge)

    def add_ref(src_marker: list, kind: str | None, name: str, relation: str,
                line: int, context: str | None = None,
                proc: str | None = None, local_only: bool = False) -> None:
        if not kind or not name:
            return
        key = (tuple(src_marker), kind, name.casefold(), relation,
               proc.casefold() if proc else None, context)
        if key in seen_refs:
            return
        seen_refs.add(key)
        ref: dict = {"src": src_marker, "kind": kind, "name": name,
                     "relation": relation, "source_file": str_path,
                     "source_location": f"L{line}"}
        if context:
            ref["context"] = context
        if proc:
            ref["proc"] = proc
        if local_only:
            ref["local_only"] = True
        refs.append(ref)

    file_nid = _make_id(str(path))
    add_node(file_nid, path.name, 1)

    def type_ref_of(type_spec) -> tuple[str, str] | None:
        """(kind, name) named by a type_specification, or None for basic types."""
        for c in type_spec.children:
            if c.type in ("record_type", "object_reference_type", "dotnet_type"):
                kind = _al_kind_of(c, source)
                names = _al_names_in(c, source)
                if kind and names:
                    return kind, names[0]
        return None

    def handle_property(prop, scope_marker: list, page_ctx: dict) -> None:
        pname = ""
        value_children = []
        for c in prop.children:
            if c.type == "property_name":
                pname = _read_text(c, source).casefold()
            else:
                value_children.append(c)
        line = prop.start_point[0] + 1
        if pname in ("sourcetable", "tableno"):
            for c in value_children:
                if c.type in ("identifier", "quoted_identifier"):
                    name = _al_name(_read_text(c, source))
                    page_ctx.setdefault("sourcetable", name)
                    add_ref(scope_marker, "table", name, "uses", line,
                            context="SourceTable" if pname == "sourcetable" else "TableNo")
                    return
                sub = type_ref_of_value(c)
                if sub:
                    page_ctx.setdefault("sourcetable", sub[1])
                    add_ref(scope_marker, sub[0], sub[1], "uses", line,
                            context="SourceTable" if pname == "sourcetable" else "TableNo")
                    return
        elif pname == "tablerelation":
            # Value may be a conditional relation; every simple_table_relation's
            # first name is the target table.
            for c in value_children:
                for rel in _iter_type(c, "simple_table_relation"):
                    names = _al_names_in(rel, source)
                    if names:
                        add_ref(scope_marker, "table", names[0], "references",
                                line, context="TableRelation")
        elif pname == "runobject":
            for c in value_children:
                sub = type_ref_of_value(c)
                if sub:
                    add_ref(scope_marker, sub[0], sub[1], "references", line,
                            context="RunObject")
        elif pname in _AL_PAGE_PROPERTIES:
            for c in value_children:
                if c.type in ("identifier", "quoted_identifier"):
                    add_ref(scope_marker, "page",
                            _al_name(_read_text(c, source)), "references",
                            line, context=pname)
                    break
        elif pname == "permissions":
            # A permission entry is an access grant, not a declaration: it may
            # only point at an object that exists, never bring one into being.
            for c in value_children:
                for perm in _iter_type(c, "tabledata_permission"):
                    kind = _al_kind_of(perm, source)
                    names = _al_names_in(perm, source)
                    if kind and names:
                        # BaseApp writes entries namespace-qualified
                        # (tabledata Microsoft.Manufacturing.Capacity."X" = R);
                        # the object is the last name, the rest is the path.
                        add_ref(scope_marker, kind, names[-1], "permits",
                                perm.start_point[0] + 1, context="Permissions",
                                local_only=True)
        elif pname == "includedpermissionsets":
            # Several values parse as an option_member_list; a lone value is a
            # bare identifier directly under the property.
            for c in value_children:
                members = list(_iter_type(c, "option_member"))
                for member in members:
                    names = _al_names_in(member, source)
                    if names:
                        add_ref(scope_marker, "permissionset", names[-1],
                                "includes", member.start_point[0] + 1,
                                context="IncludedPermissionSets",
                                local_only=True)
                if not members and c.type in ("identifier", "quoted_identifier"):
                    add_ref(scope_marker, "permissionset",
                            _al_name(_read_text(c, source)), "includes", line,
                            context="IncludedPermissionSets", local_only=True)

    def type_ref_of_value(node) -> tuple[str, str] | None:
        """(kind, name) for an object_reference_value-shaped node."""
        if node.type in ("object_reference_value", "object_reference_type",
                         "record_type", "database_reference"):
            kind = _al_kind_of(node, source)
            names = _al_names_in(node, source)
            if kind and names:
                return kind, names[0]
        return None

    def _iter_type(node, type_name: str):
        # Explicit stack: generated demo-data files nest expressions deeper
        # than the default Python recursion limit.
        stack = [node]
        while stack:
            n = stack.pop()
            if n.type == type_name:
                yield n
            else:
                stack.extend(reversed(n.children))

    def parse_attribute(attr) -> dict | None:
        """attribute_item -> {"name", "target_kind", "target_name", "event"}."""
        content = None
        for c in attr.children:
            if c.type == "attribute_content":
                content = c
        if content is None:
            return None
        info: dict = {"name": ""}
        for c in content.children:
            if c.type == "identifier" and not info["name"]:
                info["name"] = _read_text(c, source).casefold()
            elif c.type == "attribute_arguments":
                for arg in _iter_args(c):
                    if arg.type == "qualified_enum_value" and "objecttype" not in info:
                        parts = _al_names_in(arg, source)
                        if len(parts) == 2 and parts[0].casefold() == "objecttype":
                            info["objecttype"] = _AL_KIND_BY_KEYWORD.get(
                                parts[1].casefold())
                    elif arg.type == "database_reference" and "target_name" not in info:
                        kind = _al_kind_of(arg, source)
                        names = _al_names_in(arg, source)
                        if names:
                            info["target_kind"] = kind
                            info["target_name"] = names[0]
                    elif arg.type == "string_literal" and "event" not in info:
                        info["event"] = _read_text(arg, source).strip("'")
        return info

    def _iter_args(args_node):
        for c in args_node.children:
            if c.type == "attribute_argument_list":
                yield from c.children
            else:
                yield c

    # ── per-object walking ────────────────────────────────────────────────

    def collect_vars(container, scope_marker: list, var_map: dict) -> None:
        """Record var/parameter object types into var_map and emit uses refs."""
        for decl in _iter_type(container, "variable_declaration"):
            names = [c for c in decl.children if c.type == "identifier"]
            for c in decl.children:
                if c.type == "type_specification":
                    ref = type_ref_of(c)
                    if ref:
                        for name_node in names:
                            var_map[_read_text(name_node, source).casefold()] = ref
                        add_ref(scope_marker, ref[0], ref[1], "uses",
                                decl.start_point[0] + 1, context="variable")
        for param in _iter_type(container, "parameter"):
            names = [c for c in param.children if c.type == "identifier"]
            for c in param.children:
                if c.type == "type_specification":
                    ref = type_ref_of(c)
                    if ref:
                        if names:
                            var_map[_read_text(names[0], source).casefold()] = ref
                        add_ref(scope_marker, ref[0], ref[1], "uses",
                                param.start_point[0] + 1, context="parameter")

    def walk_code(root_node, scope_nid: str, scope_marker: list, var_map: dict,
                  obj_state: dict) -> None:
        # Explicit stack: generated demo-data files nest expressions deeper
        # than the default Python recursion limit.
        stack = [root_node]
        while stack:
            node = stack.pop()
            t = node.type
            if t in ("attribute_item", "qualified_enum_value",
                     "variable_declaration", "parameter"):
                # Attributes and var/parameter types are handled by their own
                # passes; qualified enum values are receiver-ambiguous noise.
                continue
            line = node.start_point[0] + 1
            if t == "database_reference":
                ref = type_ref_of_value(node)
                if ref:
                    add_ref(scope_marker, ref[0], ref[1], "references", line,
                            context="objectref")
                continue
            if t in ("record_type", "object_reference_type"):
                kind = _al_kind_of(node, source)
                names = _al_names_in(node, source)
                if kind and names:
                    add_ref(scope_marker, kind, names[0], "uses", line)
                continue
            if t == "call_expression":
                member = None
                bare = None
                for c in node.children:
                    if c.type == "member_expression":
                        member = c
                    elif c.type == "identifier" and bare is None:
                        bare = c
                    if c.type == "argument_list":
                        stack.append(c)
                if member is not None:
                    parts = member.children
                    if (len(parts) >= 2
                            and parts[0].type in ("identifier", "keyword_identifier")
                            and parts[-1].type == "identifier"):
                        recv = _read_text(parts[0], source).casefold()
                        method = _read_text(parts[-1], source)
                        target = var_map.get(recv)
                        if target:
                            add_ref(scope_marker, target[0], target[1], "calls",
                                    line, proc=method)
                elif bare is not None:
                    obj_state["bare_calls"].append(
                        (scope_nid, _read_text(bare, source), line))
                continue
            stack.extend(reversed(node.children))

    def walk_body(body, obj: dict, scope_nid: str, scope_marker: list,
                  var_map: dict, obj_state: dict, at_object_level: bool) -> None:
        pending_attrs: list[dict] = []
        for child in body.children:
            t = child.type
            line = child.start_point[0] + 1
            if t == "attribute_item":
                info = parse_attribute(child)
                if info:
                    pending_attrs.append(info)
                continue
            if t in ("procedure", "trigger_declaration", "interface_procedure"):
                attrs, pending_attrs = pending_attrs, []
                names = _al_names_in(child, source)
                proc_name = names[0] if names else ""
                if not proc_name:
                    continue
                is_object_member = at_object_level or t != "trigger_declaration"
                if is_object_member:
                    proc_cf = proc_name.casefold()
                    proc_nid = _make_id(stem, obj["kind"], obj["name"], proc_name)
                    proc_marker = ["p", obj["kind"], obj["name_cf"], proc_cf]
                    label = f"{obj['name'].rstrip('.')}.{proc_name}()"
                    extra: dict = {"_al_proc": [obj["kind"], obj["name_cf"], proc_cf]}
                    for a in attrs:
                        if a["name"] in ("integrationevent", "businessevent"):
                            extra["al_event"] = a["name"]
                    add_node(proc_nid, label, line, **extra)
                    add_edge(obj["nid"], proc_nid, "method", line,
                             context="trigger" if t == "trigger_declaration" else None)
                    obj_state["procs"].setdefault(proc_cf, proc_nid)
                else:
                    # Field/action/dataitem trigger: no node of its own; its
                    # code is attributed to the enclosing scope.
                    proc_nid, proc_marker = scope_nid, scope_marker
                for a in attrs:
                    if a["name"] == "eventsubscriber" and a.get("target_name"):
                        kind = a.get("target_kind") or a.get("objecttype")
                        event = a.get("event", "")
                        add_ref(proc_marker if is_object_member else scope_marker,
                                kind, a["target_name"], "subscribes", line,
                                context=f"event {event}" if event else "event",
                                proc=event or None)
                local_vars = dict(var_map)
                collect_vars(child, proc_marker, local_vars)
                for c in child.children:
                    if c.type == "type_specification":
                        ref = type_ref_of(c)
                        if ref:
                            add_ref(proc_marker, ref[0], ref[1], "uses", line,
                                    context="return")
                    elif c.type == "code_block":
                        walk_code(c, proc_nid, proc_marker, local_vars, obj_state)
                continue
            pending_attrs = []
            if t == "var_section":
                collect_vars(child, scope_marker, var_map)
                continue
            if t == "type_specification":
                # Table/enumextension field types: field(4; Status; Enum "X").
                ref = type_ref_of(child)
                if ref:
                    add_ref(scope_marker, ref[0], ref[1], "uses", line,
                            context="field")
                continue
            if t == "property":
                handle_property(child, scope_marker, obj_state["page_ctx"])
                continue
            if t.endswith("_dataitem") or t == "dataitem":
                names = _al_names_in(child, source)
                if names:
                    # dataitem(Alias; "Table Name") — the last name is the source.
                    add_ref(scope_marker, "table", names[-1], "uses", line,
                            context="DataItem")
                walk_body(child, obj, scope_nid, scope_marker, var_map,
                          obj_state, at_object_level=False)
                continue
            if child.child_count:
                walk_body(child, obj, scope_nid, scope_marker, var_map,
                          obj_state, at_object_level=False)

    # ── top-level declarations ────────────────────────────────────────────

    def _iter_top_declarations(node):
        """Yield object declarations, walking through preproc_conditional.

        Microsoft wraps whole objects in ``#if not CLEANSCHEMA31`` /
        ``#if not CLEAN28`` guards for staged deprecation; those are
        transparent to the graph — the object is a real declaration in the
        codebase and its permissions/references belong in the graph.
        Verified against BCApps (2026-08-26): 957 objects sat under such
        guards, and no ``#else`` branch in the entire corpus declares an
        object of its own, so there is no variant to pick between.
        """
        stack = [node]
        while stack:
            n = stack.pop()
            for c in n.children:
                # preproc_conditional_object wraps object declarations;
                # preproc_conditional wraps everything else — including nested
                # #ifs inside a preproc_conditional_object.
                if c.type in ("preproc_conditional_object",
                              "preproc_conditional"):
                    stack.append(c)
                elif c.type.endswith("_declaration"):
                    yield c
                elif c.type == "preproc_split_declaration":
                    # The object header itself is #if/#else-split into several
                    # variants (same kind and name, different implements
                    # clauses); the body follows unchanged. Treat it like a
                    # normal declaration — walk_body reads the first header's
                    # implements clause and ignores the alternates.
                    yield c

    for decl in _iter_top_declarations(root):
        t = decl.type
        if t == "preproc_split_declaration":
            # Kind lives in the first `<kind>_keyword` child of the split
            # header (the alternates repeat the same keyword).
            kw = next((c for c in decl.children
                       if c.type.endswith("_keyword")), None)
            if kw is None:
                continue
            kind = kw.type[: -len("_keyword")]
        else:
            kind = t[: -len("_declaration")]
        if kind not in _AL_OBJECT_KINDS:
            continue
        names = _al_names_in(decl, source)
        if not names:
            continue
        line = decl.start_point[0] + 1
        obj_name = names[0]
        name_cf = obj_name.casefold()
        obj_nid = _make_id(stem, kind, obj_name)
        obj_marker = ["o", kind, name_cf]
        add_node(obj_nid, f'{kind} "{obj_name}"', line, _al_obj=[kind, name_cf])
        add_edge(file_nid, obj_nid, "contains", line)
        obj = {"kind": kind, "name": obj_name, "name_cf": name_cf, "nid": obj_nid}
        obj_state: dict = {"procs": {}, "bare_calls": [], "page_ctx": {}}

        saw_extends = False
        for c in decl.children:
            if c.type == "extends_keyword":
                saw_extends = True
            elif saw_extends and c.type in ("identifier", "quoted_identifier"):
                base_kind = _AL_EXTENDS_BASE.get(kind)
                if base_kind:
                    add_ref(obj_marker, base_kind,
                            _al_name(_read_text(c, source)), "extends", line,
                            local_only=kind == "permissionsetextension")
                saw_extends = False
            elif c.type == "implements_clause":
                for iface in _al_names_in(c, source):
                    add_ref(obj_marker, "interface", iface, "implements", line)

        var_map: dict = {}
        if kind == "table":
            var_map["rec"] = ("table", obj_name)
            var_map["xrec"] = ("table", obj_name)
        for c in decl.children:
            if c.type in ("declaration_body", "interface_body"):
                # Pre-scan SourceTable so Rec binds for page triggers declared
                # before the property.
                for prop in _iter_type(c, "property"):
                    handle_property(prop, obj_marker, obj_state["page_ctx"])
                st = obj_state["page_ctx"].get("sourcetable")
                if st:
                    var_map["rec"] = ("table", st)
                    var_map["xrec"] = ("table", st)
                walk_body(c, obj, obj_nid, obj_marker, var_map, obj_state,
                          at_object_level=True)

        # Same-object bare calls bind here; unbound names are platform
        # builtins (Message, Commit, ...) and are dropped, not guessed.
        seen_calls: set[tuple[str, str]] = set()
        for caller_nid, callee, call_line in obj_state["bare_calls"]:
            tgt = obj_state["procs"].get(callee.casefold())
            if tgt and tgt != caller_nid and (caller_nid, tgt) not in seen_calls:
                seen_calls.add((caller_nid, tgt))
                add_edge(caller_nid, tgt, "calls", call_line, context="call")

    return {"nodes": nodes, "edges": edges, "_al_refs": refs}


def resolve_al_references(al_results: list[dict], all_nodes: list[dict],
                          all_edges: list[dict]) -> None:
    """Bind recorded AL object references corpus-wide.

    Declared objects/procedures are found via their ``_al_obj``/``_al_proc``
    node markers (ids may have been rewritten by the remap/disambiguation
    passes; the markers travel with the node dicts). Unresolved targets get
    one shared sourceless external stub per (kind, name) — the BC base app
    and other installed extensions are outside the corpus but their coupling
    matters. Member calls to external objects are dropped: the platform API
    surface (Get/Insert/SetRange/...) would only produce noise, and the
    variable's ``uses`` edge already records the dependency.

    Refs flagged ``local_only`` are dropped instead of stubbed. Permission
    sets are the case: their entries (Permissions, IncludedPermissionSets,
    and the permissionsetextension ``extends`` target) grant access to
    objects, they do not declare them, and a real set enumerates dozens of
    base-app names. Stubbing those would populate the graph with objects the
    codebase does not contain.
    """
    obj_ids: dict[tuple[str, str], str] = {}
    proc_ids: dict[tuple[str, str, str], str] = {}
    stub_ids: dict[tuple[str, str], str] = {}
    for n in all_nodes:
        m = n.get("_al_obj")
        if m and n.get("source_file"):
            obj_ids.setdefault((m[0], m[1]), n["id"])
        m = n.get("_al_proc")
        if m:
            proc_ids.setdefault((m[0], m[1], m[2]), n["id"])
        m = n.get("_al_ext")
        if m:
            stub_ids.setdefault((m[0], m[1]), n["id"])

    def src_id(marker: list) -> str | None:
        if marker[0] == "o":
            return obj_ids.get((marker[1], marker[2]))
        return proc_ids.get((marker[1], marker[2], marker[3]))

    seen: set[tuple] = set()
    for result in al_results:
        for ref in result.get("_al_refs") or []:
            src = src_id(ref["src"])
            if not src:
                continue
            kind, name = ref["kind"], ref["name"]
            name_cf = name.casefold()
            relation = ref["relation"]
            proc = ref.get("proc")
            declared = obj_ids.get((kind, name_cf))
            external = False
            if declared:
                tgt = declared
                if proc:
                    proc_tgt = proc_ids.get((kind, name_cf, proc.casefold()))
                    if proc_tgt:
                        tgt = proc_tgt
                    elif relation == "calls":
                        continue  # platform member (Get/SetRange/...) — noise
            else:
                if relation == "calls" or ref.get("local_only"):
                    continue
                tgt = stub_ids.get((kind, name_cf))
                if not tgt:
                    tgt = _make_id("al_external", kind, name_cf)
                    stub_ids[(kind, name_cf)] = tgt
                    # source_file stays empty: the object lives outside the
                    # corpus (BC base app / another extension). Falsy keeps the
                    # node classified as sourceless by the stub-rewire,
                    # disambiguation, and orphan-cleanup passes.
                    all_nodes.append({"id": tgt, "label": f'{kind} "{name}"',
                                      "file_type": "code", "source_file": "",
                                      "external": True,
                                      "_al_ext": [kind, name_cf]})
                external = True
            if src == tgt:
                continue
            context = ref.get("context")
            key = (src, tgt, relation, context)
            if key in seen:
                continue
            seen.add(key)
            edge: dict = {"source": src, "target": tgt, "relation": relation,
                          "confidence": "EXTRACTED",
                          "source_file": ref["source_file"],
                          "source_location": ref["source_location"],
                          "weight": 1.0}
            if context:
                edge["context"] = context
            if external:
                edge["external"] = True
            all_edges.append(edge)
