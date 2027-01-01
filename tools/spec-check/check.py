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
     - ArpgDotPulsePayload + 2B prefix <= ActiveStatusEffect.pulse_payload (52)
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

import hashlib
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
    proto_messages: dict[str, set[str]] = field(default_factory=dict)


class StrictSchemaLoader(yaml.SafeLoader):
    """YAML loader that rejects duplicate keys, aliases, floats, YAML 1.1 bools, and leading-zero ints."""


def _check_bool(loader: yaml.Loader, node: yaml.ScalarNode) -> bool:
    raw = node.value.strip().lower()
    if raw not in {"true", "false"}:
        raise yaml.constructor.ConstructorError(
            None,
            None,
            f"YAML 1.1 non-standard boolean literal '{node.value}' is forbidden; use explicit 'true' or 'false'.",
            node.start_mark,
        )
    return raw == "true"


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


StrictSchemaLoader.add_constructor("tag:yaml.org,2002:bool", _check_bool)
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
                    if not _is_strict_int(ml) or ml <= 0 or ml > 4294967295:
                        errors.append(
                            f"{rel}: {owner}.{fname} max_len '{ml}' MUST be in [1, 4294967295] (u32 wire prefix)."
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
                k, refs, needs_max = parse_type_expr(inner)
                if k in ("FORBIDDEN", "INVALID") or needs_max:
                    errors.append(f"{rel}: {tname}.inner '{inner}' is invalid, forbidden, or unbounded variable-length.")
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

    _detect_schema_cycles(index, errors)

    if check_size_budgets and not errors:
        _check_wire_size_budgets(index, errors)
        _check_canonical_constants_and_defaults(index, errors, root=root)

    return index


def _detect_schema_cycles(index: SchemaIndex, errors: list[str]) -> None:
    """Detect recursive/cyclic type definitions and unbounded newtype aliases across ALL declared types."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def walk_expr(t_expr: str, path: list[str]) -> None:
        t = t_expr.strip()
        if t in PRIMITIVES or t in FORBIDDEN_TYPES:
            return
        for pat in (r"option<(.+)>", r"vec<(.+)>"):
            m = re.fullmatch(pat, t)
            if m:
                walk_expr(m.group(1), path)
                return
        m = re.fullmatch(r"array<([^,]+),\s*\d+>", t)
        if m:
            walk_expr(m.group(1), path)
            return
        m = re.fullmatch(r"ordered_map<([^,]+),\s*(.+)>", t)
        if m:
            walk_expr(m.group(1), path)
            walk_expr(m.group(2), path)
            return
        if t in index.types:
            visit(t, path)

    def visit(tname: str, path: list[str]) -> None:
        st = state.get(tname, 0)
        if st == 2:
            return
        if st == 1:
            cyc = " -> ".join(path[path.index(tname):] + [tname])
            errors.append(f"Cyclic schema type definition detected: {cyc}.")
            return
        state[tname] = 1
        tdef = index.types[tname]
        kind = tdef.get("kind")
        if kind == "newtype":
            walk_expr(str(tdef.get("inner", "")), path + [tname])
        elif kind == "record":
            for f in tdef.get("fields") or []:
                if isinstance(f, dict) and "type" in f:
                    walk_expr(str(f["type"]), path + [tname])
        elif kind == "enum":
            for v in tdef.get("variants") or []:
                if isinstance(v, dict):
                    for f in v.get("fields") or []:
                        if isinstance(f, dict) and "type" in f:
                            walk_expr(str(f["type"]), path + [tname])
        state[tname] = 2

    for tname in sorted(index.types):
        if state.get(tname, 0) == 0:
            visit(tname, [])


SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*)?"
    r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?$"
)


def validate_version_manifest(vdata: Any, errors: list[str]) -> tuple[int, int | None]:
    """Validate spec/VERSION strict SemVer, u16 wire_protocol_version, schema_grammar_version, and required u16 game_schema_versions."""
    if not isinstance(vdata, dict):
        errors.append("spec/VERSION: top-level document must be a mapping.")
        return 1, None
    spec_ver = vdata.get("spec_version")
    if not isinstance(spec_ver, str) or not SEMVER_RE.match(spec_ver):
        errors.append(f"spec/VERSION: spec_version {spec_ver!r} is not valid SemVer.")
    wpv = vdata.get("wire_protocol_version")
    if not _is_strict_int(wpv) or not (1 <= wpv <= 65535):
        errors.append(
            f"spec/VERSION: wire_protocol_version {wpv!r} must be a u16 integer in [1, 65535]."
        )
    sgv = vdata.get("schema_grammar_version")
    if not _is_strict_int(sgv) or sgv <= 0:
        errors.append(f"spec/VERSION: schema_grammar_version {sgv!r} must be a positive integer.")
        sgv = 1
    gsv = vdata.get("game_schema_versions")
    arpg_ver: int | None = None
    if not isinstance(gsv, dict) or not gsv:
        errors.append("spec/VERSION: game_schema_versions must be a non-empty mapping of u16 versions.")
    else:
        for gname, gval in gsv.items():
            if not _is_strict_int(gval) or not (1 <= gval <= 65535):
                errors.append(
                    f"spec/VERSION: game_schema_versions.{gname} {gval!r} must be a u16 integer in [1, 65535]."
                )
        if "arpg" in gsv and _is_strict_int(gsv["arpg"]) and 1 <= gsv["arpg"] <= 65535:
            arpg_ver = gsv["arpg"]
    return sgv, arpg_ver


CUTOVER_MINUS_RE = re.compile(r"cutover_tick\s*-\s*(\d+)")
PROSE_CONST_EQ_RE = re.compile(r"\b([A-Z][A-Z0-9_]{2,})(?:\s*:\s*[a-z0-9_]+)?\s*=\s*`?(\d+)`?(?!\s*x\b)")
PROSE_CONST_PAREN_RE = re.compile(r"`([A-Z][A-Z0-9_]{2,})`\s*\(\s*`(\d+)`\s*\)")


def validate_split_fence_and_snapshot_caps(
    index: SchemaIndex, errors: list[str], root: pathlib.Path = REPO_ROOT
) -> None:
    """Enforce SplitSnapshot/MergeSnapshot ledger_buckets (>= 80), event_dedupe_entries (>= EVENT_DEDUPE_CAPACITY), completed_handoffs (>= COMPLETED_HANDOFF_CACHE_MAX_ENTRIES), and exact cutover_tick - 1 fence."""
    def _const_val(group: str, name: str, fallback: int) -> int:
        tdef = index.types.get(group)
        if isinstance(tdef, dict) and tdef.get("kind") == "const_group":
            for entry in tdef.get("values") or []:
                if entry.get("name") == name and _is_strict_int(entry.get("value")):
                    return entry["value"]
        return fallback

    dedupe_cap = _const_val("ProtocolLimits", "EVENT_DEDUPE_CAPACITY", 8192)
    handoff_cache_cap = _const_val("HandoffCacheLimits", "COMPLETED_HANDOFF_CACHE_MAX_ENTRIES", 4096)
    for snap_type in ("SplitSnapshot", "MergeSnapshot"):
        if snap_type in index.record_fields:
            fdef = index.record_fields[snap_type].get("ledger_buckets")
            cap = fdef.get("max_len") if fdef else None
            if not _is_strict_int(cap) or cap < 80:
                errors.append(
                    f"handoffs.yaml: {snap_type}.ledger_buckets.max_len ({cap!r}) MUST be >= 80 "
                    f"(60 live + 15 deferred future-skew buckets)."
                )
            ed_def = index.record_fields[snap_type].get("event_dedupe_entries")
            ed_cap = ed_def.get("max_len") if ed_def else None
            if not _is_strict_int(ed_cap) or ed_cap < dedupe_cap:
                errors.append(
                    f"handoffs.yaml: {snap_type}.event_dedupe_entries.max_len ({ed_cap!r}) MUST be >= EVENT_DEDUPE_CAPACITY ({dedupe_cap})."
                )
            ch_def = index.record_fields[snap_type].get("completed_handoffs")
            ch_cap = ch_def.get("max_len") if ch_def else None
            if not _is_strict_int(ch_cap) or ch_cap < handoff_cache_cap:
                errors.append(
                    f"handoffs.yaml: {snap_type}.completed_handoffs.max_len ({ch_cap!r}) MUST be >= COMPLETED_HANDOFF_CACHE_MAX_ENTRIES ({handoff_cache_cap})."
                )
    for proto_name in ("split.md", "merge.md"):
        pmd = root / "spec" / "protocols" / proto_name
        if pmd.exists():
            ptext = pmd.read_text(encoding="utf-8")
            bad_offsets = sorted({int(m.group(1)) for m in CUTOVER_MINUS_RE.finditer(ptext) if int(m.group(1)) != 1})
            for k in bad_offsets:
                errors.append(
                    f"spec/protocols/{proto_name}: forbidden promotion fence drift 'cutover_tick - {k}' (must be 'cutover_tick - 1')."
                )
            if not re.search(r"cutover_tick\s*-\s*1\b", ptext):
                errors.append(
                    f"spec/protocols/{proto_name}: missing required promotion fence 'cutover_tick - 1'."
                )


def validate_prose_constants_against_yaml(
    index: SchemaIndex, errors: list[str], root: pathlib.Path = REPO_ROOT
) -> None:
    """Generic prose-vs-YAML verifier: scan ALL spec/**/*.md for CONSTANT_NAME = <int> or `CONSTANT_NAME` (`<int>`)."""
    yaml_consts: dict[str, set[int]] = {}
    for tname, tdef in index.types.items():
        if not isinstance(tdef, dict) or tdef.get("kind") != "const_group":
            continue
        for entry in tdef.get("values") or []:
            cname = entry.get("name")
            cval = entry.get("value")
            if isinstance(cname, str) and _is_strict_int(cval):
                yaml_consts.setdefault(cname, set()).add(cval)

    spec_dir = root / "spec"
    if not spec_dir.exists() or not yaml_consts:
        return
    for md in sorted(spec_dir.rglob("*.md")):
        rel = md.relative_to(root).as_posix()
        text = md.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for rx in (PROSE_CONST_EQ_RE, PROSE_CONST_PAREN_RE):
                for m in rx.finditer(line):
                    cname, raw_val = m.group(1), int(m.group(2))
                    if cname not in yaml_consts:
                        continue
                    allowed = yaml_consts[cname]
                    if raw_val not in allowed:
                        expected_str = str(next(iter(allowed))) if len(allowed) == 1 else str(sorted(allowed))
                        errors.append(
                            f"{rel}:{lineno}: constant drift in prose: '{cname}' = {raw_val} != YAML {expected_str}."
                        )


def validate_critical_constants_cross_check(
    index: SchemaIndex, errors: list[str], root: pathlib.Path = REPO_ROOT
) -> None:
    """Cross-check ProtocolLimits across YAML, normative prose, oracle.py, and KiDi default curve table."""
    def get_const(group: str, name: str) -> Any:
        tdef = index.types.get(group)
        if not isinstance(tdef, dict) or tdef.get("kind") != "const_group":
            return None
        for entry in tdef.get("values") or []:
            if entry.get("name") == name:
                return entry.get("value")
        return None

    expected_grouped_consts = {
        "LedgerLimits": {
            "MAX_EVENT_AGE_TICKS": 60,
            "MAX_FUTURE_SKEW_TICKS": 15,
            "MAX_CLIENT_WS_FRAME_BYTES": 65536,
        },
        "LeaseAndCutoverLimits": {
            "ARBITER_LEASE_DURATION_MS": 10000,
            "CONTROLLER_REASSIGN_LEASE_MS": 12000,
            "CONTROLLER_GRANT_FRESHNESS_MS": 2000,
            "PREPARE_SHADOW_TTL_TICKS": 420,
            "PRE_FREEZE_SETTLE_BUDGET_TICKS": 240,
            "SPLIT_CUTOVER_TIMEOUT_TICKS": 600,
            "EVENT_DEDUPE_TTL_TICKS": 3600,
        },
        "ControllerElectionLimits": {
            "CONTROLLER_NEW_LEADER_GRACE_MS": 12000,
        },
        "HandoffCacheLimits": {
            "COMPLETED_HANDOFF_CACHE_TTL_TICKS": 1200,
            "COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS": 30,
            "COMPLETED_HANDOFF_CACHE_MAX_ENTRIES": 4096,
        },
        "RudpLimits": {
            "RUDP_RELIABLE_WINDOW": 32,
            "COMMIT_ACK_RETRY_TICKS": 180,
            "RUDP_SENDER_QUEUE_MAX": 1024,
        },
        "RudpTimeoutLimits": {
            "RUDP_RETRANSMIT_TIMEOUT_TICKS": 180,
        },
        "ProtocolLimits": {
            "MAX_RETAINED_DATA_EPOCHS": 4,
            "MAX_ATTACHED_ZONES_PER_HOST": 8,
            "MAX_DYNAMIC_OBSTACLES_PER_ARBITER": 64,
            "METRONOME_GAIN_US_PER_TICK": 200,
            "PRE_PROMOTION_BUFFER_CAP": 1024,
            "EVENT_DEDUPE_CAPACITY": 8192,
        },
    }
    all_proto_vals: dict[str, Any] = {}
    for grp_name, cmap in expected_grouped_consts.items():
        if grp_name in index.types:
            for cname, expected in cmap.items():
                actual = get_const(grp_name, cname)
                all_proto_vals[cname] = actual
                if actual != expected:
                    errors.append(
                        f"Canonical constant drift: {grp_name}::{cname} = {actual!r}, expected {expected!r}."
                    )
    ld = all_proto_vals.get("ARBITER_LEASE_DURATION_MS")
    rl = all_proto_vals.get("CONTROLLER_REASSIGN_LEASE_MS")
    ng = all_proto_vals.get("CONTROLLER_NEW_LEADER_GRACE_MS")
    pttl = all_proto_vals.get("PREPARE_SHADOW_TTL_TICKS")
    cretry = all_proto_vals.get("COMMIT_ACK_RETRY_TICKS")
    if _is_strict_int(ld) and _is_strict_int(rl) and not (ld < rl):
        errors.append(
            f"Lease fence violation: ARBITER_LEASE_DURATION_MS ({ld}) MUST be strictly < CONTROLLER_REASSIGN_LEASE_MS ({rl})."
        )
    if _is_strict_int(ng) and _is_strict_int(rl) and not (ng >= rl):
        errors.append(
            f"Lease grace violation: CONTROLLER_NEW_LEADER_GRACE_MS ({ng}) MUST be >= CONTROLLER_REASSIGN_LEASE_MS ({rl})."
        )
    if _is_strict_int(pttl) and _is_strict_int(cretry) and not (pttl >= cretry + 180):
        errors.append(
            f"Shadow TTL violation: PREPARE_SHADOW_TTL_TICKS ({pttl}) MUST be >= COMMIT_ACK_RETRY_TICKS + 180 ({cretry + 180})."
        )

    # Enforce MeshAuthHeader contains sender_kind, dest_kind, sender_id, dest_id and is exactly 69 bytes.
    if "MeshAuthHeader" in index.types:
        mh_fields = set(index.record_fields.get("MeshAuthHeader", {}).keys())
        for req_f in ("sender_kind", "dest_kind", "sender_id", "dest_id"):
            if req_f not in mh_fields:
                errors.append(f"primitives.yaml: MeshAuthHeader missing required field '{req_f}'.")
        try:
            mh_bytes = compute_max_wire_bytes("MeshAuthHeader", index)
            if mh_bytes != 69:
                errors.append(f"primitives.yaml: MeshAuthHeader wire size {mh_bytes}B != canonical 69B.")
        except ValueError as exc:
            errors.append(f"primitives.yaml: MeshAuthHeader wire size check failed: {exc}")

    # Cross-check oracle.py constant assignments
    oracle_py = root / "tools" / "spec-oracle" / "oracle.py"
    if oracle_py.exists() and all_proto_vals:
        otext = oracle_py.read_text(encoding="utf-8")
        for cname in (
            "SPLIT_CUTOVER_TIMEOUT_TICKS",
            "PRE_FREEZE_SETTLE_BUDGET_TICKS",
            "PRE_PROMOTION_BUFFER_CAP",
            "ARBITER_LEASE_DURATION_MS",
            "CONTROLLER_REASSIGN_LEASE_MS",
            "CONTROLLER_NEW_LEADER_GRACE_MS",
            "COMPLETED_HANDOFF_CACHE_TTL_TICKS",
            "COMPLETED_HANDOFF_CACHE_SKEW_GUARD_TICKS",
            "COMPLETED_HANDOFF_CACHE_MAX_ENTRIES",
            "COMMIT_ACK_RETRY_TICKS",
            "PREPARE_SHADOW_TTL_TICKS",
            "EVENT_DEDUPE_CAPACITY",
            "EVENT_DEDUPE_TTL_TICKS",
            "MAX_FUTURE_SKEW_TICKS",
            "RUDP_RELIABLE_WINDOW",
            "RUDP_SENDER_QUEUE_MAX",
            "RUDP_RETRANSMIT_TIMEOUT_TICKS",
            "MAX_RETAINED_DATA_EPOCHS",
            "MAX_ATTACHED_ZONES_PER_HOST",
        ):
            yval = all_proto_vals.get(cname)
            m = re.search(rf"^{cname}\s*=\s*(\d+)\b", otext, re.MULTILINE)
            if yval is not None and (not m or int(m.group(1)) != yval):
                errors.append(
                    f"tools/spec-oracle/oracle.py: constant {cname} = {m.group(1) if m else None!r} != YAML {yval}."
                )

    # Generic prose-vs-YAML scan across ALL spec/**/*.md
    validate_prose_constants_against_yaml(index, errors, root=root)

    # Cross-check ADR-0006 RUDP window/queue & metronome.md gain
    adr6 = root / "spec" / "decisions" / "0006-transport-and-spec-versioning.md"
    if adr6.exists():
        a6text = adr6.read_text(encoding="utf-8")
        for cname, expected in (("RUDP_RELIABLE_WINDOW", 32), ("RUDP_SENDER_QUEUE_MAX", 1024)):
            if f"`{cname} = {expected}`" not in a6text:
                errors.append(f"spec/decisions/0006-transport-and-spec-versioning.md: missing `{cname} = {expected}`.")

    metro_md = root / "spec" / "engine" / "spatial-arbiter" / "metronome.md"
    if metro_md.exists():
        mtext = metro_md.read_text(encoding="utf-8")
        gain_val = all_proto_vals.get("METRONOME_GAIN_US_PER_TICK") or 200
        if not re.search(rf"`METRONOME_GAIN_US_PER_TICK`\s*\|\s*`{gain_val}`", mtext):
            errors.append(f"spec/engine/spatial-arbiter/metronome.md: METRONOME_GAIN_US_PER_TICK table value != {gain_val}.")
        ld_v = ld if ld is not None else 10000
        rl_v = rl if rl is not None else 12000
        if f"`ARBITER_LEASE_DURATION_MS = {ld_v}`" not in mtext or f"`CONTROLLER_REASSIGN_LEASE_MS = {rl_v}`" not in mtext:
            errors.append("spec/engine/spatial-arbiter/metronome.md: missing canonical host-monotonic lease constants.")

    # Cross-check prose max_len mentions against YAML schema declarations
    prose_max_len_checks = [
        ("spec/protocols/entity-handoff.md", "EntitySnapshot", "attached_zones"),
        ("spec/engine/spatial-arbiter/projectiles.md", "EntitySnapshot", "attached_zones"),
        ("spec/engine/game-plugin/interface.md", "ActionOutcome", "spawn_entities"),
        ("spec/engine/game-plugin/interface.md", "ActionOutcome", "meta_requests"),
        ("spec/protocols/split.md", "SplitSnapshot", "ledger_buckets"),
        ("spec/protocols/merge.md", "MergeSnapshot", "ledger_buckets"),
    ]
    for rel_md, rec_name, field_name in prose_max_len_checks:
        p = root / rel_md
        if p.exists() and rec_name in index.record_fields and field_name in index.record_fields[rec_name]:
            expected_cap = index.record_fields[rec_name][field_name].get("max_len")
            if _is_strict_int(expected_cap):
                txt = p.read_text(encoding="utf-8")
                if f"`max_len: {expected_cap}`" not in txt:
                    errors.append(
                        f"{rel_md}: missing canonical `max_len: {expected_cap}` for {rec_name}.{field_name}."
                    )

    validate_critical_enum_ids_and_arpg_constants(index, errors)

    # Cross-check KiDi reference curve table in kinematic-dilation.md against conformance/vectors/dilation_curve.json
    kidi_md = root / "spec" / "engine" / "spatial-arbiter" / "kinematic-dilation.md"
    dvec_path = root / "conformance" / "vectors" / "dilation_curve.json"
    if kidi_md.exists() and dvec_path.exists():
        ktext = kidi_md.read_text(encoding="utf-8")
        dvec = json.loads(dvec_path.read_text(encoding="utf-8"))
        curve_map = {
            c["entity_count"]: c["expected_raw_i64"]
            for c in dvec.get("curve_cases", [])
            if c.get("curve_exponent") == 2
        }
        row_re = re.compile(r"^\|\s*`(?:<= |>= )?(\d+)`\s*\|\s*`(\d+)`\s*\|")
        matched_rows = 0
        for lineno, line in enumerate(ktext.splitlines(), 1):
            m = row_re.match(line)
            if not m:
                continue
            cnt, raw_val = int(m.group(1)), int(m.group(2))
            if cnt in curve_map:
                matched_rows += 1
                if raw_val != curve_map[cnt]:
                    errors.append(
                        f"spec/engine/spatial-arbiter/kinematic-dilation.md:{lineno}: KiDi table for count={cnt} "
                        f"is {raw_val} != dilation_curve.json {curve_map[cnt]}."
                    )
        if matched_rows < 5:
            errors.append("spec/engine/spatial-arbiter/kinematic-dilation.md: expected >= 5 verifiable KiDi table rows.")


def validate_critical_enum_ids_and_arpg_constants(
    index: SchemaIndex, errors: list[str]
) -> None:
    """Guard critical wire enum discriminants and non-zero sentinel ARPG constants."""
    def _enum_variant_id(enum_name: str, variant_name: str) -> Any:
        tdef = index.types.get(enum_name)
        if not isinstance(tdef, dict) or tdef.get("kind") != "enum":
            return None
        for v in tdef.get("variants") or []:
            if v.get("name") == variant_name:
                return v.get("id")
        return None

    def _const_val(grp_name: str, const_name: str) -> Any:
        tdef = index.types.get(grp_name)
        if not isinstance(tdef, dict) or tdef.get("kind") != "const_group":
            return None
        for entry in tdef.get("values") or []:
            if entry.get("name") == const_name:
                return entry.get("value")
        return None

    if "RejectReason" in index.types:
        tc_id = _enum_variant_id("RejectReason", "TopologyChanged")
        if tc_id != 12:
            errors.append(f"Canonical enum discriminant drift: RejectReason::TopologyChanged = {tc_id!r}, expected 12.")
    if "ArpgMetaErrorCode" in index.types:
        inv_id = _enum_variant_id("ArpgMetaErrorCode", "InventoryFull")
        if inv_id != 5:
            errors.append(f"Canonical enum discriminant drift: ArpgMetaErrorCode::InventoryFull = {inv_id!r}, expected 5.")
    if "ArpgArchetypeConstants" in index.types:
        wl_vals = {}
        for entry in index.types["ArpgArchetypeConstants"].get("values") or []:
            wl_vals[entry.get("name")] = entry.get("value")
        for arch_name in ("WORLD_LOOT_ARCHETYPE_ID", "WORLD_INTERACTABLE_ARCHETYPE_ID", "COMBAT_NPC_ARCHETYPE_ID"):
            aval = wl_vals.get(arch_name)
            if not _is_strict_int(aval) or aval == 0:
                errors.append(
                    f"Canonical constant drift: ArpgArchetypeConstants::{arch_name} = {aval!r} must be a non-zero integer."
                )
        if len(set(wl_vals.values())) != len(wl_vals):
            errors.append(f"Canonical constant drift: duplicate values in ArpgArchetypeConstants: {wl_vals!r}.")
    if "ArpgRejectReason" in index.types:
        r_vals = index.types["ArpgRejectReason"].get("values") or []
        if not r_vals:
            errors.append("ARPG schema error: ArpgRejectReason must declare at least one reason code.")
        for entry in r_vals:
            rname, rval = entry.get("name"), entry.get("value")
            if not _is_strict_int(rval) or not (0x0100 <= rval <= 0xFFFF):
                errors.append(
                    f"ArpgRejectReason::{rname} = {rval!r} must lie strictly inside 0x0100..=0xFFFF (injective outcome_code contract)."
                )
    if "CombatContext" in index.record_fields:
        for req_cc_field in ("damage_breakdown", "attacker_arbiter_id"):
            if req_cc_field not in index.record_fields["CombatContext"]:
                errors.append(f"ARPG schema error: CombatContext missing required field '{req_cc_field}'.")
    if "ParticipantContribution" in index.record_fields:
        if "healing_done" not in index.record_fields["ParticipantContribution"]:
            errors.append("ARPG schema error: ParticipantContribution missing required field 'healing_done'.")
    if "ArpgMetaCommand" in index.enum_variants and "UpdateBaseStats" in index.enum_variants["ArpgMetaCommand"]:
        if "cast_seq" in index.enum_variants["ArpgMetaCommand"]["UpdateBaseStats"]:
            errors.append(
                "ARPG schema error: ArpgMetaCommand::UpdateBaseStats MUST NOT contain Arbiter-owned 'cast_seq'."
            )
    if "ArpgRelayPayload" in index.enum_variants:
        required_relay_variants = {
            "CrossSeamHit",
            "ClaimRequest",
            "ClaimResult",
            "StatusSpread",
            "LeechHeal",
            "ReactiveProcRequest",
        }
        actual_relay_variants = set(index.enum_variants["ArpgRelayPayload"].keys())
        missing_rv = required_relay_variants - actual_relay_variants
        if missing_rv:
            errors.append(
                f"ARPG schema error: ArpgRelayPayload missing required variants {sorted(missing_rv)}."
            )
    else:
        errors.append("ARPG schema error: missing required discriminated enum 'ArpgRelayPayload'.")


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

    if "DilationConfig" in index.record_fields:
        cexp = index.record_fields["DilationConfig"].get("curve_exponent", {}).get("default")
        if cexp not in (1, 2, 3):
            errors.append(
                f"Canonical DilationConfig default drift: curve_exponent default {cexp!r} must be in {{1, 2, 3}}."
            )

    if "EngineIntentId" in index.types:
        for entry in index.types["EngineIntentId"].get("values") or []:
            ename, eval_ = entry.get("name"), entry.get("value")
            if ename == "GAME_INTENT_MIN":
                if eval_ != 256:
                    errors.append(f"EngineIntentId::GAME_INTENT_MIN = {eval_!r}, expected 256.")
            elif _is_strict_int(eval_) and not (0 <= eval_ < 256):
                errors.append(f"EngineIntentId::{ename} = {eval_!r} must be in [0, 255] (< 256).")

    if "ArpgIntentId" in index.types:
        for entry in index.types["ArpgIntentId"].get("values") or []:
            aname, aval = entry.get("name"), entry.get("value")
            if _is_strict_int(aval) and aval < 256:
                errors.append(f"ArpgIntentId::{aname} = {aval!r} must be >= 256 (ADR-0003 §4).")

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

    # Cross-check prose numeric defaults in ghosts.md, ingress-and-buckets.md, handoffs, and event-bus-and-dlq.md
    if "LiveConfig" in index.record_fields and "BootConfig" in index.record_fields:
        ghosts_md = root / "spec" / "engine" / "spatial-arbiter" / "ghosts.md"
        if ghosts_md.exists():
            gtext = ghosts_md.read_text(encoding="utf-8")
            for k in (
                "keyframe_interval_ticks",
                "ghost_anomaly_margin",
                "ghost_high_speed_threshold",
                "ghost_teleport_distance",
                "ghost_degraded_ttl_ticks",
                "ghost_render_ttl_ticks",
            ):
                dflt = index.record_fields["LiveConfig"][k]["default"]
                needle = f'"{dflt}"' if isinstance(dflt, str) else str(dflt)
                m = re.search(rf"`{k}`\s*\|\s*`([^`]+)`", gtext)
                if m and m.group(1).strip('"') != str(dflt):
                    errors.append(
                        f"spec/engine/spatial-arbiter/ghosts.md: table default for '{k}' is {m.group(1)} != config.yaml {needle}."
                    )

        ing_md = root / "spec" / "engine" / "spatial-arbiter" / "ingress-and-buckets.md"
        if ing_md.exists():
            itext = ing_md.read_text(encoding="utf-8")
            for k in (
                "external_inbox_capacity",
                "internal_inbox_capacity",
                "controller_inbox_capacity",
                "stale_proposals_capacity",
                "proposal_bucket_capacity",
                "proposal_bucket_refill_per_tick",
            ):
                dflt = index.record_fields["BootConfig"][k]["default"]
                m = re.search(
                    rf"^\|\s*(?:`{k}`\s*\|\s*`BootConfig`|`[^`]+`\s*\|\s*`{k}`)\s*\|\s*`([^`]+)`",
                    itext,
                    re.MULTILINE,
                )
                if m and m.group(1) != str(dflt):
                    errors.append(
                        f"spec/engine/spatial-arbiter/ingress-and-buckets.md: table default for '{k}' is {m.group(1)} != BootConfig {dflt}."
                    )

        for hp in ("projectile-handoff.md", "entity-handoff.md"):
            p = root / "spec" / "protocols" / hp
            if p.exists():
                ptext = p.read_text(encoding="utf-8")
                if "`PREPARE_SHADOW_TTL_TICKS = 420`" not in ptext:
                    errors.append(f"spec/protocols/{hp}: missing canonical `PREPARE_SHADOW_TTL_TICKS = 420` lock.")

        dlq_md = root / "spec" / "engine" / "meta-platform" / "event-bus-and-dlq.md"
        if dlq_md.exists() and "ActionOutcome" in index.record_fields and "DeadLetterRecord" in index.record_fields:
            dtext = dlq_md.read_text(encoding="utf-8")
            he_cap = index.record_fields["ActionOutcome"]["hard_events"]["max_len"]
            dl_cap = index.record_fields["DeadLetterRecord"]["original_payload"]["max_len"]
            if f"`max_len: {he_cap}`" not in dtext:
                errors.append(f"spec/engine/meta-platform/event-bus-and-dlq.md: missing `max_len: {he_cap}` for hard_events.")
            if f"`max_len: {dl_cap}`" not in dtext:
                errors.append(f"spec/engine/meta-platform/event-bus-and-dlq.md: missing `max_len: {dl_cap}` for original_payload.")

    validate_split_fence_and_snapshot_caps(index, errors, root=root)
    validate_critical_constants_cross_check(index, errors, root=root)
    validate_arpg_doc_consistency(index, errors, root=root)


def validate_arpg_doc_consistency(
    index: SchemaIndex, errors: list[str], root: pathlib.Path = REPO_ROOT
) -> None:
    """Verify documented ArpgEntityExt byte size, ArpgMetaRequest count, and 13-step count match schemas."""
    if "ArpgEntityExt" in index.types:
        worst = compute_max_wire_bytes("ArpgEntityExt", index) + 2
        if worst > 4096:
            errors.append(f"MEM-01: ArpgEntityExt (+2B prefix) = {worst}B exceeds 4096B.")
        stats_yaml = root / "spec" / "schemas" / "templates" / "arpg" / "stats.yaml"
        if stats_yaml.exists():
            stext = stats_yaml.read_text(encoding="utf-8")
            if f"{worst} bytes" not in stext:
                errors.append(
                    f"spec/schemas/templates/arpg/stats.yaml: ArpgEntityExt doc missing exact worst-case size '{worst} bytes'."
                )
        attr_md = root / "spec" / "templates" / "arpg" / "rules" / "attributes-and-stats.md"
        if attr_md.exists():
            atext = attr_md.read_text(encoding="utf-8")
            if f"`{worst}` bytes" not in atext:
                errors.append(
                    f"spec/templates/arpg/rules/attributes-and-stats.md: missing exact ArpgEntityExt worst-case size '`{worst}` bytes'."
                )
            for stale in ("3662", "3622", "3660", "3906", "3908", "3928"):
                if stale in atext:
                    errors.append(
                        f"spec/templates/arpg/rules/attributes-and-stats.md: contains stale ArpgEntityExt size '{stale}'."
                    )
    for ext_type in ("ArpgNpcExt", "ArpgWorldLootExt", "ArpgInteractableExt"):
        if ext_type in index.types:
            ext_worst = compute_max_wire_bytes(ext_type, index) + 2
            if ext_worst > 4096:
                errors.append(f"MEM-01: {ext_type} (+2B prefix) = {ext_worst}B exceeds 4096B.")
    if "ArpgMetaRequest" in index.types:
        expected_cnt = len(index.types["ArpgMetaRequest"].get("variants") or [])
        char_md = root / "spec" / "templates" / "arpg" / "meta" / "character-and-progression.md"
        if char_md.exists():
            ctext = char_md.read_text(encoding="utf-8")
            m = re.search(r"from the (\d+) in-world", ctext)
            if not m or int(m.group(1)) != expected_cnt:
                actual = m.group(1) if m else "<missing>"
                errors.append(
                    f"spec/templates/arpg/meta/character-and-progression.md: ArpgMetaRequest count {actual} != schema count {expected_cnt}."
                )
    ledger_md = root / "spec" / "MIGRATION_LEDGER.md"
    if ledger_md.exists():
        ltext = ledger_md.read_text(encoding="utf-8")
        if "ArpgIntentId" in index.types:
            ivals = [e["value"] for e in (index.types["ArpgIntentId"].get("values") or []) if _is_strict_int(e.get("value"))]
            exp_icnt = len(ivals)
            exp_imax = f"0x{max(ivals):04X}"
            im = re.search(r"(\d+)\s+ARPG intents\s+\(`0x0110`–`(0x[0-9A-Fa-f]+)`\)", ltext)
            if not im or int(im.group(1)) != exp_icnt or im.group(2).upper() != exp_imax.upper():
                got = f"{im.group(1)} ({im.group(2)})" if im else "<missing>"
                errors.append(
                    f"spec/MIGRATION_LEDGER.md: ARPG intent count/max {got} != schema {exp_icnt} ({exp_imax})."
                )
        if "ArpgHardEvent" in index.types:
            exp_he = len(index.types["ArpgHardEvent"].get("variants") or [])
            hm = re.search(r"(\d+)\s+`ArpgHardEvent`\s+variants", ltext)
            if not hm or int(hm.group(1)) != exp_he:
                got_he = hm.group(1) if hm else "<missing>"
                errors.append(
                    f"spec/MIGRATION_LEDGER.md: ArpgHardEvent count {got_he} != schema count {exp_he}."
                )
        if "ArpgMetaRequest" in index.types and "ArpgMetaResponse" in index.types:
            exp_req = len(index.types["ArpgMetaRequest"].get("variants") or [])
            exp_resp = len(index.types["ArpgMetaResponse"].get("variants") or [])
            mm = re.search(r"(\d+)\s+ARPG\s+`ArpgMetaRequest`\s+&\s+(\d+)\s+`ArpgMetaResponse`", ltext)
            if not mm or int(mm.group(1)) != exp_req or int(mm.group(2)) != exp_resp:
                got_mm = f"{mm.group(1)}/{mm.group(2)}" if mm else "<missing>"
                errors.append(
                    f"spec/MIGRATION_LEDGER.md: ArpgMetaRequest/Response count {got_mm} != schema {exp_req}/{exp_resp}."
                )
    arpg_dir = root / "spec" / "templates" / "arpg"
    if arpg_dir.exists():
        for md in sorted(arpg_dir.rglob("*.md")):
            mtext = md.read_text(encoding="utf-8")
            if "11-step" in mtext:
                rel = md.relative_to(root).as_posix()
                errors.append(f"{rel}: stale '11-step' combat pipeline reference (expected '13-step').")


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
        # 69B MeshAuthHeader + 8B ADR-0004 envelope header = 77B overhead; IPv4 UDP max = 65507B
        UDP_MAX_PAYLOAD = 65507 - 77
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
                f"MEM-01 UDP MTU overflow: worst-case '{label}' = {size}B (+77B RUDP/env = {size + 77}B > 65507B)."
            )

    # Entity extension caps (storage + downstream + client self-view)
    for ext_type in ("ArpgEntityExt", "ArpgNpcExt", "ArpgWorldLootExt", "ArpgInteractableExt"):
        check_record_field(ext_type, "EntityRecord", "game_ext", extra_prefix_bytes=2)
    check_variant_field("ArpgEntityExt", "DownstreamPayload", "EntityDelta", "game_ext_delta", extra_prefix_bytes=2)
    check_record_field("ArpgEntityExt", "EntityDeltaSnapshot", "game_ext_delta", extra_prefix_bytes=2)
    check_record_field("ArpgEntityDelta", "EntityDeltaSnapshot", "game_ext_delta", extra_prefix_bytes=2)
    # Spawn metadata cap
    check_variant_field("ArpgSpawnMetadata", "MeshInternalEvent", "SpawnEntity", "spawn_metadata", extra_prefix_bytes=2)
    # Compact DoT pulse payload inside ActiveStatusEffect.pulse_payload (48B exact cap)
    check_record_field("ArpgDotPulsePayload", "ActiveStatusEffect", "pulse_payload", extra_prefix_bytes=2)
    # World loot extension, Arbiter-to-Meta request, and discriminated relay caps
    check_record_field("ArpgWorldLootExt", "SpawnEntityDirective", "ext_payload", extra_prefix_bytes=2)
    check_record_field("ArpgArbiterMetaRequest", "PluginMetaRequest", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgRelayPayload", "OpaqueRelay", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgClaimRelayPayload", "OpaqueRelay", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgClaimResultRelayPayload", "OpaqueRelay", "payload", extra_prefix_bytes=2)
    # Projectile, Zone, GlobalEvent, Cross-Seam Relay, Cast, HardEvent payload caps
    check_record_field("ArpgProjectilePayload", "ProjectileActor", "game_payload", extra_prefix_bytes=2)
    check_record_field("ArpgZonePayload", "ZoneActor", "game_payload", extra_prefix_bytes=2)
    check_record_field("ArpgGlobalEventPayload", "GlobalEventRequest", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgGlobalEventPayload", "GlobalEventEnvelope", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgCrossSeamHitPayload", "OpaqueRelay", "payload", extra_prefix_bytes=2)
    check_variant_field("AbilityCastPayload", "EngineAction", "GameIntent", "payload", extra_prefix_bytes=2)
    check_record_field("ArpgHardEvent", "HardEventRecord", "payload", extra_prefix_bytes=2)
    check_variant_field("ArpgMetaCommand", "MeshInternalEvent", "GameMetaCommand", "payload", extra_prefix_bytes=2)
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
    for mie_var in ("GhostUpdate", "ProjectileHandoff", "EntityHandoff", "OpaqueRelay", "SpawnEntity", "RequestGhostKeyframe", "GameMetaCommand", "DynamicObstacleDelta"):
        check_udp_mtu("MeshInternalEvent", mie_var)
    for chunk_enum in ("SplitHandoffMessage", "MergeHandoffMessage"):
        for chunk_var in ("SnapshotChunk", "WalDeltaChunk"):
            check_udp_mtu(chunk_enum, chunk_var)


def check_schemas(errors: list[str]) -> tuple[SchemaIndex, int | None]:
    version_file = SPEC_DIR / "VERSION"
    expected_grammar_version = 1
    expected_arpg_schema_version: int | None = None
    if not version_file.exists():
        errors.append("spec/VERSION: missing canonical version manifest.")
    else:
        vdata = yaml.safe_load(version_file.read_text(encoding="utf-8"))
        expected_grammar_version, expected_arpg_schema_version = validate_version_manifest(vdata, errors)
    index = validate_schema_dir(SCHEMAS_DIR, errors, expected_grammar_version=expected_grammar_version)
    for proto in sorted(SCHEMAS_DIR.rglob("*.proto")):
        _extract_proto_messages(proto.read_text(encoding="utf-8"), index.proto_messages)
    return index, expected_arpg_schema_version


def _extract_proto_messages(text: str, out: dict[str, set[str]]) -> None:
    msg_stack: list[tuple[str, int]] = []
    brace_depth = 0
    for line in text.splitlines():
        code = line.split("//", 1)[0]
        mm = re.search(r"\bmessage\s+([A-Z][A-Za-z0-9_]*)\s*\{", code)
        if mm:
            mname = mm.group(1)
            out.setdefault(mname, set())
            msg_stack.append((mname, brace_depth + 1))
        elif msg_stack and brace_depth >= msg_stack[-1][1]:
            for stmt in code.split(";"):
                fm = re.match(
                    r"^\s*(?:optional|repeated|singular)?\s*(?:map<[^>]+>|[A-Za-z_][A-Za-z0-9_.]*)\s+([a-zA-Z_][A-Za-z0-9_]*)\s*=\s*\d+",
                    stmt,
                )
                if fm:
                    out[msg_stack[-1][0]].add(fm.group(1))
        brace_depth += code.count("{") - code.count("}")
        while msg_stack and brace_depth < msg_stack[-1][1]:
            msg_stack.pop()


def validate_prose_symbols(
    rel_str: str,
    lines: list[str],
    index: SchemaIndex,
    errors: list[str],
) -> None:
    """Verify backticked `Type::Member`, `Type.field`, and `Type { field }` match declared YAML/Proto types."""
    variant_fields: dict[str, list[dict[str, Any]]] = {}
    for vmap in index.enum_variants.values():
        for vname, vfields in vmap.items():
            variant_fields.setdefault(vname, []).append(vfields)
    file_ext_tokens = {"md", "yaml", "yml", "json", "proto", "sql", "rs", "bl", "toml", "py", "sh", "bin"}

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
                if is_call:
                    continue
                if tname in index.types:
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
                elif tname in index.proto_messages:
                    if member not in index.proto_messages[tname]:
                        errors.append(
                            f"{rel_str}:{lineno}: prose references unknown Protobuf field '{tname}.{member}'."
                        )
                elif tname in variant_fields:
                    valid_vfields: set[str] = set()
                    for vf in variant_fields[tname]:
                        valid_vfields.update(vf.keys())
                    if member not in valid_vfields:
                        errors.append(
                            f"{rel_str}:{lineno}: prose references unknown field '{tname}.{member}'."
                        )
                elif member not in file_ext_tokens and len(tname) > 1:
                    errors.append(
                        f"{rel_str}:{lineno}: prose references unknown schema type '{tname}.{member}'."
                    )

            for m in INLINE_BRACE_FIELDS_RE.finditer(snippet):
                tname, vname, body = m.group(1), m.group(2), m.group(3)
                valid_fields: set[str] | None = None
                owner_label = f"{tname}::{vname}" if vname else tname
                if tname in index.types:
                    if vname:
                        vmap = index.enum_variants.get(tname, {})
                        if vname in vmap:
                            valid_fields = set(vmap[vname].keys())
                    elif index.types[tname].get("kind") == "record":
                        valid_fields = set(index.record_fields.get(tname, {}).keys())
                elif not vname and tname in index.proto_messages:
                    valid_fields = set(index.proto_messages[tname])
                elif not vname and tname in variant_fields:
                    valid_fields = set()
                    for vf in variant_fields[tname]:
                        valid_fields.update(vf.keys())
                else:
                    errors.append(
                        f"{rel_str}:{lineno}: prose inline literal references unknown schema type '{owner_label}'."
                    )
                    continue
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


PROTO_SCALAR_TYPES = {
    "double", "float", "int32", "int64", "uint32", "uint64",
    "sint32", "sint64", "fixed32", "fixed64", "sfixed32", "sfixed64",
    "bool", "string", "bytes",
}

SQL_ALLOWED_COLUMN_TYPES = {
    "UUID", "TEXT", "INTEGER", "INT", "INT4", "BIGINT", "INT8",
    "SMALLINT", "INT2", "BOOLEAN", "BOOL", "TIMESTAMPTZ", "TIMESTAMP",
    "DATE", "JSONB", "JSON", "BYTEA", "NUMERIC", "DECIMAL",
    "SERIAL", "BIGSERIAL", "SMALLSERIAL", "CHAR", "VARCHAR", "INET",
}


def validate_proto_text(rel_str: str, text: str, errors: list[str]) -> None:
    # First strip /* ... */ block comments preserving newlines for accurate line numbers
    stripped = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.DOTALL)
    # Collect declared message and enum names (including dotted sub-types, though flat check suffices)
    declared_types: set[str] = set()
    for line in stripped.splitlines():
        code = line.split("//", 1)[0]
        for tm in re.finditer(r"\b(?:message|enum)\s+([A-Z][A-Za-z0-9_]*)\b", code):
            declared_types.add(tm.group(1))

    # Stack entries: (kind, name, entry_depth, seen_field_nums)
    scope_stack: list[tuple[str, str, int, set[int]]] = []
    brace_depth = 0

    for lineno, line in enumerate(stripped.splitlines(), 1):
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

        # Tokenize into chunks separated by '{', '}', ';' preserving order on the line
        pos = 0
        while pos < len(code):
            next_brace = len(code)
            sep_ch = ""
            for ch_idx in range(pos, len(code)):
                if code[ch_idx] in "{};":
                    next_brace = ch_idx
                    sep_ch = code[ch_idx]
                    break
            stmt = code[pos:next_brace].strip()
            pos = next_brace + 1

            if sep_ch == "{":
                brace_depth += 1
                mm = re.search(r"\bmessage\s+([A-Z][A-Za-z0-9_]*)$", stmt)
                om = re.search(r"\boneof\s+([a-zA-Z_][A-Za-z0-9_]*)$", stmt)
                em = re.search(r"\benum\s+([A-Z][A-Za-z0-9_]*)$", stmt)
                if mm:
                    scope_stack.append(("message", mm.group(1), brace_depth, set()))
                elif om:
                    # oneof shares field numbers with enclosing message
                    enclosing_nums = set()
                    for sk, _, _, snums in reversed(scope_stack):
                        if sk == "message":
                            enclosing_nums = snums
                            break
                    scope_stack.append(("oneof", om.group(1), brace_depth, enclosing_nums))
                elif em:
                    scope_stack.append(("enum", em.group(1), brace_depth, set()))
            elif sep_ch == ";":
                if stmt and scope_stack and scope_stack[-1][0] in ("message", "oneof"):
                    # Parse field declaration inside message or oneof (handles multi-field single lines)
                    if not stmt.startswith(("option ", "reserved ", "syntax ", "package ", "import ", "extensions ")):
                        fm = re.match(
                            r"^(?:optional|repeated|required|singular)?\s*(?:(map<\s*[^,>]+\s*,\s*[^>]+>)|([A-Za-z_][A-Za-z0-9_.]*))\s+([a-zA-Z_][A-Za-z0-9_]*)\s*=\s*(-?\d+)(?:\s*\[.*\])?$",
                            stmt,
                        )
                        if fm:
                            map_type, ftype, fname, fnum = fm.group(1), fm.group(2), fm.group(3), int(fm.group(4))
                            skind, sname, _, seen_nums = scope_stack[-1]
                            msg_owner = sname
                            if skind == "oneof":
                                for pk, pname, _, _ in reversed(scope_stack[:-1]):
                                    if pk == "message":
                                        msg_owner = pname
                                        break
                            if fnum <= 0 or (19000 <= fnum <= 19999) or fnum > 536870911:
                                errors.append(
                                    f"{rel_str}:{lineno}: invalid Protobuf field number {fnum} on {msg_owner}.{fname} (must be 1..536870911, excluding 19000..19999)."
                                )
                            elif fnum in seen_nums:
                                errors.append(
                                    f"{rel_str}:{lineno}: duplicate Protobuf field number {fnum} in message {msg_owner} (field '{fname}')."
                                )
                            seen_nums.add(fnum)
                            if map_type:
                                inner_m = re.match(r"map<\s*([^,>\s]+)\s*,\s*([^>\s]+)\s*>", map_type)
                                if inner_m:
                                    kt, vt = inner_m.group(1), inner_m.group(2)
                                    for part_t in (kt, vt):
                                        if part_t not in PROTO_SCALAR_TYPES and part_t not in declared_types:
                                            errors.append(
                                                f"{rel_str}:{lineno}: unknown Protobuf map type '{part_t}' on {msg_owner}.{fname}."
                                            )
                            elif ftype:
                                base_t = ftype.lstrip(".")
                                if base_t not in PROTO_SCALAR_TYPES and base_t not in declared_types:
                                    errors.append(
                                        f"{rel_str}:{lineno}: unknown Protobuf field type '{ftype}' on {msg_owner}.{fname}."
                                    )
            elif sep_ch == "}":
                brace_depth -= 1
                if brace_depth < 0:
                    errors.append(f"{rel_str}:{lineno}: unmatched closing brace '}}' in Protobuf.")
                    brace_depth = 0
                while scope_stack and brace_depth < scope_stack[-1][2]:
                    scope_stack.pop()

    if brace_depth != 0:
        errors.append(f"{rel_str}: unclosed Protobuf braces (net brace depth {brace_depth} at EOF).")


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
            if re.search(rf"\b{col}\s+(?:SMALLINT|INT2)\b", no_str, re.IGNORECASE):
                errors.append(
                    f"{rel_str}:{lineno}: u16 column '{col}' MUST NOT use signed SMALLINT/INT2 (max 32767 < 65535); use INTEGER."
                )
            elif col in ("durability", "max_durability") and re.search(rf"(?:^|[,\(\s]){col}\s+INTEGER\b", no_str, re.IGNORECASE):
                # Strip valid `col IS NULL OR` guard before validating conjunctive range CHECK (rejects tautological OR!)
                normalized_chk = re.sub(rf"\b{col}\s+IS\s+NULL\s+OR\b", "", no_str, flags=re.IGNORECASE)
                has_lo = bool(re.search(rf"{col}\s*>=\s*0\b", normalized_chk, re.IGNORECASE))
                has_hi = bool(re.search(rf"{col}\s*<=\s*65535\b", normalized_chk, re.IGNORECASE))
                has_taut_or = bool(re.search(rf"\bCHECK\s*\([^)]*\bOR\b", normalized_chk, re.IGNORECASE))
                if not (has_lo and has_hi) or has_taut_or:
                    errors.append(
                        f"{rel_str}:{lineno}: u16 column '{col}' INTEGER must declare conjunctive CHECK ({col} >= 0 AND {col} <= 65535)."
                    )
        if re.search(r"\b(?:SMALLINT|INT2)\b", no_str, re.IGNORECASE):
            for cm in re.finditer(r"(<=\s*|BETWEEN\s+\d+\s+AND\s+)(\d+)", no_str, re.IGNORECASE):
                if int(cm.group(2)) > 32767:
                    errors.append(
                        f"{rel_str}:{lineno}: SMALLINT/INT2 column has impossible CHECK upper bound {cm.group(2)} > 32767."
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
        r"^(?:"
        r"CREATE\s+(?:(?:TEMP|TEMPORARY|UNLOGGED|UNIQUE|OR\s+REPLACE)\s+)*(?:TABLE|INDEX(?:\s+CONCURRENTLY)?|TYPE|VIEW|MATERIALIZED\s+VIEW|FUNCTION|TRIGGER|EXTENSION|SCHEMA|SEQUENCE|POLICY)\b"
        r"|ALTER\s+(?:TABLE|INDEX|TYPE|VIEW|MATERIALIZED\s+VIEW|FUNCTION|TRIGGER|EXTENSION|SCHEMA|SEQUENCE|POLICY|DATABASE)\b"
        r"|DROP\s+(?:TABLE|INDEX|TYPE|VIEW|MATERIALIZED\s+VIEW|FUNCTION|TRIGGER|EXTENSION|SCHEMA|SEQUENCE|POLICY)\b"
        r"|(?:COMMENT|SET|DO|INSERT|BEGIN|COMMIT|GRANT|REVOKE|TRUNCATE|ANALYZE)\b"
        r")",
        re.IGNORECASE,
    )

    declared_tables: set[str] = set()
    referenced_tables: list[str] = []

    def _split_top_level_commas(body: str) -> list[str]:
        parts: list[str] = []
        cur: list[str] = []
        pdepth = 0
        for ch in body:
            if ch == "(":
                pdepth += 1
            elif ch == ")":
                pdepth -= 1
            if ch == "," and pdepth == 0:
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        if cur:
            parts.append("".join(cur))
        return parts

    for stmt in joined.split(";"):
        s = stmt.strip()
        if not s:
            continue
        if not valid_stmt_re.match(s):
            preview = s.splitlines()[0][:60]
            errors.append(f"{rel_str}: invalid PostgreSQL DDL statement starting with '{preview}'.")
            continue

        for rm in re.finditer(r"\bREFERENCES\s+([a-zA-Z_][a-zA-Z0-9_.]*)", s, re.IGNORECASE):
            referenced_tables.append(rm.group(1).lower())

        ct_m = re.match(
            r"^CREATE\s+(?:(?:TEMP|TEMPORARY|UNLOGGED)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z_][a-zA-Z0-9_.]*)\s*\(",
            s,
            re.IGNORECASE,
        )
        if ct_m:
            tname = ct_m.group(1)
            tkey = tname.lower()
            if tkey in declared_tables:
                errors.append(f"{rel_str}: duplicate CREATE TABLE '{tname}'.")
            declared_tables.add(tkey)
            open_idx = s.find("(")
            close_idx = s.rfind(")")
            if open_idx != -1 and close_idx > open_idx:
                body = s[open_idx + 1 : close_idx]
                for item in _split_top_level_commas(body):
                    col_line = " ".join(item.strip().split())
                    if not col_line:
                        continue
                    if re.match(r"^(?:PRIMARY\s+KEY|FOREIGN\s+KEY|CONSTRAINT|UNIQUE|CHECK|EXCLUDE)\b", col_line, re.IGNORECASE):
                        continue
                    cm = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s+([a-zA-Z_][a-zA-Z0-9_]*)", col_line)
                    if cm:
                        cname, ctype = cm.group(1), cm.group(2).upper()
                        if ctype not in SQL_ALLOWED_COLUMN_TYPES:
                            errors.append(
                                f"{rel_str}: column '{tname}.{cname}' uses unknown/unsupported SQL type '{ctype}'."
                            )

    for ref_tbl in referenced_tables:
        if declared_tables and ref_tbl not in declared_tables:
            errors.append(f"{rel_str}: foreign key REFERENCES unknown table '{ref_tbl}'.")


def validate_arpg_sql_contracts(rel_str: str, text: str, errors: list[str]) -> None:
    """Enforce critical ARPG SQL schema parity columns, types, and nullability constraints."""
    cleaned_lines = [re.sub(r"'([^']|'')*'", "''", ln.split("--", 1)[0]) for ln in text.splitlines()]
    joined = "\n".join(cleaned_lines)

    def _split_cols(body: str) -> dict[str, str]:
        cols: dict[str, str] = {}
        cur: list[str] = []
        pdepth = 0
        parts: list[str] = []
        for ch in body:
            if ch == "(":
                pdepth += 1
            elif ch == ")":
                pdepth -= 1
            if ch == "," and pdepth == 0:
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
        if cur:
            parts.append("".join(cur))
        for item in parts:
            line = " ".join(item.strip().split())
            if not line or re.match(r"^(?:PRIMARY\s+KEY|FOREIGN\s+KEY|CONSTRAINT|UNIQUE|CHECK|EXCLUDE)\b", line, re.IGNORECASE):
                continue
            cm = re.match(r"^([a-zA-Z_][a-zA-Z0-9_]*)\s+(.+)$", line)
            if cm:
                cols[cm.group(1).lower()] = cm.group(2)
        return cols

    tables: dict[str, dict[str, str]] = {}
    table_bodies: dict[str, str] = {}
    for stmt in joined.split(";"):
        s = stmt.strip()
        ct_m = re.match(
            r"^CREATE\s+(?:(?:TEMP|TEMPORARY|UNLOGGED)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z_][a-zA-Z0-9_.]*)\s*\(",
            s,
            re.IGNORECASE,
        )
        if ct_m:
            oi, ci = s.find("("), s.rfind(")")
            if oi != -1 and ci > oi:
                tname = ct_m.group(1).lower()
                body = s[oi + 1 : ci]
                table_bodies[tname] = body
                tables[tname] = _split_cols(body)

    affix_def = tables.get("inventory.item_affixes", {}).get("affix_id")
    if not affix_def or not re.match(r"^INTEGER\b", affix_def, re.IGNORECASE):
        errors.append(f"{rel_str}: inventory.item_affixes.affix_id must be INTEGER (got {affix_def!r}).")

    drops_inst = tables.get("loot.drops", {}).get("instance_id")
    if not drops_inst or not re.match(r"^BIGINT\b", drops_inst, re.IGNORECASE) or re.search(r"\bNOT\s+NULL\b", drops_inst, re.IGNORECASE):
        errors.append(f"{rel_str}: loot.drops.instance_id must be nullable BIGINT (got {drops_inst!r}).")

    for tbl in ("transactions.recovery_inbox", "transactions.pending", "currency.auction_listings"):
        inst_def = tables.get(tbl, {}).get("instance_id")
        if not inst_def or not re.match(r"^BIGINT\b", inst_def, re.IGNORECASE):
            errors.append(f"{rel_str}: {tbl}.instance_id must exist as BIGINT (got {inst_def!r}).")

    # Pass 5.7b ARPG SQL parity contracts:
    idem_body = table_bodies.get("transactions.idempotency_keys", "")
    if not idem_body or not re.search(r"\bPRIMARY\s+KEY\b", idem_body, re.IGNORECASE):
        errors.append(f"{rel_str}: transactions.idempotency_keys must exist and declare a PRIMARY KEY.")

    pend_exp = tables.get("transactions.pending", {}).get("expires_at_tick")
    if not pend_exp or not re.match(r"^BIGINT\b", pend_exp, re.IGNORECASE) or not re.search(r"\bNOT\s+NULL\b", pend_exp, re.IGNORECASE):
        errors.append(f"{rel_str}: transactions.pending.expires_at_tick must exist as BIGINT NOT NULL (got {pend_exp!r}).")

    pend_inst = tables.get("transactions.pending", {}).get("instance_id")
    if pend_inst and re.search(r"\bNOT\s+NULL\b", pend_inst, re.IGNORECASE):
        errors.append(f"{rel_str}: transactions.pending.instance_id must be nullable BIGINT (got {pend_inst!r}).")

    if "social.instance_transfers" not in tables:
        errors.append(f"{rel_str}: missing required durable table 'social.instance_transfers'.")

    for tbl, col in (
        ("inventory.item_instances", "base_item_id"),
        ("inventory.bags", "base_item_id"),
        ("loot.drops", "base_item_id"),
        ("loot.drops", "monster_type_id"),
        ("loot.boss_lockouts", "monster_type_id"),
        ("social.guild_bank_items", "base_item_id"),
        ("social.guild_bank_log", "base_item_id"),
    ):
        cdef = tables.get(tbl, {}).get(col)
        if not cdef or not re.match(r"^BIGINT\b", cdef, re.IGNORECASE):
            errors.append(f"{rel_str}: {tbl}.{col} must be BIGINT to hold full u32 range up to 4294967295 (got {cdef!r}).")

    for tbl in ("loot.drops", "transactions.pending", "transactions.recovery_inbox", "currency.auction_listings"):
        cdef = tables.get(tbl, {}).get("instance_id")
        if cdef and not re.search(r"instance_id\s*>\s*0", cdef, re.IGNORECASE):
            errors.append(f"{rel_str}: {tbl}.instance_id must enforce CHECK (instance_id IS NULL OR instance_id > 0) (got {cdef!r}).")

    # Pass 5.8b ARPG SQL parity & fence contracts:
    wallet_body = table_bodies.get("currency.wallets", "")
    if not wallet_body or not re.search(
        r"\bCONSTRAINT\s+positive_balance\s+CHECK\s*\(\s*balance\s*>=\s*0\s*\)",
        wallet_body,
        re.IGNORECASE,
    ):
        errors.append(
            f"{rel_str}: currency.wallets must enforce CONSTRAINT positive_balance CHECK (balance >= 0)."
        )

    rec_item_def = tables.get("transactions.recovery_inbox", {}).get("item_id")
    if not rec_item_def or not re.match(r"^BIGINT\b", rec_item_def, re.IGNORECASE):
        errors.append(
            f"{rel_str}: transactions.recovery_inbox.item_id must be BIGINT to hold full u32 range up to 4294967295 (got {rec_item_def!r})."
        )

    for tbl in (
        "loot.drops",
        "inventory.bags",
        "transactions.pending",
        "transactions.recovery_inbox",
        "social.guild_bank_items",
        "social.guild_bank_log",
        "currency.auction_listings",
    ):
        qdef = tables.get(tbl, {}).get("quantity")
        if not qdef or not re.match(r"^BIGINT\b", qdef, re.IGNORECASE) or "4294967295" not in qdef:
            errors.append(
                f"{rel_str}: {tbl}.quantity must be BIGINT supporting full u32 max 4294967295 (got {qdef!r})."
            )

    fences_body = table_bodies.get("meta.ownership_epoch_fences", "")
    if not fences_body or not re.search(
        r"\bPRIMARY\s+KEY\s*\(\s*stack_id\s*,\s*cell_id\s*,\s*fenced_epoch\s*\)",
        fences_body,
        re.IGNORECASE,
    ):
        errors.append(
            f"{rel_str}: meta.ownership_epoch_fences must exist and declare PRIMARY KEY (stack_id, cell_id, fenced_epoch)."
        )


def validate_sample_abilities_text(
    rel_str: str,
    text: str,
    valid_npc_tiers: set[str],
    errors: list[str],
    valid_targeting_modes: set[str] | None = None,
    valid_damage_types: set[str] | None = None,
    valid_damage_type_ids: set[int] | None = None,
    expected_game_schema_version: int | None = None,
    valid_target_filter_tags: dict[str, int] | None = None,
    primary_attribute_fields: set[str] | None = None,
    valid_damage_type_pairs: dict[str, int] | None = None,
    valid_falloff_curves: set[str] | None = None,
) -> None:
    def _forbid_float(s: str) -> Any:
        raise ValueError(f"DET-01 violation: JSON float literal '{s}' is forbidden; use raw q32_32 integer.")

    def _forbid_const(s: str) -> Any:
        raise ValueError(f"DET-01 violation: non-finite JSON constant '{s}' is forbidden.")

    try:
        data = json.loads(text, parse_float=_forbid_float, parse_constant=_forbid_const)
    except ValueError as exc:
        errors.append(f"{rel_str}: {exc}")
        return

    if not isinstance(data, dict):
        errors.append(f"{rel_str}: top-level JSON must be an object.")
        return

    if expected_game_schema_version is not None:
        actual_gsv = data.get("game_schema_version")
        if actual_gsv != expected_game_schema_version:
            errors.append(
                f"{rel_str}: game_schema_version {actual_gsv!r} != spec/VERSION ARPG game_schema_version {expected_game_schema_version}."
            )

    # Walk all integers in JSON to enforce strict signed i64 bounds
    def _check_int_bounds(node: Any, ctx: str) -> None:
        if _is_strict_int(node):
            if node < -(1 << 63) or node > (1 << 63) - 1:
                errors.append(f"{rel_str}: {ctx} integer {node} exceeds signed i64 range.")
        elif isinstance(node, dict):
            for k, v in node.items():
                _check_int_bounds(v, f"{ctx}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                _check_int_bounds(v, f"{ctx}[{i}]")

    _check_int_bounds(data, "root")

    abilities = data.get("abilities") or []
    status_effects = data.get("status_effects") or []
    global_events = data.get("global_events") or []

    if not abilities:
        errors.append(f"{rel_str}: 'abilities' array must be non-empty.")
    if not status_effects:
        errors.append(f"{rel_str}: 'status_effects' array must be non-empty.")

    seen_ability_ids: set[int] = set()
    for idx, ab in enumerate(abilities):
        aid = ab.get("ability_id")
        if not _is_strict_int(aid) or aid < 0 or aid > 0xFFFFFFFF:
            errors.append(f"{rel_str}: abilities[{idx}].ability_id '{aid}' must be u32 integer >= 0.")
        elif aid in seen_ability_ids:
            errors.append(f"{rel_str}: duplicate ability_id {aid}.")
        else:
            seen_ability_ids.add(aid)

    seen_effect_ids: set[int] = set()
    for idx, se in enumerate(status_effects):
        eid = se.get("effect_id")
        if not _is_strict_int(eid) or eid < 0 or eid > 65535:
            errors.append(f"{rel_str}: status_effects[{idx}].effect_id '{eid}' must be u16 integer.")
        elif eid in seen_effect_ids:
            errors.append(f"{rel_str}: duplicate effect_id {eid}.")
        else:
            seen_effect_ids.add(eid)

    defined_ability_ids = seen_ability_ids
    defined_effect_ids = seen_effect_ids

    normalized_dmg_names = {d.upper() for d in (valid_damage_types or set())}
    if "TRUEDAMAGE" in normalized_dmg_names:
        normalized_dmg_names.add("TRUE")
    normalized_dmg_pairs: dict[str, int] = {}
    if valid_damage_type_pairs:
        for dname, did in valid_damage_type_pairs.items():
            normalized_dmg_pairs[dname.upper()] = did
            if dname.upper() == "TRUEDAMAGE":
                normalized_dmg_pairs["TRUE"] = did

    valid_tf_names = set(valid_target_filter_tags.keys()) if valid_target_filter_tags else None
    valid_tf_ids = set(valid_target_filter_tags.values()) if valid_target_filter_tags else None

    if valid_target_filter_tags is not None and "target_filter_registry" in data:
        reg = data.get("target_filter_registry")
        if reg != valid_target_filter_tags:
            errors.append(
                f"{rel_str}: target_filter_registry {reg!r} does not match canonical abilities.yaml TargetFilterTag {valid_target_filter_tags!r}."
            )

    def _validate_target_filters(label: str, filters: Any) -> None:
        if filters is None:
            return
        if not isinstance(filters, list):
            errors.append(f"{rel_str}: {label} target_filters must be a list.")
            return
        if len(filters) > 16:
            errors.append(
                f"{rel_str}: {label} target_filters length {len(filters)} exceeds max_len 16."
            )
        for tf in filters:
            if _is_strict_int(tf):
                if valid_tf_ids is not None:
                    if tf not in valid_tf_ids:
                        errors.append(
                            f"{rel_str}: {label} target_filters ID {tf!r} not in canonical TargetFilterTag IDs {sorted(valid_tf_ids)}."
                        )
                elif tf < 0 or tf > 65535:
                    errors.append(f"{rel_str}: {label} target_filters ID {tf!r} out of u16 range.")
            elif isinstance(tf, str):
                if valid_tf_names is not None and tf not in valid_tf_names:
                    errors.append(
                        f"{rel_str}: {label} target_filters name '{tf}' not in canonical TargetFilterTag {sorted(valid_tf_names)}."
                    )
            else:
                errors.append(
                    f"{rel_str}: {label} target_filters entry {tf!r} must be a canonical TargetFilterTag u16 ID or enum name."
                )

    def _validate_damage_pair(label: str, obj: dict[str, Any]) -> None:
        dt_id = obj.get("damage_type_id")
        dt_name = obj.get("damage_type")
        if dt_id is not None:
            if not _is_strict_int(dt_id):
                errors.append(f"{rel_str}: {label} damage_type_id {dt_id!r} must be a strict integer (not bool).")
            elif valid_damage_type_ids is not None and dt_id not in valid_damage_type_ids:
                errors.append(f"{rel_str}: {label} has unknown damage_type_id {dt_id!r}.")
        if normalized_dmg_names and isinstance(dt_name, str) and dt_name.upper() not in normalized_dmg_names:
            errors.append(f"{rel_str}: {label} has unknown damage_type '{dt_name}'.")
        if (
            normalized_dmg_pairs
            and isinstance(dt_name, str)
            and dt_name.upper() in normalized_dmg_pairs
            and _is_strict_int(dt_id)
        ):
            expected_id = normalized_dmg_pairs[dt_name.upper()]
            if dt_id != expected_id:
                errors.append(
                    f"{rel_str}: {label} damage_type '{dt_name}' pairs with damage_type_id {dt_id} != canonical {expected_id}."
                )

    for idx, ab in enumerate(abilities):
        aid = ab.get("ability_id", idx)
        geom = ab.get("geometry") or {}
        gtype = geom.get("type")
        if gtype not in {"Circle", "Cone", "Box"}:
            errors.append(
                f"{rel_str}: ability {aid} has invalid geometry.type '{gtype}' (expected Circle|Cone|Box)."
            )
        for dim_key in ("radius_q32_32", "width_q32_32", "length_q32_32", "angle_degrees_q32_32"):
            if dim_key in geom and (not _is_strict_int(geom[dim_key]) or geom[dim_key] < 0):
                errors.append(f"{rel_str}: ability {aid} geometry.{dim_key} must be non-negative integer.")
        for tick_key in ("fuse_ticks", "cast_time_ticks", "lifetime_ticks"):
            if tick_key in ab and ab[tick_key] is not None:
                tv = ab[tick_key]
                if not _is_strict_int(tv) or tv < 0 or tv > 0xFFFFFFFF:
                    errors.append(f"{rel_str}: ability {aid} {tick_key} {tv!r} must be u32 integer in 0..=4294967295.")
        if "cooldown_ticks" in ab and ab["cooldown_ticks"] is not None:
            cv = ab["cooldown_ticks"]
            if not _is_strict_int(cv) or cv < 0:
                errors.append(f"{rel_str}: ability {aid} cooldown_ticks must be non-negative integer.")
        if "pierce" in ab and ab["pierce"] is not None:
            pv = ab["pierce"]
            if not _is_strict_int(pv) or pv < 0 or pv > 65535:
                errors.append(f"{rel_str}: ability {aid} pierce {pv!r} must be u16 integer in 0..=65535.")
        if "falloff_curve" not in ab or not isinstance(ab.get("falloff_curve"), str):
            errors.append(f"{rel_str}: ability {aid} missing required 'falloff_curve' string.")
        elif valid_falloff_curves is not None and ab["falloff_curve"] not in valid_falloff_curves:
            errors.append(
                f"{rel_str}: ability {aid} has unknown falloff_curve '{ab['falloff_curve']}' (valid: {sorted(valid_falloff_curves)})."
            )
        if "falloff_radius_q32_32" in ab and (not _is_strict_int(ab["falloff_radius_q32_32"]) or ab["falloff_radius_q32_32"] < 0):
            errors.append(f"{rel_str}: ability {aid} falloff_radius_q32_32 must be non-negative integer.")
        _validate_damage_pair(f"ability {aid}", ab)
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
        _validate_target_filters(f"ability {aid}", ab.get("target_filters"))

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
        _validate_damage_pair(f"global_event {gid}", ge)
        _validate_target_filters(f"global_event {gid}", ge.get("target_filters"))

    seen_archetype_ids: set[int] = set()
    req_npc_attrs = primary_attribute_fields or {
        "vigor", "agility", "endurance", "intellect", "perception", "willpower",
        "spirit", "attunement", "resolve", "fortune", "presence", "cunning",
    }
    for idx, npc in enumerate(data.get("npc_archetypes") or []):
        arch_id = npc.get("archetype_id")
        if not _is_strict_int(arch_id) or arch_id <= 0 or arch_id > 0xFFFFFFFF:
            errors.append(f"{rel_str}: npc_archetypes[{idx}].archetype_id {arch_id!r} must be positive u32.")
        elif arch_id in seen_archetype_ids:
            errors.append(f"{rel_str}: duplicate npc_archetypes archetype_id {arch_id}.")
        else:
            seen_archetype_ids.add(arch_id)
        tier = npc.get("npc_tier")
        if valid_npc_tiers and tier not in valid_npc_tiers:
            errors.append(
                f"{rel_str}: npc_archetypes[{idx}] has invalid npc_tier '{tier}' "
                f"(valid: {sorted(valid_npc_tiers)})."
            )
        attrs = npc.get("base_attributes")
        if not isinstance(attrs, dict) or set(attrs.keys()) != req_npc_attrs or any(not _is_strict_int(v) for v in attrs.values()):
            errors.append(
                f"{rel_str}: npc_archetypes[{idx}].base_attributes must contain all 12 integer PrimaryAttributes fields."
            )
        mhp = npc.get("max_hp")
        if not _is_strict_int(mhp) or mhp <= 0:
            errors.append(f"{rel_str}: npc_archetypes[{idx}].max_hp must be a positive integer.")
        for qkey in ("move_speed_q32_32", "aggro_radius_q32_32", "leash_radius_q32_32"):
            qv = npc.get(qkey)
            if not _is_strict_int(qv) or qv < 0:
                errors.append(f"{rel_str}: npc_archetypes[{idx}].{qkey} must be a non-negative integer.")
        ottl = npc.get("orphan_ttl_ticks")
        if not _is_strict_int(ottl) or ottl < 0 or ottl > 0xFFFFFFFF:
            errors.append(f"{rel_str}: npc_archetypes[{idx}].orphan_ttl_ticks must be a non-negative u32.")
        ab_ids = npc.get("ability_ids")
        if not isinstance(ab_ids, list):
            errors.append(f"{rel_str}: npc_archetypes[{idx}].ability_ids must be a list of u32 ability IDs.")
        else:
            for ab_id in ab_ids:
                if not _is_strict_int(ab_id) or (defined_ability_ids and ab_id not in defined_ability_ids):
                    errors.append(
                        f"{rel_str}: npc_archetypes[{idx}].ability_ids references undefined ability_id {ab_id!r}."
                    )


ALLOWED_SCENARIO_PROFILES = {"core-math", "wire", "arbiter", "mesh", "arpg", "infra"}
ALLOWED_SCENARIO_GAMES = {"boids-benchmark", "arpg"}


CANONICAL_PLUGIN_CALLBACKS = (
    "validate_game_intent",
    "resolve_game_action",
    "resolve_internal_relay",
    "on_projectile_hit",
    "on_global_event",
    "tick_entity",
    "tick_local_npc",
    "filter_ext_for_observer",
    "summarize_ext_for_ghost",
    "entity_retained_data_epochs",
    "on_entity_spawned",
    "build_initial_entity",
    "handle_hard_event",
    "apply_meta_command",
    "resolve_tick_actions",
    "resolve_post_hit_reactions",
)


FROZEN_HISTORICAL_WIRE_DIGESTS: dict[str, Any] = {
    "engine": {
        "8": "49e7d67c390921dfeda9f3c5dc98b52fcbfeab9d3743b76eba0db6adf45d3960",
        "9": "75477929ee4e07061c4a909ec17d4351d151157b1e7b0097b33e8b6d9ef6500b",
        "10": "67fc517ad4ed84657e7f42e754bcc5f26cc917cdd9d73a2e1458b5db6c3c5d15",
    },
    "games": {
        "arpg": {
            "5": "9f37350d28933f9ef13e2ac6abf9e8ea051344e1e01b32814bc5e6d9bc188dd2",
            "6": "58086bf7bb4868c05eb587854940faea2b1bdb7ebea1618272b0bd10c0c046e0",
            "7": "4425511363f9956eebf97fbf31464475d5b9186da8dd96f78679501004003d17",
        },
    },
}


def compute_wire_layout_digest(
    schema_files: list[pathlib.Path],
    *,
    include_defaults: bool = True,
    proto_files: list[pathlib.Path] | None = None,
) -> str:
    """Compute canonical SHA-256 layout digest over YAML types (field/variant order, IDs, max_len, optional defaults) and optional .proto files."""
    def _field_entry(f: dict[str, Any]) -> list[Any]:
        base = [f["name"], str(f["type"]), f.get("max_len")]
        if include_defaults and "default" in f:
            base.append(f["default"])
        return base

    types_map: dict[str, Any] = {}
    for sf in sorted(schema_files):
        doc = yaml.safe_load(sf.read_text(encoding="utf-8")) or {}
        for tname, tdef in (doc.get("types") or {}).items():
            kind = tdef.get("kind")
            if kind == "newtype":
                types_map[tname] = {"kind": "newtype", "inner": str(tdef["inner"])}
            elif kind == "const_group":
                types_map[tname] = {
                    "kind": "const_group",
                    "type": str(tdef["type"]),
                    "values": [[e["name"], e["value"]] for e in (tdef.get("values") or [])],
                }
            elif kind == "record":
                types_map[tname] = {
                    "kind": "record",
                    "fields": [_field_entry(f) for f in (tdef.get("fields") or [])],
                }
            elif kind == "enum":
                types_map[tname] = {
                    "kind": "enum",
                    "tag_type": str(tdef["tag_type"]),
                    "variants": [
                        [
                            v["id"],
                            v["name"],
                            [_field_entry(f) for f in (v.get("fields") or [])],
                        ]
                        for v in (tdef.get("variants") or [])
                    ],
                }
    canonical: Any = [[k, types_map[k]] for k in sorted(types_map.keys())]
    if proto_files:
        proto_hashes = [
            [pf.name, hashlib.sha256(pf.read_bytes()).hexdigest()]
            for pf in sorted(proto_files)
            if pf.exists()
        ]
        if proto_hashes:
            canonical = {"types": canonical, "protos": proto_hashes}
    encoded = json.dumps(canonical, sort_keys=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_wire_layout_digests(
    errors: list[str],
    *,
    root: pathlib.Path = REPO_ROOT,
    schemas_dir: pathlib.Path | None = None,
    version_file: pathlib.Path | None = None,
    digests_file: pathlib.Path | None = None,
    enforce_historical_immutability: bool | None = None,
) -> None:
    """Enforce live YAML/.proto layout digests match frozen WIRE_LAYOUT_DIGESTS.json entries and preserve historical digests."""
    sdir = schemas_dir if schemas_dir is not None else (root / "spec" / "schemas")
    vfile = version_file if version_file is not None else (root / "spec" / "VERSION")
    dfile = digests_file if digests_file is not None else (sdir / "WIRE_LAYOUT_DIGESTS.json")
    check_hist = (
        enforce_historical_immutability
        if enforce_historical_immutability is not None
        else (dfile == REPO_ROOT / "spec" / "schemas" / "WIRE_LAYOUT_DIGESTS.json")
    )
    if not vfile.exists():
        errors.append("spec/VERSION: missing for wire layout digest verification.")
        return
    if not dfile.exists():
        errors.append(f"{dfile.name}: missing frozen wire layout digest manifest.")
        return
    try:
        vdata = yaml.safe_load(vfile.read_text(encoding="utf-8")) or {}
        ddata = json.loads(dfile.read_text(encoding="utf-8"))
    except (ValueError, yaml.YAMLError) as exc:
        errors.append(f"WIRE_LAYOUT_DIGESTS.json: failed to parse manifest: {exc}")
        return
    if check_hist:
        eng_manifest = ddata.get("engine") or {}
        for hver, hdig in sorted(FROZEN_HISTORICAL_WIRE_DIGESTS["engine"].items()):
            if eng_manifest.get(hver) != hdig:
                errors.append(
                    f"WIRE_LAYOUT_DIGESTS.json: historical engine[{hver!r}] digest was mutated or deleted "
                    f"(got {eng_manifest.get(hver)!r}, expected {hdig!r})."
                )
        games_manifest = ddata.get("games") or {}
        for gname, ghist in sorted(FROZEN_HISTORICAL_WIRE_DIGESTS["games"].items()):
            gmap = games_manifest.get(gname) or {}
            for hver, hdig in sorted(ghist.items()):
                if gmap.get(hver) != hdig:
                    errors.append(
                        f"WIRE_LAYOUT_DIGESTS.json: historical games.{gname}[{hver!r}] digest was mutated or deleted "
                        f"(got {gmap.get(hver)!r}, expected {hdig!r})."
                    )
    wpv_raw = vdata.get("wire_protocol_version")
    wpv = str(wpv_raw)
    wpv_int = int(wpv_raw) if _is_strict_int(wpv_raw) else 0
    eng_dir = sdir / "engine"
    if eng_dir.exists():
        use_defaults = wpv_int >= 9
        proto_files = sorted(eng_dir.glob("*.proto")) if wpv_int >= 9 else None
        live_eng = compute_wire_layout_digest(
            sorted(eng_dir.glob("*.yaml")),
            include_defaults=use_defaults,
            proto_files=proto_files,
        )
        frozen_eng = (ddata.get("engine") or {}).get(wpv)
        if frozen_eng is None:
            errors.append(
                f"WIRE_LAYOUT_DIGESTS.json: missing frozen engine digest for wire_protocol_version={wpv}."
            )
        elif live_eng != frozen_eng:
            errors.append(
                f"WIRE_LAYOUT_DIGESTS.json: engine schema layout digest mismatch for wire_protocol_version={wpv} "
                f"(live {live_eng} != frozen {frozen_eng}); bump wire_protocol_version and update WIRE_LAYOUT_DIGESTS.json."
            )
    gsv = vdata.get("game_schema_versions") or {}
    games_digests = ddata.get("games") or {}
    for gname, gver in sorted(gsv.items()):
        gdir = sdir / "templates" / str(gname)
        if not gdir.exists():
            continue
        gver_int = int(gver) if _is_strict_int(gver) else 0
        game_use_defaults = not (str(gname) == "arpg" and gver_int <= 6)
        live_game = compute_wire_layout_digest(
            sorted(gdir.glob("*.yaml")),
            include_defaults=game_use_defaults,
        )
        frozen_game = (games_digests.get(str(gname)) or {}).get(str(gver))
        if frozen_game is None:
            errors.append(
                f"WIRE_LAYOUT_DIGESTS.json: missing frozen '{gname}' digest for game_schema_version={gver}."
            )
        elif live_game != frozen_game:
            errors.append(
                f"WIRE_LAYOUT_DIGESTS.json: '{gname}' schema layout digest mismatch for game_schema_version={gver} "
                f"(live {live_game} != frozen {frozen_game}); bump game_schema_versions.{gname} and update WIRE_LAYOUT_DIGESTS.json."
            )


def validate_plugin_interface_callbacks(
    errors: list[str], root: pathlib.Path = REPO_ROOT
) -> None:
    """Enforce interface.md §2 callback table contains all 14 canonical callbacks and no stale 11-callback wording."""
    iface = root / "spec" / "engine" / "game-plugin" / "interface.md"
    if not iface.exists():
        errors.append("spec/engine/game-plugin/interface.md: missing plugin interface spec.")
        return
    text = iface.read_text(encoding="utf-8")
    in_sec2 = False
    found: list[str] = []
    cb_row_re = re.compile(r"^\|\s*`([a-z_][a-z0-9_]*)\(")
    for line in text.splitlines():
        if line.startswith("## 2. Canonical Callback Table"):
            in_sec2 = True
            continue
        if in_sec2 and line.startswith("## ") and not line.startswith("## 2."):
            break
        if in_sec2:
            m = cb_row_re.match(line)
            if m:
                found.append(m.group(1))
    expected_set = set(CANONICAL_PLUGIN_CALLBACKS)
    found_set = set(found)
    if len(found) != len(CANONICAL_PLUGIN_CALLBACKS) or found_set != expected_set:
        missing = sorted(expected_set - found_set)
        extra = sorted(found_set - expected_set)
        errors.append(
            f"spec/engine/game-plugin/interface.md: callback table has {len(found)} entries "
            f"(expected {len(CANONICAL_PLUGIN_CALLBACKS)}; missing={missing}, extra={extra})."
        )
    stale_cb_re = re.compile(r"\b11[- ]callbacks?\b|\bcallback\s+#11\b", re.IGNORECASE)
    for rel_md in (
        "spec/decisions/0003-engine-game-boundary.md",
        "spec/templates/boids-benchmark/spec.md",
        "spec/schemas/engine/envelopes.yaml",
    ):
        p = root / rel_md
        if p.exists():
            for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if stale_cb_re.search(line):
                    errors.append(
                        f"{rel_md}:{lineno}: stale 11-callback reference found (canonical plugin seam has {len(CANONICAL_PLUGIN_CALLBACKS)} callbacks)."
                    )


def validate_scenarios_text(rel_str: str, text: str, index: SchemaIndex, errors: list[str]) -> None:
    def _const_val(group: str, name: str, fallback: int) -> int:
        tdef = index.types.get(group)
        if isinstance(tdef, dict) and tdef.get("kind") == "const_group":
            for entry in tdef.get("values") or []:
                if entry.get("name") == name and _is_strict_int(entry.get("value")):
                    return entry["value"]
        return fallback

    reassign_lease_ms = _const_val("LeaseAndCutoverLimits", "CONTROLLER_REASSIGN_LEASE_MS", 12000)
    shadow_ttl_ms = (_const_val("LeaseAndCutoverLimits", "PREPARE_SHADOW_TTL_TICKS", 420) * 1000) // 60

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
        prof = s.get("profile")
        if prof not in ALLOWED_SCENARIO_PROFILES:
            errors.append(f"{rel_str}: Scenario {sid} invalid profile '{prof}' (allowed: {sorted(ALLOWED_SCENARIO_PROFILES)}).")
        rgame = s.get("requires_game")
        if rgame not in ALLOWED_SCENARIO_GAMES:
            errors.append(f"{rel_str}: Scenario {sid} invalid requires_game '{rgame}' (allowed: {sorted(ALLOWED_SCENARIO_GAMES)}).")
        tms = s.get("timeout_ms")
        if not _is_strict_int(tms) or tms < 1000:
            errors.append(f"{rel_str}: Scenario {sid} must have integer 'timeout_ms' >= 1000.")
        elif sid == "I" and tms < reassign_lease_ms:
            errors.append(
                f"{rel_str}: Scenario I timeout_ms ({tms}) MUST be >= CONTROLLER_REASSIGN_LEASE_MS ({reassign_lease_ms})."
            )
        elif sid == "R" and tms < shadow_ttl_ms:
            errors.append(
                f"{rel_str}: Scenario R timeout_ms ({tms}) MUST be >= PREPARE_SHADOW_TTL_TICKS * 1000 // 60 ({shadow_ttl_ms})."
            )
        assertions = s.get("assertions")
        if not isinstance(assertions, list) or not assertions or any(not isinstance(a, str) or not a.strip() for a in assertions):
            errors.append(f"{rel_str}: Scenario {sid} must declare at least one non-empty assertion.")
        elif any(len(a.strip()) < 10 or a.strip().lower() in {"true", "ok", "pass", "none"} for a in assertions):
            errors.append(f"{rel_str}: Scenario {sid} contains vacuous assertion.")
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


def check_extra_artifacts(
    index: SchemaIndex,
    errors: list[str],
    expected_arpg_schema_version: int | None = None,
    scenarios_path: pathlib.Path | None = None,
) -> None:
    for proto in sorted(SCHEMAS_DIR.rglob("*.proto")):
        validate_proto_text(proto.relative_to(REPO_ROOT).as_posix(), proto.read_text(encoding="utf-8"), errors)
    for sql in sorted(SCHEMAS_DIR.rglob("*.sql")):
        sql_rel = sql.relative_to(REPO_ROOT).as_posix()
        sql_text = sql.read_text(encoding="utf-8")
        validate_sql_text(sql_rel, sql_text, errors)
        if sql.name == "meta_services.sql":
            validate_arpg_sql_contracts(sql_rel, sql_text, errors)

    sample_json = SPEC_DIR / "templates" / "arpg" / "data" / "sample_abilities.json"
    if sample_json.exists():
        valid_tiers = set(index.enum_variants.get("NpcTier", {}).keys())
        valid_tmodes = set(index.enum_variants.get("TargetingMode", {}).keys())
        dmg_tdef = index.types.get("DamageType") or {}
        valid_dmg_names = {v["name"] for v in (dmg_tdef.get("variants") or [])} if dmg_tdef else None
        valid_dmg_ids = {v["id"] for v in (dmg_tdef.get("variants") or [])} if dmg_tdef else None
        valid_dmg_pairs = {v["name"]: v["id"] for v in (dmg_tdef.get("variants") or [])} if dmg_tdef else None
        valid_falloffs = set(index.enum_variants.get("FalloffCurve", {}).keys()) or None
        tf_tdef = index.types.get("TargetFilterTag") or {}
        valid_tf_tags = {e["name"]: e["value"] for e in (tf_tdef.get("values") or [])} if tf_tdef else None
        primary_attr_fields = set(index.record_fields.get("PrimaryAttributes", {}).keys()) or None
        validate_sample_abilities_text(
            sample_json.relative_to(REPO_ROOT).as_posix(),
            sample_json.read_text(encoding="utf-8"),
            valid_tiers,
            errors,
            valid_targeting_modes=valid_tmodes,
            valid_damage_types=valid_dmg_names,
            valid_damage_type_ids=valid_dmg_ids,
            expected_game_schema_version=expected_arpg_schema_version,
            valid_target_filter_tags=valid_tf_tags,
            primary_attribute_fields=primary_attr_fields,
            valid_damage_type_pairs=valid_dmg_pairs,
            valid_falloff_curves=valid_falloffs,
        )

    scenarios_json = scenarios_path if scenarios_path is not None else (REPO_ROOT / "conformance" / "scenarios" / "scenarios_a_to_t.json")
    if not scenarios_json.exists():
        errors.append(f"{scenarios_json.name}: required conformance scenario matrix is missing.")
    else:
        rel_scen = scenarios_json.relative_to(REPO_ROOT).as_posix() if scenarios_json.is_relative_to(REPO_ROOT) else str(scenarios_json)
        validate_scenarios_text(
            rel_scen,
            scenarios_json.read_text(encoding="utf-8"),
            index,
            errors,
        )


def main() -> int:
    errors: list[str] = []
    index, expected_arpg_schema_version = check_schemas(errors)
    all_gaps, norm_gaps = check_markdown(index, errors)
    check_gaps(all_gaps, norm_gaps, errors)
    check_extra_artifacts(index, errors, expected_arpg_schema_version=expected_arpg_schema_version)
    validate_wire_layout_digests(errors)
    validate_plugin_interface_callbacks(errors)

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
