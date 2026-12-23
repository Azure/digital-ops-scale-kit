"""Read every role assignment that compiled ARM creates, through a closed expression grammar.

Each reader here fails closed. A form it does not model, such as an ARM
function outside `ALLOWED_FUNCTIONS`, a dynamic `parameters()` name, a linked
template, an outer evaluation scope or a value that refers to itself, raises
AssertionError naming it, rather than reading as no dependency. Extending the
grammar or the allowlist is a reviewed change.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from siteops.compilation import _DEPLOYMENT_SCHEMA_SUFFIXES

GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

# ARM functions whose result depends only on their arguments or the deployment's context, never on a resource's
# state. A gate or role definition ID that calls anything else, such as reference() or listKeys(), fails closed.
ALLOWED_FUNCTIONS = frozenset({
    "add", "and", "array", "base64", "base64tostring", "bool", "coalesce", "concat", "contains", "copyindex",
    "createarray", "createobject", "deployment", "div", "empty", "endswith", "environment", "equals",
    "extensionresourceid", "fail", "false", "first", "format", "greater", "greaterorequals", "guid", "if",
    "indexof", "int", "intersection", "json", "last", "lastindexof", "length", "less", "lessorequals",
    "managementgroupresourceid", "max", "min", "mod", "mul", "not", "null", "or", "padleft", "range", "replace",
    "resourcegroup", "resourceid", "skip", "split", "startswith", "string", "sub", "subscription",
    "subscriptionresourceid", "substring", "take", "tenant", "tenantresourceid", "tolower", "toupper", "trim",
    "true", "tryget", "union", "uniquestring", "uri", "uricomponent", "uricomponenttostring",
})
_COPY_KEYS = frozenset({"name", "count", "mode", "batchSize"})


def is_role_assignment(kind: str) -> bool:
    """Whether an ARM resource type, in any case, is a role assignment, directly or in the providers form,
    including a child's short providers/roleAssignments."""
    parts = kind.lower().split("/")
    return parts == ["microsoft.authorization", "roleassignments"] or parts[-2:] == ["providers", "roleassignments"]


def bicep_command() -> list[str] | None:
    """The Bicep CLI that Azure CLI installed, or one on PATH, or None."""
    names = ("bicep.exe", "bicep") if os.name == "nt" else ("bicep",)
    roots = [Path(os.environ["AZURE_CONFIG_DIR"])] if os.environ.get("AZURE_CONFIG_DIR") else []
    roots.append(Path.home() / ".azure")
    for root in roots:
        for name in names:
            if (root / "bin" / name).is_file():
                return [str(root / "bin" / name)]
    found = shutil.which("bicep")
    return [found] if found else None


def compile_tree(root: Path, outdir: Path, az: str | None = None) -> dict[str, dict]:
    """Every .bicep file under `root` compiled to ARM, and every ARM template .json file, by path from `root`.

    One `bicep build --pattern` run compiles every file. Without a Bicep CLI, `az bicep build` compiles each.
    """
    sources = sorted(path.relative_to(root).as_posix() for path in root.rglob("*.bicep"))
    documents: dict[str, dict] = {}
    command = bicep_command()
    if sources and command:
        outdir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [*command, "build", "--pattern", "**/*.bicep", "--outdir", str(outdir)], cwd=root,
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        assert result.returncode == 0, result.stderr
        for source in sources:
            documents[source] = json.loads((outdir / source).with_suffix(".json").read_text(encoding="utf-8"))
    elif sources:
        assert az, "Neither a Bicep CLI nor Azure CLI is available to compile the templates."

        def build(source: str) -> dict:
            result = subprocess.run(
                [az, "bicep", "build", "--file", str(root / source), "--stdout"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            assert result.returncode == 0, (source, result.stderr)
            return json.loads(result.stdout)

        with ThreadPoolExecutor(max_workers=4) as pool:
            documents.update(zip(sources, pool.map(build, sources)))
    for path in sorted(root.rglob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        schema = document.get("$schema") if isinstance(document, dict) else None
        if isinstance(schema, str) and schema.lower().endswith(_DEPLOYMENT_SCHEMA_SUFFIXES):
            documents[path.relative_to(root).as_posix()] = document
    return documents


def is_expression(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("[") and value.endswith("]") and not value.startswith("[[")


_TOKEN = re.compile(
    r"\s*(?:(?P<string>'(?:[^']|'')*')|(?P<number>-?\d+)|(?P<name>[A-Za-z_$][\w$]*)|(?P<mark>\.\?|\[\?|[(),.\[\]]))"
)


def parse(expression: str) -> tuple:
    """Parse an ARM expression into nested tuples: str, num, lit, call, prop and index nodes."""
    assert is_expression(expression), expression
    body, tokens, position = expression[1:-1], [], 0
    while body[position:].strip():
        match = _TOKEN.match(body, position)
        assert match and match.lastgroup and match.end() > position, f"Unrecognized ARM expression syntax at {position}: {expression}"
        tokens.append((match.lastgroup, match.group(match.lastgroup)))
        position = match.end()
    reader = _Reader(tokens, expression)
    node = reader.expression()
    assert reader.done(), f"Unrecognized ARM expression syntax: {expression}"
    return node


class _Reader:
    def __init__(self, tokens: list[tuple[str, str]], text: str):
        self.tokens, self.index, self.text = tokens, 0, text

    def done(self) -> bool:
        return self.index == len(self.tokens)

    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        index = self.index + offset
        return self.tokens[index] if index < len(self.tokens) else None

    def take(self, kind: str, value: str | None = None) -> str:
        token = self.peek()
        assert token and token[0] == kind and (value is None or token[1] == value), (
            f"Unrecognized ARM expression syntax: {self.text}"
        )
        self.index += 1
        return token[1]

    def expression(self) -> tuple:
        node = self.primary()
        while (token := self.peek()) and token[0] == "mark" and token[1] in {".", ".?", "[", "[?"}:
            self.index += 1
            if token[1] in {".", ".?"}:
                node = ("prop", node, self.take("name"))
            else:
                node = ("index", node, self.expression())
                self.take("mark", "]")
        return node

    def primary(self) -> tuple:
        token = self.peek()
        assert token, f"Unrecognized ARM expression syntax: {self.text}"
        self.index += 1
        if token[0] == "string":
            return ("str", token[1][1:-1].replace("''", "'"))
        if token[0] == "number":
            return ("num", int(token[1]))
        assert token[0] == "name", f"Unrecognized ARM expression syntax: {self.text}"
        name = token[1]
        if self.peek() == ("mark", ".") and (self.peek(1) or ("", ""))[0] == "name" and self.peek(2) == ("mark", "("):
            self.index += 1
            name = f"{name}.{self.take('name')}"
        if self.peek() == ("mark", "("):
            self.index += 1
            arguments = []
            if self.peek() != ("mark", ")"):
                arguments.append(self.expression())
                while self.peek() == ("mark", ","):
                    self.index += 1
                    arguments.append(self.expression())
            self.take("mark", ")")
            return ("call", name, tuple(arguments))
        assert name.lower() in {"true", "false", "null"}, f"Unrecognized ARM expression syntax: {self.text}"
        return ("lit", name.lower())


@dataclass(frozen=True)
class Scope:
    """One template in a compiled document: the deployed one, a module's inline template with the values its
    parent passes, or a user defined function's body with the arguments of its call.

    `calls` names the user defined functions whose bodies hold this scope, outermost first. An argument is read
    in the scope of its call, with that scope's own `calls`.
    """

    template: dict
    bindings: Mapping[str, Any] | None = None
    parent: Scope | None = None
    arguments: Mapping[str, tuple[tuple, Scope]] | None = None
    calls: tuple[str, ...] = ()


@dataclass(frozen=True)
class Trace:
    """The deployed template's parameters that a value reads, and the literal strings it can take."""

    parameters: frozenset[str] = frozenset()
    literals: frozenset[str] = frozenset()

    def __or__(self, other: Trace) -> Trace:
        return Trace(self.parameters | other.parameters, self.literals | other.literals)


@dataclass
class Tracer:
    """Trace values through variables, module values, defaults and user defined functions, failing closed."""

    active: set = field(default_factory=set)

    def value(self, value: Any, scope: Scope) -> Trace:
        if isinstance(value, str):
            if is_expression(value):
                return self.node(parse(value), scope)
            return Trace(literals=frozenset({value[1:] if value.startswith("[[") else value}))
        if isinstance(value, dict):
            return _union(self.value(key, scope) | self.value(item, scope) for key, item in value.items())
        if isinstance(value, list):
            return _union(self.value(item, scope) for item in value)
        return Trace()

    def node(self, node: tuple, scope: Scope) -> Trace:
        kind = node[0]
        if kind == "str":
            return Trace(literals=frozenset({node[1]}))
        if kind in {"num", "lit"}:
            return Trace()
        if kind == "prop":
            target = node[1]
            literal = target[0] == "call" and len(target[2]) == 1 and target[2][0][0] == "str"
            if literal and target[1].lower() == "variables" and scope.arguments is None:
                found = self._variable(target, scope)
                if isinstance(found, dict) and node[2] in found and "copy" not in found:
                    return self._guarded(("prop", id(scope), target[2][0][1], node[2]),
                                         lambda: self.value(found[node[2]], scope))
            return self.node(target, scope)
        if kind == "index":
            return self.node(node[1], scope) | self.node(node[2], scope)
        assert kind == "call", node
        name, arguments = node[1], node[2]
        lowered = name.lower()
        if lowered in {"parameters", "variables"}:
            assert len(arguments) == 1 and arguments[0][0] == "str", (
                f"A dynamic {name}() name hides what it reads: {node}"
            )
            return self.parameter(arguments[0][1], scope) if lowered == "parameters" else self.variable(node, scope)
        if "." in name:
            return self.function(name, arguments, scope)
        assert lowered in ALLOWED_FUNCTIONS, (
            f"The ARM function {name}() is not modeled. Add it to ALLOWED_FUNCTIONS only if its result depends on "
            "nothing but its arguments."
        )
        return _union(self.node(argument, scope) for argument in arguments)

    def parameter(self, name: str, scope: Scope) -> Trace:
        if scope.arguments is not None:
            assert name in scope.arguments, f"parameters('{name}') names no argument of the function"
            argument, caller = scope.arguments[name]
            return self.node(argument, caller)
        declared = scope.template.get("parameters") or {}
        assert name in declared, f"parameters('{name}') names no declared parameter"
        definition = declared[name] if isinstance(declared[name], dict) else {}

        def read() -> Trace:
            if scope.parent is None:
                result = Trace(parameters=frozenset({name}))
                if "defaultValue" in definition:
                    result |= self.value(definition["defaultValue"], scope)
                return result
            bindings = scope.bindings or {}
            if name in bindings:
                binding = bindings[name]
                if isinstance(binding, str):
                    return self.value(binding, scope.parent)
                assert isinstance(binding, dict) and "reference" not in binding, (
                    f"Module parameter {name} takes a Key Vault reference, which hides its value"
                )
                assert "value" in binding, f"Module parameter {name} has no value: {binding}"
                return self.value(binding["value"], scope.parent)
            assert "defaultValue" in definition, f"Module parameter {name} has no value and no default"
            return self.value(definition["defaultValue"], scope)

        return self._guarded(("parameter", id(scope), name), read)

    def _variable(self, node: tuple, scope: Scope) -> Any:
        assert scope.arguments is None, "A user defined function cannot read variables"
        name = node[2][0][1]
        variables = scope.template.get("variables") or {}
        if name != "copy" and name in variables:
            return variables[name]
        entries = [entry for entry in variables.get("copy") or [] if isinstance(entry, dict) and entry.get("name") == name]
        assert len(entries) == 1, f"variables('{name}') names no variable"
        return {"__copy__": entries[0]}

    def variable(self, node: tuple, scope: Scope) -> Trace:
        found = self._variable(node, scope)
        if isinstance(found, dict) and "__copy__" in found:
            entry = found["__copy__"]
            assert "count" in entry and "input" in entry, f"Variable loop {entry.get('name')} has no count or input"
            return self._guarded(("variable", id(scope), entry["name"]),
                                 lambda: self.value(entry["count"], scope) | self.value(entry["input"], scope))
        return self._guarded(("variable", id(scope), node[2][0][1]), lambda: self.value(found, scope))

    def function(self, name: str, arguments: tuple, scope: Scope) -> Trace:
        namespace, member = name.split(".", 1)
        definitions = [
            (group.get("members") or {})[member] for group in scope.template.get("functions") or []
            if isinstance(group, dict) and group.get("namespace") == namespace and member in (group.get("members") or {})
        ]
        assert len(definitions) == 1, f"{name}() is not a function the template defines"
        definition = definitions[0]
        names = [item["name"] for item in definition.get("parameters") or []]
        assert len(names) == len(arguments), f"{name}() takes {len(names)} arguments, not {len(arguments)}"
        # A call inside a function's body, directly or through the functions it calls, is a cycle. A call in an
        # argument, such as the inner call of f(f(x)), is read in its caller's scope and is not.
        assert name not in scope.calls, (
            f"{name}() calls itself through {' -> '.join((*scope.calls, name))}. A user defined function cannot "
            "recurse, and the reader does not model the cycle."
        )
        body = Scope(scope.template, arguments={item: (argument, scope) for item, argument in zip(names, arguments)},
                     calls=(*scope.calls, name))
        return self.value(definition["output"]["value"], body)

    def _guarded(self, key: tuple, read) -> Trace:
        assert key not in self.active, (
            f"The {'parameter' if key[0] == 'parameter' else 'variable'} {key[2]!r} refers to itself. ARM refuses "
            "the cycle, and the reader does not model it."
        )
        self.active.add(key)
        try:
            return read()
        finally:
            self.active.discard(key)


def _union(traces: Iterable[Trace]) -> Trace:
    result = Trace()
    for trace in traces:
        result |= trace
    return result


def grants(document: dict) -> list[tuple[str, frozenset[str]]]:
    """Every role assignment that a compiled template creates, off by default or not, with the deployed
    template's parameters that its conditions and loop counts read, its own and every enclosing module's."""
    tracer = Tracer()
    found: list[tuple[str, frozenset[str]]] = []

    def walk(resources: Any, scope: Scope, chain: tuple) -> None:
        assert isinstance(resources, (list, dict)), f"Resources must be a list or a mapping: {resources!r}"
        for resource in resources.values() if isinstance(resources, dict) else resources:
            assert isinstance(resource, dict), f"A resource must be a mapping: {resource!r}"
            existing = resource.get("existing", False)
            assert isinstance(existing, bool), f"existing must be true or false: {existing!r}"
            kind = resource.get("type")
            assert isinstance(kind, str) and not is_expression(kind), f"A resource type must be literal: {kind!r}"
            gates = list(chain)
            if "condition" in resource:
                gates.append((resource["condition"], scope))
            if "copy" in resource:
                copy = resource["copy"]
                assert isinstance(copy, dict) and "count" in copy and set(copy) <= _COPY_KEYS, (
                    f"A resource loop must have a count and no other fields than {sorted(_COPY_KEYS)}: {copy!r}"
                )
                # ARM refuses a loop over a resource with children, and a child here would miss the count.
                assert not resource.get("resources"), f"A resource loop cannot hold child resources: {copy!r}"
                gates.append((copy["count"], scope))
            properties = resource.get("properties")
            if not existing and is_role_assignment(kind):
                assert isinstance(properties, dict) and "roleDefinitionId" in properties, (
                    f"A role assignment needs properties.roleDefinitionId: {resource.get('name')!r}"
                )
                role = tracer.value(properties["roleDefinitionId"], scope)
                # A role that a deployment parameter chooses could differ from the one pinned for the grant.
                assert not role.parameters, (
                    f"The role of {resource.get('name')!r} reads the parameters {sorted(role.parameters)}, so a "
                    "deployment could assign another role than the one pinned."
                )
                roles = sorted({guid.lower() for literal in role.literals for guid in GUID.findall(literal)})
                assert roles, f"No role definition ID found in {resource.get('name')!r}"
                parameters = frozenset().union(*(tracer.value(gate, owner).parameters for gate, owner in gates))
                found.extend((role, parameters) for role in roles)
            elif not existing and kind.lower() == "microsoft.resources/deployments":
                assert isinstance(properties, dict), f"A deployment needs properties: {resource.get('name')!r}"
                assert "templateLink" not in properties, f"A linked template hides its grants: {resource.get('name')!r}"
                assert "copy" not in properties, (
                    f"A property loop in a module's properties is not modeled: {resource.get('name')!r}"
                )
                options = properties.get("expressionEvaluationOptions")
                assert isinstance(options, dict) and options.get("scope") == "inner", (
                    f"A module that evaluates in its parent's scope is not modeled: {resource.get('name')!r}"
                )
                template = properties.get("template")
                assert isinstance(template, dict), f"A module needs an inline template: {resource.get('name')!r}"
                passed = properties.get("parameters", {})
                if isinstance(passed, str):
                    assert is_expression(passed), passed
                    # One expression passes every parameter, so each reads whatever that expression reads.
                    bindings: Mapping[str, Any] = dict.fromkeys(template.get("parameters") or {}, passed)
                else:
                    assert isinstance(passed, dict), f"Module parameters must be a mapping: {passed!r}"
                    bindings = passed
                walk(template.get("resources") or [], Scope(template, bindings, scope), tuple(gates))
            # ARM deploys a child resource whatever its parent's condition, so a child reads only its own gates
            # and the enclosing modules'.
            walk(resource.get("resources") or [], scope, chain)

    walk(document.get("resources") or [], Scope(document), ())
    return found


def _without_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_metadata(item) for key, item in value.items() if key != "metadata"}
    if isinstance(value, list):
        return [_without_metadata(item) for item in value]
    return value


def canonical(template: dict) -> str:
    """A template's compiled form without generator metadata, so a module's own build equals its inline copy."""
    return json.dumps(_without_metadata(template), sort_keys=True)


def inline_templates(document: dict) -> set[str]:
    """The canonical form of every module template inlined in a compiled document, at any depth."""
    found: set[str] = set()

    def walk(resources: Any) -> None:
        for resource in (resources.values() if isinstance(resources, dict) else resources or []):
            if not isinstance(resource, dict):
                continue
            properties = resource.get("properties")
            template = properties.get("template") if isinstance(properties, dict) else None
            if str(resource.get("type", "")).lower() == "microsoft.resources/deployments" and isinstance(template, dict):
                found.add(canonical(template))
                walk(template.get("resources"))
            walk(resource.get("resources"))

    walk(document.get("resources"))
    return found
