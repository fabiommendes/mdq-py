"""
The QTI 2.1 converter: a question to the XML of an `assessmentItem`.

Export only. The text is Markdown in MDQ and XHTML in QTI (`_qti_xhtml`). The
grading is exact: where the answer key has a standard response processing
template that gives the score, the item uses it (`template=`). Otherwise the
item carries a `responseProcessing` made of standard QTI 2.1 expressions.

What a package builder (`export_package`) needs from this module:

* `encode_item`: the `assessmentItem` element of a question, with the
  identifier and the image rewriter that the package gives.
* `render_item`: the XML text of an element.
* `item_identifier`: the identifier a question gets by default.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar, Final

from ..models import (
    MultipleChoiceQuestion,
    MultipleSelectionQuestion,
    Question,
    TrueFalseQuestion,
)
from ..types import QuestionType
from ._base import ConversionBase, Report
from ._common import format_num
from ._moodle import exported_general_feedback, report_dropped_fields
from ._qti_xhtml import QTI_NS, XML_LANG, XhtmlWriter, local_name, qname

__all__ = ["Qti21", "encode_item", "item_identifier", "render_item"]

XSI_SCHEMA_LOCATION: Final = "{http://www.w3.org/2001/XMLSchema-instance}schemaLocation"
SCHEMA_LOCATION: Final = (
    f"{QTI_NS} http://www.imsglobal.org/xsd/qti/qtiv2p1/imsqti_v2p1.xsd"
)
TEMPLATE_URL: Final = "http://www.imsglobal.org/question/qti_v2p1/rptemplates/"
MATCH_CORRECT: Final = TEMPLATE_URL + "match_correct"
MAP_RESPONSE: Final = TEMPLATE_URL + "map_response"

#: The characters XML 1.0 forbids (its `Char` production).
_NOT_XML_CHAR_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")

#: The labels of the two columns of a true or false item, by language.
_TRUE_FALSE_LABELS: dict[str, tuple[str, str]] = {
    "pt": ("Verdadeiro", "Falso"),
    "es": ("Verdadero", "Falso"),
}
_DEFAULT_LABELS = ("True", "False")

#: The elements whose children are indented in the rendered XML. The others
#: hold text, so white space inside them would change the content.
_STRUCTURAL = frozenset(
    """
    assessmentItem responseDeclaration correctResponse mapping outcomeDeclaration
    defaultValue itemBody choiceInteraction matchInteraction simpleMatchSet
    responseProcessing responseCondition responseIf responseElseIf responseElse setOutcomeValue
    and or not isNull match member sum multiple modalFeedback
    """.split()
)


class Qti21(ConversionBase[ET.Element]):
    """QTI 2.1: an `assessmentItem` element. Export only."""

    name: ClassVar[str] = "QTI 2.1"
    imports: ClassVar[bool] = False
    exports: ClassVar[bool] = True
    supports: ClassVar[frozenset[QuestionType]] = frozenset(
        {"multiple-choice", "multiple-selection", "true-false"}
    )

    def from_mdq(self, question: Question, report: Report, /) -> ET.Element:
        return encode_item(question, report)

    def render(self, external: ET.Element, /) -> str:
        return render_item(external)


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


def item_identifier(question: Question) -> str:
    """The `identifier` of the item of `question`: its `id`, or its `uuid`, made an `NCName`."""
    return ncname(question.id or question.uuid or "item", "q-")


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


def _map_response() -> ET.Element:
    return _el(None, "mapResponse", identifier="RESPONSE")


# ---------------------------------------------------------------------
# What a type gives to the item
# ---------------------------------------------------------------------
@dataclass
class _Feedback:
    """A feedback text, shown when `condition` holds."""

    identifier: str
    text: str
    path: tuple[str | int, ...]
    #: `None` for a feedback that is always shown.
    condition: ET.Element | None


@dataclass
class _Parts:
    """What a question type gives to the item."""

    response: ET.Element
    interaction: ET.Element
    #: The standard template that gives the same score as `score`, if any.
    template: str | None
    #: The statements of the response processing that set `SCORE`.
    score: list[ET.Element]
    feedback: list[_Feedback] = field(default_factory=list)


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


def _multiple_choice(question: MultipleChoiceQuestion, ids: Identifiers, item: _Item) -> _Parts:
    unspecified = question.unspecified_score()
    weight = question.weight
    identifiers = [ids.new(c.id or "", "c-") for c in question.choices]
    scores = [c.score if c.score is not None else unspecified for c in question.choices]
    correct = [i for i, s in zip(identifiers, scores) if s == 1]
    mapping = _mapping([(i, s * weight) for i, s in zip(identifiers, scores)])
    response = _response_declaration("single", "identifier", correct[:1], mapping)

    interaction = _el(None, "choiceInteraction", responseIdentifier="RESPONSE",
                      shuffle=_bool(question.effective_shuffle()), maxChoices="1")  # fmt: skip
    feedback = []
    for index, (choice, identifier) in enumerate(zip(question.choices, identifiers)):
        _simple_choice(interaction, "simpleChoice", identifier, choice.text, item, index)
        if choice.feedback:
            feedback.append(
                _Feedback(
                    ids.new("fb-" + identifier, "fb-"),
                    choice.feedback,
                    ("choices", index, "feedback"),
                    _call("match", _variable(), _identifier(identifier)),
                )
            )
    score = [
        _if_else(
            _call("isNull", _variable()),
            [_set("SCORE", _number(0))],
            [_set("SCORE", _map_response())],
        )
    ]
    return _Parts(response, interaction, MAP_RESPONSE, score, feedback)


def _multiple_selection(
    question: MultipleSelectionQuestion, ids: Identifiers, item: _Item
) -> _Parts:
    weight = question.weight
    n = len(question.choices)
    grading = question.effective_grading()
    identifiers = [ids.new(c.id or "", "c-") for c in question.choices]
    correct = [i for i, c in zip(identifiers, question.choices) if c.correct]
    wrong = n - len(correct)

    mapping: ET.Element | None = None
    template: str | None = None
    score: list[ET.Element]
    if grading == "all-or-nothing":
        if correct:
            condition = _call("match", _variable(), _el(None, "correct", identifier="RESPONSE"))
            template = MATCH_CORRECT if weight == 1 else None
        else:
            condition = _call("isNull", _variable())
        score = [_if_else(condition, [_set("SCORE", _number(weight))], [_set("SCORE", _number(0))])]
    else:
        # Judged correctly = wrong + sum of (+1 ticked correct, -1 ticked wrong).
        unit = (1 if grading == "partial" else 2) * weight / n
        base = wrong * weight / n if grading == "partial" else (2 * wrong - n) * weight / n
        mapping = _mapping(
            [(i, unit if c.correct else -unit) for i, c in zip(identifiers, question.choices)]
        )
        score = [
            _if_else(
                _call("isNull", _variable()),
                [_set("SCORE", _number(base))],
                [_set("SCORE", _call("sum", _number(base), _map_response()))],
            )
        ]
    response = _response_declaration("multiple", "identifier", correct, mapping)

    interaction = _el(None, "choiceInteraction", responseIdentifier="RESPONSE",
                      shuffle=_bool(question.effective_shuffle()), maxChoices="0")  # fmt: skip
    feedback = []
    for index, (choice, identifier) in enumerate(zip(question.choices, identifiers)):
        _simple_choice(interaction, "simpleChoice", identifier, choice.text, item, index)
        if choice.feedback:
            ticked = _call("member", _identifier(identifier), _variable())
            # An empty response is "nothing ticked": see `_Parts.feedback` users.
            condition = (
                _call("or", _call("isNull", _variable()), _call("not", ticked))
                if choice.correct
                else ticked
            )
            feedback.append(
                _Feedback(
                    ids.new("fb-" + identifier, "fb-"),
                    choice.feedback,
                    ("choices", index, "feedback"),
                    condition,
                )
            )
    return _Parts(response, interaction, template, score, feedback)


def _true_false(question: TrueFalseQuestion, ids: Identifiers, item: _Item) -> _Parts:
    weight = question.weight
    n = len(question.choices)
    grading = question.effective_grading()
    labels = _TRUE_FALSE_LABELS.get((question.locale or "").split("-")[0].lower(), _DEFAULT_LABELS)
    true_id, false_id = ids.new("true", "t-"), ids.new("false", "t-")
    identifiers = [ids.new(c.id or "", "s-") for c in question.choices]
    right = [f"{i} {true_id if c.correct else false_id}" for i, c in zip(identifiers, question.choices)]
    wrong = [f"{i} {false_id if c.correct else true_id}" for i, c in zip(identifiers, question.choices)]

    unit = weight / n
    mapping: ET.Element | None
    template: str | None
    score: list[ET.Element]
    guarded = [_if_else(_call("isNull", _variable()), [_set("SCORE", _number(0))],
                        [_set("SCORE", _map_response())])]  # fmt: skip
    match grading:
        case "partial":
            mapping = _mapping([(p, unit) for p in right])
            template, score = MAP_RESPONSE, guarded
        case "symmetric":
            mapping = _mapping([(p, unit) for p in right] + [(p, -unit) for p in wrong])
            template, score = MAP_RESPONSE, guarded
        case "all-or-nothing":
            mapping = None
            template = MATCH_CORRECT if weight == 1 else None
            score = [
                _if_else(
                    _call("match", _variable(), _el(None, "correct", identifier="RESPONSE")),
                    [_set("SCORE", _number(weight))],
                    [_set("SCORE", _number(0))],
                )
            ]
        case _:  # no-mistakes
            mapping = _mapping([(p, unit) for p in right])
            template = None
            any_wrong = _call("or", *[_call("member", _pair(p), _variable()) for p in wrong])
            condition = _el(None, "responseCondition")
            _el(condition, "responseIf").extend(
                [_call("isNull", _variable()), _set("SCORE", _number(0))]
            )
            _el(condition, "responseElseIf").extend([any_wrong, _set("SCORE", _number(0))])
            _el(condition, "responseElse").append(_set("SCORE", _map_response()))
            score = [condition]
    response = _response_declaration("multiple", "directedPair", right, mapping)

    interaction = _el(None, "matchInteraction", responseIdentifier="RESPONSE",
                      shuffle=_bool(question.effective_shuffle()), maxAssociations=str(n))  # fmt: skip
    sources = _el(interaction, "simpleMatchSet")
    targets = _el(interaction, "simpleMatchSet")
    feedback = []
    for index, (statement, identifier) in enumerate(zip(question.choices, identifiers)):
        _simple_choice(sources, "simpleAssociableChoice", identifier, statement.text, item, index,
                       matchMax="1")  # fmt: skip
        if statement.feedback:
            feedback.append(
                _Feedback(
                    ids.new("fb-" + identifier, "fb-"),
                    statement.feedback,
                    ("choices", index, "feedback"),
                    _call(
                        "or",
                        _call("isNull", _variable()),
                        _call("not", _call("member", _pair(right[index]), _variable())),
                    ),
                )
            )
    for identifier, label in zip((true_id, false_id), labels):
        _el(targets, "simpleAssociableChoice", label, identifier=identifier, fixed="true",
            matchMax=str(n))  # fmt: skip
    return _Parts(response, interaction, template, score, feedback)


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
# The item
# ---------------------------------------------------------------------
@dataclass
class _Item:
    """What the encoding of one item needs."""

    writer: XhtmlWriter


def encode_item(
    question: Question,
    report: Report,
    *,
    identifier: str | None = None,
    rewrite_src: Callable[[str], str] | None = None,
) -> ET.Element:
    """
    The `assessmentItem` element of `question`.

    Args:
        question: The question to export.
        report: Where to report what QTI cannot hold.
        identifier: The `identifier` of the item. `item_identifier(question)` by default.
        rewrite_src: See `XhtmlWriter`.

    Raises:
        ConversionError: the type is not supported (`unsupported-type`).
    """
    question = question.with_ids()
    writer = XhtmlWriter(report, rewrite_src)
    item = _Item(writer)
    ids = Identifiers(("RESPONSE", "SCORE", "MAXSCORE", "FEEDBACK"))
    parts: _Parts
    if isinstance(question, MultipleChoiceQuestion):
        parts = _multiple_choice(question, ids, item)
    elif isinstance(question, MultipleSelectionQuestion):
        parts = _multiple_selection(question, ids, item)
    elif isinstance(question, TrueFalseQuestion):
        parts = _true_false(question, ids, item)
    else:
        report.error("unsupported-type", f"'qti-2.1' does not support {question.type!r} questions")

    _report_dropped(question, report)
    identifier = identifier or item_identifier(question)
    root = _el(None, "assessmentItem", identifier=identifier,
               title=question.title or question.id or identifier,
               adaptive="false", timeDependent="false")  # fmt: skip
    root.set(XSI_SCHEMA_LOCATION, SCHEMA_LOCATION)
    if question.locale:
        root.set(XML_LANG, question.locale)

    general = exported_general_feedback(question, report)
    feedback = list(parts.feedback)
    if general is not None:
        feedback.append(
            _Feedback(ids.new("general-feedback", "fb-"), general, ("meta", "generalFeedback"), None)
        )

    root.append(parts.response)
    _outcome(root, "SCORE", "float", default="0", normalMaximum=format_num(question.weight))
    _outcome(root, "MAXSCORE", "float", default=format_num(question.weight))
    _outcome(root, "FEEDBACK", "identifier", cardinality="multiple")

    body = _el(root, "itemBody")
    writer.append(body, question.stem, ("stem",))
    body.append(parts.interaction)
    if question.epilogue:
        writer.append(body, question.epilogue, ("epilogue",))

    processing = _el(root, "responseProcessing")
    if parts.template is not None and not feedback:
        processing.set("template", parts.template)
    else:
        processing.extend(parts.score)
        for entry in feedback:
            add = _set("FEEDBACK", _call("multiple", _variable("FEEDBACK"), _identifier(entry.identifier)))
            if entry.condition is None:
                processing.append(add)
            else:
                processing.append(_if_else(entry.condition, [add], []))
    for entry in feedback:
        modal = _el(root, "modalFeedback", outcomeIdentifier="FEEDBACK",
                    identifier=entry.identifier, showHide="show")  # fmt: skip
        writer.append(modal, entry.text, entry.path)
    if match := _NOT_XML_CHAR_RE.search(ET.tostring(root, encoding="unicode")):
        report.error(
            "invalid-xml-character",
            f"cannot convert to QTI 2.1: the text has U+{ord(match.group()):04X}, "
            "which XML 1.0 cannot hold, not even as a character reference",
        )
    return root


def _outcome(
    root: ET.Element,
    identifier: str,
    base_type: str,
    *,
    cardinality: str = "single",
    default: str | None = None,
    **attrs: str,
) -> None:
    element = _el(root, "outcomeDeclaration", identifier=identifier,
                  cardinality=cardinality, baseType=base_type, **attrs)  # fmt: skip
    if default is not None:
        _el(_el(element, "defaultValue"), "value", default)


#: The fields QTI has no place for in a single item.
_DROPPED_FIELDS = frozenset({"comment", "author", "uuid", "attachments"})


def _report_dropped(question: Question, report: Report) -> None:
    report_dropped_fields(question, report, _DROPPED_FIELDS)
    if question.tags:
        report.info(
            "metadata-dropped",
            f"{report.format} has no place for `tags` in a single item: they are dropped",
            ("tags",),
        )


# ---------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------
def _indent(element: ET.Element, level: int = 0) -> None:
    """Indent the children of the structural elements, and only those."""
    if local_name(element) not in _STRUCTURAL or not len(element):
        return
    inner = "\n" + "  " * (level + 1)
    element.text = inner
    for child in element:
        child.tail = inner
        _indent(child, level + 1)
    element[-1].tail = "\n" + "  " * level


def render_item(element: ET.Element) -> str:
    """
    The XML text of `element`, with its XML declaration.

    `ElementTree` cannot write a default namespace next to attributes with no
    namespace, so the tags lose theirs and the root declares it.
    """
    for node in element.iter():
        node.tag = local_name(node)
    element.set("xmlns", QTI_NS)
    _indent(element)
    text = ET.tostring(element, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + text + "\n"
