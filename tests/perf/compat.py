"""Backward-compatibility checker for JSON Schemas (legacy -> current).

Not an equality check: a later PR may *add* optional properties or loosen a
constraint, but must not remove a legacy property, change its type/default,
narrow its bounds, or make anything required that was optional.

Direction matters. For *input* schemas nothing may become newly required. For
*output* schemas the mirror rule holds: every field that was required must stay
required, at every nesting level (a strict client may rely on it being present),
while adding optional properties is fine.
"""

from __future__ import annotations

from typing import Any

_ANNOTATION_KEYS = {"title", "description", "examples", "$defs", "definitions"}
_TYPE_KEYS = ("type", "format", "const", "$ref")


def _deref(node: Any, root: dict) -> Any:
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 20:
        ref = node["$ref"]
        assert ref.startswith("#/"), f"non-local $ref {ref}"
        target: Any = root
        for part in ref[2:].split("/"):
            target = target[part]
        node = {**{k: v for k, v in node.items() if k != "$ref"}, **target}
        seen += 1
    return node


def check_compatible(
    old: Any, new: Any, old_root: dict, new_root: dict, path: str, *, output: bool
) -> list[str]:
    """Return a list of human-readable incompatibilities (empty == compatible)."""
    old, new = _deref(old, old_root), _deref(new, new_root)
    if not isinstance(old, dict):
        return [] if old == new else [f"{path}: {old!r} -> {new!r}"]
    if not isinstance(new, dict):
        return [f"{path}: schema became {new!r}"]
    errs: list[str] = []
    for key in _TYPE_KEYS:
        if old.get(key) != new.get(key):
            errs.append(f"{path}: {key} {old.get(key)!r} -> {new.get(key)!r}")
    if old.get("default", "<none>") != new.get("default", "<none>"):
        errs.append(
            f"{path}: default {old.get('default', '<none>')!r} -> {new.get('default', '<none>')!r}"
        )
    if "enum" in old and not set(map(repr, old["enum"])) <= set(map(repr, new.get("enum", []))):
        errs.append(f"{path}: enum lost values")
    for key in ("minimum", "minLength", "minItems", "exclusiveMinimum"):
        if key in new and new[key] > old.get(key, float("-inf")):
            errs.append(f"{path}: {key} narrowed {old.get(key)!r} -> {new[key]!r}")
    for key in ("maximum", "maxLength", "maxItems", "exclusiveMaximum"):
        if key in old and new.get(key, float("inf")) < old[key]:
            errs.append(f"{path}: {key} narrowed {old[key]!r} -> {new.get(key)!r}")
    if old.get("pattern") != new.get("pattern"):
        errs.append(f"{path}: pattern changed")
    if "additionalProperties" in old and old["additionalProperties"] != new.get(
        "additionalProperties"
    ):
        if not isinstance(old["additionalProperties"], dict):
            errs.append(
                f"{path}: additionalProperties changed from {old['additionalProperties']!r}"
            )
    # composite keywords: every legacy branch must still have a compatible branch
    for kw in ("anyOf", "oneOf", "allOf"):
        if kw in old:
            new_branches = new.get(kw, [])
            for i, ob in enumerate(old[kw]):
                if not any(
                    not check_compatible(
                        ob, nb, old_root, new_root, f"{path}.{kw}[{i}]", output=output
                    )
                    for nb in new_branches
                ):
                    errs.append(f"{path}.{kw}[{i}]: no compatible branch in current schema")
    if "items" in old:
        errs += check_compatible(
            old["items"], new.get("items", {}), old_root, new_root, f"{path}[]", output=output
        )
    old_props = old.get("properties", {})
    new_props = new.get("properties", {})
    old_req, new_req = set(old.get("required", [])), set(new.get("required", []))
    if output:
        for name in sorted(old_req - new_req):
            errs.append(f"{path}.{name}: required field is no longer required")
    for name, sub in old_props.items():
        if name not in new_props:
            errs.append(f"{path}.{name}: legacy property removed")
            continue
        errs += check_compatible(
            sub, new_props[name], old_root, new_root, f"{path}.{name}", output=output
        )
        if name not in old_req and name in new_req and not output:
            errs.append(f"{path}.{name}: optional property became required")
    if not output:
        for name in set(new_props) - set(old_props):
            if name in new_req:
                errs.append(f"{path}.{name}: new property must be optional")
    return errs
