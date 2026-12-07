"""
The QTI 2.1 export of numeric, short-answer and fill-in questions: the score of
`responseProcessing` against the one of mdq-py for each case of
`examples/grading/`, the translation of regexes, and each diagnostic.

The text of the items and the item skeleton are in `test_convert_qti.py`.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from fractions import Fraction
from typing import Any

import pytest
import yaml
from _corpus import EXAMPLES_ROOT
from _qti_support import QTI_NS, Evaluator, python_pattern, validation_errors

import mdq
from mdq.convert import dump_question
from mdq.convert._qti_regex import UntranslatableRegex, to_xsd_regex
from mdq.errors import ConversionError
from mdq.models import AnswerPattern, Question

GRADING_ROOT = EXAMPLES_ROOT / "grading"
WEIGHTS = (1.0, 2.5)
STRATEGIES = ("partial", "no-mistakes", "all-or-nothing", "symmetric")


def _tag(name: str) -> str:
    return f"{{{QTI_NS}}}{name}"


def _question(**fields: Any) -> Question:
    loaded = mdq.load(fields, kind="question")
    assert not [d for d in loaded.diagnostics if d.severity == "error"], loaded.diagnostics
    assert loaded.document is not None
    return loaded.document


def _export(question: Question) -> tuple[str, list[str]]:
    converted = dump_question(question, format="qti-2.1")
    assert converted.value is not None, converted.diagnostics
    assert validation_errors(converted.value) == []
    return converted.value, [d.code for d in converted.diagnostics]


def _numeric(**extra: Any) -> Question:
    return _question(type="numeric", id="n", stem="Quantos gramas há em um litro de água?", **extra)


def _short(**extra: Any) -> Question:
    return _question(type="short-answer", id="s", stem="Capital do Brasil?", **extra)


def _cases(name: str) -> list[dict[str, Any]]:
    data = yaml.safe_load((GRADING_ROOT / f"{name}.yaml").read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = data["questions"]
    return cases


def _fraction(value: Any) -> Fraction:
    return Fraction(str(value))


# ---------------------------------------------------------------------
# Numeric
# ---------------------------------------------------------------------
def _typed(response: Any, integer: bool) -> float | None:
    """The number a student types for `response`, or `None` if the box of QTI cannot take it."""
    if isinstance(response, dict):
        if response.get("unit") is not None:
            return None
        response = response["value"]
    if isinstance(response, bool):
        return None
    text = response if isinstance(response, str) else repr(response)
    if "/" in text or text in ("inf", "-inf", "nan"):
        return None
    if integer and not re.fullmatch(r"[+-]?\d+", text):
        return None
    return float(text)


@pytest.mark.parametrize("weight", WEIGHTS)
@pytest.mark.parametrize("case", _cases("numeric"), ids=lambda c: c["name"])
def test_numeric_score_is_exact(case: dict[str, Any], weight: float) -> None:
    question = _numeric(weight=weight, **case["question"])
    xml, codes = _export(question)
    if "inexact-answer" in codes:
        return  # more digits than a float holds: reported, and not part of the proof
    declaration = ET.fromstring(xml).find(_tag("responseDeclaration"))
    assert declaration is not None
    integer = declaration.get("baseType") == "integer"
    evaluator = Evaluator(xml)
    for example in case["examples"]:
        if example["score"] == "malformed":
            continue
        typed = _typed(example["response"], integer)
        if typed is None:
            continue
        score, shown = evaluator.run(typed)
        assert score == pytest.approx(example["score"] * weight), example
        if "feedback" in example:
            expected = [example["feedback"]] if example["feedback"] else []
            assert evaluator.feedback_texts(shown) == expected, example


def test_numeric_item_shape() -> None:
    xml, codes = _export(_numeric(answer=1000, unit="g"))
    item = ET.fromstring(xml)
    assert codes == ["unit-not-graded"]
    declaration = item.find(_tag("responseDeclaration"))
    assert declaration is not None and declaration.get("baseType") == "integer"
    paragraph = item.find(f"{_tag('itemBody')}/{_tag('p')}[2]")
    assert paragraph is not None
    box = paragraph.find(_tag("textEntryInteraction"))
    assert box is not None and box.tail == " g"


def test_numeric_decimal_and_integer_base_types() -> None:
    def base_type(**fields: Any) -> str:
        item = ET.fromstring(_export(_numeric(**fields))[0])
        declaration = item.find(_tag("responseDeclaration"))
        assert declaration is not None
        return declaration.get("baseType", "")

    assert base_type(answer=42) == "integer"
    assert base_type(answer=3.14) == "float"
    assert base_type(answer=3000000000) == "float"
    assert base_type(answer=5, domain="decimal") == "float"


def test_numeric_without_tolerance_uses_the_standard_template() -> None:
    xml, _ = _export(_numeric(answer=42))
    processing = ET.fromstring(xml).find(_tag("responseProcessing"))
    assert processing is not None
    assert processing.get("template", "").endswith("match_correct")
    xml, _ = _export(_numeric(answer=42, weight=2))
    processing = ET.fromstring(xml).find(_tag("responseProcessing"))
    assert processing is not None and processing.get("template") is None


def test_numeric_edge_of_the_tolerance_is_exact() -> None:
    xml, _ = _export(_numeric(answer=3.14, tolerance={"absolute": 0.1}))
    evaluator = Evaluator(xml)
    assert [evaluator.run(r)[0] for r in (3.24, 3.04, 3.25, 3.03)] == [1.0, 1.0, 0.0, 0.0]


def test_numeric_incorrect_feedback_is_for_a_wrong_number_only() -> None:
    xml, _ = _export(_numeric(answer=42, incorrectFeedback="Quase."))
    evaluator = Evaluator(xml)
    assert evaluator.feedback_texts(evaluator.run(41.0)[1]) == ["Quase."]
    assert evaluator.feedback_texts(evaluator.run(42.0)[1]) == []
    assert evaluator.feedback_texts(evaluator.run(None)[1]) == []


def test_numeric_fraction_domain_is_inexact() -> None:
    _, codes = _export(_numeric(answer="1/3"))
    assert codes == ["inexact-answer"]
    _, codes = _export(_numeric(answer="1/3", tolerance={"absolute": 0.01}))
    assert codes == []  # a decimal question, rounded to two places


# ---------------------------------------------------------------------
# Short answer
# ---------------------------------------------------------------------
@pytest.mark.parametrize("weight", WEIGHTS)
@pytest.mark.parametrize("case", _cases("short-answer"), ids=lambda c: c["name"])
def test_short_answer_score_is_exact(case: dict[str, Any], weight: float) -> None:
    question = _short(weight=weight, **case["question"])
    converted = dump_question(question, format="qti-2.1")
    if converted.value is None:
        assert [d.code for d in converted.diagnostics if d.severity == "error"] == ["no-accept"]
        return
    assert validation_errors(converted.value) == []
    reported = {d.code for d in converted.diagnostics} & {"inexact-answer"}
    evaluator = Evaluator(converted.value)
    for example in case["examples"]:
        response = example["response"]
        if example["score"] in ("pending", "malformed") or not isinstance(response, str):
            continue
        if reported:
            continue  # `inexact-answer` reports the literals that the regex cannot match like MDQ
        score, shown = evaluator.run(response)
        assert score == pytest.approx(example["score"] * weight), example
        if "feedback" in example:
            expected = [example["feedback"]] if example["feedback"] else []
            assert evaluator.feedback_texts(shown) == expected, example


def test_short_answer_literals() -> None:
    xml, codes = _export(_short(accept=["Brasil", "`Rio Negro`"], diacritics="keep"))
    assert codes == []
    assert not list(ET.fromstring(xml).iter(_tag("stringMatch")))
    assert len(list(ET.fromstring(xml).iter(_tag("patternMatch")))) == 2
    evaluator = Evaluator(xml)
    assert evaluator.run("BRASIL")[0] == 1.0
    assert evaluator.run("  brasil ")[0] == 1.0
    assert evaluator.run("rio negro")[0] == 0.0
    assert evaluator.run("Rio Negro")[0] == 1.0
    assert evaluator.run(" Rio Negro\u00a0")[0] == 1.0
    assert evaluator.run("Rio  Negro")[0] == 0.0  # an exact literal is compared as it is


def test_short_answer_literal_is_exact_where_a_regex_can_say_it() -> None:
    xml, codes = _export(_short(accept=["Brasília", "d'água", "H2O"]))
    assert codes == []
    evaluator = Evaluator(xml)
    for response in ["BRASILIA", " brasília ", "Bra\u0301si\u0301lia", "d\u2019agua", "H2O", "h2o"]:
        assert evaluator.run(response)[0] == 1.0, response
    for response in ["Brasil", "dagua", "H3O"]:
        assert evaluator.run(response)[0] == 0.0, response
    _, codes = _export(_short(accept=["Brasília"], diacritics="keep"))
    assert codes == []


def test_short_answer_literal_does_not_normalize_compatibility_characters() -> None:
    """The documented limit: a response typed with compatibility characters is not normalized."""
    xml, codes = _export(_short(accept=["H2O", "Amazônia"]))
    assert codes == []
    evaluator = Evaluator(xml)
    for response in ["h\u2082o", "\uff28\uff12\uff2f", "\U0001d400mazônia", "\uff21mazônia"]:
        assert evaluator.run(response)[0] == 0.0, response


@pytest.mark.parametrize(
    ("literal", "inexact", "exact"),
    [
        ("\ud55c\uad6d", True, True),  # Hangul written as jamo
        ("q\u0301ue", True, True),  # a mark that composes with nothing
        ("sss", False, False),  # `ß` stands for two of the three `s`: the regex says both cuts
        ("\u1ec7", True, True),  # two marks, which a response can write in another order
        ("Maceió", False, False),
    ],
)
def test_short_answer_literal_that_a_regex_cannot_say_is_reported(
    literal: str, inexact: bool, exact: bool
) -> None:
    _, codes = _export(_short(accept=[literal], diacritics="keep"))
    assert codes == (["inexact-answer"] if inexact else [])
    _, codes = _export(_short(accept=[f"`{literal}`"]))
    assert codes == (["inexact-answer"] if exact else [])


def test_short_answer_regex_with_a_loss_is_reported() -> None:
    _, codes = _export(_short(accept=["/Brasília/"]))
    assert codes == ["inexact-answer"]  # NFC of the response
    _, codes = _export(_short(accept=["/.*/"]))
    assert codes == ["inexact-answer"]  # an empty box is no response
    _, codes = _export(_short(accept=["/cerrado/"]))
    assert codes == []


def test_short_answer_no_accept_is_an_error() -> None:
    converted = dump_question(_short(reject=["Rio"], unmatched="incorrect"), format="qti-2.1")
    assert converted.value is None
    assert [d.code for d in converted.diagnostics] == ["no-accept"]
    converted = dump_question(_short(accept=["/[r]io/n"]), format="qti-2.1")
    assert [d.code for d in converted.diagnostics] == ["regex-dropped", "no-accept"]


def test_short_answer_manual_grading_and_pre_validation_are_reported() -> None:
    _, codes = _export(_short(accept=["Brasil"], unmatched="manual", preReject=["/\\d+/"]))
    assert codes == ["manual-grading-dropped", "field-dropped"]


def test_short_answer_feedback_follows_the_first_matching_pattern() -> None:
    question = _short(
        accept=[{"pattern": "Brasil", "feedback": "Certo."}],
        reject=[
            "Argentina",
            {"pattern": "/Buenos.*/", "feedback": "Capital da Argentina."},
            {"pattern": "/B.*/", "feedback": "Outra B."},
        ],
        incorrectFeedback="Não é.",
    )
    xml, _ = _export(question)
    evaluator = Evaluator(xml)

    def shown(response: str) -> list[str]:
        return evaluator.feedback_texts(evaluator.run(response)[1])

    assert shown("brasil") == ["Certo."]
    assert shown("Buenos Aires") == ["Capital da Argentina."]
    assert shown("Bolívia") == ["Outra B."]
    assert shown("Argentina") == ["Não é."]
    assert shown("Chile") == ["Não é."]
    assert shown("") == []


def test_short_answer_incorrect_feedback_is_not_for_a_pending_response() -> None:
    question = _short(
        accept=["Brasil"], unmatched="manual", incorrectFeedback="Não.", reject=["Chile"]
    )
    evaluator = Evaluator(_export(question)[0])
    assert evaluator.feedback_texts(evaluator.run("Chile")[1]) == ["Não."]
    assert evaluator.feedback_texts(evaluator.run("Peru")[1]) == []


# ---------------------------------------------------------------------
# Regex
# ---------------------------------------------------------------------
REGEXES = [
    ("/cerrado/", ["cerrado", "Cerrado", " cerrado ", "cerrados", ""]),
    ("/[Bb]ras[íi]lia/i", ["Brasília", "BRASILIA", "brasilia", "Brasil", "brasſília"]),
    ("/(?:o )?cerrado brasileiro/i", ["o Cerrado brasileiro", "cerrado brasileiro", "cerrado"]),
    ("/\\d{4}-\\d{2}/", ["2024-05", "2024-5", "٣٣٣٣-٣٣", " 2024-05\n"]),
    ("/\\w+/", ["José", "Jose", "a_1", "a b"]),
    ("/Rio.Negro/", ["Rio Negro", "Rio\nNegro", "Rio Negro", "RioNegro"]),
    ("/a\\.b|c$/", ["a.b", "axb", "c", "c "]),
    ("/^abc/f", ["abc", "abcd", "xabc"]),
    ("/abc$/f", ["abc", "xabc", "abcx"]),
    ("/abc/b", ["abc", "abcd", "xabc"]),
    ("/abc/f", ["abc", "xabcx", "ab"]),
    ("/[^aeiou]+/", ["xyz", "xya", "ç"]),
    ("/[a-c\\d_-]+/", ["a-c_9", "d", "-"]),
    ("/x*?y+?z??/", ["y", "xyz", "xxyy", "z"]),
    ("/\\u{1F600}+/", ["\U0001f600", "\U0001f600\U0001f600", "x"]),
    ("/[$^]\\$[[]/", ["^$[", "$$[", "a"]),
    ("/a{2,3}b{2}c{1,}/", ["aabbc", "aaabbcc", "abbc"]),
    ("/a\\s+x/", ["a  x", "a\u00a0x", "ax", "a\nx"]),
    ("/a|/", ["a", "", "b"]),
    ("/água/n", ["agua", "água", "a\u0301gua", "ÁGUA", "agu", "ágüa"]),
    ("/Brasília/ni", ["BRASILIA", "brasília", "Bra\u0301si\u0301lia", "Brasil"]),
    ("/(sao|são) paulo/ni", ["São Paulo", "SAO PAULO", "sao  paulo", "sa paulo"]),
    ("/caf\\u{65}/n", ["cafe", "café"]),
    ("/e+\\.?/n", ["ééé.", "eee", "e.e"]),
]


@pytest.mark.parametrize(("pattern", "responses"), REGEXES, ids=[r[0] for r in REGEXES])
def test_xsd_regex_matches_like_the_mdq_regex(pattern: str, responses: list[str]) -> None:
    rule = AnswerPattern(pattern=pattern)
    xsd = to_xsd_regex(pattern)
    for response in responses:
        if not response:
            continue  # the empty response is null in QTI
        assert (re.fullmatch(python_pattern(xsd), response) is not None) == rule.matches(response), (
            pattern,
            xsd,
            response,
        )


@pytest.mark.parametrize(
    ("pattern", "reason"),
    [
        ("/[a]/n", "`n` flag"),
        ("/./n", "`n` flag"),
        ("/\\w/n", "`n` flag"),
        ("/caf\\u00e9/n", "strips"),
        ("/\\bword\\b/", "word boundary"),
        ("/a(?=b)/", "lookahead"),
        ("/a(?!b)/", "lookahead"),
        ("/a^b/", "anchor"),
        ("/a$b/", "anchor"),
        ("/(^a)/", "anchor"),
        ("/\\v/", "cannot be written in XML"),
        ("/[\\D]/", "negated shorthand"),
        ("/[a-\\u{1F600}]/i", "too large"),
    ],
)
def test_untranslatable_regex(pattern: str, reason: str) -> None:
    with pytest.raises(UntranslatableRegex, match=reason):
        to_xsd_regex(pattern)


def test_regex_that_xml_schema_cannot_express_is_dropped_with_a_warning() -> None:
    question = _short(accept=["Brasil", {"pattern": "/\\bBra/", "feedback": "x"}])
    converted = dump_question(question, format="qti-2.1")
    assert [(d.code, d.path) for d in converted.diagnostics] == [("regex-dropped", ("accept", 1))]
    assert converted.value is not None
    assert converted.value.count("<patternMatch") == 1  # only "Brasil" is left
    assert "x</" not in converted.value  # and the feedback of the dropped one


# ---------------------------------------------------------------------
# Fill in
# ---------------------------------------------------------------------
TABLE = next(c for c in _cases("fill-in") if c["name"] == "Table of fill-in.md")


def _fill_in(**extra: Any) -> Question:
    fields = {"type": "fill-in", "id": "f", **TABLE["question"], **extra}
    return _question(**fields)


def test_fill_in_puts_each_interaction_at_its_blank() -> None:
    xml, codes = _export(_fill_in())
    assert codes == []
    item = ET.fromstring(xml)
    paragraph = item.find(f"{_tag('itemBody')}/{_tag('p')}")
    assert paragraph is not None
    assert [c.tag for c in paragraph] == [
        _tag("textEntryInteraction"),
        _tag("textEntryInteraction"),
        _tag("inlineChoiceInteraction"),
    ]
    assert paragraph.text == "O rio "
    assert paragraph[0].tail == " tem cerca de "
    assert paragraph[2].tail == "."
    assert [d.get("identifier") for d in item.iter(_tag("responseDeclaration"))] == [
        "RESPONSE-river",
        "RESPONSE-length",
        "RESPONSE-city",
    ]
    assert [o.get("identifier") for o in item.iter(_tag("outcomeDeclaration"))] == [
        "SCORE", "SCORE-river", "SCORE-length", "SCORE-city", "MAXSCORE",
    ]  # fmt: skip


def _blank_response(blank: dict[str, Any], value: Any, integer: bool) -> Any:
    if value is None or value == "":
        return None
    if blank["type"] == "numeric":
        return _typed(value, integer)
    return value


def _fill_in_params() -> list[Any]:
    return [
        pytest.param(case, strategy, weight, id=f"{strategy}/{case['name']}/w{weight}")
        for case in _cases("fill-in")
        for strategy in STRATEGIES
        for weight in WEIGHTS
        if any("scores" in e and strategy in e["scores"] for e in case["examples"])
    ]


@pytest.mark.parametrize(("case", "strategy", "weight"), _fill_in_params())
def test_fill_in_score_is_exact(case: dict[str, Any], strategy: str, weight: float) -> None:
    question = _question(
        type="fill-in", id="f", grading=strategy, weight=weight, **case["question"]
    )
    converted = dump_question(question, format="qti-2.1")
    if converted.value is None:
        assert [d.code for d in converted.diagnostics if d.severity == "error"] == ["no-accept"]
        return
    assert validation_errors(converted.value) == []
    if "inexact-answer" in {d.code for d in converted.diagnostics}:
        return  # reported (`inexact-answer`): a regex with a loss that QTI cannot hold
    blanks = {b["id"]: b for b in case["question"]["blanks"]}
    evaluator = Evaluator(converted.value)
    kinds = {
        d.get("identifier"): d.get("baseType")
        for d in ET.fromstring(converted.value).iter(_tag("responseDeclaration"))
    }
    choice_ids = {
        str(i.get("responseIdentifier")).removeprefix("RESPONSE-"): [
            c.get("identifier") for c in i.iter(_tag("inlineChoice"))
        ]
        for i in ET.fromstring(converted.value).iter(_tag("inlineChoiceInteraction"))
    }
    for example in case["examples"]:
        response = example["response"]
        if "manual" in example or strategy not in example.get("scores", {}):
            continue
        if not isinstance(response, dict) or any(v == "" for v in response.values()):
            continue
        given: dict[str, Any] = {}
        enterable = True
        for blank_id, blank in blanks.items():
            value = _blank_response(
                blank, response.get(blank_id), kinds[f"RESPONSE-{blank_id}"] == "integer"
            )
            if blank["type"] == "multiple-choice" and value is not None:
                # Choice ids repeated across blanks get a suffix in the export.
                value = choice_ids[blank_id][[c["id"] for c in blank["choices"]].index(value)]
            if value is None and response.get(blank_id) is not None:
                enterable = False
            given[f"RESPONSE-{blank_id}"] = value
        if not enterable:
            continue
        score, shown = evaluator.run(given)
        assert score == pytest.approx(float(_fraction(example["scores"][strategy])) * weight), example
        if "feedback" in example:
            assert evaluator.feedback_texts(shown) == example["feedback"], example


def test_fill_in_choice_blank_holds_text_only() -> None:
    question = _question(
        type="fill-in",
        id="f",
        stem="A capital é [^c].",
        blanks=[
            {
                "id": "c",
                "type": "multiple-choice",
                "choices": [
                    {"id": "a", "text": "**Brasília**", "score": 1, "feedback": "Isso."},
                    {"id": "b", "text": "Rio"},
                ],
            }
        ],
    )
    xml, codes = _export(question)
    assert codes == ["html-dropped"]
    texts = [c.text for c in ET.fromstring(xml).iter(_tag("inlineChoice"))]
    assert texts == ["Brasília", "Rio"]
    evaluator = Evaluator(xml)
    assert evaluator.feedback_texts(evaluator.run({"RESPONSE-c": "a"})[1]) == ["Isso."]


def test_fill_in_blank_with_a_unit_and_in_inline_html() -> None:
    question = _question(
        type="fill-in",
        id="f",
        stem="O rio tem <span>[^len]</span> de extensão.",
        blanks=[{"id": "len", "type": "numeric", "answer": 6400, "unit": "km"}],
    )
    xml, codes = _export(question)
    assert codes == ["unit-not-graded"]
    span = ET.fromstring(xml).find(f".//{_tag('span')}")
    assert span is not None and span[0].tag == _tag("textEntryInteraction")
    assert span[0].tail == " km"


def test_fill_in_blank_in_text_that_qti_keeps_literal_is_an_error() -> None:
    question = _question(
        type="fill-in",
        id="f",
        stem="Use <code>[^x]</code> aqui.",
        blanks=[{"id": "x", "type": "short-answer", "accept": ["a"]}],
    )
    converted = dump_question(question, format="qti-2.1")
    assert converted.value is None
    assert [d.code for d in converted.diagnostics] == ["blank-marker-mismatch"]
    with pytest.raises(ConversionError):
        mdq.convert.export_question(question, format="qti-2.1")


def test_fill_in_code_blank_marker_stays_text() -> None:
    question = _question(
        type="fill-in",
        id="f",
        stem="Digite `[^x]` e depois [^y].",
        blanks=[{"id": "y", "type": "short-answer", "accept": ["a"]}],
    )
    xml, _ = _export(question)
    item = ET.fromstring(xml)
    assert len(list(item.iter(_tag("textEntryInteraction")))) == 1
    assert "[^x]" in "".join(item.find(_tag("itemBody")).itertext())  # type: ignore[union-attr]


def test_fill_in_manual_blank_is_reported() -> None:
    question = _question(
        type="fill-in",
        id="f",
        stem="Cite um bioma: [^b].",
        unmatched="manual",
        blanks=[{"id": "b", "type": "short-answer", "accept": ["Cerrado"]}],
    )
    _, codes = _export(question)
    assert codes == ["manual-grading-dropped"]
