#!/usr/bin/env python3
"""
tools/spec-check/check.py — Mechanical specification, schema, SQL, proto & fixture validator.

Enforces:
  1. Strict YAML schema grammar (META.md): no duplicate keys, no aliases, no floats,
     no leading-zero unquoted ints, valid primitives, positive integer max_len,
     explicit enum tags, const_group range & uniqueness checks, no duplicate type names,
     no unresolved type refs, no engine -> templates imports, and BOUND-01 game-blind
     engine schema identifiers.
  2. Worst-case canonical LE encoded wire-size invariants (ADR-0004 + MEM-01):
     - ArpgEntityExt + 2B prefix <= EntityRecord.game_ext / EntityDelta.game_ext_delta / EntityDeltaSnapshot.game_ext_delta (4096)
     - ArpgEntityDelta + 2B prefix <= EntityDeltaSnapshot.game_ext_delta (4096)
     - ArpgDotPulsePayload + 2B prefix <= ActiveStatusEffect.pulse_payload (64)
     - ArpgProjectilePayload/ArpgZonePayload + 2B <= ProjectileActor/ZoneActor.game_payload (2048)
     - ArpgGlobalEventPayload/ArpgCrossSeamHitPayload/AbilityCastPayload + 2B <= 4096
     - ArpgHardEvent + 2B <= HardEventRecord.payload (16384); HardEventRecord/ArbiterCrashedEvent <= DeadLetterRecord.original_payload (40960)
     - ClientEnvelope / EdgeEnvelope::MetaResponse + 8B <= 65536 (WS cap); UDP-bound frames + 71B <= 65507 (UDP MTU)
  3. Markdown size budgets (AGENTS.md <=100, spec/README.md <=200, engine/templates <=250,
     protocols <=400).
  4. Zero Rust/C-style struct/enum/trait declarations inside spec/**/*.md (BOUND-02).
  5. Prose <-> Schema symbol verification: backticked `Type::Variant` and `Type.field`
     references in normative spec Markdown must match declared YAML schema types.
  6. Two-way GAP(ID) marker <-> spec/gaps/<ID>-*.md bijection (no broken refs, no orphan gaps).
  7. Retired-term ban list & BOUND-01 ARPG leak ban in normative engine/boids Markdown.
  8. Broken relative Markdown links inside AGENTS.md and spec/**/*.md.
  9. Strict linting of ai_node.proto (DET-01/BOUND-01), meta_services.sql (syntax, DET-01,
     u16 width safety), and sample_abilities.json (zero JSON floats, valid geometries/tiers/speeds).
"""

from __future__ import annotations

import json
import pathlib
import re
import sys
from dataclasses import dataclass, field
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
INT_RANGES: dict[str, tuple[int, int]] = {
    "u8": (0, 255),
    "u16": (0, 65535),
    "u32": (0, (1 << 32) - 1),
    "u64": (0, (1 << 64) - 1),
    "i32": (-(1 << 31), (1 << 31) - 1),
    "i64": (-(1 << 63), (1 << 63) - 1),
    "q32_32": (-(1 << 63), (1 << 63) - 1),
}
PRIMITIVE_FIXED_BYTES: dict[str, int] = {
    "bool": 1,
    "u8": 1,
    "u16": 2,
    "u32": 4,
    "u64": 8,
    "i32": 4,
    "i64": 8,
    "q32_32": 8,
    "uuid": 16,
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

# Exact identifier names forbidden in engine YAML schemas & ai_node.proto (BOUND-01).
ENGINE_FORBIDDEN_IDENTIFIERS = {
    "hp",
    "max_hp",
    "mana",
    "max_mana",
    "loot",
    "loot_id",
    "guild",
    "guild_id",
    "spell",
    "spell_id",
    "spell_data",
    "combat_context",
    "offensive_stats",
    "defensive_stats",
    "primary_attributes",
    "secondary_attributes",
    "item_id",
    "base_item_id",
    "monster_type_id",
    "quest_id",
    "xp",
    "talent",
    "auction",
    "offensivestats",
    "defensivestats",
    "combatcontext",
    "spelldata",
    "primaryattributes",
    "secondaryattributes",
}

U16_SQL_COLUMNS = {
    "base_item_id",
    "monster_type_id",
    "item_id",
    "slot_index",
    "rank_index",
    "tab_index",
    "durability",
    "max_durability",
}

RETIRED_NPC_TIERS = {
    "Tier0Passive",
    "Tier1Ambient",
    "Tier2Combat",
    "Tier3Commander",
}

STRUCT_DECL_RE = re.compile(r"^\s*(pub\s+)?(struct|enum|trait)\s+[A-Z][A-Za-z0-9_]*")
GAP_MARKER_RE = re.compile(r"GAP\(([A-Z0-9-]+)\)")
GAP_FILENAME_RE = re.compile(r"^([A-Z]\d+-\d+)-[a-z0-9-]+\.md$")
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")
LEADING_ZERO_INT_RE = re.compile(r"^0[0-9]+$")
BACKTICK_CODE_RE = re.compile(r"`([^`]+)`")
TYPE_COLON_REF_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)::([A-Za-z_][A-Za-z0-9_]*)\b")
TYPE_DOT_REF_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)\.([a-zA-Z_][A-Za-z0-9_]*)\b(\s*\()?")
INLINE_BRACE_FIELDS_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9_]*)(?:::([A-Z][A-Za-z0-9_]*))?\s*\{([^{}]+)\}"
)


@dataclass
class SchemaIndex:
    types: dict[str, dict[str, Any]] = field(default_factory=dict)
    type_files: dict[str, pathlib.Path] = field(default_factory=dict)
    record_fields: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    enum_variants: dict[str, dict[str, dict[str, dict[str, Any]]]] = field(default_factory=dict)
    const_names: dict[str, set[str]] = field(default_factory=dict)


class StrictSchemaLoader(yaml.SafeLoader):
    """YAML loader that rejects duplicate keys, aliases, floats, and leading-zero ints."""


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


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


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
        inner_kind, refs, inner_var = parse_type_expr(m.group(1))
        if inner_kind in ("FORBIDDEN", "INVALID") or inner_var:
            return ("FORBIDDEN" if inner_kind == "FORBIDDEN" else "INVALID", refs or [t], False)
        return ("vec", refs, True)

    m = re.fullmatch(r"array<([^,]+),\s*(\d+)>", t)
    if m:
        inner_kind, refs, inner_var = parse_type_expr(m.group(1))
        n = int(m.group(2))
        if inner_kind in ("FORBIDDEN", "INVALID") or inner_var or n <= 0:
            return ("FORBIDDEN" if inner_kind == "FORBIDDEN" else "INVALID", refs or [t], False)
        return ("array", refs, False)

    m = re.fullmatch(r"ordered_map<([^,]+),\s*(.+)>", t)
    if m:
        k_kind, k_refs, k_var = parse_type_expr(m.group(1))
        v_kind, v_refs, v_var = parse_type_expr(m.group(2))
        if k_kind in ("FORBIDDEN", "INVALID") or v_kind in ("FORBIDDEN", "INVALID") or k_var or v_var:
            return ("FORBIDDEN" if "FORBIDDEN" in (k_kind, v_kind) else "INVALID", k_refs + v_refs or [t], False)
        return ("ordered_map", k_refs + v_refs, True)

    if re.fullmatch(r"[A-Z][A-Za-z0-9_]*", t):
        return ("ref", [t], False)

    return ("INVALID", [t], False)


def load_strict_yaml(path: pathlib.Path, errors: list[str], root: pathlib.Path = REPO_ROOT) -> dict[str, Any] | None:
    text = path.read_text(encoding="utf-8")
    rel = path.relative_to(root) if path.is_relative_to(root) else path
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.split("#", 1)[0]
        if re.search(r"(^|\s)[&*][A-Za-z0-9_-]+", stripped):
            errors.append(f"{rel}:{lineno}: YAML anchors/aliases are forbidden.")
    try:
        data = yaml.load(text, Loader=StrictSchemaLoader)
    except yaml.YAMLError as exc:
        errors.append(f"{rel}: YAML error: {exc}")
        return None
    if not isinstance(data, dict):
        errors.append(f"{rel}: top-level document must be a mapping.")
        return None
    return data


def compute_max_wire_bytes(
    type_expr: str,
    index: SchemaIndex,
    max_len: int | None = None,
    visiting: set[str] | None = None,
) -> int:
    """Exact worst-case canonical LE encoded wire size in bytes (ADR-0004)."""
    t = type_expr.strip()
    if t in PRIMITIVE_FIXED_BYTES:
        return PRIMITIVE_FIXED_BYTES[t]
    if t in ("bytes", "string"):
        if max_len is None:
            raise ValueError(f"{t} missing max_len")
        return 4 + max_len

    m = re.fullmatch(r"option<(.+)>", t)
    if m:
        return 1 + compute_max_wire_bytes(m.group(1), index, max_len=max_len, visiting=visiting)

    m = re.fullmatch(r"vec<(.+)>", t)
    if m:
        if max_len is None:
            raise ValueError(f"{t} missing max_len")
        return 4 + max_len * compute_max_wire_bytes(m.group(1), index, visiting=visiting)

    m = re.fullmatch(r"array<([^,]+),\s*(\d+)>", t)
    if m:
        return int(m.group(2)) * compute_max_wire_bytes(m.group(1), index, visiting=visiting)

    m = re.fullmatch(r"ordered_map<([^,]+),\s*(.+)>", t)
    if m:
        if max_len is None:
            raise ValueError(f"{t} missing max_len")
        kv = compute_max_wire_bytes(m.group(1), index, visiting=visiting) + compute_max_wire_bytes(
            m.group(2), index, visiting=visiting
        )
        return 4 + max_len * kv

    if t not in index.types:
        raise ValueError(f"unknown type '{t}'")
    seen = set() if visiting is None else set(visiting)
    if t in seen:
        raise ValueError(f"cyclic type definition involving '{t}'")
    seen.add(t)

    tdef = index.types[t]
    kind = tdef["kind"]
    if kind == "newtype":
        return compute_max_wire_bytes(str(tdef["inner"]), index, visiting=seen)
    if kind == "record":
        return sum(
            compute_max_wire_bytes(str(f["type"]), index, max_len=f.get("max_len"), visiting=seen)
            for f in (tdef.get("fields") or [])
        )
    if kind == "enum":
        tag_bytes = 1 if tdef.get("tag_type") == "u8" else 2
        worst_variant = 0
        for v in tdef.get("variants") or []:
            vsize = sum(
                compute_max_wire_bytes(str(f["type"]), index, max_len=f.get("max_len"), visiting=seen)
                for f in (v.get("fields") or [])
            )
            if vsize > worst_variant:
                worst_variant = vsize
        return tag_bytes + worst_variant
    raise ValueError(f"cannot compute wire size for kind '{kind}' on '{t}'")


def validate_schema_dir(
    schemas_dir: pathlib.Path,
    errors: list[str],
    expected_grammar_version: int = 1,
    root: pathlib.Path = REPO_ROOT,
    check_size_budgets: bool = True,
) -> SchemaIndex:
    index = SchemaIndex()
    schema_files = sorted(schemas_dir.rglob("*.yaml")) if schemas_dir.exists() else []
    parsed: dict[pathlib.Path, dict[str, Any]] = {}
    types_by_file: dict[pathlib.Path, set[str]] = {}

    for sf in schema_files:
        rel = sf.relative_to(root) if sf.is_relative_to(root) else sf
        doc = load_strict_yaml(sf, errors, root=root)
        if doc is None:
            continue
        parsed[sf] = doc

        allowed_doc_keys = {"schema_version", "namespace", "imports", "types"}
        unknown_doc_keys = set(doc.keys()) - allowed_doc_keys
        if unknown_doc_keys:
            errors.append(f"{rel}: unknown top-level schema key(s): {sorted(unknown_doc_keys)}.")

        if doc.get("schema_version") != expected_grammar_version:
            errors.append(
                f"{rel}: schema_version={doc.get('schema_version')} != expected {expected_grammar_version}"
            )
        ns = doc.get("namespace")
        if not isinstance(ns, str) or not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+", ns):
            errors.append(f"{rel}: invalid or missing namespace '{ns}'.")

        is_engine_file = "engine" in sf.relative_to(schemas_dir).parts[:1]
        if is_engine_file and isinstance(ns, str) and not ns.startswith("engine."):
            errors.append(f"{rel}: engine schema file must have namespace starting with 'engine.'.")

        types_map = doc.get("types")
        if not isinstance(types_map, dict) or not types_map:
            errors.append(f"{rel}: missing or empty 'types' mapping.")
            continue

        file_type_names: set[str] = set()
        for tname, tdef in types_map.items():
            if not re.fullmatch(r"[A-Z][A-Za-z0-9_]*", str(tname)):
                errors.append(f"{rel}: type name '{tname}' must be PascalCase.")
            if is_engine_file and str(tname).lower() in ENGINE_FORBIDDEN_IDENTIFIERS:
                errors.append(
                    f"{rel}: BOUND-01 violation: engine type name '{tname}' leaks game-template concept."
                )
            if tname in index.type_files:
                prev = index.type_files[tname]
                prev_rel = prev.relative_to(root) if prev.is_relative_to(root) else prev
                errors.append(f"{rel}: duplicate type '{tname}' (already defined in {prev_rel}).")
            else:
                index.type_files[tname] = sf
                if isinstance(tdef, dict):
                    index.types[tname] = tdef
            file_type_names.add(tname)
        types_by_file[sf] = file_type_names

    for sf, doc in parsed.items():
        rel = sf.relative_to(root) if sf.is_relative_to(root) else sf
        ns = str(doc.get("namespace", ""))
        is_engine_ns = ns.startswith("engine.")
        visible_types = set(types_by_file.get(sf, set()))

        for imp in doc.get("imports", []) or []:
            imp_path = (sf.parent / imp).resolve()
            if imp_path not in parsed:
                errors.append(f"{rel}: broken import '{imp}'.")
                continue
            imp_ns = str(parsed[imp_path].get("namespace", ""))
            if is_engine_ns and not imp_ns.startswith("engine."):
                errors.append(
                    f"{rel}: BOUND-01 violation: engine namespace '{ns}' cannot import '{imp_ns}' ({imp})."
                )
            visible_types.update(types_by_file.get(imp_path, set()))

        types_map = doc.get("types", {})
        if not isinstance(types_map, dict):
            continue

        allowed_field_keys = {"name", "type", "doc", "max_len", "default"}
        allowed_variant_keys = {"id", "name", "doc", "fields"}
        allowed_const_keys = {"name", "value", "doc"}
        allowed_type_keys = {
            "newtype": {"kind", "inner", "doc"},
            "record": {"kind", "fields", "doc"},
            "enum": {"kind", "tag_type", "variants", "doc"},
            "const_group": {"kind", "type", "values", "doc"},
        }

        def validate_fields(owner: str, fields: Any) -> dict[str, dict[str, Any]]:
            field_map: dict[str, dict[str, Any]] = {}
            if not isinstance(fields, list):
                errors.append(f"{rel}: {owner}.fields must be an ordered YAML list.")
                return field_map
            for idx, f in enumerate(fields):
                if not isinstance(f, dict) or "name" not in f or "type" not in f:
                    errors.append(f"{rel}: {owner}.fields[{idx}] must have 'name' and 'type'.")
                    continue
                unknown_fkeys = set(f.keys()) - allowed_field_keys
                if unknown_fkeys:
                    errors.append(
                        f"{rel}: {owner}.fields[{idx}] ('{f['name']}') has unknown attribute(s): {sorted(unknown_fkeys)}."
                    )
                fname = str(f["name"])
                if fname in field_map:
                    errors.append(f"{rel}: {owner} has duplicate field '{fname}'.")
                field_map[fname] = f
                if is_engine_ns and fname.lower() in ENGINE_FORBIDDEN_IDENTIFIERS:
                    errors.append(
                        f"{rel}: BOUND-01 violation: engine field '{owner}.{fname}' leaks game-template concept."
                    )
                kind, refs, needs_max = parse_type_expr(str(f["type"]))
                if kind == "FORBIDDEN":
                    errors.append(f"{rel}: {owner}.{fname} uses forbidden type '{f['type']}'.")
                elif kind == "INVALID":
                    errors.append(f"{rel}: {owner}.{fname} has invalid type expression '{f['type']}'.")
                if "max_len" in f:
                    ml = f["max_len"]
                    if not _is_strict_int(ml) or ml <= 0:
                        errors.append(
                            f"{rel}: {owner}.{fname} max_len '{ml}' MUST be a positive integer (> 0)."
                        )
                if needs_max and (not _is_strict_int(f.get("max_len")) or f["max_len"] <= 0):
                    errors.append(
                        f"{rel}: {owner}.{fname} ({f['type']}) MUST declare positive integer 'max_len' (MEM-01)."
                    )
                if "default" in f:
                    dval = f["default"]
                    ftype = str(f["type"]).strip()
                    if ftype == "bool":
                        if not isinstance(dval, bool):
                            errors.append(f"{rel}: {owner}.{fname} default '{dval}' must be bool.")
                    elif ftype == "q32_32":
                        if isinstance(dval, str):
                            if not re.fullmatch(r"[+-]?\d+(\.\d+)?", dval.strip()):
                                errors.append(
                                    f"{rel}: {owner}.{fname} default '{dval}' is not a valid q32_32 decimal string."
                                )
                        elif _is_strict_int(dval):
                            lo, hi = INT_RANGES["q32_32"]
                            if dval < lo or dval > hi:
                                errors.append(f"{rel}: {owner}.{fname} default {dval} out of q32_32 range.")
                        else:
                            errors.append(f"{rel}: {owner}.{fname} default '{dval}' invalid for q32_32.")
                    elif ftype in INT_RANGES:
                        lo, hi = INT_RANGES[ftype]
                        if not _is_strict_int(dval) or dval < lo or dval > hi:
                            errors.append(
                                f"{rel}: {owner}.{fname} default '{dval}' out of range [{lo}, {hi}] for {ftype}."
                            )
                for r in refs:
                    if r not in visible_types:
                        errors.append(
                            f"{rel}: {owner}.{fname} references unknown/unimported type '{r}'."
                        )
            return field_map

        for tname, tdef in types_map.items():
            if not isinstance(tdef, dict) or "kind" not in tdef:
                errors.append(f"{rel}: type '{tname}' must be a mapping with 'kind'.")
                continue
            kind = tdef["kind"]
            if kind in allowed_type_keys:
                unknown_tkeys = set(tdef.keys()) - allowed_type_keys[kind]
                if unknown_tkeys:
                    errors.append(
                        f"{rel}: type '{tname}' ({kind}) has unknown attribute(s): {sorted(unknown_tkeys)}."
                    )
            if kind == "newtype":
                inner = str(tdef.get("inner", ""))
                k, refs, _ = parse_type_expr(inner)
                if k in ("FORBIDDEN", "INVALID"):
                    errors.append(f"{rel}: {tname}.inner '{inner}' is invalid/forbidden.")
                for r in refs:
                    if r not in visible_types:
                        errors.append(f"{rel}: {tname}.inner references unknown type '{r}'.")
            elif kind == "record":
                index.record_fields[tname] = validate_fields(tname, tdef.get("fields"))
            elif kind == "enum":
                tag_type = tdef.get("tag_type")
                if tag_type not in ("u8", "u16"):
                    errors.append(f"{rel}: enum '{tname}' tag_type must be 'u8' or 'u16'.")
                variants = tdef.get("variants")
                if not isinstance(variants, list) or not variants:
                    errors.append(f"{rel}: enum '{tname}' must have a non-empty 'variants' list.")
                    continue
                seen_ids: set[int] = set()
                vmap: dict[str, dict[str, dict[str, Any]]] = {}
                max_tag = 255 if tag_type == "u8" else 65535
                for v in variants:
                    if not isinstance(v, dict) or "id" not in v or "name" not in v:
                        errors.append(f"{rel}: enum '{tname}' variant must have 'id' and 'name'.")
                        continue
                    unknown_vkeys = set(v.keys()) - allowed_variant_keys
                    if unknown_vkeys:
                        errors.append(
                            f"{rel}: enum '{tname}.{v['name']}' has unknown attribute(s): {sorted(unknown_vkeys)}."
                        )
                    vid = v["id"]
                    vname = str(v["name"])
                    if is_engine_ns and vname.lower() in ENGINE_FORBIDDEN_IDENTIFIERS:
                        errors.append(
                            f"{rel}: BOUND-01 violation: engine enum variant '{tname}::{vname}' leaks game-template concept."
                        )
                    if not _is_strict_int(vid) or vid < 0 or vid > max_tag:
                        errors.append(f"{rel}: enum '{tname}.{vname}' id '{vid}' out of range for {tag_type}.")
                    elif vid in seen_ids:
                        errors.append(f"{rel}: enum '{tname}' duplicate discriminant id {vid}.")
                    seen_ids.add(vid)
                    if vname in vmap:
                        errors.append(f"{rel}: enum '{tname}' duplicate variant '{vname}'.")
                    vfields = validate_fields(f"{tname}::{vname}", v["fields"]) if "fields" in v else {}
                    vmap[vname] = vfields
                index.enum_variants[tname] = vmap
            elif kind == "const_group":
                ctype = str(tdef.get("type", ""))
                if ctype not in PRIMITIVES:
                    errors.append(f"{rel}: const_group '{tname}' type '{ctype}' must be a primitive.")
                vals = tdef.get("values")
                if not isinstance(vals, list) or not vals:
                    errors.append(f"{rel}: const_group '{tname}' must have a non-empty 'values' list.")
                    continue
                seen_cnames: set[str] = set()
                seen_cvals: set[Any] = set()
                bounds = INT_RANGES.get(ctype)
                for entry in vals:
                    if not isinstance(entry, dict) or "name" not in entry or "value" not in entry:
                        errors.append(f"{rel}: const_group '{tname}' entry must have 'name' and 'value'.")
                        continue
                    unknown_ckeys = set(entry.keys()) - allowed_const_keys
                    if unknown_ckeys:
                        errors.append(
                            f"{rel}: const_group '{tname}.{entry['name']}' has unknown attribute(s): {sorted(unknown_ckeys)}."
                        )
                    cname = str(entry["name"])
                    cval = entry["value"]
                    if cname in seen_cnames:
                        errors.append(f"{rel}: const_group '{tname}' duplicate constant name '{cname}'.")
                    seen_cnames.add(cname)
                    if bounds is not None:
                        if not _is_strict_int(cval):
                            errors.append(
                                f"{rel}: const_group '{tname}.{cname}' value '{cval}' must be an integer for {ctype}."
                            )
                        else:
                            lo, hi = bounds
                            if cval < lo or cval > hi:
                                errors.append(
                                    f"{rel}: const_group '{tname}.{cname}' value {cval} out of range [{lo}, {hi}] for {ctype}."
                                )
                            if cval in seen_cvals:
                                errors.append(
                                    f"{rel}: const_group '{tname}' duplicate constant value {cval} on '{cname}'."
                                )
                            seen_cvals.add(cval)
                index.const_names[tname] = seen_cnames
            else:
                errors.append(f"{rel}: type '{tname}' has unknown kind '{kind}'.")

    if check_size_budgets and not errors:
        _check_wire_size_budgets(index, errors)
        _check_canonical_constants_and_defaults(index, errors, root=root)

    return index


def _check_canonical_constants_and_defaults(
    index: SchemaIndex, errors: list[str], root: pathlib.Path = REPO_ROOT
) -> None:
    def get_const(group: str, name: str) -> Any:
        tdef = index.types.get(group)
        if not isinstance(tdef, dict) or tdef.get("kind") != "const_group":
            return None
        for entry in tdef.get("values") or []:
            if entry.get("name") == name:
                return entry.get("value")
        return None

    expected_consts = [
        ("WireMessageType", "RUDP_ACK_ONLY", 0),
        ("WireMessageType", "P2P_VISUAL_HINT", 42),
        ("WireQuantization", "NET_COORD_SCALE", 100),
        ("WireQuantization", "FACING_QUANTIZED_SCALE", 10000),
        ("LedgerLimits", "MAX_EVENT_AGE_TICKS", 60),
        ("LedgerLimits", "MAX_CLIENT_WS_FRAME_BYTES", 65536),
    ]
    for grp, cname, expected in expected_consts:
        if grp in index.types:
            actual = get_const(grp, cname)
            if actual != expected:
                errors.append(
                    f"Canonical constant drift: {grp}::{cname} = {actual!r}, expected {expected!r}."
                )

    expected_boot_defaults = {
        "proposal_bucket_capacity": 24,
        "proposal_bucket_refill_per_tick": 2,
        "movement_action_token_cost": 1,
        "discrete_action_token_cost": 3,
        "max_event_age_ticks": 60,
        "idempotency_bucket_capacity": 8192,
        "external_inbox_capacity": 5000,
        "internal_inbox_capacity": 2000,
        "controller_inbox_capacity": 256,
        "stale_proposals_capacity": 1000,
    }
    if "BootConfig" in index.record_fields:
        for fname, expected in expected_boot_defaults.items():
            fdef = index.record_fields["BootConfig"].get(fname)
            if not fdef or fdef.get("default") != expected:
                errors.append(
                    f"Canonical BootConfig default drift: BootConfig.{fname} = "
                    f"{fdef.get('default') if fdef else None!r}, expected {expected!r}."
                )

    # Cross-check spec/ops/configuration-registry.md table defaults against config.yaml
    cfg_reg = root / "spec" / "ops" / "configuration-registry.md"
    if cfg_reg.exists() and "BootConfig" in index.record_fields and "LiveConfig" in index.record_fields:
        all_cfg_fields: dict[str, Any] = {}
        for rec in ("BootConfig", "LiveConfig", "DilationConfig"):
            for fname, fdef in index.record_fields.get(rec, {}).items():
                if "default" in fdef:
                    all_cfg_fields[fname] = fdef["default"]
        row_re = re.compile(r"^\|\s*`([a-z0-9_]+)`\s*\|\s*`[^`]+`\s*\|\s*`([^`]+)`\s*\|")
        for lineno, line in enumerate(cfg_reg.read_text(encoding="utf-8").splitlines(), 1):
            m = row_re.match(line)
            if not m:
                continue
            key, raw_default = m.group(1), m.group(2).strip()
            if key not in all_cfg_fields:
                continue
            schema_default = all_cfg_fields[key]
            expected_str = f'"{schema_default}"' if isinstance(schema_default, str) else str(schema_default)
            if raw_default != expected_str and raw_default.strip('"') != str(schema_default):
                errors.append(
                    f"spec/ops/configuration-registry.md:{lineno}: default for '{key}' is `{raw_default}` "
                    f"but config.yaml declares `{expected_str}`."
                )


def _check_wire_size_budgets(index: SchemaIndex, errors: list[str]) -> None:
    def check_record_field(
        payload_type: str,
        container_type: str,
        container_field: str,
        extra_prefix_bytes: int = 0,
    ) -> None:
        if payload_type not in index.types or container_type not in index.record_fields:
            return
        fdef = index.record_fields[container_type].get(container_field)
        if not fdef or not _is_strict_int(fdef.get("max_len")):
            return
        cap = fdef["max_len"]
        worst = compute_max_wire_bytes(payload_type, index) + extra_prefix_bytes
        if worst > cap:
            errors.append(
                f"MEM-01 wire-size overflow: worst-case '{payload_type}' (+{extra_prefix_bytes}B prefix) = "
                f"{worst}B exceeds {container_type}.{container_field}.max_len ({cap}B)."
            )

    def check_variant_field(
        payload_type: str,
        enum_type: str,
        variant_name: str,
        field_name: str,
        extra_prefix_bytes: int = 0,
    ) -> None:
        if payload_type not in index.types or enum_type not in index.enum_variants:
            return
        fdef = index.enum_variants[enum_type].get(variant_name, {}).get(field_name)
        if not fdef or not _is_strict_int(fdef.get("max_len")):
            return
        cap = fdef["max_len"]
        worst = compute_max_wire_bytes(payload_type, index) + extra_prefix_bytes
        if worst > cap:
            errors.append(
                f"MEM-01 wire-size overflow: worst-case '{payload_type}' (+{extra_prefix_bytes}B prefix) = "
                f"{worst}B exceeds {enum_type}::{variant_name}.{field_name}.max_len ({cap}B)."
            )

    def check_udp_mtu(type_name: str, variant_name: str | None = None) -> None:
        # 63B MeshAuthHeader + 8B ADR-0004 envelope header = 71B overhead; IPv4 UDP max = 65507B
        UDP_MAX_PAYLOAD = 65507 - 71
        if type_name not in index.types:
            return
        if variant_name is None:
            size = compute_max_wire_bytes(type_name, index)
            label = type_name
        else:
            if type_name not in index.enum_variants or variant_name not in index.enum_variants[type_name]:
                return
            tag_bytes = 1 if index.types[type_name].get("tag_type") == "u8" else 2
            size = tag_bytes + sum(
                compute_max_wire_bytes(str(f["type"]), index, max_len=f.get("max_len"))
                for f in index.enum_variants[type_name][variant_name].values()
            )
            label = f"{type_name}::{variant_name}"
        if size > UDP_MAX_PAYLOAD:
            errors.append(
                f"MEM-01 UDP MTU overflow: worst-case '{label}' = {size}B (+71B RUDP/env = {size + 71}B > 65507B)."
            )

    # Entity extension caps (storage + downstream + client self-view)
    check_record_field("ArpgEntityExt", "EntityRecord", "game_ext", extra_prefix_bytes=2)
    check_variant_field("ArpgEntityExt", "DownstreamPayload", "EntityDelta", "game_ext_delta", extra_prefix_bytes=2)
    check_record_field("ArpgEntityExt", "EntityDeltaSnapshot", "game_ext_delta", extra_prefix_bytes=2)
    check_record_field("ArpgEntityDelta", "EntityDeltaSnapshot", "game_ext_delta", extra_prefix_bytes=2)
    # Compact DoT pulse payload inside ActiveStatusEffect.pulse_payload (64B)
    check_record_field("ArpgDotPulsePayload", "ActiveStatusEffect", "pulse_payload", extra_prefix_bytes=2)
    # Projectile, Zone, GlobalEvent, Cross-Seam Relay, Cast, HardEvent payload caps
    check_record_field("ArpgProjectilePayload", "ProjectileActor", "game_payload", extra_prefix_bytes=2)
    check_record_field("ArpgZonePayload", "ZoneActor", "game_payload", extra_prefix_bytes=2)
    check_record_field("ArpgGlobalEventPayload", "GlobalEventRequest", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgGlobalEventPayload", "GlobalEventEnvelope", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgCrossSeamHitPayload", "OpaqueRelay", "payload", extra_prefix_bytes=2)
    check_variant_field("AbilityCastPayload", "EngineAction", "GameIntent", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgHardEvent", "HardEventRecord", "payload", extra_prefix_bytes=2)
    # Every ArpgMetaResponse variant (+2B prefix) fits EdgeEnvelope::MetaResponse.payload (65000B)
    check_variant_field("ArpgMetaResponse", "EdgeEnvelope", "MetaResponse", "payload", extra_prefix_bytes=2)
    # Client WS frames (+8B ADR-0004 header) fit 65536B MAX_CLIENT_WS_FRAME_BYTES
    check_record_field("ClientControlPayload", "ClientEnvelope", "payload", extra_prefix_bytes=0)
    if "ClientEnvelope" in index.types:
        ce_wire = compute_max_wire_bytes("ClientEnvelope", index)
        if ce_wire + 8 > 65536:
            errors.append(
                f"MEM-01 WS frame overflow: ClientEnvelope (+8B header) = {ce_wire + 8}B > 65536B."
            )
    if "EdgeEnvelope" in index.enum_variants and "MetaResponse" in index.enum_variants["EdgeEnvelope"]:
        meta_vfields = index.enum_variants["EdgeEnvelope"]["MetaResponse"]
        meta_resp_wire = 1 + sum(
            compute_max_wire_bytes(str(f["type"]), index, max_len=f.get("max_len"))
            for f in meta_vfields.values()
        )
        if meta_resp_wire + 8 > 65536:
            errors.append(
                f"MEM-01 WS frame overflow: EdgeEnvelope::MetaResponse (+8B header) = {meta_resp_wire + 8}B > 65536B."
            )
    # DLQ holds worst-case HardEventRecord AND ArbiterCrashedEvent
    check_record_field("HardEventRecord", "DeadLetterRecord", "original_payload", extra_prefix_bytes=0)
    check_record_field("ArbiterCrashedEvent", "DeadLetterRecord", "original_payload", extra_prefix_bytes=0)
    # All single-datagram UDP-bound engine messages fit 65507B IPv4 UDP MTU
    for udp_type in (
        "SnapshotChunk",
        "GhostUpdate",
        "EntityHandoffMessage",
        "ProjectileHandoffMessage",
        "ActionProposal",
        "OpaqueRelay",
        "EdgeControlMessage",
        "P2pVisualHint",
    ):
        check_udp_mtu(udp_type)
    for ds_var in ("EntityDelta", "EntityDespawn", "ActionAck", "ActionFailed", "GameNotification", "DilationTelemetry", "TopologyUpdate", "P2pPeerList"):
        check_udp_mtu("DownstreamPayload", ds_var)


def check_schemas(errors: list[str]) -> SchemaIndex:
    version_file = SPEC_DIR / "VERSION"
    expected_grammar_version = 1
    if version_file.exists():
        vdata = yaml.safe_load(version_file.read_text(encoding="utf-8"))
        expected_grammar_version = int(vdata.get("schema_grammar_version", 1))
    return validate_schema_dir(SCHEMAS_DIR, errors, expected_grammar_version=expected_grammar_version)


def validate_prose_symbols(
    rel_str: str,
    lines: list[str],
    index: SchemaIndex,
    errors: list[str],
) -> None:
    """Verify backticked `Type::Member` and `Type.field` refs match declared YAML schema types."""
    in_code_fence = False
    for lineno, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence or "spec-check: allow-symbol" in line:
            continue

        for bm in BACKTICK_CODE_RE.finditer(line):
            snippet = bm.group(1)
            for m in TYPE_COLON_REF_RE.finditer(snippet):
                tname, member = m.group(1), m.group(2)
                if tname not in index.types:
                    if member[:1].isupper() and tname not in {"Option", "Result", "Ok", "Err", "Some", "None"}:
                        errors.append(
                            f"{rel_str}:{lineno}: prose references unknown schema type '{tname}::{member}'."
                        )
                    continue
                kind = index.types[tname].get("kind")
                if kind == "enum" and member not in index.enum_variants.get(tname, {}):
                    errors.append(
                        f"{rel_str}:{lineno}: prose references unknown variant '{tname}::{member}'."
                    )
                elif kind == "const_group" and member not in index.const_names.get(tname, set()):
                    errors.append(
                        f"{rel_str}:{lineno}: prose references unknown constant '{tname}::{member}'."
                    )

            for m in TYPE_DOT_REF_RE.finditer(snippet):
                tname, member, is_call = m.group(1), m.group(2), m.group(3)
                if is_call or tname not in index.types:
                    continue
                kind = index.types[tname].get("kind")
                if kind == "record":
                    if member not in index.record_fields.get(tname, {}):
                        errors.append(
                            f"{rel_str}:{lineno}: prose references unknown field '{tname}.{member}'."
                        )
                elif kind == "const_group":
                    if member not in index.const_names.get(tname, set()):
                        errors.append(
                            f"{rel_str}:{lineno}: prose references unknown constant '{tname}.{member}'."
                        )
                elif kind == "enum":
                    vmap = index.enum_variants.get(tname, {})
                    valid_enum_members = set(vmap.keys())
                    for vfields in vmap.values():
                        valid_enum_members.update(vfields.keys())
                    if member not in valid_enum_members:
                        errors.append(
                            f"{rel_str}:{lineno}: prose references unknown enum member '{tname}.{member}'."
                        )

            for m in INLINE_BRACE_FIELDS_RE.finditer(snippet):
                tname, vname, body = m.group(1), m.group(2), m.group(3)
                if tname not in index.types:
                    continue
                valid_fields: set[str] | None = None
                owner_label = tname
                if vname:
                    vmap = index.enum_variants.get(tname, {})
                    if vname in vmap:
                        valid_fields = set(vmap[vname].keys())
                        owner_label = f"{tname}::{vname}"
                elif index.types[tname].get("kind") == "record":
                    valid_fields = set(index.record_fields.get(tname, {}).keys())
                if valid_fields is None:
                    continue
                for raw_item in body.split(","):
                    part = raw_item.strip()
                    if not part or part in ("...", ".."):
                        continue
                    fm = re.match(r"^([a-z_][a-z0-9_]*)\b", part)
                    if not fm:
                        continue
                    fname = fm.group(1)
                    if fname not in valid_fields:
                        errors.append(
                            f"{rel_str}:{lineno}: prose inline literal references unknown field '{owner_label}.{fname}'."
                        )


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


def check_markdown(index: SchemaIndex, errors: list[str]) -> tuple[set[str], set[str]]:
    md_files: list[pathlib.Path] = []
    for root_md in (REPO_ROOT / "AGENTS.md", REPO_ROOT / "GEMINI.md", REPO_ROOT / "CLAUDE.md"):
        if root_md.exists():
            md_files.append(root_md)
    if SPEC_DIR.exists():
        md_files.extend(sorted(SPEC_DIR.rglob("*.md")))

    all_referenced_gaps: set[str] = set()
    normative_referenced_gaps: set[str] = set()

    for mf in md_files:
        rel = mf.relative_to(REPO_ROOT)
        rel_str = rel.as_posix()
        lines = mf.read_text(encoding="utf-8").splitlines()

        budget = line_budget_for(rel)
        if budget is not None and len(lines) > budget:
            errors.append(f"{rel_str}: {len(lines)} lines exceeds budget of {budget}.")

        is_decision = rel_str.startswith("spec/decisions/")
        is_ledger = rel_str == "spec/MIGRATION_LEDGER.md"
        is_gap_file = rel_str.startswith("spec/gaps/")
        is_normative = rel_str.startswith(
            ("spec/engine/", "spec/protocols/", "spec/templates/", "spec/ops/")
        )
        is_engine_normative = rel_str.startswith("spec/engine/") or rel_str.startswith(
            "spec/templates/boids-benchmark/"
        )

        if is_normative or is_decision:
            validate_prose_symbols(rel_str, lines, index, errors)

        in_code_fence = False
        for lineno, line in enumerate(lines, 1):
            if line.strip().startswith("```"):
                in_code_fence = not in_code_fence
                continue

            for m in GAP_MARKER_RE.finditer(line):
                gid = m.group(1)
                if gid != "ID":
                    all_referenced_gaps.add(gid)
                    if is_normative:
                        normative_referenced_gaps.add(gid)

            if rel_str.startswith("spec/") and STRUCT_DECL_RE.match(line):
                errors.append(
                    f"{rel_str}:{lineno}: BOUND-02 violation: type declaration forbidden in Markdown ('{line.strip()}')."
                )

            if (
                rel_str.startswith("spec/")
                and not is_decision
                and not is_ledger
                and not is_gap_file
                and "spec-check: allow-retired" not in line
            ):
                for term in RETIRED_TERMS:
                    if term in line:
                        errors.append(
                            f"{rel_str}:{lineno}: retired term '{term}' found in normative spec."
                        )

            if is_engine_normative and "spec-check: allow-arpg-ref" not in line:
                for leak in ARPG_LEAK_TERMS:
                    if leak in line:
                        errors.append(
                            f"{rel_str}:{lineno}: BOUND-01 violation: ARPG identifier '{leak}' in engine/boids spec."
                        )

            if not in_code_fence:
                for lm in MD_LINK_RE.finditer(line):
                    target = lm.group(1).strip()
                    if not target or target.startswith(("http://", "https://", "mailto:", "file://")):
                        continue
                    resolved = (mf.parent / target).resolve()
                    if not resolved.exists():
                        errors.append(f"{rel_str}:{lineno}: broken relative link '{target}'.")

    return all_referenced_gaps, normative_referenced_gaps


def validate_gaps(
    all_referenced_gaps: set[str],
    normative_referenced_gaps: set[str],
    open_gap_ids: set[str],
    errors: list[str],
) -> None:
    for gid in sorted(all_referenced_gaps):
        if gid not in open_gap_ids:
            errors.append(f"GAP({gid}) marker referenced in spec/ but no spec/gaps/{gid}-*.md exists.")
    for gid in sorted(open_gap_ids):
        if gid not in normative_referenced_gaps:
            errors.append(
                f"Orphan gap file spec/gaps/{gid}-*.md is never cited by GAP({gid}) in normative spec/."
            )


def check_gaps(
    all_referenced_gaps: set[str],
    normative_referenced_gaps: set[str],
    errors: list[str],
    gaps_dir: pathlib.Path = GAPS_DIR,
) -> None:
    open_gap_ids: set[str] = set()
    if gaps_dir.exists():
        for gf in sorted(gaps_dir.glob("*.md")):
            if gf.name == "README.md":
                continue
            m = GAP_FILENAME_RE.match(gf.name)
            if not m:
                errors.append(
                    f"spec/gaps/{gf.name}: malformed gap filename (expected '<ID>-<kebab-slug>.md', e.g. 'T1-01-topic.md')."
                )
                continue
            gid = m.group(1)
            if gid in open_gap_ids:
                errors.append(f"spec/gaps/{gf.name}: duplicate gap ID '{gid}'.")
            open_gap_ids.add(gid)
    validate_gaps(all_referenced_gaps, normative_referenced_gaps, open_gap_ids, errors)


def validate_proto_text(rel_str: str, text: str, errors: list[str]) -> None:
    msg_stack: list[tuple[str, set[int]]] = []
    brace_depth = 0
    msg_depths: list[int] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        code = line.split("//", 1)[0]
        if re.search(r"\b(float|double)\b", code):
            errors.append(
                f"{rel_str}:{lineno}: DET-01 violation: float/double field forbidden in Protobuf ('{code.strip()}')."
            )
        for tok in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", code):
            if tok.lower() in ENGINE_FORBIDDEN_IDENTIFIERS:
                errors.append(
                    f"{rel_str}:{lineno}: BOUND-01 violation: game-template identifier '{tok}' in engine proto."
                )
        mm = re.search(r"\bmessage\s+([A-Z][A-Za-z0-9_]*)\s*\{", code)
        if mm:
            msg_stack.append((mm.group(1), set()))
            msg_depths.append(brace_depth + 1)
        elif msg_stack and brace_depth == msg_depths[-1]:
            fm = re.match(
                r"^\s*(?:optional|repeated|singular)?\s*(?:map<[^>]+>|[A-Za-z_][A-Za-z0-9_.]*)\s+([a-zA-Z_][A-Za-z0-9_]*)\s*=\s*(\d+)\s*(?:\[.*\])?\s*;",
                code,
            )
            if fm:
                fname, fnum = fm.group(1), int(fm.group(2))
                mname, seen_nums = msg_stack[-1]
                if fnum <= 0 or (19000 <= fnum <= 19999):
                    errors.append(
                        f"{rel_str}:{lineno}: invalid Protobuf field number {fnum} on {mname}.{fname}."
                    )
                elif fnum in seen_nums:
                    errors.append(
                        f"{rel_str}:{lineno}: duplicate Protobuf field number {fnum} in message {mname} (field '{fname}')."
                    )
                seen_nums.add(fnum)
        brace_depth += code.count("{") - code.count("}")
        while msg_depths and brace_depth < msg_depths[-1]:
            msg_stack.pop()
            msg_depths.pop()


def validate_sql_text(rel_str: str, text: str, errors: list[str]) -> None:
    # Strip -- line comments and '...' string literals for structural checks.
    cleaned_lines: list[str] = []
    depth = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        no_comment = line.split("--", 1)[0]
        no_str = re.sub(r"'([^']|'')*'", "''", no_comment)
        cleaned_lines.append(no_str)

        if re.search(r"\b(FLOAT|FLOAT4|FLOAT8|DOUBLE\s+PRECISION|REAL)\b", no_str, re.IGNORECASE):
            errors.append(f"{rel_str}:{lineno}: DET-01 violation: floating-point SQL column forbidden.")

        for col in U16_SQL_COLUMNS:
            if re.search(rf"\b{col}\s+SMALLINT\b", no_str, re.IGNORECASE):
                errors.append(
                    f"{rel_str}:{lineno}: u16 column '{col}' MUST NOT use signed SMALLINT (max 32767 < 65535); use INTEGER."
                )
            elif col in ("durability", "max_durability") and re.search(rf"(?:^|[,\(\s]){col}\s+INTEGER\b", no_str, re.IGNORECASE):
                has_lo = bool(re.search(rf"{col}\s*>=\s*0\b", no_str, re.IGNORECASE))
                has_hi = bool(re.search(rf"{col}\s*<=\s*65535\b", no_str, re.IGNORECASE))
                if not (has_lo and has_hi):
                    errors.append(
                        f"{rel_str}:{lineno}: u16 column '{col}' INTEGER must declare CHECK ({col} >= 0 AND {col} <= 65535)."
                    )
        if re.search(r"\bSMALLINT\b", no_str, re.IGNORECASE):
            for cm in re.finditer(r"(<=\s*|BETWEEN\s+\d+\s+AND\s+)(\d+)", no_str, re.IGNORECASE):
                if int(cm.group(2)) > 32767:
                    errors.append(
                        f"{rel_str}:{lineno}: SMALLINT column has impossible CHECK upper bound {cm.group(2)} > 32767."
                    )

        for ch in no_str:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    errors.append(f"{rel_str}:{lineno}: unmatched closing parenthesis ')'.")
                    depth = 0

    if depth != 0:
        errors.append(f"{rel_str}: unbalanced parentheses (net depth {depth}).")

    joined = "\n".join(cleaned_lines)
    if re.search(r",\s*\)", joined):
        errors.append(f"{rel_str}: trailing comma before ')' is invalid PostgreSQL DDL.")
    valid_stmt_re = re.compile(
        r"^(CREATE|ALTER|DROP|COMMENT|SET|DO|INSERT|BEGIN|COMMIT|GRANT|REVOKE|TRUNCATE|ANALYZE)\b",
        re.IGNORECASE,
    )
    for stmt in joined.split(";"):
        s = stmt.strip()
        if not s:
            continue
        if not valid_stmt_re.match(s):
            preview = s.splitlines()[0][:60]
            errors.append(f"{rel_str}: invalid PostgreSQL DDL statement starting with '{preview}'.")


def validate_sample_abilities_text(
    rel_str: str,
    text: str,
    valid_npc_tiers: set[str],
    errors: list[str],
    valid_targeting_modes: set[str] | None = None,
) -> None:
    def _forbid_float(s: str) -> Any:
        raise ValueError(f"DET-01 violation: JSON float literal '{s}' is forbidden; use raw q32_32 integer.")

    try:
        data = json.loads(text, parse_float=_forbid_float)
    except ValueError as exc:
        errors.append(f"{rel_str}: {exc}")
        return

    if not isinstance(data, dict):
        errors.append(f"{rel_str}: top-level JSON must be an object.")
        return

    abilities = data.get("abilities") or []
    status_effects = data.get("status_effects") or []
    global_events = data.get("global_events") or []

    defined_ability_ids = {ab.get("ability_id") for ab in abilities if _is_strict_int(ab.get("ability_id"))}
    defined_effect_ids = {se.get("effect_id") for se in status_effects if _is_strict_int(se.get("effect_id"))}

    for idx, ab in enumerate(abilities):
        aid = ab.get("ability_id", idx)
        geom = ab.get("geometry") or {}
        gtype = geom.get("type")
        if gtype not in {"Circle", "Cone", "Box"}:
            errors.append(
                f"{rel_str}: ability {aid} has invalid geometry.type '{gtype}' (expected Circle|Cone|Box)."
            )
        tmode = ab.get("targeting_mode")
        if valid_targeting_modes and tmode is not None and tmode not in valid_targeting_modes:
            errors.append(
                f"{rel_str}: ability {aid} has unknown targeting_mode '{tmode}' (valid: {sorted(valid_targeting_modes)})."
            )
        se = ab.get("status_effect_id")
        if se is not None:
            if not _is_strict_int(se) or se < 0 or se > 65535:
                errors.append(
                    f"{rel_str}: ability {aid} status_effect_id '{se}' must be null or u16 integer."
                )
            elif defined_effect_ids and se not in defined_effect_ids:
                errors.append(
                    f"{rel_str}: ability {aid} references undefined status_effect_id {se}."
                )
        if tmode == "DirectionalProjectile":
            spd = ab.get("projectile_speed_q32_32")
            fuse = ab.get("fuse_ticks", 0)
            if not _is_strict_int(spd) or spd < 0 or (fuse == 0 and spd == 0):
                errors.append(
                    f"{rel_str}: DirectionalProjectile ability {aid} must have positive projectile_speed_q32_32 (or fuse_ticks > 0 for stationary telegraphed AoE)."
                )
        for tf in ab.get("target_filters") or []:
            if not isinstance(tf, dict) or "kind" not in tf or "value" not in tf:
                errors.append(
                    f"{rel_str}: ability {aid} target_filters entry {tf!r} must be a structured object with 'kind' and 'value'."
                )

    def _walk_cascades(node: Any, ctx: str) -> None:
        if isinstance(node, dict):
            if "cascade_ability_id" in node:
                cid = node["cascade_ability_id"]
                if cid is not None and (not _is_strict_int(cid) or cid not in defined_ability_ids):
                    errors.append(
                        f"{rel_str}: {ctx} references undefined cascade_ability_id {cid!r}."
                    )
            for k, v in node.items():
                _walk_cascades(v, f"{ctx}.{k}")
        elif isinstance(node, list):
            for i, item in enumerate(node):
                _walk_cascades(item, f"{ctx}[{i}]")

    _walk_cascades(data, "root")

    for idx, ge in enumerate(global_events):
        gid = ge.get("ability_id", idx)
        se = ge.get("status_effect_id")
        if se is not None and defined_effect_ids and se not in defined_effect_ids:
            errors.append(
                f"{rel_str}: global_event {gid} references undefined status_effect_id {se}."
            )
        for tf in ge.get("target_filters") or []:
            if not isinstance(tf, dict) or "kind" not in tf or "value" not in tf:
                errors.append(
                    f"{rel_str}: global_event {gid} target_filters entry {tf!r} must be a structured object with 'kind' and 'value'."
                )

    for idx, npc in enumerate(data.get("npc_archetypes") or []):
        tier = npc.get("default_npc_tier")
        if valid_npc_tiers and tier not in valid_npc_tiers:
            errors.append(
                f"{rel_str}: npc_archetypes[{idx}] has invalid default_npc_tier '{tier}' "
                f"(valid: {sorted(valid_npc_tiers)})."
            )


def validate_scenarios_text(rel_str: str, text: str, index: SchemaIndex, errors: list[str]) -> None:
    try:
        data = json.loads(text)
    except ValueError as exc:
        errors.append(f"{rel_str}: invalid JSON: {exc}")
        return
    scenarios = data.get("scenarios") or []
    ids = [s.get("id") for s in scenarios]
    expected_ids = [chr(c) for c in range(ord("A"), ord("T") + 1)]
    if ids != expected_ids:
        errors.append(f"{rel_str}: scenario IDs {ids} != canonical A..T.")
    for s in scenarios:
        sid = s.get("id")
        for req_str in ("name", "profile", "requires_game", "setup"):
            val = s.get(req_str)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{rel_str}: Scenario {sid} missing non-empty '{req_str}'.")
        tms = s.get("timeout_ms")
        if not _is_strict_int(tms) or tms <= 0:
            errors.append(f"{rel_str}: Scenario {sid} must have positive integer 'timeout_ms'.")
        assertions = s.get("assertions")
        if not isinstance(assertions, list) or not assertions or any(not isinstance(a, str) or not a.strip() for a in assertions):
            errors.append(f"{rel_str}: Scenario {sid} must declare at least one non-empty assertion.")
        blob = " ".join([str(s.get("setup", "")), *[str(a) for a in (assertions or [])]])
        for retired in RETIRED_NPC_TIERS:
            if retired in blob:
                errors.append(f"{rel_str}: Scenario {sid} uses retired NPC tier name '{retired}'.")
        for m in TYPE_COLON_REF_RE.finditer(blob):
            tname, member = m.group(1), m.group(2)
            if tname not in index.types:
                if member[:1].isupper() and tname not in {"Option", "Result", "Ok", "Err", "Some", "None"}:
                    errors.append(f"{rel_str}: Scenario {sid} references unknown schema type '{tname}::{member}'.")
                continue
            kind = index.types[tname].get("kind")
            if kind == "enum" and member not in index.enum_variants.get(tname, {}):
                errors.append(f"{rel_str}: Scenario {sid} references unknown variant '{tname}::{member}'.")
            elif kind == "const_group" and member not in index.const_names.get(tname, set()):
                errors.append(f"{rel_str}: Scenario {sid} references unknown constant '{tname}::{member}'.")


def check_extra_artifacts(index: SchemaIndex, errors: list[str]) -> None:
    for proto in sorted(SCHEMAS_DIR.rglob("*.proto")):
        validate_proto_text(proto.relative_to(REPO_ROOT).as_posix(), proto.read_text(encoding="utf-8"), errors)
    for sql in sorted(SCHEMAS_DIR.rglob("*.sql")):
        validate_sql_text(sql.relative_to(REPO_ROOT).as_posix(), sql.read_text(encoding="utf-8"), errors)

    sample_json = SPEC_DIR / "templates" / "arpg" / "data" / "sample_abilities.json"
    if sample_json.exists():
        valid_tiers = set(index.enum_variants.get("NpcTier", {}).keys())
        valid_tmodes = set(index.enum_variants.get("TargetingMode", {}).keys())
        validate_sample_abilities_text(
            sample_json.relative_to(REPO_ROOT).as_posix(),
            sample_json.read_text(encoding="utf-8"),
            valid_tiers,
            errors,
            valid_targeting_modes=valid_tmodes,
        )

    scenarios_json = REPO_ROOT / "conformance" / "scenarios" / "scenarios_a_to_t.json"
    if scenarios_json.exists():
        validate_scenarios_text(
            scenarios_json.relative_to(REPO_ROOT).as_posix(),
            scenarios_json.read_text(encoding="utf-8"),
            index,
            errors,
        )


def main() -> int:
    errors: list[str] = []
    index = check_schemas(errors)
    all_gaps, norm_gaps = check_markdown(index, errors)
    check_gaps(all_gaps, norm_gaps, errors)
    check_extra_artifacts(index, errors)

    if errors:
        print(f"spec-check FAILED ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    schema_count = len(list(SCHEMAS_DIR.rglob("*.yaml"))) if SCHEMAS_DIR.exists() else 0
    spec_md_count = len(list(SPEC_DIR.rglob("*.md"))) if SPEC_DIR.exists() else 0
    proto_count = len(list(SCHEMAS_DIR.rglob("*.proto"))) if SCHEMAS_DIR.exists() else 0
    sql_count = len(list(SCHEMAS_DIR.rglob("*.sql"))) if SCHEMAS_DIR.exists() else 0
    print(
        f"spec-check PASSED ({schema_count} YAML schema(s), {proto_count} proto, {sql_count} SQL, "
        f"{spec_md_count} spec markdown file(s); prose symbols, wire size budgets & two-way gaps verified)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
