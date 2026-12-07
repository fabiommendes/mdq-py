"""
The QTI 2.1 export of ordering questions: the score of `responseProcessing`
against the one of mdq-py for each case of `examples/grading/ordering.yaml`, the
choices and their range, and each diagnostic.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

import pytest
import yaml
from _corpus import EXAMPLES_ROOT
from _qti_support import QTI_NS, Evaluator, validation_errors

import mdq
from mdq.convert import dump_question
from mdq.errors import ResponseError
from mdq.models import Question

WEIGHTS = (1.0, 2.5)
_CASES: list[dict[str, Any]] = yaml.safe_load(
    (EXAMPLES_ROOT / "grading" / "ordering.yaml").read_text(encoding="utf-8")
)["questions"]


def _tag(name: str) -> str:
    return f"{{{QTI_NS}}}{name}"


def _question(**fields: Any) -> Question:
    loaded = mdq.load({"type": "ordering", "id": "o", "stem": "Ordene.", **fields}, kind="question")
    assert not [d for d in loaded.diagnostics if d.severity == "error"], loaded.diagnostics
    assert loaded.document is not None
    return loaded.document


def _export(question: Question) -> tuple[str, list[str]]:
    converted = dump_question(question, format="qti-2.1")
    assert converted.value is not None, converted.diagnostics
    assert validation_errors(converted.value) == []
    return converted.value, [d.code for d in converted.diagnostics]


def _choices(xml: str) -> dict[str, str]:
    root = ET.fromstring(xml)
    return {
        c.get("identifier", ""): "".join(c.itertext())
        for c in root.iter(_tag("simpleChoice"))
    }


def _ids(question: Any, xml: str, response: list[list[Any]]) -> list[str]:
    """The identifiers of the choices that a student placed to write `response`."""
    identifiers = list(_choices(xml))
    skip = "skip-blanks" in question.effective_normalizations()
    pool = [line for line in [*question.lines, *question.extra] if not (skip and line[1] == "")]
    by_text = question.indentation != "fixed"
    taken: set[int] = set()
    result = []
    for level, text in response:
        if skip and text == "":
            continue
        for index, (pool_level, pool_text) in enumerate(pool):
            if index not in taken and pool_text == text and (by_text or pool_level == level):
                taken.add(index)
                result.append(identifiers[index])
                break
        else:
            raise AssertionError(f"no choice for {[level, text]}")
    return result


def _params() -> list[Any]:
    return [
        pytest.param(case, weight, id=f"{case['name']}/w{weight}")
        for case in _CASES
        for weight in WEIGHTS
    ]


@pytest.mark.parametrize(("case", "weight"), _params())
def test_ordering_score_is_exact(case: dict[str, Any], weight: float) -> None:
    question = _question(weight=weight, **case["question"])
    xml, _ = _export(question)
    evaluator = Evaluator(xml)
    for example in case["examples"]:
        if example["score"] in ("malformed", "pending"):
            continue  # a response QTI cannot send, and a score only an instructor gives
        response = example["response"]
        expected = float(example["score"])
        if question.indentation != "fixed":
            # The student of QTI sets no level: the lines compare by their text.
            flat = [[0, text] for _, text in response]
            lenient = question.model_copy(update={"indentation": "lenient"})
            try:
                expected = lenient.score_response(flat).score
            except ResponseError:
                continue
            response = flat
        score, shown = evaluator.run(_ids(question, xml, response))
        assert score == pytest.approx(expected * weight), example
        if "feedback" in example:
            texts = evaluator.feedback_texts(shown)
            assert (texts[0] if texts else None) == example["feedback"], example


def test_every_example_has_a_case_of_each_indentation() -> None:
    assert {c["question"].get("indentation", "fixed") for c in _CASES} == {"fixed", "lenient", "strict"}


def test_distractor_and_shorter_accept_set_the_range() -> None:
    question = _question(
        content="text",
        lines=[[0, "A"], [0, "B"], [0, "C"]],
        extra=[[0, "X"]],
        accept=[{"lines": [[0, "A"], [0, "C"]]}],
    )
    xml, codes = _export(question)
    interaction = ET.fromstring(xml).find(f".//{_tag('orderInteraction')}")
    assert interaction is not None
    assert (interaction.get("minChoices"), interaction.get("maxChoices")) == ("1", "4")
    assert interaction.get("shuffle") == "true"
    assert codes == []
    evaluator = Evaluator(xml)
    assert evaluator.run(["line-1", "line-3"])[0] == 1.0
    assert evaluator.run(["line-1", "line-4", "line-3"])[0] == 0.0


def test_all_lines_with_no_distractor_leave_the_range_out() -> None:
    xml, _ = _export(_question(content="text", lines=[[0, "A"], [0, "B"]]))
    interaction = ET.fromstring(xml).find(f".//{_tag('orderInteraction')}")
    assert interaction is not None
    assert interaction.get("minChoices") is None and interaction.get("maxChoices") is None


def test_plain_ordering_uses_the_match_correct_template() -> None:
    xml, _ = _export(_question(content="text", lines=[[0, "A"], [0, "B"]]))
    processing = ET.fromstring(xml).find(_tag("responseProcessing"))
    assert processing is not None
    assert processing.get("template", "").endswith("/match_correct")


def test_equal_lines_are_interchangeable() -> None:
    question = _question(content="text", lines=[[0, "A"], [0, "B"], [0, "A"]])
    xml, _ = _export(question)
    evaluator = Evaluator(xml)
    assert evaluator.run(["line-1", "line-2", "line-3"])[0] == 1.0
    assert evaluator.run(["line-3", "line-2", "line-1"])[0] == 1.0
    assert evaluator.run(["line-2", "line-1", "line-3"])[0] == 0.0


def test_code_lines_are_preformatted_and_keep_their_indentation() -> None:
    question = _question(
        content="code", highlight="python", lines=[[0, "for x in y:"], [1, "print(x)"]]
    )
    xml, _ = _export(question)
    codes = [c for c in ET.fromstring(xml).iter(_tag("code"))]
    assert [c.text for c in codes] == ["for x in y:", "    print(x)"]
    assert {c.get("class") for c in codes} == {"language-python"}


def test_blank_lines_are_not_offered_with_skip_blanks_and_are_visible_without() -> None:
    lines = [[0, "a = 1"], [0, ""], [0, "b = 2"]]
    skipped, _ = _export(_question(content="code", normalizations=["skip-blanks"], lines=lines))
    assert len(_choices(skipped)) == 2
    kept, _ = _export(_question(content="code", lines=lines))
    assert list(_choices(kept).values())[1] == " "


def test_indentation_other_than_fixed_is_reported() -> None:
    question = _question(content="text", indentation="strict", lines=[[0, "A"], [1, "B"]])
    _, codes = _export(question)
    assert codes == ["indentation-lost"]


def test_unmatched_manual_is_reported() -> None:
    question = _question(content="text", unmatched="manual", lines=[[0, "A"], [0, "B"]])
    _, codes = _export(question)
    assert codes == ["manual-grading-dropped"]


def test_reject_feedback_wins_over_incorrect_feedback_and_first_match_decides() -> None:
    question = _question(
        content="text",
        lines=[[0, "A"], [0, "B"], [0, "C"]],
        incorrectFeedback="Errado.",
        reject=[
            {"lines": [[0, "C"], [0, "B"], [0, "A"]], "feedback": "Ao contrario."},
            {"lines": [[0, "B"], [0, "A"], [0, "C"]]},
        ],
    )
    xml, _ = _export(question)
    evaluator = Evaluator(xml)
    score, shown = evaluator.run(["line-3", "line-2", "line-1"])
    assert (score, evaluator.feedback_texts(shown)) == (0.0, ["Ao contrario."])
    score, shown = evaluator.run(["line-2", "line-1", "line-3"])
    assert (score, evaluator.feedback_texts(shown)) == (0.0, ["Errado."])
    assert evaluator.run(["line-1", "line-2", "line-3"]) == (1.0, [])


def test_reject_of_a_shorter_answer_is_matched() -> None:
    question = _question(
        content="text",
        lines=[[0, "A"], [0, "B"]],
        reject=[{"lines": [[0, "A"]], "feedback": "Pouco."}],
    )
    xml, _ = _export(question)
    assert Evaluator(xml).run(["line-1"]) == (0.0, ["fb-reject-1"])


def test_reject_with_no_line_after_normalization_answers_the_empty_response() -> None:
    question = _question(
        content="code",
        normalizations=["skip-blanks"],
        lines=[[0, "a = 1"], [0, "b = 2"]],
        reject=[{"lines": [[0, ""]], "feedback": "Nada."}],
    )
    xml, _ = _export(question)
    evaluator = Evaluator(xml)
    score, shown = evaluator.run([])
    assert (score, evaluator.feedback_texts(shown)) == (0.0, ["Nada."])
