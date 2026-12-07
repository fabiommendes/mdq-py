"""
The shared kit of the QTI 2.1 encoders: `NCName` identifiers, the helpers that
build elements and expressions, and what a question type gives to the item
(`_Parts`).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

from ._common import format_num
from ._qti_xhtml import XhtmlWriter, qname


TEMPLATE_URL: Final = "http://www.imsglobal.org/question/qti_v2p1/rptemplates/"
MATCH_CORRECT: Final = TEMPLATE_URL + "match_correct"
MAP_RESPONSE: Final = TEMPLATE_URL + "map_response"


def ncname(value: str, prefix: str) -> str:
    """
    An XML `NCName` made from `value`: each character that an `NCName` cannot
    have becomes `-`, and `prefix` goes first if the result does not start with
    a letter or `_`.
    """
    text = "".join(c if c.isalpha() or c.isdecimal() or c in "._-" else "-" for c in value)
    if not text or not (text[0].isalpha() or text[0] == "_"):
        text = prefix + text
    return text


class Identifiers:
    """Hands out `NCName` identifiers that are unique in an item."""

    def __init__(self, reserved: tuple[str, ...] = ()) -> None:
        self._used = set(reserved)

    def new(self, value: str, prefix: str) -> str:
        """An identifier for `value`, with `-2`, `-3`... added if it is taken."""
        base = ncname(value, prefix)
        candidate, number = base, 2
        while candidate in self._used:
            candidate = f"{base}-{number}"
            number += 1
        self._used.add(candidate)
        return candidate


# ---------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------
def _el(parent: ET.Element | None, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    """A QTI element, appended to `parent` if there is one."""
    if parent is None:
        element = ET.Element(qname(tag), attrs)
    else:
        element = ET.SubElement(parent, qname(tag), attrs)
    if text is not None:
        element.text = text
    return element


def _base(value: str, base_type: str = "float") -> ET.Element:
    return _el(None, "baseValue", value, baseType=base_type)


def _number(value: float) -> ET.Element:
    return _base(format_num(value))


def _identifier(value: str) -> ET.Element:
    return _base(value, "identifier")


def _pair(value: str) -> ET.Element:
    return _base(value, "directedPair")


def _variable(name: str = "RESPONSE") -> ET.Element:
    return _el(None, "variable", identifier=name)


def _call(tag: str, *operands: ET.Element, **attrs: str) -> ET.Element:
    element = _el(None, tag, **attrs)
    element.extend(operands)
    return element


def _set(outcome: str, expression: ET.Element) -> ET.Element:
    return _call("setOutcomeValue", expression, identifier=outcome)


def _if_else(
    condition: ET.Element, then: list[ET.Element], otherwise: list[ET.Element]
) -> ET.Element:
    """A `responseCondition` with a `responseIf` and, if `otherwise`, a `responseElse`."""
    element = _el(None, "responseCondition")
    _el(element, "responseIf").extend([condition, *then])
    if otherwise:
        _el(element, "responseElse").extend(otherwise)
    return element


def _add_feedback(identifier: str) -> ET.Element:
    """The statement that sets the outcome of the feedback `identifier` to its own value."""
    return _set(identifier, _identifier(identifier))


def _map_response() -> ET.Element:
    return _el(None, "mapResponse", identifier="RESPONSE")


# ---------------------------------------------------------------------
# What a type gives to the item
# ---------------------------------------------------------------------
@dataclass
class _Feedback:
    """
    A feedback text, shown when `condition` holds.

    The `identifier` is also the identifier of its own single-cardinality outcome,
    which the `modalFeedback` reads and the response processing sets to the
    `identifier` (TAO shows no feedback of a `multiple` outcome).
    """

    identifier: str
    text: str
    path: tuple[str | int, ...]
    #: `None` for a feedback that is always shown.
    condition: ET.Element | None
    #: Whether the `score` statements already add the feedback: the item only declares it.
    in_score: bool = False


@dataclass
class _Parts:
    """What a question type gives to the item."""

    #: The `responseDeclaration` of each interaction.
    responses: list[ET.Element]
    #: The block that follows the stem, if the interactions are not in the stem.
    interaction: ET.Element | None
    #: The standard template that gives the same score as `score`, if any.
    template: str | None
    #: The statements of the response processing that set `SCORE`.
    score: list[ET.Element]
    feedback: list[_Feedback] = field(default_factory=list)
    #: The identifiers of the outcomes (other than `SCORE`) that `score` sets, all floats.
    outcomes: list[str] = field(default_factory=list)
    #: Writes the stem into the item body, if the interactions are in the stem.
    write_stem: Callable[[ET.Element], None] | None = None
    #: A `rubricBlock` for the scorer, written at the end of the item body.
    rubric: ET.Element | None = None


def _response_declaration(
    cardinality: str, base_type: str, correct: list[str], mapping: ET.Element | None
) -> ET.Element:
    element = _el(None, "responseDeclaration", identifier="RESPONSE",
                  cardinality=cardinality, baseType=base_type)  # fmt: skip
    if correct:
        holder = _el(element, "correctResponse")
        for value in correct:
            _el(holder, "value", value)
    if mapping is not None:
        element.append(mapping)
    return element


def _mapping(entries: list[tuple[str, float]]) -> ET.Element:
    mapping = _el(None, "mapping", defaultValue="0")
    for key, value in entries:
        _el(mapping, "mapEntry", mapKey=key, mappedValue=format_num(value))
    return mapping


def _bool(value: bool) -> str:
    return "true" if value else "false"


def _simple_choice(
    parent: ET.Element,
    tag: str,
    identifier: str,
    text: str,
    item: _Item,
    index: int,
    **attrs: str,
) -> None:
    choice = _el(parent, tag, identifier=identifier, **attrs)
    item.writer.append(choice, text, ("choices", index, "text"), inline=True)


# ---------------------------------------------------------------------

# ---------------------------------------------------------------------
@dataclass
class _Item:
    """What the encoding of one item needs."""

    writer: XhtmlWriter
