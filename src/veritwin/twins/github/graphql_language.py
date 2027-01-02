"""Lexer and parser for the GraphQL query language, without any GitHub knowledge."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

# Also bounds the recursion of everything that walks a parsed document.
MAX_DEPTH = 40

_IGNORED = re.compile(r"(?:[ \t\r\n,\ufeff]+|#[^\r\n]*)+")
_TOKEN = re.compile(
    r"(?P<punct>\.\.\.|[!$&()\[\]{}:=@|])"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<float>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][+-]?[0-9]+)?|[eE][+-]?[0-9]+)"
    r"(?![A-Za-z0-9_.]))"
    r"|(?P<int>-?(?:0|[1-9][0-9]*)(?![A-Za-z0-9_.]))"
    r'|"""(?P<block>(?:\\"""|(?!""")[\s\S])*)"""'
    r'|(?!""")"(?P<string>(?:\\.|[^"\\\r\n])*)"'
)
_ESCAPE = re.compile(r"\\(?:u\{([0-9A-Fa-f]{1,8})\}|u([0-9A-Fa-f]{4})|(.))")
_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


class GraphQLError(Exception):
    """An entry of the ``errors`` list in a GraphQL response."""

    def __init__(
        self,
        message: str,
        *,
        pos: int | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.pos = pos
        self.error_type = error_type
        self.path: list[str | int] | None = None

    def to_dict(self, source: str) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if self.error_type is not None:
            payload["type"] = self.error_type
        if self.path is not None:
            payload["path"] = self.path
        if self.pos is not None:
            before = source[: self.pos]
            column = self.pos - (before.rfind("\n") + 1) + 1
            payload["locations"] = [{"line": before.count("\n") + 1, "column": column}]
        payload["message"] = self.message
        return payload


@dataclass(frozen=True, slots=True)
class Variable:
    """A ``$name`` used as a value."""

    name: str


class EnumValue(str):
    """A bare word used as a value, kept apart from a quoted string."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Directive:
    name: str
    args: dict[str, Any]
    pos: int


@dataclass(frozen=True, slots=True)
class FieldNode:
    key: str
    name: str
    args: dict[str, Any]
    directives: list[Directive]
    selections: list[Selection] | None
    pos: int


@dataclass(frozen=True, slots=True)
class FragmentSpread:
    name: str
    directives: list[Directive]
    pos: int


@dataclass(frozen=True, slots=True)
class InlineFragment:
    on_type: str | None
    directives: list[Directive]
    selections: list[Selection]
    pos: int


type Selection = FieldNode | FragmentSpread | InlineFragment


@dataclass(frozen=True, slots=True)
class VariableDefinition:
    name: str
    type: str
    has_default: bool
    default: Any
    pos: int


@dataclass(frozen=True, slots=True)
class Operation:
    kind: str
    name: str | None
    variables: list[VariableDefinition]
    selections: list[Selection]
    pos: int


@dataclass(frozen=True, slots=True)
class Fragment:
    name: str
    on_type: str
    selections: list[Selection]
    pos: int


@dataclass(slots=True)
class Document:
    operations: list[Operation] = field(default_factory=list)
    fragments: dict[str, Fragment] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str
    text: str
    pos: int


def _unescape(raw: str, pos: int) -> str:
    def replace(match: re.Match[str]) -> str:
        code = match.group(1) or match.group(2)
        if code is None:
            char = _SIMPLE_ESCAPES.get(match.group(3))
            if char is None:
                raise GraphQLError(f"Bad string escape \\{match.group(3)}", pos=pos)
            return char
        value = int(code, 16)
        if value > 0x10FFFF:
            raise GraphQLError(f"Bad unicode escape {match.group(0)}", pos=pos)
        return chr(value)

    text = _ESCAPE.sub(replace, raw)
    try:
        # Two \uXXXX escapes may spell one character outside the 16-bit range.
        return text.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeDecodeError as exc:
        raise GraphQLError("Bad unicode escape: unpaired surrogate", pos=pos) from exc


def _dedent_block(raw: str) -> str:
    lines = re.split(r"\r\n|\n|\r", raw.replace('\\"""', '"""'))
    indents = [len(ln) - len(ln.lstrip(" \t")) for ln in lines[1:] if ln.strip(" \t")]
    indent = min(indents, default=0)
    lines = lines[:1] + [ln[indent:] for ln in lines[1:]]
    while lines and not lines[0].strip(" \t"):
        lines.pop(0)
    while lines and not lines[-1].strip(" \t"):
        lines.pop()
    return "\n".join(lines)


def _tokenize(source: str) -> list[_Token]:
    tokens: list[_Token] = []
    pos = 0
    while True:
        if ignored := _IGNORED.match(source, pos):
            pos = ignored.end()
        if pos == len(source):
            tokens.append(_Token("end", "end of query", pos))
            return tokens
        match = _TOKEN.match(source, pos)
        if match is None or match.lastgroup is None:
            raise GraphQLError(f"Unexpected character {source[pos]!r}", pos=pos)
        tokens.append(_Token(match.lastgroup, match.group(match.lastgroup), pos))
        pos = match.end()


class _Parser:
    def __init__(self, source: str) -> None:
        self._tokens = _tokenize(source)
        self._index = 0
        self._depth = 0

    @property
    def _next(self) -> _Token:
        return self._tokens[self._index]

    def _advance(self) -> _Token:
        token = self._next
        if token.kind != "end":
            self._index += 1
        return token

    def _unexpected(self, expected: str) -> GraphQLError:
        token = self._next
        return GraphQLError(f"Expected {expected}, found {token.text!r}", pos=token.pos)

    def _skip(self, punct: str) -> bool:
        if self._next.kind == "punct" and self._next.text == punct:
            self._index += 1
            return True
        return False

    def _expect(self, punct: str) -> None:
        if not self._skip(punct):
            raise self._unexpected(repr(punct))

    def _name(self) -> str:
        if self._next.kind != "name":
            raise self._unexpected("a name")
        return self._advance().text

    def _enter(self) -> None:
        self._depth += 1
        if self._depth > MAX_DEPTH:
            raise GraphQLError(
                f"Query is nested more than {MAX_DEPTH} levels deep", pos=self._next.pos
            )

    def document(self) -> Document:
        document = Document()
        while self._next.kind != "end":
            pos = self._next.pos
            if self._next.kind == "name" and self._next.text == "fragment":
                fragment = self._fragment()
                if fragment.name in document.fragments:
                    raise GraphQLError(f'Fragment name "{fragment.name}" must be unique', pos=pos)
                document.fragments[fragment.name] = fragment
            else:
                document.operations.append(self._operation())
        return document

    def _operation(self) -> Operation:
        pos = self._next.pos
        if self._next.text == "{" and self._next.kind == "punct":
            return Operation("query", None, [], self._selections(), pos)
        if self._next.kind != "name" or self._next.text not in {
            "query",
            "mutation",
            "subscription",
        }:
            raise self._unexpected("a query, mutation or fragment")
        kind = self._advance().text
        name = self._name() if self._next.kind == "name" else None
        variables: list[VariableDefinition] = []
        if self._skip("("):
            while not self._skip(")"):
                variables.append(self._variable_definition())
        self._no_directives()
        return Operation(kind, name, variables, self._selections(), pos)

    def _fragment(self) -> Fragment:
        pos = self._advance().pos
        name = self._name()
        if name == "on" or self._name() != "on":
            raise GraphQLError('Expected a fragment like "fragment Name on Type"', pos=pos)
        on_type = self._name()
        self._no_directives()
        return Fragment(name, on_type, self._selections(), pos)

    def _no_directives(self) -> None:
        for directive in self._directives():
            raise GraphQLError(f"'@{directive.name}' can't be applied here", pos=directive.pos)

    def _variable_definition(self) -> VariableDefinition:
        pos = self._next.pos
        self._expect("$")
        name = self._name()
        self._expect(":")
        var_type = self._type()
        has_default = self._skip("=")
        default = self._value(constant=True) if has_default else None
        return VariableDefinition(name, var_type, has_default, default, pos)

    def _type(self) -> str:
        self._enter()
        if self._skip("["):
            text = f"[{self._type()}]"
            self._expect("]")
        else:
            text = self._name()
        self._depth -= 1
        return f"{text}!" if self._skip("!") else text

    def _selections(self) -> list[Selection]:
        self._enter()
        self._expect("{")
        selections = [self._selection()]
        while not self._skip("}"):
            selections.append(self._selection())
        self._depth -= 1
        return selections

    def _selection(self) -> Selection:
        pos = self._next.pos
        if self._skip("..."):
            if self._next.kind == "name" and self._next.text != "on":
                return FragmentSpread(self._name(), self._directives(), pos)
            on_type = None
            if self._next.kind == "name":
                self._advance()
                on_type = self._name()
            return InlineFragment(on_type, self._directives(), self._selections(), pos)
        key = name = self._name()
        if self._skip(":"):
            name = self._name()
        args = self._arguments()
        directives = self._directives()
        has_selections = self._next.kind == "punct" and self._next.text == "{"
        selections = self._selections() if has_selections else None
        return FieldNode(key, name, args, directives, selections, pos)

    def _directives(self) -> list[Directive]:
        directives: list[Directive] = []
        while self._next.kind == "punct" and self._next.text == "@":
            pos = self._advance().pos
            directives.append(Directive(self._name(), self._arguments(), pos))
        return directives

    def _arguments(self) -> dict[str, Any]:
        if not self._skip("("):
            return {}
        args = self._pairs(")", constant=False)
        if not args:
            raise self._unexpected("an argument")
        return args

    def _pairs(self, end: str, *, constant: bool) -> dict[str, Any]:
        pairs: dict[str, Any] = {}
        while not self._skip(end):
            pos = self._next.pos
            name = self._name()
            if name in pairs:
                raise GraphQLError(f'"{name}" is given more than once', pos=pos)
            self._expect(":")
            pairs[name] = self._value(constant=constant)
        return pairs

    def _value(self, *, constant: bool) -> Any:
        self._enter()
        value = self._value_inner(constant=constant)
        self._depth -= 1
        return value

    def _value_inner(self, *, constant: bool) -> Any:
        if self._skip("["):
            items: list[Any] = []
            while not self._skip("]"):
                items.append(self._value(constant=constant))
            return items
        if self._skip("{"):
            return self._pairs("}", constant=constant)
        if not constant and self._skip("$"):
            return Variable(self._name())
        if self._next.kind in {"punct", "end"}:
            raise self._unexpected("a value")
        token = self._advance()
        match token.kind:
            case "int" if len(token.text) > 20:
                raise GraphQLError("Integer is out of range", pos=token.pos)
            case "int":
                return int(token.text)
            case "float":
                val = float(token.text)
                if not math.isfinite(val):
                    raise GraphQLError("Float is out of range", pos=token.pos)
                return val
            case "string":
                return _unescape(token.text, token.pos)
            case "block":
                return _dedent_block(token.text)
            case _:
                constants = {"true": True, "false": False, "null": None}
                return constants.get(token.text, EnumValue(token.text))


def parse(source: str) -> Document:
    """Parse a request document, raising ``GraphQLError`` with a position if it is malformed."""
    return _Parser(source).document()
