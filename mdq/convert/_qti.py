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
from collections.abc import Callable, Sequence
from typing import ClassVar, Final

from ..models import (
    CodeQuestion,
    EssayQuestion,
    FillInQuestion,
    MultipleChoiceQuestion,
    MultipleSelectionQuestion,
    NumericQuestion,
    OrderingQuestion,
    Question,
    ShortAnswerQuestion,
    TrueFalseQuestion,
    UploadQuestion,
)
from ..types import QuestionType
from ._base import ConversionBase, Report
from ._common import format_num
from ._moodle import exported_general_feedback, report_dropped_fields, require_automatic
from ._qti_parts import (
    MAP_RESPONSE,
    MATCH_CORRECT,
    Identifiers,
    _bool,
    _call,
    _el,
    _Feedback,
    _identifier,
    _if_else,
    _Item,
    _add_feedback,
    _map_response,
    _mapping,
    _number,
    _pair,
    _Parts,
    _response_declaration,
    _set,
    _simple_choice,
    _variable,
    ncname,
)
from ._qti_answers import numeric_box, text_box
from ._qti_fill_in import fill_in_parts
from ._qti_manual import code_parts, essay_parts, upload_parts
from ._qti_ordering import ordering_parts
from ._qti_xhtml import QTI_NS, XML_LANG, XhtmlWriter, local_name

__all__ = ["Qti21", "encode_item", "item_identifier", "render_item"]

XSI_SCHEMA_LOCATION: Final = "{http://www.w3.org/2001/XMLSchema-instance}schemaLocation"
SCHEMA_LOCATION: Final = (
    f"{QTI_NS} http://www.imsglobal.org/xsd/qti/qtiv2p1/imsqti_v2p1.xsd"
)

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
    and or not isNull match member sum multiple modalFeedback equal gt gte lt lte
    stringMatch patternMatch divide product orderInteraction ordered index containerSize
    rubricBlock
    """.split()
)


class Qti21(ConversionBase[ET.Element]):
    """QTI 2.1: an `assessmentItem` element. Export only."""

    name: ClassVar[str] = "QTI 2.1"
    imports: ClassVar[bool] = False
    exports: ClassVar[bool] = True
    supports: ClassVar[frozenset[QuestionType]] = frozenset(
        {
            "multiple-choice", "multiple-selection", "true-false", "numeric", "short-answer",
            "fill-in", "ordering", "essay", "upload", "code",
        }
    )  # fmt: skip

    def from_mdq(self, question: Question, report: Report, /) -> ET.Element:
        return encode_item(question, report)

    def render(self, external: ET.Element, /) -> str:
        return render_item(external)



def item_identifier(question: Question) -> str:
    """The `identifier` of the item of `question`: its `id`, or its `uuid`, made an `NCName`."""
    return ncname(question.id or question.uuid or "item", "q-")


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
    return _Parts([response], interaction, MAP_RESPONSE, score, feedback)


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
    return _Parts([response], interaction, template, score, feedback)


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
    return _Parts([response], interaction, template, score, feedback)


def _numeric(question: NumericQuestion, ids: Identifiers, item: _Item, report: Report) -> _Parts:
    weight = question.weight
    box = numeric_box(question, "RESPONSE", report)
    interaction = _el(None, "p")
    interaction.append(box.interaction)
    if question.unit is not None:
        box.interaction.tail = " " + question.unit
    score = [
        _if_else(
            _call("and", _call("not", _call("isNull", _variable())), box.accepted()),
            [_set("SCORE", _number(weight))],
            [_set("SCORE", _number(0))],
        )
    ]
    feedback = []
    if question.incorrect_feedback is not None:
        feedback.append(
            _Feedback(
                ids.new("fb-incorrect", "fb-"),
                question.incorrect_feedback,
                ("incorrectFeedback",),
                box.incorrect(),
            )
        )
    template = MATCH_CORRECT if box.template_exact and weight == 1 else None
    return _Parts([box.declaration], interaction, template, score, feedback)


def _short_answer(
    question: ShortAnswerQuestion, ids: Identifiers, item: _Item, report: Report
) -> _Parts:
    require_automatic(question.automation, report)
    box = text_box(
        accept=question.accept,
        reject=question.reject,
        incorrect_feedback=question.incorrect_feedback,
        diacritics=question.diacritics,
        unmatched=question.effective_unmatched,
        response_id="RESPONSE",
        ids=ids,
        report=report,
    )
    score = [
        _if_else(
            _call("and", _call("not", _call("isNull", _variable())), box.accepted()),
            [_set("SCORE", _number(question.weight))],
            [_set("SCORE", _number(0))],
        )
    ]
    interaction = _el(None, "p")
    interaction.append(box.interaction)
    return _Parts([box.declaration], interaction, None, score, box.feedback)


def encode_item(
    question: Question,
    report: Report,
    *,
    identifier: str | None = None,
    rewrite_src: Callable[[str, tuple[str | int, ...]], str] | None = None,
    in_package: bool = False,
    attachment_links: Sequence[tuple[str, str]] = (),
) -> ET.Element:
    """
    The `assessmentItem` element of `question`.

    Args:
        question: The question to export.
        report: Where to report what QTI cannot hold.
        identifier: The `identifier` of the item. `item_identifier(question)` by default.
        rewrite_src: See `XhtmlWriter`.
        in_package: The item goes in a package: the manifest holds the `tags`
            and the `author`, and `attachment_links` holds the attachments.
        attachment_links: The `href` and the text of a link to each attachment,
            for the list at the end of the `itemBody`.

    Raises:
        ConversionError: the type is not supported (`unsupported-type`).
    """
    question = question.with_ids()
    writer = XhtmlWriter(report, rewrite_src)
    item = _Item(writer)
    ids = Identifiers(("RESPONSE", "SCORE", "MAXSCORE"))
    parts: _Parts
    if isinstance(question, MultipleChoiceQuestion):
        parts = _multiple_choice(question, ids, item)
    elif isinstance(question, MultipleSelectionQuestion):
        parts = _multiple_selection(question, ids, item)
    elif isinstance(question, TrueFalseQuestion):
        parts = _true_false(question, ids, item)
    elif isinstance(question, NumericQuestion):
        parts = _numeric(question, ids, item, report)
    elif isinstance(question, ShortAnswerQuestion):
        parts = _short_answer(question, ids, item, report)
    elif isinstance(question, FillInQuestion):
        parts = fill_in_parts(question, ids, item, report)
    elif isinstance(question, OrderingQuestion):
        parts = ordering_parts(question, ids, item, report)
    elif isinstance(question, EssayQuestion):
        parts = essay_parts(question, item, report)
    elif isinstance(question, UploadQuestion):
        parts = upload_parts(question, item, report)
    elif isinstance(question, CodeQuestion):
        parts = code_parts(question, item, report)
    else:
        report.error("unsupported-type", f"'qti-2.1' does not support {question.type!r} questions")

    _report_dropped(question, report, in_package)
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

    root.extend(parts.responses)
    _outcome(root, "SCORE", "float", default="0", normalMaximum=format_num(question.weight))
    for identifier in parts.outcomes:
        _outcome(root, identifier, "float", default="0")
    _outcome(root, "MAXSCORE", "float", default=format_num(question.weight))
    for entry in feedback:
        _outcome(root, entry.identifier, "identifier")

    body = _el(root, "itemBody")
    if parts.write_stem is not None:
        parts.write_stem(body)
    else:
        writer.append(body, question.stem, ("stem",))
    if parts.interaction is not None:
        body.append(parts.interaction)
    if question.epilogue:
        writer.append(body, question.epilogue, ("epilogue",))

    if parts.rubric is not None:
        body.append(parts.rubric)
    if attachment_links:
        links = _el(body, "ul", **{"class": "attachments"})
        for href, text in attachment_links:
            _el(_el(links, "li"), "a", text, href=href)

    statements = list(parts.score)
    for entry in feedback:
        if entry.in_score:
            continue
        add = _add_feedback(entry.identifier)
        statements.append(add if entry.condition is None else _if_else(entry.condition, [add], []))
    if parts.template is not None and not feedback:
        _el(root, "responseProcessing", template=parts.template)
    elif statements:  # a manual item has none: its score is not computed
        _el(root, "responseProcessing").extend(statements)
    for entry in feedback:
        modal = _el(root, "modalFeedback", outcomeIdentifier=entry.identifier,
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
_DROPPED_FIELDS = frozenset({"comment", "author", "uuid", "attachments", "pre_accept", "pre_reject"})


def _report_dropped(question: Question, report: Report, in_package: bool) -> None:
    fields = _DROPPED_FIELDS - {"author", "attachments"} if in_package else _DROPPED_FIELDS
    report_dropped_fields(question, report, fields)
    if question.tags and not in_package:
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
