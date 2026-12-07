"""
The fill-in question as a QTI 2.1 item: an interaction in the text at each
blank, one response per blank, and a `SCORE` that combines the score of the
blanks by the grading strategy of the question.

A blank is a `[^id]` marker in a paragraph of the stem. The marker is replaced
by a private-use placeholder before the Markdown is rendered, and the
placeholder is replaced by the interaction in the XHTML that comes out.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Final

from .._markdown import locate_blank_markers
from ..models import (
    ChoiceBlank,
    FillInQuestion,
    NumericBlank,
    ShortAnswerBlank,
)
from ._base import Report
from ._moodle import require_automatic
from ._qti_answers import numeric_box, text_box
from ._qti_parts import (
    Identifiers,
    _bool,
    _call,
    _el,
    _Feedback,
    _identifier,
    _if_else,
    _Item,
    _mapping,
    _number,
    _Parts,
    _set,
    _variable,
)
from ._qti_xhtml import local_name

__all__ = ["fill_in_parts"]

#: Where QTI 2.1 holds no interaction: the text is literal there.
_STATIC: Final = frozenset("a pre code kbd samp tt var".split())
_PLACEHOLDERS: Final = (("", ""), ("", ""), ("", ""))


def _score_outcome(identifier: str, expression: ET.Element) -> ET.Element:
    return _set(identifier, expression)


def _blank_statement(
    response_id: str, score_id: str, accepted: ET.Element, correct: float = 1.0
) -> ET.Element:
    """The score of a blank that is right or wrong, 1 or 0."""
    return _if_else(
        _call("and", _call("not", _call("isNull", _variable(response_id))), accepted),
        [_set(score_id, _number(correct))],
        [_set(score_id, _number(0))],
    )


def _plain_text(element: ET.Element) -> str:
    """The text of `element` with no markup."""
    return "".join(element.itertext())


def fill_in_parts(
    question: FillInQuestion, ids: Identifiers, item: _Item, report: Report
) -> _Parts:
    """
    The parts of a fill-in question. `question` has its ids (`with_ids`).

    Raises:
        ConversionError: a blank has no `accept` pattern that QTI can express
            (`no-accept`), or the stem and the blanks disagree
            (`blank-marker-mismatch`).
    """
    grading = question.effective_grading()
    weight = question.weight
    responses: list[ET.Element] = []
    interactions: dict[str, ET.Element] = {}
    statements: list[ET.Element] = []
    feedback: list[_Feedback] = []
    outcomes: list[str] = []
    response_ids: list[str] = []

    for index, blank in enumerate(question.blanks):
        response_id = ids.new("RESPONSE-" + blank.id, "R-")
        score_id = ids.new("SCORE-" + blank.id, "S-")
        response_ids.append(response_id)
        outcomes.append(score_id)
        base_path: tuple[str | int, ...] = ("blanks", index)
        with report.under(*base_path):
            if isinstance(blank, ChoiceBlank):
                declaration, interaction, statement, found = _choice_blank(
                    question, blank, response_id, score_id, ids, item, base_path
                )
            elif isinstance(blank, NumericBlank):
                declaration, interaction, statement, found = _numeric_blank(
                    blank, response_id, score_id, ids, report, base_path
                )
            else:
                assert isinstance(blank, ShortAnswerBlank)
                declaration, interaction, statement, found = _short_blank(
                    question, blank, response_id, score_id, ids, report, base_path
                )
        responses.append(declaration)
        interactions[blank.id] = interaction
        statements.append(statement)
        feedback.extend(found)

    clamped = grading == "partial" and any(
        isinstance(b, ChoiceBlank) and any(c.score is not None and c.score < 0 for c in b.choices)
        for b in question.blanks
    )
    statements.extend(_combine(grading, weight, response_ids, outcomes, clamped))

    def write_stem(body: ET.Element) -> None:
        _write_stem(question, interactions, item, report, body)

    return _Parts(
        responses, None, None, statements, feedback, outcomes=outcomes, write_stem=write_stem
    )


def _choice_blank(
    question: FillInQuestion,
    blank: ChoiceBlank,
    response_id: str,
    score_id: str,
    ids: Identifiers,
    item: _Item,
    base_path: tuple[str | int, ...],
) -> tuple[ET.Element, ET.Element, ET.Element, list[_Feedback]]:
    grading = question.effective_grading()
    identifiers = [ids.new(c.id or "", "c-") for c in blank.choices]
    scores = [
        blank.score(
            c.id, symmetric=grading == "symmetric", diacritics=question.diacritics, unmatched=None
        ).score
        for c in blank.choices
    ]
    # fill-in.md says that `partial` takes a negative blank score as 0, but the model
    # clamps the mean (`FillInQuestion.combine`): the blank keeps its score here and
    # `_combine` clamps the sum.
    mapped = scores
    correct = [i for i, s in zip(identifiers, scores) if s == 1]
    declaration = _el(None, "responseDeclaration", identifier=response_id, cardinality="single",
                      baseType="identifier")  # fmt: skip
    if correct:
        _el(_el(declaration, "correctResponse"), "value", correct[0])
    declaration.append(_mapping(list(zip(identifiers, mapped))))

    interaction = _el(None, "inlineChoiceInteraction", responseIdentifier=response_id,
                      shuffle=_bool(question.effective_shuffle()))  # fmt: skip
    found: list[_Feedback] = []
    for position, (choice, identifier) in enumerate(zip(blank.choices, identifiers)):
        element = _el(interaction, "inlineChoice", identifier=identifier)
        holder = ET.Element("holder")
        item.writer.append(
            holder, choice.text, (*base_path, "choices", position, "text"), inline=True
        )
        # An inline choice holds text only.
        element.text = _plain_text(holder)
        if len(holder):
            item.writer.report.warning(
                "html-dropped",
                "an inline choice holds only text: its markup is dropped and its text is kept",
                ("choices", position, "text"),
            )
        if choice.feedback:
            found.append(
                _Feedback(
                    ids.new("fb-" + identifier, "fb-"),
                    choice.feedback,
                    (*base_path, "choices", position, "feedback"),
                    _call("match", _variable(response_id), _identifier(identifier)),
                )
            )
    statement = _if_else(
        _call("isNull", _variable(response_id)),
        [_set(score_id, _number(0))],
        [_set(score_id, _el(None, "mapResponse", identifier=response_id))],
    )
    return declaration, interaction, statement, found


def _numeric_blank(
    blank: NumericBlank,
    response_id: str,
    score_id: str,
    ids: Identifiers,
    report: Report,
    base_path: tuple[str | int, ...],
) -> tuple[ET.Element, ET.Element, ET.Element, list[_Feedback]]:
    box = numeric_box(blank, response_id, report)
    if blank.unit is not None:
        box.interaction.tail = " " + blank.unit
    found = []
    if blank.incorrect_feedback is not None:
        found.append(
            _Feedback(
                ids.new(f"fb-{response_id}-incorrect", "fb-"),
                blank.incorrect_feedback,
                (*base_path, "incorrectFeedback"),
                box.incorrect(),
            )
        )
    statement = _blank_statement(response_id, score_id, box.accepted())
    return box.declaration, box.interaction, statement, found


def _short_blank(
    question: FillInQuestion,
    blank: ShortAnswerBlank,
    response_id: str,
    score_id: str,
    ids: Identifiers,
    report: Report,
    base_path: tuple[str | int, ...],
) -> tuple[ET.Element, ET.Element, ET.Element, list[_Feedback]]:
    unmatched = blank.effective_unmatched(question.unmatched)
    require_automatic(blank.automation(question.unmatched), report)
    box = text_box(
        accept=blank.accept,
        reject=blank.reject,
        incorrect_feedback=blank.incorrect_feedback,
        diacritics=question.diacritics,
        unmatched=unmatched,
        response_id=response_id,
        ids=ids,
        report=report,
        path=base_path,
    )
    statement = _blank_statement(response_id, score_id, box.accepted())
    return box.declaration, box.interaction, statement, box.feedback


def _combine(
    grading: str,
    weight: float,
    response_ids: list[str],
    score_ids: list[str],
    clamped: bool = False,
) -> list[ET.Element]:
    """
    The statements that set `SCORE` from the score of each blank, by the strategy.
    `clamped` is for `partial` with a negative blank score: the model takes the
    mean of the scores as they stand and clamps that mean at 0.
    """
    count = len(score_ids)

    def scaled() -> ET.Element:
        expression = _call("sum", *[_variable(s) for s in score_ids])
        if weight != 1:
            expression = _call("product", expression, _number(weight))
        if count != 1:
            expression = _call("divide", expression, _number(count))
        return expression

    match grading:
        case "all-or-nothing":
            every = [_call("equal", _variable(s), _number(1), toleranceMode="exact") for s in score_ids]
            condition = every[0] if count == 1 else _call("and", *every)
            return [_if_else(condition, [_set("SCORE", _number(weight))], [_set("SCORE", _number(0))])]
        case "no-mistakes":
            # An empty blank is no mistake: only a filled blank below 1 is.
            mistakes = [
                _call("and", _call("not", _call("isNull", _variable(r))),
                      _call("lt", _variable(s), _number(1)))  # fmt: skip
                for r, s in zip(response_ids, score_ids)
            ]
            condition = mistakes[0] if count == 1 else _call("or", *mistakes)
            return [_if_else(condition, [_set("SCORE", _number(0))], [_set("SCORE", scaled())])]
        case "partial" if clamped:
            negative = _call("lt", _call("sum", *[_variable(s) for s in score_ids]), _number(0))
            return [_if_else(negative, [_set("SCORE", _number(0))], [_set("SCORE", scaled())])]
        case _:  # partial and symmetric: the choice scores are already the strategy's
            return [_set("SCORE", scaled())]


# ---------------------------------------------------------------------
# The stem
# ---------------------------------------------------------------------
def _write_stem(
    question: FillInQuestion,
    interactions: dict[str, ET.Element],
    item: _Item,
    report: Report,
    body: ET.Element,
) -> None:
    """Write the stem into `body`, with the interaction of each blank in its place."""
    stem = question.stem
    lead, trail = next(
        (a, b) for a, b in _PLACEHOLDERS if a not in stem and b not in stem
    )
    referenced: dict[str, ET.Element] = {}
    order: list[str] = []
    for marker in reversed(locate_blank_markers(stem)):
        if marker.span is None or marker.misplaced or marker.id not in interactions:
            report.error(
                "blank-marker-mismatch",
                f"cannot convert to QTI 2.1: the marker [^{marker.id}] of the stem is not "
                "in a plain paragraph or has no blank",
                ("stem",),
            )
        start, end = marker.span
        stem = stem[:start] + f"{lead}{marker.id}{trail}" + stem[end:]
        order.append(marker.id)
    missing = [blank.id for blank in question.blanks if blank.id not in order]
    if missing:
        report.error(
            "blank-marker-mismatch",
            f"cannot convert to QTI 2.1: blank(s) not referenced by the stem: {missing!r}",
            ("blanks",),
        )

    holder = ET.Element("holder")
    item.writer.append(holder, stem, ("stem",))
    pattern = re.compile(f"{lead}(.*?){trail}", re.S)
    for blank_id in order:
        referenced[blank_id] = interactions[blank_id]
    found = _splice(holder, pattern, referenced, report, blocked=False)
    if sorted(found) != sorted(order):
        report.error(
            "blank-marker-mismatch",
            "cannot convert to QTI 2.1: a blank is where a QTI text holds no interaction "
            "(code, a link or a preformatted block)",
            ("stem",),
        )
    body.extend(list(holder))


def _splice(
    element: ET.Element,
    pattern: re.Pattern[str],
    interactions: dict[str, ET.Element],
    report: Report,
    *,
    blocked: bool,
) -> list[str]:
    """
    Replace each placeholder in the text of `element` and of its descendants by
    the interaction. Return the ids it replaced. Inside an element of `_STATIC`
    the placeholder stays, so the caller reports it.
    """
    here = blocked or local_name(element) in _STATIC
    children = list(element)
    found: list[str] = []
    for child in children:
        found.extend(_splice(child, pattern, interactions, report, blocked=here))
    if here:
        return found
    sequence: list[ET.Element | str] = [element.text or ""]
    for child in children:
        child.tail, tail = None, child.tail or ""
        sequence += [child, tail]
    for child in children:
        element.remove(child)
    element.text = None
    last: ET.Element | None = None

    def put_text(text: str) -> None:
        nonlocal last
        if not text:
            return
        if last is None:
            element.text = (element.text or "") + text
        else:
            last.tail = (last.tail or "") + text

    for node in sequence:
        if isinstance(node, ET.Element):
            element.append(node)
            last = node
            continue
        position = 0
        for match in pattern.finditer(node):
            put_text(node[position : match.start()])
            blank_id = match.group(1)
            interaction = interactions[blank_id]
            element.append(interaction)
            last = interaction
            found.append(blank_id)
            position = match.end()
        put_text(node[position:])
    return found
