"""
An MDQ regex as an XML Schema regex, the dialect of `patternMatch` in QTI 2.1.

The XML Schema dialect matches the whole string, as an MDQ regex does, but it
has no anchors, no lookahead, no word boundary, no lazy quantifier and no case
flag. `to_xsd_regex` translates what it can, with the same meaning, and raises
`UntranslatableRegex` for the rest. The regex subject of MDQ (the response in
NFC with `UNICODE_SPACE` removed from its ends, patterns.md, "Regex subject")
is written into the pattern: it may start and end with `UNICODE_SPACE`. The NFC
of the response cannot be written, and the `n` flag is not translatable.
"""

from __future__ import annotations

import re
import unicodedata
from functools import cache
from typing import Final

from .._markdown import UNICODE_SPACE

__all__ = ["UntranslatableRegex", "to_xsd_regex"]

#: The code points XML 1.0 cannot hold (its `Char` production), as a range test.
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_ESCAPE_RE = re.compile(r"\\(?:u\{[0-9A-Fa-f]{1,6}\}|u[0-9A-Fa-f]{4}|x[0-9A-Fa-f]{2}|.)", re.S)
_QUANTIFIER_RE = re.compile(r"\{[0-9]+(?:,[0-9]*)?\}")
_SYNTAX: Final = frozenset("\\^$.*+?()[]{}|")
_CONTROL_ESCAPES: Final = {"t": 0x09, "n": 0x0A, "v": 0x0B, "f": 0x0C, "r": 0x0D}
#: What XML Schema needs a backslash for, outside and inside a character class.
_ESCAPE_OUTSIDE: Final = frozenset("\\|.^-?*+{}()[]")
_ESCAPE_INSIDE: Final = frozenset("\\^-[]")
_MAX_RANGE_VARIANTS: Final = 512


class UntranslatableRegex(ValueError):
    """The regex has a construct or a flag that XML Schema cannot express."""


@cache
def _space_class() -> str:
    """The members of `UNICODE_SPACE` that XML can hold, as the body of a class."""
    members = [
        chr(c)
        for c in range(0x3100)
        if re.fullmatch(f"[{UNICODE_SPACE}]", chr(c)) and not _NOT_XML.match(chr(c))
    ]
    return "".join(_class_char(c) for c in members)


@cache
def _case_variants() -> dict[str, list[str]]:
    """Each cased code point to the code points with the same simple case folding."""
    groups: dict[str, list[str]] = {}
    for code in range(0x30000):
        char = chr(code)
        if 0xD800 <= code <= 0xDFFF:
            continue
        key = char.casefold()
        if len(key) != 1:
            key = char.lower()
            if len(key) != 1:
                continue
        groups.setdefault(key, []).append(char)
    return {c: members for members in groups.values() if len(members) > 1 for c in members}


def _variants(char: str) -> list[str]:
    return _case_variants().get(char, [char])


def _check_xml(char: str) -> None:
    if _NOT_XML.match(char):
        raise UntranslatableRegex(f"U+{ord(char):04X} cannot be written in XML")


def _char(char: str) -> str:
    """One code point outside a class."""
    _check_xml(char)
    if char == "\t":
        return "\\t"
    if char == "\n":
        return "\\n"
    if char == "\r":
        return "\\r"
    if char == "$":
        return "[$]"
    return "\\" + char if char in _ESCAPE_OUTSIDE else char


def _class_char(char: str) -> str:
    """One code point inside a class."""
    _check_xml(char)
    if char == "\t":
        return "\\t"
    if char == "\n":
        return "\\n"
    if char == "\r":
        return "\\r"
    return "\\" + char if char in _ESCAPE_INSIDE else char


class _Translator:
    def __init__(self, body: str, *, ignore_case: bool) -> None:
        self.body = body
        self.index = 0
        self.ignore_case = ignore_case

    def error(self, reason: str) -> UntranslatableRegex:
        return UntranslatableRegex(reason)

    def peek(self, offset: int = 0) -> str:
        position = self.index + offset
        return self.body[position] if position < len(self.body) else ""

    # -- structure --
    def alternatives(self) -> list[list[str]]:
        """The top-level alternatives, each as its terms (a term is a string)."""
        result = [self.alternative()]
        while self.peek() == "|":
            self.index += 1
            result.append(self.alternative())
        if self.index < len(self.body):
            raise self.error("an unbalanced parenthesis")
        return result

    def alternative(self) -> list[str]:
        terms: list[str] = []
        while self.index < len(self.body) and self.peek() not in "|)":
            terms.append(self.term())
        return terms

    def inner(self) -> str:
        """An alternation inside a group, with no anchors."""
        parts = []
        while True:
            terms = self.alternative()
            if any(t in ("^", "$") for t in terms):
                raise self.error("an anchor inside a group")
            parts.append("".join(terms))
            if self.peek() != "|":
                return "|".join(parts)
            self.index += 1

    def term(self) -> str:
        char = self.peek()
        if char in "^$":
            self.index += 1
            return char  # the caller checks where it is
        if char == "\\" and self.peek(1) in ("b", "B"):
            raise self.error("a word boundary")
        if char == "(" and self.peek(1) == "?" and self.peek(2) in ("=", "!"):
            raise self.error("a lookahead")
        return self.atom() + self.quantifier()

    def atom(self) -> str:
        char = self.peek()
        if char == ".":
            self.index += 1
            return "[^\\n\\r\u2028\u2029]"
        if char == "(":
            self.index += 1
            if self.peek() == "?":
                if self.peek(1) != ":":
                    raise self.error("a group construct XML Schema does not have")
                self.index += 2
            text = self.inner()
            if self.peek() != ")":
                raise self.error("an unbalanced parenthesis")
            self.index += 1
            return f"({text})"
        if char == "[":
            return self.char_class()
        if char == "\\":
            letter = self.peek(1)
            if letter in "dDwWsS":
                self.index += 2
                return self.shorthand(letter)
            return self.literal(self.escaped_code_point())
        self.index += 1
        return self.literal(char)

    def literal(self, char: str) -> str:
        """A code point, with its case variants under the `i` flag."""
        if self.ignore_case:
            variants = _variants(char)
            if len(variants) > 1:
                return "[" + "".join(_class_char(v) for v in variants) + "]"
        return _char(char)

    def quantifier(self) -> str:
        char = self.peek()
        if char in ("*", "+", "?"):
            self.index += 1
            text = char
        elif char == "{":
            found = _QUANTIFIER_RE.match(self.body, self.index)
            if found is None:
                raise self.error("a quantifier that XML Schema cannot read")
            self.index = found.end()
            text = found.group(0)
        else:
            return ""
        if self.peek() == "?":  # lazy: the same language for a whole match
            self.index += 1
        return text

    # -- escapes and classes --
    def escaped_code_point(self) -> str:
        found = _ESCAPE_RE.match(self.body, self.index)
        if found is None:
            raise self.error("an escape at the end of the pattern")
        escape = found.group(0)
        self.index = found.end()
        letter = escape[1]
        if letter == "u" and len(escape) > 2:
            return chr(int(escape.strip("\\u{}"), 16))
        if letter == "x" and len(escape) == 4:
            return chr(int(escape[2:], 16))
        if letter in _CONTROL_ESCAPES:
            return chr(_CONTROL_ESCAPES[letter])
        if letter in _SYNTAX or letter in "/-":
            return letter
        raise self.error(f"the escape {escape!r}")

    def shorthand(self, letter: str) -> str:
        """`\\d`, `\\w` and `\\s`, and their complements, as explicit classes."""
        items = {"d": "0-9", "w": "A-Za-z0-9_", "s": _space_class()}[letter.lower()]
        if letter.lower() == "w" and self.ignore_case:
            items += "\u017f\u212a"
        return f"[{'^' if letter.isupper() else ''}{items}]"

    def char_class(self) -> str:
        self.index += 1
        negated = self.peek() == "^"
        if negated:
            self.index += 1
        items: list[str] = []
        while self.peek() != "]":
            if self.index >= len(self.body):
                raise self.error("a class with no end")
            low = self.class_atom(items)
            if low is None:
                continue
            if self.peek() == "-" and self.peek(1) not in ("]", ""):
                self.index += 1
                high = self.class_atom(items)
                if high is None:
                    raise self.error("a shorthand class in a range")
                items.extend(self.range_items(low, high))
            else:
                items.extend(_class_char(v) for v in self.class_variants(low))
        self.index += 1
        return f"[{'^' if negated else ''}{''.join(dict.fromkeys(items))}]"

    def class_variants(self, char: str) -> list[str]:
        return _variants(char) if self.ignore_case else [char]

    def range_items(self, low: str, high: str) -> list[str]:
        if ord(low) > ord(high):
            raise self.error("a class range out of order")
        text = [f"{_class_char(low)}-{_class_char(high)}"]
        if self.ignore_case:
            if ord(high) - ord(low) > _MAX_RANGE_VARIANTS:
                raise self.error("a case-insensitive range that is too large")
            seen = {chr(c) for c in range(ord(low), ord(high) + 1)}
            for code in range(ord(low), ord(high) + 1):
                for variant in _variants(chr(code)):
                    if variant not in seen:
                        seen.add(variant)
                        text.append(_class_char(variant))
        return text

    def class_atom(self, items: list[str]) -> str | None:
        """A code point of a class, or `None` after a shorthand class added its items."""
        char = self.peek()
        if char == "\\":
            letter = self.peek(1)
            if letter in "DWS":
                raise self.error("a negated shorthand class inside a class")
            if letter in "dws":
                self.index += 2
                members = {"d": "0-9", "w": "A-Za-z0-9_", "s": _space_class()}[letter]
                if letter == "w" and self.ignore_case:
                    members += "\u017f\u212a"
                items.append(members)
                return None
            if letter == "b":
                raise self.error("a backspace, which XML cannot hold")
            return self.escaped_code_point()
        self.index += 1
        return char


def _nfc_literals(body: str) -> str:
    """Normalize the literal text of `body` to NFC, never across an escape."""
    parts: list[str] = []
    last = 0
    for found in _ESCAPE_RE.finditer(body):
        parts.append(unicodedata.normalize("NFC", body[last : found.start()]))
        parts.append(found.group(0))
        last = found.end()
    parts.append(unicodedata.normalize("NFC", body[last:]))
    return "".join(parts)


def to_xsd_regex(pattern: str) -> str:
    """
    The XML Schema regex that a `patternMatch` needs for the MDQ regex `pattern`
    (with its `/` delimiters and flags).

    Raises:
        UntranslatableRegex: the regex has an anchor in the middle, a
            lookahead, a word boundary, a character that XML cannot hold, a
            large range under `i`, or the `n` flag. The message says which.
    """
    text = pattern.strip(" \t")
    closing = text.rfind("/")
    body, flags = text[1:closing], text[closing + 1 :]
    if "n" in flags:
        raise UntranslatableRegex("the `n` flag, which strips diacritics")
    translator = _Translator(_nfc_literals(body), ignore_case="i" in flags)
    space = f"[{_space_class()}]*"
    wildcard = "[\\s\\S]*"
    result = []
    for terms in translator.alternatives():
        caret = bool(terms) and terms[0] == "^"
        dollar = len(terms) > int(caret) and terms[-1] == "$"
        core = terms[int(caret) : len(terms) - int(dollar)]
        if "^" in core or "$" in core:
            raise UntranslatableRegex("an anchor in the middle of the pattern")
        leading = wildcard if "f" in flags and not caret else space
        trailing = wildcard if ("f" in flags or "b" in flags) and not dollar else space
        result.append(leading + "".join(core) + trailing)
    return "|".join(result)
