"""
The text boxes of QTI 2.1: a numeric answer and a short answer as a
`textEntryInteraction`, with the expression that says if the response is
correct and the feedback that depends on it.

A numeric answer is exact. MDQ accepts a response when it rounds (`decimalPlaces`)
to a value within the tolerance of the answer, in exact arithmetic. That set
of responses is one interval, so the item compares the response with its two
ends (`gte`, `lt`...): the `equal` expression of QTI 2.1 subtracts floats,
and `|3.14 - 3.24| <= 0.1` is false for them.

A short answer is not exact, see `text_box`.
"""

from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import Final

from .._markdown import UNICODE_SPACE
from ..models import AnswerPattern, NumericBlank, NumericQuestion
from ..types import Diacritics, Unmatched
from ._base import Report
from ._qti_parts import (
    Identifiers,
    _base,
    _call,
    _el,
    _Feedback,
    _variable,
)
from ._qti_literal import inexact_form, literal_pattern
from ._qti_regex import NONSPACING, UntranslatableRegex, to_xsd_regex

__all__ = ["NumericBox", "TextBox", "numeric_box", "text_box"]

_INT_MAX: Final = 2**31 - 1
_SPACE_ENDS_RE = re.compile(rf"^[{UNICODE_SPACE}]+|[{UNICODE_SPACE}]+$")
_SPACE_RUN_RE = re.compile(rf"[{UNICODE_SPACE}]+")


def _any(expressions: list[ET.Element]) -> ET.Element:
    """`or` of the expressions, or the expression itself if there is one."""
    return expressions[0] if len(expressions) == 1 else _call("or", *expressions)


def _all(expressions: list[ET.Element]) -> ET.Element:
    """`and` of the expressions, or the expression itself if there is one."""
    return expressions[0] if len(expressions) == 1 else _call("and", *expressions)


def _not_null(response_id: str) -> ET.Element:
    return _call("not", _call("isNull", _variable(response_id)))


# ---------------------------------------------------------------------
# Numeric
# ---------------------------------------------------------------------
@dataclass(frozen=True)
class _Region:
    """The responses a numeric key accepts: an interval of the exact rationals."""

    low: Fraction
    high: Fraction
    low_closed: bool
    high_closed: bool
    #: The value that `correctResponse` holds.
    centre: Fraction
    #: The lowest and the highest value that rounds into the interval: its ends, or
    #: the ends of the cells in a decimal question.
    first: Fraction
    last: Fraction

    @property
    def is_point(self) -> bool:
        return self.low == self.high and self.low_closed and self.high_closed


@dataclass
class NumericBox:
    """A numeric text box: its declaration, its interaction and what decides the score."""

    declaration: ET.Element
    interaction: ET.Element
    #: A new expression that is true for a correct response.
    accepted: Callable[[], ET.Element]
    #: A new expression that is true for a response that is a number and is wrong.
    incorrect: Callable[[], ET.Element]
    #: Whether `match_correct` gives the same result as `accepted`.
    template_exact: bool


def _fraction(value: int | float | str) -> Fraction:
    """The exact value of an answer or a tolerance (numeric.md, "Exact arithmetic")."""
    return Fraction(repr(value)) if isinstance(value, float) else Fraction(value)


def _round_half_away(value: Fraction, places: int) -> Fraction:
    scale = 10**places
    scaled = abs(value) * scale
    rounded = (scaled.numerator * 2 + scaled.denominator) // (scaled.denominator * 2)
    return Fraction(rounded if value >= 0 else -rounded, scale)


def _width(key: NumericQuestion | NumericBlank, answer: Fraction) -> Fraction:
    """The distance from the answer that the tolerance accepts: either tolerance is enough."""
    width = Fraction(0)
    tolerance = key.tolerance
    if tolerance is not None:
        if tolerance.absolute is not None:
            width = _fraction(tolerance.absolute)
        if tolerance.relative is not None:
            width = max(width, abs(answer) * _fraction(tolerance.relative))
    return width


def _region(key: NumericQuestion | NumericBlank, answer: Fraction, width: Fraction) -> _Region:
    """
    The interval of the responses with `|round(answer) - round(response)| <= width`
    (numeric.md, "Tolerances"). Rounding is half away from zero, so the responses
    that round to the value `m` are `[m - h, m + h)` for `m > 0`, `(m - h, m + h]` for
    `m < 0` and `(-h, h)` for 0, where `h` is half a unit of the last place.
    """
    if key.effective_domain != "decimal":
        return _Region(answer - width, answer + width, True, True, answer, answer - width, answer + width)
    places = key.effective_decimal_places
    assert places is not None  # A decimal domain always has its places.
    step = Fraction(1, 10**places)
    centre = _round_half_away(answer, places)
    reach = (width // step) * step
    low, high = centre - reach, centre + reach
    return _Region(low - step / 2, high + step / 2, low > 0, high < 0, centre, low, high)


def _float(value: Fraction) -> float:
    """The nearest float, or an infinity if `value` is out of the range of a double."""
    try:
        return float(value)
    except OverflowError:
        return float("inf") if value > 0 else float("-inf")


def decimal_text(value: Fraction) -> tuple[str, bool]:
    """
    The decimal text of `value` and whether it is exact. A value with no
    finite decimal form (`1/3`) gives the text of the nearest float.
    """
    rest, twos, fives = value.denominator, 0, 0
    while rest % 2 == 0:
        rest //= 2
        twos += 1
    while rest % 5 == 0:
        rest //= 5
        fives += 1
    if rest != 1:
        return repr(_float(value)), False
    scale = max(twos, fives)
    units = abs(value.numerator) * 10**scale // value.denominator
    digits = str(units).rjust(scale + 1, "0")
    text = f"{digits[:-scale]}.{digits[-scale:]}" if scale else digits
    return ("-" if value < 0 else "") + text, True


def numeric_box(
    key: NumericQuestion | NumericBlank, response_id: str, report: Report
) -> NumericBox:
    """
    The text box of the numeric answer `key`. `report` is under the question
    or the blank, so the paths are relative to it.
    """
    answer = _fraction(key.answer)
    width = _width(key, answer)
    region = _region(key, answer, width)
    domain = key.effective_domain
    integer = domain == "integer" and answer.denominator == 1 and abs(answer) <= _INT_MAX

    centre_text, exact = decimal_text(region.centre)
    warned = False
    if domain == "fraction" and isinstance(key.answer, str) and "/" in key.answer:
        message = (
            f"the answer {key.answer!r} is a fraction: the box of QTI takes a decimal, "
            "so a response written as a fraction cannot be entered"
        )
        if not exact and width == 0:
            message += f", and only the nearest float, {centre_text}, is accepted"
        report.warning("inexact-answer", message, ("answer",))
        warned = True
    if key.unit is not None:
        report.warning(
            "unit-not-graded",
            f"the unit {key.unit!r} is shown after the box, but QTI does not read it: "
            "a response that has a unit is not a number there",
            ("unit",),
        )

    declaration = _el(None, "responseDeclaration", identifier=response_id, cardinality="single",
                      baseType="integer" if integer else "float")  # fmt: skip
    _el(_el(declaration, "correctResponse"), "value", centre_text)
    interaction = _el(None, "textEntryInteraction", responseIdentifier=response_id)

    # Past 15 digits a bound is the same double as the value inside it: the end
    # then includes it, or the answer itself would be rejected.
    low_closed = region.low_closed or _float(region.low) == _float(region.first)
    high_closed = region.high_closed or _float(region.high) == _float(region.last)
    precise = (
        Fraction(repr(_float(region.centre))) == region.centre
        and low_closed == region.low_closed
        and high_closed == region.high_closed
    )
    if not precise and not warned:
        report.warning(
            "inexact-answer",
            f"the answer {key.answer!r} has more digits than a float holds, and {report.format} "
            "compares floats: a response that differs only past them is accepted",
            ("answer",),
        )

    def accepted() -> ET.Element:
        if region.is_point:
            return _call("equal", _variable(response_id), _base(centre_text), toleranceMode="exact")
        above = _call("gte" if low_closed else "gt", _variable(response_id),
                      _base(decimal_text(region.low)[0]))  # fmt: skip
        below = _call("lte" if high_closed else "lt", _variable(response_id),
                      _base(decimal_text(region.high)[0]))  # fmt: skip
        return _call("and", above, below)

    def incorrect() -> ET.Element:
        return _call("and", _not_null(response_id), _call("not", accepted()))

    return NumericBox(declaration, interaction, accepted, incorrect, integer and region.is_point)


# ---------------------------------------------------------------------
# Short answer
# ---------------------------------------------------------------------
@dataclass
class _Matcher:
    """One pattern as a QTI expression on a response."""

    #: A new expression that is true if the response matches.
    expression: Callable[[], ET.Element]
    rule: AnswerPattern
    path: tuple[str | int, ...]
    #: The text of a literal answer.
    literal: str | None


@dataclass
class TextBox:
    """A short answer text box: its declaration, its interaction and what decides the score."""

    declaration: ET.Element
    interaction: ET.Element
    #: A new expression that is true for a correct response.
    accepted: Callable[[], ET.Element]
    feedback: list[_Feedback]


def _translate(
    rules: list[AnswerPattern] | None,
    field_name: str,
    response_id: str,
    diacritics: Diacritics,
    report: Report,
) -> list[_Matcher]:
    """The patterns of `rules` that QTI can express, with a warning for each that it cannot."""
    matchers: list[_Matcher] = []
    for index, rule in enumerate(rules or []):
        path: tuple[str | int, ...] = (field_name, index)
        match rule.kind:
            case "regex":
                try:
                    pattern = to_xsd_regex(rule.pattern)
                except UntranslatableRegex as exc:
                    report.warning(
                        "regex-dropped",
                        f"the pattern {rule.pattern.strip()!r} has {exc}, which an XML Schema "
                        f"regex of {report.format} cannot express: it is dropped"
                        + (" with its feedback" if rule.feedback else ""),
                        path,
                    )
                    continue

                lost = []
                if any(len(unicodedata.normalize("NFD", c)) > 1 for c in rule.pattern):
                    lost.append(
                        "a letter with a mark, which the pattern matches in one code point "
                        "and not as the letter and the mark apart (NFC of the response)"
                    )
                # `re` has no categories: any mark stands for `\p{Mn}`, which cannot matter for ""
                if re.fullmatch(pattern.replace(NONSPACING, "\u0300"), ""):
                    lost.append("a match for an empty response, which QTI takes as no response")
                if lost:
                    report.warning(
                        "inexact-answer",
                        f"the pattern {rule.pattern.strip()!r} has {'; '.join(lost)}: "
                        f"{report.format} cannot compare it as MDQ does",
                        path,
                    )

                def regex(pattern: str = pattern) -> ET.Element:
                    return _call("patternMatch", _variable(response_id), pattern=pattern)

                matchers.append(_Matcher(regex, rule, path, None))
            case "exact":
                content = rule.exact_content or ""
                text = _SPACE_ENDS_RE.sub("", unicodedata.normalize("NFC", content))
                matchers.append(_literal(response_id, text, text, True, diacritics, rule, path, report))
            case _:
                text = _SPACE_RUN_RE.sub(" ", unicodedata.normalize("NFC", rule.pattern)).strip(" ")
                form = inexact_form(rule.pattern.strip(" \t"), diacritics)
                matchers.append(_literal(response_id, text, form, False, diacritics, rule, path, report))
    return matchers


def _literal(
    response_id: str,
    text: str,
    form: str,
    exact: bool,
    diacritics: Diacritics,
    rule: AnswerPattern,
    path: tuple[str | int, ...],
    report: Report,
) -> _Matcher:
    """
    A literal as a `patternMatch` that reproduces its comparison (`_qti_literal`).
    A `stringMatch` is never the same: MDQ trims the response, and that is only
    one of the differences. The literal is reported (`inexact-answer`) for what
    the pattern leaves out, and it is a `stringMatch` of `text` if XML cannot
    hold it in a pattern (the XML check of the item reports it).
    """
    try:
        pattern, reasons = literal_pattern(form, exact=exact, diacritics=diacritics)
    except UntranslatableRegex:
        return _Matcher(_string_match(response_id, text, exact), rule, path, text)
    if reasons:
        report.warning(
            "inexact-answer",
            f"the answer {text!r} has {'; '.join(reasons)}: {report.format} cannot "
            "compare it as MDQ does, and a response that writes it so is wrong there",
            path,
        )

    def expression() -> ET.Element:
        return _call("patternMatch", _variable(response_id), pattern=pattern)

    return _Matcher(expression, rule, path, text)


def _string_match(response_id: str, text: str, case_sensitive: bool) -> Callable[[], ET.Element]:
    def expression() -> ET.Element:
        return _call("stringMatch", _variable(response_id), _base(text, "string"),
                     caseSensitive="true" if case_sensitive else "false", substring="false")  # fmt: skip

    return expression


def text_box(
    *,
    accept: list[AnswerPattern] | None,
    reject: list[AnswerPattern] | None,
    incorrect_feedback: str | None,
    diacritics: Diacritics,
    unmatched: Unmatched,
    response_id: str,
    ids: Identifiers,
    report: Report,
    path: tuple[str | int, ...] = (),
) -> TextBox:
    """
    The text box of a short answer or of a short answer blank.

    A literal is a `patternMatch` that writes its comparison as a regex
    (`_qti_literal`): the trim and the white space runs of the response, the
    case of a bare literal, its quotes, dashes, compatibility forms and, with
    `diacritics: fold`, its diacritics, and the NFC forms of an exact literal. What
    the regex cannot say is reported (`inexact-answer`). A regex is a
    `patternMatch` if XML Schema can express it, with the trim of the regex
    subject written into the pattern.

    Args:
        accept: The patterns of the correct responses.
        reject: The patterns of the known incorrect responses.
        incorrect_feedback: The feedback of an incorrect response that no pattern
            gave feedback to.
        diacritics: The `diacritics` of the question.
        unmatched: The effective `unmatched`.
        response_id: The identifier of the response.
        ids: The identifiers of the item.
        report: Where to report. It is under the question or the blank.
        path: Where the `report` is in the question: for the paths of the feedback.

    Raises:
        ConversionError: no `accept` pattern is left (`no-accept`).
    """
    accepting = _translate(accept, "accept", response_id, diacritics, report)
    rejecting = _translate(reject, "reject", response_id, diacritics, report)
    if not accepting:
        report.error(
            "no-accept",
            f"cannot convert to {report.format}: no `accept` pattern is left that it can "
            "express, so no response could be correct",
            ("accept",),
        )

    def accepted() -> ET.Element:
        return _any([m.expression() for m in accepting])

    feedback: list[_Feedback] = []

    def add(label: str, matcher: _Matcher, condition: ET.Element) -> None:
        assert matcher.rule.feedback is not None
        feedback.append(
            _Feedback(
                ids.new(f"fb-{response_id}-{label}-{matcher.path[1]}", "fb-"),
                matcher.rule.feedback,
                path + matcher.path + ("feedback",),
                condition,
            )
        )

    # The first pattern with a feedback among the ones that match decides it.
    accept_fb = [m for m in accepting if m.rule.feedback]
    for index, matcher in enumerate(accept_fb):
        earlier = [_call("not", p.expression()) for p in accept_fb[:index]]
        add("accept", matcher, _all([matcher.expression(), *earlier]))
    reject_fb = [m for m in rejecting if m.rule.feedback]
    for index, matcher in enumerate(reject_fb):
        earlier = [_call("not", p.expression()) for p in reject_fb[:index]]
        add("reject", matcher, _all([_call("not", accepted()), matcher.expression(), *earlier]))
    if incorrect_feedback is not None and (rejecting or unmatched == "incorrect"):
        conditions = [_not_null(response_id), _call("not", accepted())]
        if unmatched == "manual":
            # A response that matches no pattern is pending, and has no feedback.
            conditions.append(_any([m.expression() for m in rejecting]))
        if reject_fb:
            conditions.append(_call("not", _any([m.expression() for m in reject_fb])))
        feedback.append(
            _Feedback(
                ids.new(f"fb-{response_id}-incorrect", "fb-"),
                incorrect_feedback,
                path + ("incorrectFeedback",),
                _all(conditions),
            )
        )

    first = next((m.literal for m in accepting if m.literal is not None), None)
    declaration = _el(None, "responseDeclaration", identifier=response_id, cardinality="single",
                      baseType="string")  # fmt: skip
    if first is not None:
        _el(_el(declaration, "correctResponse"), "value", first)
    interaction = _el(None, "textEntryInteraction", responseIdentifier=response_id)
    return TextBox(declaration, interaction, accepted, feedback)
