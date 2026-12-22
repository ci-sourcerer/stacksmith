import ast
import textwrap
from pathlib import Path
from typing import Literal

from .exceptions import StacksmithConfigError, StacksmithRemoteError
from .models import ModulePropertySpec, RemoteAuthConfig, TransformSpec
from .remote import resolve_reference_path

type TypeSource = Literal["declared", "module", "inferred"]

_SCALARS = {"str": "string", "int": "number", "float": "number", "bool": "bool"}
_COLLECTIONS = {
    "list": "list",
    "List": "list",
    "Sequence": "list",
    "set": "set",
    "Set": "set",
    "frozenset": "set",
    "FrozenSet": "set",
    "dict": "map",
    "Dict": "map",
    "Mapping": "map",
}


def _annotation_name(node: ast.expr) -> str:
    name = ast.unparse(node)
    for prefix in ("typing.", "collections.abc.", "builtins."):
        if name.startswith(prefix):
            return name.removeprefix(prefix)
    return name


def _union_type(members: list[ast.expr]) -> str | None:
    types = {
        _annotation_type(member)
        for member in members
        if not (isinstance(member, ast.Constant) and member.value is None)
    }
    return types.pop() if len(types) == 1 else None


def _union_members(node: ast.expr) -> list[ast.expr]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _union_members(node.left) + _union_members(node.right)
    return [node]


def _collection_type(name: str, args: list[ast.expr]) -> str | None:
    if name in {"tuple", "Tuple"}:
        if (
            len(args) == 2
            and isinstance(args[1], ast.Constant)
            and args[1].value is Ellipsis
        ):
            return f"list({_annotation_type(args[0]) or 'any'})"
        return (
            "tuple([" + ", ".join(_annotation_type(arg) or "any" for arg in args) + "])"
        )
    collection = _COLLECTIONS.get(name)
    if collection == "map":
        if len(args) == 2 and _annotation_type(args[0]) == "string":
            return f"map({_annotation_type(args[1]) or 'any'})"
    elif collection and len(args) == 1:
        return f"{collection}({_annotation_type(args[0]) or 'any'})"
    return None


def _annotation_type(node: ast.expr) -> str | None:
    match node:
        case ast.Constant(value=str() as annotation):
            return _annotation_type(ast.parse(annotation.strip(), mode="eval").body)
        case ast.BinOp(op=ast.BitOr()):
            return _union_type(_union_members(node))
        case ast.Subscript(value=base, slice=index):
            name = _annotation_name(base)
            args = index.elts if isinstance(index, ast.Tuple) else [index]
            if name == "Optional" and len(args) == 1:
                return _annotation_type(args[0])
            if name == "Union":
                return _union_type(args)
            return _collection_type(name, args)
        case ast.Name() | ast.Attribute():
            name = _annotation_name(node)
            if name in {"tuple", "Tuple"}:
                return "list(any)"
            if name in _COLLECTIONS:
                return f"{_COLLECTIONS[name]}(any)"
            return _SCALARS.get(name)
    return None


def _python_value_type(
    spec: TransformSpec,
    base_path: Path | None,
    cache_dir: Path | None,
    auth_config: RemoteAuthConfig | None,
) -> str | None:
    code = spec.inline
    try:
        if spec.script is not None:
            code = resolve_reference_path(
                spec.script, base_path, cache_dir=cache_dir, auth_config=auth_config
            ).read_text(encoding="utf-8")
        if code is None:
            return None
        for statement in reversed(ast.parse(textwrap.dedent(code)).body):
            if isinstance(statement, ast.FunctionDef) and statement.name == "transform":
                for parameter in statement.args.posonlyargs + statement.args.args:
                    if parameter.arg == "value" and parameter.annotation is not None:
                        return _annotation_type(parameter.annotation)
                break
    except (
        OSError,
        UnicodeError,
        SyntaxError,
        StacksmithConfigError,
        StacksmithRemoteError,
    ):
        return None
    return None


def _default_matches_type(default: object, constraint: str) -> bool:
    match constraint.partition("(")[0].strip():
        case "bool":
            return isinstance(default, bool)
        case "number":
            return isinstance(default, (int, float)) and not isinstance(default, bool)
        case "string":
            return isinstance(default, str)
        case "list" | "set" | "tuple":
            return isinstance(default, (list, tuple, set, frozenset))
        case "map" | "object":
            return isinstance(default, dict)
        case _:
            return True


def resolve_input_type(
    spec: ModulePropertySpec,
    module_type: str | None,
    base_path: Path | None,
    cache_dir: Path | None,
    auth_config: RemoteAuthConfig | None,
) -> tuple[str, TypeSource]:
    """Resolve a catalog property's caller-facing type and its provenance.

    Args:
        spec: Configured module property.
        module_type: Constraint for the mapped variable, if it exists.
        base_path: Base directory for local scripts.
        cache_dir: Cache directory for remote scripts.
        auth_config: Authentication for remote scripts.

    Returns:
        Catalog type and its source.
    """
    if spec.transform is not None and (
        hint := _python_value_type(spec.transform, base_path, cache_dir, auth_config)
    ):
        return hint, "declared"
    if spec.type is not None:
        return spec.type, "declared"
    if spec.transform is None and module_type is not None:
        return module_type, "module"
    if module_type is not None and (
        spec.default is None or _default_matches_type(spec.default, module_type)
    ):
        return module_type, "inferred"
    return "any", "inferred"
