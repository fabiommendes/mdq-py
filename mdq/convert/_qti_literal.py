"""
A literal answer as an XML Schema regex: the `patternMatch` of QTI 2.1 that
accepts the responses MDQ accepts for it.

`stringMatch` compares the response as it is, so it cannot trim it, collapse its
white space, normalize it or fold its quotes and dashes. MDQ compares an exact
literal after NFC and the trim of `UNICODE_SPACE`, and an inexact one after the
six steps of patterns.md, "Inexact literals". A regex can say the same,
because both comparisons are, up to some cases that `literal_pattern` lists, a
code point by code point comparison where each code point of the
normalized literal stands for a set of code points of the response:

* the code points that the normalization takes to it (`Á`, `á` and `Ａ` for `a`);
* a few code points for a whole sequence (`ß` for `ss`);
* in front of, behind and between them, the code points that the normalization
  removes (invisible characters and, with `diacritics: fold`, nonspacing marks);
* for a space, a run of the space code points and of those removable ones.

The sets come from the same tables as the comparison (`inexact-tables.json`),
so the pattern follows the model and not the Unicode of the platform.

The pattern is practical, not exhaustive: it lists only code points of the Basic
Multilingual Plane (a class with an astral code point breaks a regex engine that
reads no `u` flag) and it leaves out the compatibility variants of NFKC. Responses
typed with compatibility characters (for example fullwidth or mathematical letters,
circled letters, ligatures and superscripts) are not normalized. The pattern
keeps the white space, the case, the quotes and dashes, the invisible characters of
the BMP and the precomposed variants of a letter (Latin ones included), as well as
`ß` for `ss`.
"""

from __future__ import annotations

import re
import unicodedata
from functools import cache
from typing import Final

from .._markdown import UNICODE_SPACE
from ..types import Diacritics
from ._qti_regex import (
    _NOT_XML,
    NONSPACING,
    UntranslatableRegex,
    _body,
    _char,
    _class_or_char,
    _space_class,
    _tables,
)

__all__ = ["literal_pattern"]

#: The code points that the pattern can list: the Basic Multilingual Plane.
_SCAN: Final = range(0x10000)
_SPACE_RUN_RE = re.compile(f"[{UNICODE_SPACE}]+")
_SPACE_RE = re.compile(f"[{UNICODE_SPACE}]")


def _core(value: str, diacritics: Diacritics) -> str:
    """The steps 1 to 5 of the inexact comparison: all but the white space."""
    ignorable, nonspacing, letters, punctuation, folding = _tables()
    value = unicodedata.normalize("NFKC", value).translate(ignorable)
    if diacritics == "fold":
        stripped = unicodedata.normalize("NFD", value).translate(nonspacing)
        value = unicodedata.normalize("NFC", stripped).translate(letters)
    value = value.translate(punctuation)
    return unicodedata.normalize("NFC", value.translate(folding))


def inexact_form(value: str, diacritics: Diacritics) -> str:
    """`value` after the six steps of the inexact comparison."""
    return _SPACE_RUN_RE.sub(" ", _core(value, diacritics)).strip(" ")


def _latin_variant(char: str, core: str) -> bool:
    """Whether `char` is the letter `core` with marks or another case, or a letter of Latin-1 to Latin Extended-B."""
    return ord(char) < 0x250 or unicodedata.normalize("NFD", _core(char, "keep"))[:1] == core


class _Sets:
    """What each code point of a normalized literal stands for, for one `diacritics`."""

    def __init__(self, diacritics: Diacritics) -> None:
        #: The code points the normalization removes.
        removed: list[int] = []
        #: The code points that the normalization takes to white space.
        space: list[int] = []
        #: The normalized form of a code point to the code points that have it.
        single: dict[str, list[int]] = {}
        multi: dict[str, list[int]] = {}
        for code in _SCAN:
            if 0xD800 <= code <= 0xDFFF:
                continue
            char = chr(code)
            if _NOT_XML.match(char):
                continue
            core = _core(char, diacritics)
            if unicodedata.decomposition(char).startswith("<") and not _SPACE_RE.fullmatch(char):
                continue  # an NFKC variant (fullwidth, circled, ligature): not normalized
            if not core:
                removed.append(code)
            elif _SPACE_RUN_RE.fullmatch(core):
                if _SPACE_RE.fullmatch(char):  # not a spacing accent that only folds to a space
                    space.append(code)
            elif diacritics == "fold" and len(core) == 1 and not _latin_variant(char, core):
                continue  # a phonetic or modifier letter that only the `letters` table folds
            elif len(core) == 1:
                single.setdefault(core, []).append(code)
            elif " " not in core:
                multi.setdefault(core, []).append(code)
        if diacritics == "fold":
            # The nonspacing marks are `\p{Mn}` (see `NONSPACING` for the drift of Unicode).
            nonspacing = _tables()[1]
            removed = [code for code in removed if code not in nonspacing]
            self.removed = _body(removed) + NONSPACING
        else:
            self.removed = _body(removed)
        self.space = _body(space)
        self.single = single
        self.multi = multi
        self.diacritics = diacritics


@cache
def _sets(diacritics: Diacritics) -> _Sets:
    return _Sets(diacritics)


@cache
def _unicode_space() -> str:
    return _space_class()


def _marks(char: str) -> str:
    """The code points after the first one in the canonical decomposition of `char`."""
    return unicodedata.normalize("NFD", char)[1:]


def _hangul(char: str) -> bool:
    return "ᄀ" <= char <= "ᇿ" or "가" <= char <= "힣"


def _residue(text: str, *, keep_marks: bool) -> list[str]:
    """What a regex cannot say about `text`: the cases of the normalization it leaves out."""
    reasons: list[str] = []
    if any(unicodedata.combining(c) for c in text):
        reasons.append("a combining mark that follows no letter it composes with")
    if keep_marks and any(len(_marks(c)) > 1 for c in text):
        reasons.append("a letter with several marks, which a response can write in another order")
    if any(_hangul(c) for c in text):
        reasons.append("a Hangul letter, which a response can write as its jamo")
    return reasons


def _group(alternatives: list[str]) -> str:
    return alternatives[0] if len(alternatives) == 1 else "(" + "|".join(alternatives) + ")"


def _inexact_unit(char: str, sets: _Sets) -> str:
    """The regex of one code point of a normalized inexact literal."""
    members = list(sets.single.get(char, []))
    if ord(char) not in members:
        members.append(ord(char))
    alternatives = [_class_or_char(members)]
    if sets.diacritics == "keep" and len(unicodedata.normalize("NFD", char)) > 1:
        # The letter and its marks in separate code points: the letter in any of its forms.
        base = unicodedata.normalize("NFD", char)[0]
        bases = [*sets.single.get(base, []), ord(base)]
        alternatives.append(_class_or_char(bases) + "".join(_char(m) for m in _marks(char)))
    return _group(alternatives)


def _image_matches(text: str, sets: _Sets) -> list[tuple[int, int, str]]:
    """The `(start, end, image)` of each sequence of `text` that a code point stands for."""
    found = []
    for image in sets.multi:
        start = text.find(image)
        while start != -1:
            found.append((start, start + len(image), image))
            start = text.find(image, start + 1)
    return sorted(found)


_MAX_PATHS: Final = 128


def _cluster(text: str, start: int, end: int, images: list[tuple[int, int, str]], sets: _Sets) -> str | None:
    """
    The regex of `text[start:end]`, where the `images` overlap: every way to cut
    it into code points and sequences. `None` if there are too many ways.
    """
    removed = f"[{sets.removed}]*"
    paths: dict[int, list[list[str]]] = {end: [[]]}
    for index in range(end - 1, start - 1, -1):
        found = [[_inexact_unit(text[index], sets), *tail] for tail in paths[index + 1]]
        for first, last, image in images:
            if first == index:
                found += [[f"[{_body(sets.multi[image])}]", *tail] for tail in paths[last]]
        if len(found) > _MAX_PATHS:
            return None
        paths[index] = found
    return _group([removed.join(path) for path in paths[start]])


def _inexact(text: str, sets: _Sets) -> tuple[str, list[str]]:
    """The regex of the normalized inexact literal `text`, and what it leaves out."""
    reasons = _residue(text, keep_marks=sets.diacritics == "keep")
    images = _image_matches(text, sets)
    clusters: dict[int, tuple[int, str]] = {}
    first = 0
    while first < len(images):
        last = first + 1
        end = images[first][1]
        while last < len(images) and images[last][0] < end:
            end = max(end, images[last][1])
            last += 1
        start = images[first][0]
        regex = _cluster(text, start, end, images[first:last], sets)
        if regex is None:
            reasons.append(f"too many ways to write {text[start:end]!r} with compatibility letters")
        else:
            clusters[start] = (end, regex)
        first = last
    removed = f"[{sets.removed}]*"
    gap = f"{removed}[{sets.space}][{sets.space}{sets.removed}]*"
    result = ""
    index = 0
    previous_is_space = True  # no `removed` before the first unit: the lead has it
    while index < len(text):
        if text[index] == " ":
            result += gap
            previous_is_space, index = True, index + 1
            continue
        end, unit = clusters.get(index) or (index + 1, _inexact_unit(text[index], sets))
        result += unit if previous_is_space else removed + unit
        previous_is_space, index = False, end
    both = f"[{sets.space}{sets.removed}]*"
    return both + result + both, reasons


@cache
def _composed() -> dict[str, list[int]]:
    """Each code point that NFC changes to the one it becomes (`\u212b` to `\u00c5`)."""
    singles: dict[str, list[int]] = {}
    for code in _SCAN:
        if code < 0xC0 or 0xD800 <= code <= 0xDFFF:
            continue
        char = chr(code)
        if unicodedata.normalize("NFC", char) != char and not _NOT_XML.match(char):
            singles.setdefault(unicodedata.normalize("NFC", char), []).append(code)
    return singles


def _exact(text: str) -> tuple[str, list[str]]:
    """The regex of the exact literal `text` (NFC, with no space at its ends)."""
    singles = _composed()
    units = []
    for char in text:
        alternatives = [_char(char)]
        alternatives += [_char(chr(c)) for c in singles.get(char, [])]
        decomposed = unicodedata.normalize("NFD", char)
        if decomposed != char:
            alternatives.append("".join(_char(c) for c in decomposed))
        units.append(_group(alternatives))
    spaces = f"[{_unicode_space()}]*"
    return spaces + "".join(units) + spaces, _residue(text, keep_marks=True)


def literal_pattern(text: str, *, exact: bool, diacritics: Diacritics) -> tuple[str, list[str]]:
    """
    The XML Schema regex that matches the responses that an MDQ literal accepts.

    Args:
        text: The text of the literal: the content of an exact literal in NFC with
            no `UNICODE_SPACE` at its ends, or the inexact one after the six steps
            (`inexact_form`).
        exact: Whether the literal is exact (case sensitive and compared as it is)
            or inexact.
        diacritics: The `diacritics` of the question, for an inexact literal.

    Returns:
        The regex and the reasons, if any, why it is not the same comparison. A
        reason is a case that the regex cannot say, such as a response with the
        letters of a Hangul syllable written apart.

    Raises:
        UntranslatableRegex: `text` has a code point that XML cannot hold.
    """
    for char in text:
        if _NOT_XML.match(char):
            raise UntranslatableRegex(f"U+{ord(char):04X} cannot be written in XML")
    if exact:
        return _exact(text)
    return _inexact(text, _sets(diacritics))
