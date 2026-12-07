"""
An ordering question as a QTI 2.1 `orderInteraction`.

The lines of the question and its `extra` lines are the choices of the
interaction, and the response is the ordered list of the choices the student
placed. MDQ compares a response with the declared answers by content: two lines
with the same text are one line, and the normalizations and `indentation` decide
what else makes two lines the same (ordering.md, "Grading"). The identifiers of
the choices are not content, so each declared answer becomes a condition of the
response processing that accepts every identifier of the line at each position.

The score is exact: 1 (the weight) for the answer key and each `accept`, 0 for
each `reject` and for the rest. The student of QTI cannot change the
indentation of a line, which is what `indentation: lenient` and `strict` give
the student, so those two are compared as MDQ does under `dedent`
(`indentation-lost`).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass

from ..models import OrderingQuestion
from ._base import Report
from ._moodle import require_automatic
from ._qti_parts import (
    Identifiers,
    _add_feedback,
    _base,
    _call,
    _el,
    _Feedback,
    _identifier,
    MATCH_CORRECT,
    _Item,
    _number,
    _Parts,
    _response_declaration,
    _set,
    _variable,
)

__all__ = ["ordering_parts"]

#: A line as compared: its level (0 when the level takes no part) and its text.
type _Key = tuple[int, str]

#: A no-break space: the only content of a choice that is a blank line.
_NBSP = " "
_UNIT = 4


@dataclass
class _Answer:
    """A declared answer: what it scores, its feedback and the lines it needs."""

    sequence: list[_Key]
    credit: bool
    feedback: _Feedback | None


def _line_key(question: OrderingQuestion, line: tuple[int, str]) -> _Key:
    """
    The comparison form of `line`. The level counts only under `fixed` without
    `dedent`: under the other two values of `indentation` QTI has no level to
    compare, so the text decides.
    """
    level = line[0] if question.indentation == "fixed" and question.grades_indentation() else 0
    return (level, line[1])


def _condition(sequence: list[_Key], classes: dict[_Key, list[str]]) -> ET.Element:
    """The condition that holds when the response is `sequence`, each line in any of its identifiers."""
    if not sequence:
        return _call("isNull", _variable())
    if all(len(classes[key]) == 1 for key in sequence):
        order = _call("ordered", *[_identifier(classes[key][0]) for key in sequence])
        return _call("match", _variable(), order)
    positions = [
        _call(
            "or",
            *[
                _call("match", _call("index", _variable(), n=str(n)), _identifier(identifier))
                for identifier in classes[key]
            ],
        )
        for n, key in enumerate(sequence, 1)
    ]
    size = _call("equal", _call("containerSize", _variable()), _base(str(len(sequence)), "integer"),
                 toleranceMode="exact")  # fmt: skip
    return _call("and", size, *positions)


def _write_choice(
    choice: ET.Element, question: OrderingQuestion, line: tuple[int, str], item: _Item,
    path: tuple[str | int, ...],
) -> None:  # fmt: skip
    """The content of the choice of `line`: code as `pre`, a text line as inline Markdown."""
    level = line[0] if question.indentation == "fixed" else 0
    text = line[1]
    if question.content == "code":
        pre = _el(choice, "pre")
        code = _el(pre, "code", " " * _UNIT * level + text if text else _NBSP)
        if question.highlight:
            code.set("class", f"language-{question.highlight}")
        return
    if not text:
        choice.text = _NBSP
        return
    choice.text = _NBSP * _UNIT * level
    item.writer.append(choice, text, path, inline=True)


def ordering_parts(
    question: OrderingQuestion, ids: Identifiers, item: _Item, report: Report
) -> _Parts:
    """What the item of an ordering question needs: the interaction, its answer key and the score."""
    require_automatic(question.automation, report, ("unmatched",))
    if question.indentation != "fixed":
        report.warning(
            "indentation-lost",
            f"`indentation: {question.indentation}` lets the student set the level of each line, "
            f"which {report.format} cannot do: the lines are shown at level 0 and a response is "
            "compared by the text of its lines, as under `dedent`",
            ("indentation",),
        )
    skip_blanks = "skip-blanks" in question.effective_normalizations()

    def kept(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
        return [line for line in lines if not (skip_blanks and line[1] == "")]

    # The pool: the lines, then the extra ones. With `skip-blanks` a blank line
    # is not offered: no declared answer holds one.
    pool: list[tuple[tuple[int, str], tuple[str | int, ...]]] = [
        (line, (field, index))
        for field, lines in (("lines", question.lines), ("extra", question.extra))
        for index, line in enumerate(lines)
        if not (skip_blanks and line[1] == "")
    ]
    identifiers = [ids.new(f"line-{n}", "line-") for n in range(1, len(pool) + 1)]
    classes: dict[_Key, list[str]] = {}
    for (line, _), identifier in zip(pool, identifiers):
        classes.setdefault(_line_key(question, line), []).append(identifier)

    # The declared answers, in the order the model compares them.
    answers: list[_Answer] = []
    feedback: list[_Feedback] = []
    incorrect: _Feedback | None = None
    if question.incorrect_feedback:
        incorrect = _Feedback(
            ids.new("fb-incorrect", "fb-"), question.incorrect_feedback, ("incorrectFeedback",),
            None, in_score=True,
        )  # fmt: skip
        feedback.append(incorrect)

    def declare(
        lines: list[tuple[int, str]], credit: bool, text: str | None, name: str, path: tuple[str | int, ...]
    ) -> None:  # fmt: skip
        sequence = [_line_key(question, line) for line in kept(lines)]
        needed = Counter(sequence)
        if any(needed[key] > len(classes.get(key, [])) for key in needed):
            return  # a line the student is never offered: no response matches it
        entry: _Feedback | None = None
        if text:
            entry = _Feedback(ids.new(name, "fb-"), text, path + ("feedback",), None, in_score=True)
            feedback.append(entry)
        elif not credit:
            entry = incorrect
        answers.append(_Answer(sequence, credit, entry))

    declare(question.lines, True, None, "fb-key", ("lines",))
    for index, alternative in enumerate(question.accept):
        declare(alternative.lines, True, alternative.feedback, f"fb-accept-{index + 1}", ("accept", index))
    for index, alternative in enumerate(question.reject):
        declare(alternative.lines, False, alternative.feedback, f"fb-reject-{index + 1}", ("reject", index))

    # The answer key as the correct response: each position takes the next identifier of its class.
    taken: Counter[_Key] = Counter()
    correct = []
    for key in answers[0].sequence:
        correct.append(classes[key][taken[key]])
        taken[key] += 1
    response = _response_declaration("ordered", "identifier", correct, None)

    # The response can hold fewer lines than the pool when a distractor is left out
    # or an accepted answer skips a line: QTI then needs the range of its size.
    interaction = _el(None, "orderInteraction", responseIdentifier="RESPONSE", shuffle="true")
    if len(pool) != len(answers[0].sequence) or any(len(a.sequence) != len(pool) for a in answers):
        interaction.set("minChoices", "1")
        interaction.set("maxChoices", str(len(pool)))
    for (line, path), identifier in zip(pool, identifiers):
        choice = _el(interaction, "simpleChoice", identifier=identifier)
        _write_choice(choice, question, line, item, path)

    # The first declared answer that the response matches decides.
    weight = question.weight
    chain = _el(None, "responseCondition")
    for position, answer in enumerate(answers):
        branch = _el(chain, "responseIf" if position == 0 else "responseElseIf")
        branch.append(_condition(answer.sequence, classes))
        branch.append(_set("SCORE", _number(weight if answer.credit else 0)))
        if answer.feedback is not None:
            branch.append(_add_feedback(answer.feedback.identifier))
    if question.unmatched == "incorrect":
        otherwise = _el(chain, "responseElse")
        otherwise.append(_set("SCORE", _number(0)))
        if incorrect is not None:
            otherwise.append(_add_feedback(incorrect.identifier))

    plain = all(len(members) == 1 for members in classes.values())
    # A `reject` with no feedback scores 0, as the rest does.
    exact = plain and not question.accept and weight == 1 and question.unmatched == "incorrect"
    template = MATCH_CORRECT if exact and not feedback else None
    return _Parts([response], interaction, template, [chain], feedback)
