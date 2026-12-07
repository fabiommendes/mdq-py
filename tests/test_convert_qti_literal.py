"""
A literal short answer in QTI 2.1 (`mdq.convert._qti_literal`): the `patternMatch`
that the export writes accepts the responses `AnswerPattern.matches` accepts, on
variants of the literal (case, spaces, quotes, dashes, invisible characters,
accents, NFC and NFD), with the Evaluator of `_qti_support` as the platform.
"""

from __future__ import annotations

import json
import unicodedata
from functools import cache
from importlib import resources
from typing import Any

import pytest
from _qti_support import Evaluator, validation_errors
from hypothesis import given, settings
from hypothesis import strategies as st

import mdq
from mdq.convert import dump_question
from mdq.convert._qti_literal import literal_pattern
from mdq.models import AnswerPattern

#: A letter takes about 70 characters (a class of the letter and its Latin variants, and the
#: class of the removable code points between letters), plus the two ends: 1500 holds a word
#: of 20 letters. A pattern with the compatibility variants or an astral range is 4 KB for one word.
PATTERN_BOUND = 1500

LITERALS = [
    "Brasília",
    "caixa d'água",
    "pau-brasil",
    "Rio Negro",
    "Straße",
    "Ørsted",
    "H2O",
    "São Paulo",
    "filho",
    "Maceió",
    "Æther",
]


@cache
def _evaluator(pattern: str, diacritics: str) -> Evaluator:
    loaded = mdq.load(
        {"type": "short-answer", "id": "s", "stem": "Q?", "accept": [pattern], "diacritics": diacritics},
        kind="question",
    )
    assert loaded.document is not None
    converted = dump_question(loaded.document, format="qti-2.1")
    assert converted.value is not None
    assert [d.code for d in converted.diagnostics] == []
    assert validation_errors(converted.value) == []
    assert "stringMatch" not in converted.value
    return Evaluator(converted.value)


def _strip_marks(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text)
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if unicodedata.category(c) != "Mn"))


def _spaced(text: str) -> str:
    return text.replace(" ", " \t ")


VARIANTS = {
    "upper": str.upper,
    "lower": str.lower,
    "swapcase": str.swapcase,
    "nfd": lambda t: unicodedata.normalize("NFD", t),
    "nfc": lambda t: unicodedata.normalize("NFC", t),
    "unaccent": _strip_marks,
    "quotes": lambda t: t.replace("'", "’"),
    "dashes": lambda t: t.replace("-", "–"),
    "wide-space": _spaced,
    "double-space": lambda t: t.replace(" ", "  "),
    "ends": lambda t: " 　" + t + "\t ",
    "invisible": lambda t: t[:1] + "​­" + t[1:],
    "drop": lambda t: t[:-1],
    "ascii-ss": lambda t: t.replace("ß", "ss"),
    "nfkc-latin": lambda t: t.replace("ﬁ", "fi"),
}


def _responses(literal: str) -> st.SearchStrategy[str]:
    def build(names: list[str]) -> str:
        text = literal
        for name in names:
            text = VARIANTS[name](text)
        return text

    return st.lists(st.sampled_from(sorted(VARIANTS)), max_size=4).map(build)


@pytest.mark.parametrize("diacritics", ["fold", "keep"])
@pytest.mark.parametrize("literal", LITERALS)
def test_bare_literal_matches_like_mdq(literal: str, diacritics: str) -> None:
    evaluator = _evaluator(literal, diacritics)
    rule = AnswerPattern(pattern=literal)

    @settings(max_examples=60, deadline=None)
    @given(_responses(literal))
    def check(response: str) -> None:
        if not response.strip():
            return  # the empty box is no response in QTI
        expected = rule.matches(response, diacritics=diacritics)  # type: ignore[arg-type]
        assert (evaluator.run(response)[0] == 1.0) == expected, response

    check()


@pytest.mark.parametrize("literal", LITERALS)
def test_exact_literal_matches_like_mdq(literal: str) -> None:
    pattern = f"`{literal}`"
    evaluator = _evaluator(pattern, "fold")
    rule = AnswerPattern(pattern=pattern)

    @settings(max_examples=60, deadline=None)
    @given(_responses(literal))
    def check(response: str) -> None:
        if not response.strip():
            return
        assert (evaluator.run(response)[0] == 1.0) == rule.matches(response), response

    check()


def test_literal_is_not_a_string_match_even_when_ascii() -> None:
    # MDQ trims and collapses the response, so no `stringMatch` is the same comparison.
    evaluator = _evaluator("Rio Negro", "fold")
    assert evaluator.run("  rio \t negro ")[0] == 1.0
    assert evaluator.run("Rio-Negro")[0] == 0.0


def test_fill_in_choice_blank_negative_score_clamps_the_mean() -> None:
    """
    fill-in.md says that `partial` takes a negative blank score as 0, and the
    model clamps the mean: with blanks that score 1 and -0.5 the model gives 0.25
    (`(1 - 0.5) / 2`), and the text gives 0.5.
    """
    data: dict[str, Any] = {
        "type": "fill-in",
        "id": "f",
        "grading": "partial",
        "stem": "[^a] e [^b]",
        "blanks": [
            {"id": "a", "type": "short-answer", "accept": ["um"]},
            {"id": "b", "type": "multiple-choice", "choices": [
                {"id": "x", "text": "x", "score": 1},
                {"id": "y", "text": "y", "score": -0.5},
            ]},
        ],
    }  # fmt: skip
    loaded = mdq.load(data, kind="question")
    assert loaded.document is not None, loaded.diagnostics
    converted = dump_question(loaded.document, format="qti-2.1")
    assert converted.value is not None
    evaluator = Evaluator(converted.value)
    model = loaded.document.score_response({"a": "um", "b": "y"})
    assert model.score == pytest.approx(0.25)
    assert evaluator.run({"RESPONSE-a": "um", "RESPONSE-b": "y"})[0] == pytest.approx(0.25)
    # The sum of the blanks is negative: the model clamps it at 0.
    assert loaded.document.score_response({"a": "dois", "b": "y"}).score == 0.0
    assert evaluator.run({"RESPONSE-a": "dois", "RESPONSE-b": "y"})[0] == 0.0


def test_pattern_is_compact() -> None:
    pattern, _ = literal_pattern("brasilia", exact=False, diacritics="fold")
    assert len(pattern) < PATTERN_BOUND
    assert "\\p{Mn}" in pattern


@pytest.mark.parametrize("diacritics", ["fold", "keep"])
@pytest.mark.parametrize("exact", [False, True])
def test_pattern_has_only_bmp_code_points(exact: bool, diacritics: str) -> None:
    pattern, _ = literal_pattern("amazônia", exact=exact, diacritics=diacritics)  # type: ignore[arg-type]
    assert max(map(ord, pattern)) < 0x10000
    assert len(pattern) < PATTERN_BOUND


def test_category_mn_follows_the_nonspacing_table() -> None:
    """The pattern writes `\\p{Mn}` for the table: the two differ only by a few code points of another Unicode version."""
    raw = json.loads(resources.files("mdq").joinpath("inexact-tables.json").read_text("utf-8"))
    table = {c for first, last in raw["nonspacing"] for c in range(first, last + 1)}
    marks = {c for c in range(0x110000) if unicodedata.category(chr(c)) == "Mn"}
    # Marks that only one of the two Unicode versions has (a few code points).
    assert len(table ^ marks) < 200
