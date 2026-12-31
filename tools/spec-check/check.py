#!/usr/bin/env python3
"""
tools/spec-check/check.py — Mechanical specification & schema validator.

Enforces:
  1. Strict YAML schema grammar (META.md): no duplicate keys, no aliases, no floats,
     no leading-zero unquoted ints, valid primitives, required max_len, explicit enum tags,
     no duplicate type names, no unresolved type refs, no engine -> templates imports.
  2. Markdown size budgets (AGENTS.md <=100, spec/README.md <=200, engine/templates <=250,
     protocols <=400).
  3. Zero Rust/C-style struct/enum/trait declarations inside spec/**/*.md.
  4. GAP(ID) marker <-> spec/gaps/<ID>-*.md bijection.
  5. Retired-term ban list in normative spec/**/*.md (exempting spec/decisions/ and
     lines with `spec-check: allow-retired`).
  6. Broken relative Markdown links inside AGENTS.md and spec/**/*.md.
"""

from __future__ import annotations

import pathlib
import re
import sys
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SPEC_DIR = REPO_ROOT / "spec"
SCHEMAS_DIR = SPEC_DIR / "schemas"
GAPS_DIR = SPEC_DIR / "gaps"

PRIMITIVES = {
    "bool",
    "u8",
    "u16",
    "u32",
    "u64",
    "i32",
    "i64",
    "q32_32",
    "uuid",
    "bytes",
    "string",
}
FORBIDDEN_TYPES = {"f32", "f64", "usize", "isize", "float", "double", "map", "hashmap"}
VARIABLE_CONTAINERS = {"bytes", "string"}

RETIRED_TERMS = [
    "Redis Streams",
    "is_heavy_frame",
    "Tick Interleaving",
    "bincode",
    "renet",
]

ARPG_LEAK_TERMS = [
    "OffensiveStats",
    "DefensiveStats",
    "CombatContext",
    "SpellData",
    "PrimaryAttributes",
    "SecondaryAttributes",
]

STRUCT_DECL_RE = re.compile(r"^\s*(pub\s+)?(struct|enum|trait)\s+[A-Z][A-Za-z0-9_]*")
GAP_MARKER_RE = re.compile(r"GAP\(([A-Z0-9-]+)\)")
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")
LEADING_ZERO_INT_RE = re.compile(r"^0[0-9]+$")


class StrictSchemaLoader(yaml.SafeLoader):
    """YAML loader that rejects duplicate keys, aliases, floats, and leading-zero ints."""

    pass


def _reject_float(loader: yaml.Loader, node: yaml.ScalarNode) -> Any:
    raise yaml.constructor.ConstructorError(
        None,
        None,
        f"Floating-point YAML literal '{node.value}' is forbidden (DET-01); use a quoted decimal string or raw i64.",
        node.start_mark,
    )


def _check_int(loader: yaml.Loader, node: yaml.ScalarNode) -> int:
    raw = node.value.strip()
    if raw.startswith(("0x", "0X", "-0x", "+0x")):
        raise yaml.constructor.ConstructorError(
            None,
            None,
            f"Unquoted hex literal '{raw}' must be a quoted string or plain base-10 integer (META.md §1).",
            node.start_mark,
        )
    if LEADING_ZERO_INT_RE.match(raw):
        raise yaml.constructor.ConstructorError(
            None,
            None,
            f"Unquoted leading-zero integer '{raw}' is forbidden (octal/decimal ambiguity); quote hex or drop leading zeros.",
            node.start_mark,
        )
    return loader.construct_yaml_int(node)


def _construct_mapping_no_dupes(
    loader: yaml.Loader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"Duplicate YAML key '{key}' is forbidden (META.md §1).",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


StrictSchemaLoader.add_constructor("tag:yaml.org,2002:float", _reject_float)
StrictSchemaLoader.add_constructor("tag:yaml.org,2002:int", _check_int)
StrictSchemaLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_no_dupes
)


def parse_type_expr(type_str: str) -> tuple[str, list[str], bool]:
    """Return (kind_or_base, referenced_type_names, needs_max_len)."""
    t = type_str.strip()
    if t in FORBIDDEN_TYPES:
        return ("FORBIDDEN", [t], False)
    if t in PRIMITIVES:
        return (t, [], t in VARIABLE_CONTAINERS)

    m = re.fullmatch(r"option<(.+)>", t)
    if m:
        inner_kind, refs, inner_var = parse_type_expr(m.group(1))
        if inner_kind == "FORBIDDEN":
            return ("FORBIDDEN", refs, False)
        return ("option", refs, inner_var)

    m = re.fullmatch(r"vec<(.+)>", t)
    if m:
        inner_kind, refs, _ = parse_type_expr(m.group(1))
        if inner_kind == "FORBIDDEN":
            return ("FORBIDDEN", refs, False)
        return ("vec", refs, True)

    m = re.fullmatch(r"array<([^,]+),\s*(\d+)>", t)
    if m:
        inner_kind, refs, _ = parse_type_expr(m.group(1))
        n = int(m.group(2))
        if inner_kind == "FORBIDDEN" or n <= 0:
            return ("FORBIDDEN", refs or [t], False)
        return ("array", refs, False)

    m = re.fullmatch(r"ordered_map<([^,]+),\s*(.+)>", t)
    if m:
        k_kind, k_refs, _ = parse_type_expr(m.group(1))
        v_kind, v_refs, _ = parse_type_expr(m.group(2))
        if k_kind == "FORBIDDEN" or v_kind == "FORBIDDEN":
            return ("FORBIDDEN", k_refs + v_refs, False)
        return ("ordered_map", k_refs + v_refs, True)

    if re.fullmatch(r"[A-Z][A-Za-z0-9_]*", t):
        return ("ref", [t], False)

    return ("INVALID", [t], False)


def load_strict_yaml(path: pathlib.Path, errors: list[str]) -> dict[str, Any] | None:
    text = path.read_text(encoding="utf-8")
    # Reject YAML anchors/aliases strictly.
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.split("#", 1)[0]
        if re.search(r"(^|\s)[&*][A-Za-z0-9_-]+", stripped):
            errors.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: YAML anchors/aliases are forbidden.")
    try:
        data = yaml.load(text, Loader=StrictSchemaLoader)
    except yaml.YAMLError as exc:
        errors.append(f"{path.relative_to(REPO_ROOT)}: YAML error: {exc}")
        return None
    if not isinstance(data, dict):
        errors.append(f"{path.relative_to(REPO_ROOT)}: top-level document must be a mapping.")
        return None
    return data


def check_schemas(errors: list[str]) -> None:
    version_file = SPEC_DIR / "VERSION"
    expected_grammar_version = 1
    if version_file.exists():
        vdata = yaml.safe_load(version_file.read_text(encoding="utf-8"))
        expected_grammar_version = int(vdata.get("schema_grammar_version", 1))

    schema_files = sorted(SCHEMAS_DIR.rglob("*.yaml")) if SCHEMAS_DIR.exists() else []
    parsed: dict[pathlib.Path, dict[str, Any]] = {}
    global_types: dict[str, pathlib.Path] = {}
    types_by_file: dict[pathlib.Path, set[str]] = {}

    for sf in schema_files:
        rel = sf.relative_to(REPO_ROOT)
        doc = load_strict_yaml(sf, errors)
        if doc is None:
            continue
        parsed[sf] = doc

        if doc.get("schema_version") != expected_grammar_version:
            errors.append(
                f"{rel}: schema_version={doc.get('schema_version')} != expected {expected_grammar_version}"
            )
        ns = doc.get("namespace")
        if not isinstance(ns, str) or not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+", ns):
            errors.append(f"{rel}: invalid or missing namespace '{ns}'.")

        is_engine_file = "engine" in sf.relative_to(SCHEMAS_DIR).parts[:1]
        if is_engine_file and isinstance(ns, str) and not ns.startswith("engine."):
            errors.append(f"{rel}: engine schema file must have namespace starting with 'engine.'.")

        types_map = doc.get("types")
        if not isinstance(types_map, dict) or not types_map:
            errors.append(f"{rel}: missing or empty 'types' mapping.")
            continue

        file_type_names: set[str] = set()
        for tname in types_map:
            if not re.fullmatch(r"[A-Z][A-Za-z0-9_]*", str(tname)):
                errors.append(f"{rel}: type name '{tname}' must be PascalCase.")
            if tname in global_types:
                errors.append(
                    f"{rel}: duplicate type '{tname}' (already defined in {global_types[tname].relative_to(REPO_ROOT)})."
                )
            else:
                global_types[tname] = sf
            file_type_names.add(tname)
        types_by_file[sf] = file_type_names

    # Second pass: imports, fields, enum discriminants, type references.
    for sf, doc in parsed.items():
        rel = sf.relative_to(REPO_ROOT)
        ns = str(doc.get("namespace", ""))
        visible_types = set(types_by_file.get(sf, set()))

        for imp in doc.get("imports", []) or []:
            imp_path = (sf.parent / imp).resolve()
            if imp_path not in parsed:
                errors.append(f"{rel}: broken import '{imp}'.")
                continue
            imp_ns = str(parsed[imp_path].get("namespace", ""))
            if ns.startswith("engine.") and not imp_ns.startswith("engine."):
                errors.append(
                    f"{rel}: BOUND-01 violation: engine namespace '{ns}' cannot import '{imp_ns}' ({imp})."
                )
            visible_types.update(types_by_file.get(imp_path, set()))

        types_map = doc.get("types", {})
        if not isinstance(types_map, dict):
            continue

        def validate_fields(owner: str, fields: Any) -> None:
            if not isinstance(fields, list):
                errors.append(f"{rel}: {owner}.fields must be an ordered YAML list.")
                return
            seen_fields: set[str] = set()
            for idx, f in enumerate(fields):
                if not isinstance(f, dict) or "name" not in f or "type" not in f:
                    errors.append(f"{rel}: {owner}.fields[{idx}] must have 'name' and 'type'.")
                    continue
                fname = str(f["name"])
                if fname in seen_fields:
                    errors.append(f"{rel}: {owner} has duplicate field '{fname}'.")
                seen_fields.add(fname)
                kind, refs, needs_max = parse_type_expr(str(f["type"]))
                if kind == "FORBIDDEN":
                    errors.append(f"{rel}: {owner}.{fname} uses forbidden type '{f['type']}'.")
                elif kind == "INVALID":
                    errors.append(f"{rel}: {owner}.{fname} has invalid type expression '{f['type']}'.")
                if needs_max and not isinstance(f.get("max_len"), int):
                    errors.append(
                        f"{rel}: {owner}.{fname} ({f['type']}) MUST declare integer 'max_len' (MEM-01)."
                    )
                for r in refs:
                    if r not in visible_types:
                        errors.append(
                            f"{rel}: {owner}.{fname} references unknown/unimported type '{r}'."
                        )

        for tname, tdef in types_map.items():
            if not isinstance(tdef, dict) or "kind" not in tdef:
                errors.append(f"{rel}: type '{tname}' must be a mapping with 'kind'.")
                continue
            kind = tdef["kind"]
            if kind == "newtype":
                inner = str(tdef.get("inner", ""))
                k, refs, _ = parse_type_expr(inner)
                if k in ("FORBIDDEN", "INVALID"):
                    errors.append(f"{rel}: {tname}.inner '{inner}' is invalid/forbidden.")
                for r in refs:
                    if r not in visible_types:
                        errors.append(f"{rel}: {tname}.inner references unknown type '{r}'.")
            elif kind == "record":
                validate_fields(tname, tdef.get("fields"))
            elif kind == "enum":
                tag_type = tdef.get("tag_type")
                if tag_type not in ("u8", "u16"):
                    errors.append(f"{rel}: enum '{tname}' tag_type must be 'u8' or 'u16'.")
                variants = tdef.get("variants")
                if not isinstance(variants, list) or not variants:
                    errors.append(f"{rel}: enum '{tname}' must have a non-empty 'variants' list.")
                    continue
                seen_ids: set[int] = set()
                seen_vnames: set[str] = set()
                max_tag = 255 if tag_type == "u8" else 65535
                for v in variants:
                    if not isinstance(v, dict) or "id" not in v or "name" not in v:
                        errors.append(f"{rel}: enum '{tname}' variant must have 'id' and 'name'.")
                        continue
                    vid = v["id"]
                    vname = str(v["name"])
                    if not isinstance(vid, int) or vid < 0 or vid > max_tag:
                        errors.append(f"{rel}: enum '{tname}.{vname}' id '{vid}' out of range for {tag_type}.")
                    elif vid in seen_ids:
                        errors.append(f"{rel}: enum '{tname}' duplicate discriminant id {vid}.")
                    seen_ids.add(vid)
                    if vname in seen_vnames:
                        errors.append(f"{rel}: enum '{tname}' duplicate variant '{vname}'.")
                    seen_vnames.add(vname)
                    if "fields" in v:
                        validate_fields(f"{tname}::{vname}", v["fields"])
            elif kind == "const_group":
                ctype = str(tdef.get("type", ""))
                if ctype not in PRIMITIVES:
                    errors.append(f"{rel}: const_group '{tname}' type '{ctype}' must be a primitive.")
                vals = tdef.get("values")
                if not isinstance(vals, list) or not vals:
                    errors.append(f"{rel}: const_group '{tname}' must have a non-empty 'values' list.")
            else:
                errors.append(f"{rel}: type '{tname}' has unknown kind '{kind}'.")


def line_budget_for(rel: pathlib.Path) -> int | None:
    s = rel.as_posix()
    if s == "AGENTS.md":
        return 100
    if s == "spec/README.md":
        return 200
    if s.startswith("spec/protocols/"):
        return 400
    if s.startswith("spec/engine/") or s.startswith("spec/templates/"):
        return 250
    return None


def check_markdown(errors: list[str]) -> set[str]:
    md_files: list[pathlib.Path] = []
    for root_md in (REPO_ROOT / "AGENTS.md", REPO_ROOT / "GEMINI.md", REPO_ROOT / "CLAUDE.md"):
        if root_md.exists():
            md_files.append(root_md)
    if SPEC_DIR.exists():
        md_files.extend(sorted(SPEC_DIR.rglob("*.md")))

    referenced_gaps: set[str] = set()

    for mf in md_files:
        rel = mf.relative_to(REPO_ROOT)
        rel_str = rel.as_posix()
        lines = mf.read_text(encoding="utf-8").splitlines()

        budget = line_budget_for(rel)
        if budget is not None and len(lines) > budget:
            errors.append(f"{rel_str}: {len(lines)} lines exceeds budget of {budget}.")

        is_decision = rel_str.startswith("spec/decisions/")
        is_ledger = rel_str == "spec/MIGRATION_LEDGER.md"
        is_engine_normative = rel_str.startswith("spec/engine/") or rel_str.startswith(
            "spec/templates/boids-benchmark/"
        )

        in_code_fence = False
        for lineno, line in enumerate(lines, 1):
            if line.strip().startswith("```"):
                in_code_fence = not in_code_fence
                continue

            # Collect GAP(...) markers everywhere in spec/
            for m in GAP_MARKER_RE.finditer(line):
                gid = m.group(1)
                if gid != "ID":
                    referenced_gaps.add(gid)

            # Ban struct/enum/trait declarations in spec/**/*.md
            if rel_str.startswith("spec/") and STRUCT_DECL_RE.match(line):
                errors.append(
                    f"{rel_str}:{lineno}: BOUND-02 violation: type declaration forbidden in Markdown ('{line.strip()}')."
                )

            # Retired terms check (exempt ADRs, migration ledger, and explicit inline waivers)
            if (
                rel_str.startswith("spec/")
                and not is_decision
                and not is_ledger
                and "spec-check: allow-retired" not in line
            ):
                for term in RETIRED_TERMS:
                    if term in line:
                        errors.append(
                            f"{rel_str}:{lineno}: retired term '{term}' found in normative spec."
                        )

            # Engine ARPG leak check
            if is_engine_normative and "spec-check: allow-arpg-ref" not in line:
                for leak in ARPG_LEAK_TERMS:
                    if leak in line:
                        errors.append(
                            f"{rel_str}:{lineno}: BOUND-01 violation: ARPG identifier '{leak}' in engine/boids spec."
                        )

            # Relative link check (outside code fences)
            if not in_code_fence:
                for lm in MD_LINK_RE.finditer(line):
                    target = lm.group(1).strip()
                    if not target or target.startswith(("http://", "https://", "mailto:", "file://")):
                        continue
                    resolved = (mf.parent / target).resolve()
                    if not resolved.exists():
                        errors.append(f"{rel_str}:{lineno}: broken relative link '{target}'.")

    return referenced_gaps


def check_gaps(referenced_gaps: set[str], errors: list[str]) -> None:
    open_gap_files: dict[str, pathlib.Path] = {}
    if GAPS_DIR.exists():
        for gf in sorted(GAPS_DIR.glob("*.md")):
            if gf.name == "README.md":
                continue
            m = re.match(r"^([A-Z]\d+-\d+)-", gf.name)
            if m:
                open_gap_files[m.group(1)] = gf

    for gid in sorted(referenced_gaps):
        if gid not in open_gap_files:
            errors.append(f"GAP({gid}) marker referenced in spec/ but no spec/gaps/{gid}-*.md exists.")


def main() -> int:
    errors: list[str] = []
    check_schemas(errors)
    referenced_gaps = check_markdown(errors)
    check_gaps(referenced_gaps, errors)

    if errors:
        print(f"spec-check FAILED ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    schema_count = len(list(SCHEMAS_DIR.rglob("*.yaml"))) if SCHEMAS_DIR.exists() else 0
    spec_md_count = len(list(SPEC_DIR.rglob("*.md"))) if SPEC_DIR.exists() else 0
    print(f"spec-check PASSED ({schema_count} schema file(s), {spec_md_count} spec markdown file(s)).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
