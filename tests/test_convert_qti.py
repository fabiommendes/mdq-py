"""
The QTI 2.1 export of multiple-choice, multiple-selection and true-false
questions: the format registry, the XHTML of the text, the item skeleton, the
XSD validation of every valid question of the corpus, and the score of
`responseProcessing` against the one of mdq-py for each case of
`examples/grading/`.

The snapshot, `tests/snapshots/convert/qti-2.1.json`, holds the export of every
valid question of the corpus. Run with `MDQ_UPDATE_SNAPSHOTS=1` to rewrite it
after an intended change, and review the diff.
"""

from __future__ import annotations

import json
import os
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any, get_args

import pytest
import yaml
from _corpus import EXAMPLES_ROOT, VALID_EXAMS_DIR, VALID_PARSED
from _qti_support import QTI_NS, Evaluator, validation_errors
from typer.testing import CliRunner

import mdq
from mdq import load
from mdq.cli import app
from mdq.convert import (
    EXPORT_FORMATS,
    FORMATS,
    IMPORT_FORMATS,
    dump_question,
    export_question,
    import_question,
    load_question,
)
from mdq.convert._base import load_converter
from mdq.convert._qti import Qti21
from mdq.errors import ConversionError
from mdq.models import Exam, Question
from mdq.types import QuestionType

runner = CliRunner()
SNAPSHOT = Path(__file__).parent / "snapshots" / "convert" / "qti-2.1.json"
UPDATE = os.environ.get("MDQ_UPDATE_SNAPSHOTS") == "1"
QTI_TYPES = set(get_args(QuestionType))


def _question(**fields: Any) -> Question:
    loaded = mdq.load(fields, kind="question")
    assert not [d for d in loaded.diagnostics if d.severity == "error"], loaded.diagnostics
    assert loaded.document is not None
    return loaded.document


def _mc(**extra: Any) -> Question:
    return _question(
        type="multiple-choice",
        id="capital",
        stem="Qual é a capital do Brasil?",
        choices=[{"id": "rio", "text": "Rio de Janeiro"}, {"id": "bsb", "text": "Brasília", "score": 1}],
        **extra,
    )


def _export(question: Question) -> tuple[str, list[str]]:
    converted = dump_question(question, format="qti-2.1")
    assert converted.value is not None, converted.diagnostics
    return converted.value, [d.code for d in converted.diagnostics]


def _root(xml: str) -> ET.Element:
    return ET.fromstring(xml)


def _tag(name: str) -> str:
    return f"{{{QTI_NS}}}{name}"


# ---------------------------------------------------------------------
# Format registry and CLI
# ---------------------------------------------------------------------
def test_format_lists() -> None:
    assert "qti-2.1" in EXPORT_FORMATS
    assert "qti-2.1" not in IMPORT_FORMATS
    assert set(FORMATS) == set(IMPORT_FORMATS) | set(EXPORT_FORMATS)


@pytest.mark.parametrize("format", FORMATS)
def test_format_lists_agree_with_the_capabilities(format: str) -> None:
    converter = load_converter(format)
    assert converter.imports == (format in IMPORT_FORMATS)
    assert converter.exports == (format in EXPORT_FORMATS)


def test_qti_is_an_alias_of_qti_2_1() -> None:
    assert type(load_converter("qti")) is type(load_converter("QTI-2.1"))
    assert _export(_mc())[0] == export_question(_mc(), format="qti")


def test_an_export_only_format_has_no_parser() -> None:
    converter = load_converter("qti-2.1")
    with pytest.raises(NotImplementedError):
        converter.parse("<assessmentItem/>")
    with pytest.raises(NotImplementedError):
        converter.to_mdq(ET.Element("x"), None)  # type: ignore[arg-type]


def test_import_of_qti_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="cannot be imported"):
        load_question("<assessmentItem/>", format="qti-2.1")
    with pytest.raises(ValueError, match="cannot be imported"):
        import_question("<assessmentItem/>", format="qti")


def test_cli_import_of_qti_fails_cleanly(tmp_path: Path) -> None:
    source = tmp_path / "q.xml"
    source.write_text("<assessmentItem/>", encoding="utf-8")
    for name in ("qti-2.1", "qti"):
        result = runner.invoke(app, ["import", str(source), "--format", name])
        assert result.exit_code == 2
        assert "not available" in result.output
        assert "Traceback" not in result.output
    result = runner.invoke(app, ["import", "--help"])
    assert "qti" not in result.output


def test_cli_export_to_qti(tmp_path: Path) -> None:
    source = tmp_path / "q.mdq.md"
    source.write_text(
        "---\nid: capital\n---\n\nQual é a capital?\n\n* [ ] Rio\n* [*] Brasília\n",
        encoding="utf-8",
    )
    for name in ("qti-2.1", "qti"):
        result = runner.invoke(app, ["export", str(source), "--format", name])
        assert result.exit_code == 0, result.output
        assert "<assessmentItem" in result.output
    out = tmp_path / "q.qti"
    result = runner.invoke(app, ["export", str(source), "-o", str(out)])
    assert result.exit_code == 0, result.output
    assert out.read_text(encoding="utf-8").startswith("<?xml")
    assert "qti-2.1" in runner.invoke(app, ["export", "--help"]).output


def test_every_type_is_supported() -> None:
    assert Qti21.supports == QTI_TYPES


# ---------------------------------------------------------------------
# Markdown to XHTML
# ---------------------------------------------------------------------
def _stem_xml(stem: str) -> tuple[ET.Element, list[str]]:
    xml, codes = _export(_mc_with(stem=stem))
    assert validation_errors(xml) == []
    body = _root(xml).find(_tag("itemBody"))
    assert body is not None
    return body, codes


def _mc_with(**fields: Any) -> Question:
    data: dict[str, Any] = {
        "type": "multiple-choice",
        "id": "q",
        "stem": "x",
        "choices": [{"id": "a", "text": "A"}, {"id": "b", "text": "B", "score": 1}],
    }
    return _question(**(data | fields))


def test_text_becomes_xhtml() -> None:
    body, codes = _stem_xml("Uma *ênfase*, **força**, `código` e [link](https://exemplo.org).")
    paragraph = body[0]
    assert paragraph.tag == _tag("p")
    assert [child.tag for child in paragraph] == [_tag(t) for t in ("em", "strong", "code", "a")]
    assert codes == []


def test_code_block_keeps_the_language() -> None:
    body, _ = _stem_xml("Veja:\n\n```python\nprint('é')\n```")
    code = body.find(f"{_tag('pre')}/{_tag('code')}")
    assert code is not None
    assert code.get("class") == "language-python"
    assert code.text == "print('é')\n"


def test_element_outside_the_content_model_is_dropped_with_its_text_kept() -> None:
    body, codes = _stem_xml("Texto <details>escondido</details> e ~~riscado~~.")
    assert "".join(body[0].itertext()) == "Texto escondido e riscado."
    assert codes == ["html-dropped", "html-dropped"]


def test_attribute_outside_the_content_model_is_dropped() -> None:
    body, codes = _stem_xml('<p style="color: red" class="x">Olá</p>')
    assert body[0].attrib == {"class": "x"}
    assert codes == ["html-dropped"]


def test_script_content_is_dropped() -> None:
    body, codes = _stem_xml("Antes\n\n<script>alert(1)</script>\n\nDepois")
    assert "alert" not in "".join(body.itertext())
    assert codes == ["html-dropped"]


def test_table_alignment_is_kept_without_a_warning() -> None:
    body, codes = _stem_xml("| a | b |\n|:-:|--:|\n| 1 | 2 |")
    cells = list(body.iter(_tag("th")))
    assert [c.get("align") for c in cells] == ["center", "right"]
    assert codes == []


def test_loose_inline_html_goes_into_a_paragraph() -> None:
    body, _ = _stem_xml("<span>solto</span>\n\n> citação")
    assert [child.tag for child in body][:2] == [_tag("p"), _tag("blockquote")]
    assert body[1][0].tag == _tag("p")


def test_a_local_image_is_reported_in_a_single_item() -> None:
    _, codes = _stem_xml("![mapa](img/mapa.png) e ![web](https://exemplo.org/a.png)")
    assert codes == ["resource-not-packaged"]


def test_a_single_paragraph_choice_has_no_paragraph() -> None:
    xml, _ = _export(_mc())
    choice = _root(xml).find(f".//{_tag('simpleChoice')}")
    assert choice is not None
    assert len(choice) == 0 and choice.text == "Rio de Janeiro"


# ---------------------------------------------------------------------
# The item
# ---------------------------------------------------------------------
def test_item_skeleton() -> None:
    question = _mc_with(
        id="2024-q1", title="Capitais", locale="pt-BR", weight=2.5, epilogue="Fim.", comment="nota"
    )
    xml, codes = _export(question)
    assert validation_errors(xml) == []
    item = _root(xml)
    assert item.get("identifier") == "q-2024-q1"
    assert item.get("title") == "Capitais"
    assert item.get("{http://www.w3.org/XML/1998/namespace}lang") == "pt-BR"
    assert (item.get("adaptive"), item.get("timeDependent")) == ("false", "false")
    outcomes = {o.get("identifier"): o for o in item.iter(_tag("outcomeDeclaration"))}
    assert set(outcomes) == {"SCORE", "MAXSCORE"}
    maxscore = outcomes["MAXSCORE"].find(f".//{_tag('value')}")
    assert maxscore is not None and maxscore.text == "2.5"
    body = item.find(_tag("itemBody"))
    assert body is not None
    assert [c.tag for c in body] == [_tag("p"), _tag("choiceInteraction"), _tag("p")]
    assert codes == ["metadata-dropped"]


def test_title_falls_back_to_the_id() -> None:
    item = _root(_export(_mc())[0])
    assert item.get("title") == "capital"


def test_identifiers_are_ncnames() -> None:
    question = _question(
        type="multiple-choice",
        id="a b/c",
        stem="x",
        choices=[{"id": "1", "text": "um", "score": 1}, {"id": "2", "text": "dois"}],
    )
    xml, _ = _export(question)
    assert validation_errors(xml) == []
    item = _root(xml)
    assert item.get("identifier") == "a-b-c"
    ids = [c.get("identifier") for c in item.iter(_tag("simpleChoice"))]
    assert ids == ["c-1", "c-2"]


def test_tags_and_meta_are_dropped_as_metadata() -> None:
    question = _mc(tags=["geografia"], meta={"origem": "banco"})
    xml, codes = _export(question)
    assert validation_errors(xml) == []
    assert codes == ["metadata-dropped", "metadata-dropped"]


def test_feedback_and_general_feedback() -> None:
    question = _question(
        type="multiple-choice",
        id="capital",
        stem="Qual é a capital do Brasil?",
        meta={"generalFeedback": "Brasília foi inaugurada em 1960."},
        choices=[
            {"id": "rio", "text": "Rio", "feedback": "Foi a capital até 1960."},
            {"id": "bsb", "text": "Brasília", "score": 1},
        ],
    )
    xml, codes = _export(question)
    assert validation_errors(xml) == []
    assert codes == []
    item = _root(xml)
    assert item.find(_tag("responseProcessing")).get("template") is None  # type: ignore[union-attr]
    shown = [m.get("identifier") for m in item.iter(_tag("modalFeedback"))]
    assert shown == ["fb-rio", "general-feedback"]
    evaluator = Evaluator(xml)
    assert evaluator.feedback_texts(evaluator.run("rio")[1]) == [
        "Foi a capital até 1960.",
        "Brasília foi inaugurada em 1960.",
    ]
    assert evaluator.feedback_texts(evaluator.run("bsb")[1]) == ["Brasília foi inaugurada em 1960."]
    assert evaluator.feedback_texts(evaluator.run(None)[1]) == ["Brasília foi inaugurada em 1960."]


def test_invalid_xml_character_is_an_error() -> None:
    converted = dump_question(_mc_with(stem="a\x0cb"), format="qti-2.1")
    assert converted.value is None
    assert [d.code for d in converted.diagnostics] == ["invalid-xml-character"]
    with pytest.raises(ConversionError):
        export_question(_mc_with(stem="a\x0cb"), format="qti-2.1")


# ---------------------------------------------------------------------
# Templates and explicit response processing
# ---------------------------------------------------------------------
def _template(question: Question) -> str | None:
    processing = _root(_export(question)[0]).find(_tag("responseProcessing"))
    assert processing is not None
    template = processing.get("template")
    return template.rsplit("/", 1)[-1] if template else None


def _ms(grading: str, **extra: Any) -> Question:
    return _question(
        type="multiple-selection",
        id="biomas",
        stem="Marque os biomas do Brasil.",
        grading=grading,
        choices=[
            {"id": "cerrado", "text": "Cerrado", "correct": True},
            {"id": "taiga", "text": "Taiga", "correct": False},
            {"id": "pampa", "text": "Pampa", "correct": True},
        ],
        **extra,
    )


def _tf(grading: str, **extra: Any) -> Question:
    return _question(
        type="true-false",
        id="fatos",
        stem="Julgue.",
        grading=grading,
        choices=[
            {"id": "s1", "text": "A Amazônia fica no Brasil.", "correct": True},
            {"id": "s2", "text": "O Pampa é um deserto.", "correct": False},
        ],
        **extra,
    )


def test_multiple_choice_uses_map_response() -> None:
    assert _template(_mc()) == "map_response"
    assert _template(_mc(weight=3)) == "map_response"


def test_a_template_is_used_only_when_it_gives_the_exact_score() -> None:
    assert _template(_ms("all-or-nothing")) == "match_correct"
    assert _template(_ms("all-or-nothing", weight=2)) is None
    assert _template(_ms("partial")) is None
    assert _template(_ms("symmetric")) is None
    assert _template(_tf("partial")) == "map_response"
    assert _template(_tf("symmetric", weight=2)) == "map_response"
    assert _template(_tf("all-or-nothing")) == "match_correct"
    assert _template(_tf("all-or-nothing", weight=2)) is None
    assert _template(_tf("no-mistakes")) is None


def test_feedback_forces_an_explicit_response_processing() -> None:
    question = _tf("symmetric")
    assert _template(question) == "map_response"
    with_feedback = question.model_copy(
        update={"choices": [question.choices[0].model_copy(update={"feedback": "Sim."}), question.choices[1]]}  # type: ignore[attr-defined]
    )
    assert _template(with_feedback) is None


def test_true_false_is_a_match_interaction() -> None:
    xml, _ = _export(_tf("partial", locale="pt"))
    assert validation_errors(xml) == []
    item = _root(xml)
    interaction = item.find(f".//{_tag('matchInteraction')}")
    assert interaction is not None and interaction.get("maxAssociations") == "2"
    sets = list(interaction)
    assert [c.text for c in sets[1]] == ["Verdadeiro", "Falso"]
    declaration = item.find(_tag("responseDeclaration"))
    assert declaration is not None and declaration.get("baseType") == "directedPair"


def test_no_correct_choice_gives_no_correct_response() -> None:
    question = _question(
        type="multiple-selection",
        id="nenhuma",
        stem="Marque os polos do Brasil.",
        grading="all-or-nothing",
        weight=1,
        choices=[
            {"id": "a", "text": "Norte", "correct": False},
            {"id": "b", "text": "Sul", "correct": False},
        ],
    )
    xml, _ = _export(question)
    assert validation_errors(xml) == []
    assert _root(xml).find(f".//{_tag('correctResponse')}") is None
    evaluator = Evaluator(xml)
    assert evaluator.run([])[0] == 1.0
    assert evaluator.run(["a"])[0] == 0.0


# ---------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------
def _valid_questions() -> list[tuple[str, Question]]:
    questions: list[tuple[str, Question]] = []
    for path in VALID_PARSED:
        if path.is_relative_to(VALID_EXAMS_DIR):
            continue
        document = load(path).document
        if document is not None and not isinstance(document, Exam):
            questions.append((path.relative_to(EXAMPLES_ROOT).as_posix(), document))
    return questions


QUESTIONS = _valid_questions()
SUPPORTED = [(name, q) for name, q in QUESTIONS if q.type in QTI_TYPES]


#: The valid questions that QTI cannot hold, with the code of the error.
EXPECTED_ERRORS = {
    # U+000B is not an XML 1.0 character.
    "valid/multiple-choice/line-separators-in-choice-text.yaml": "invalid-xml-character",
    "valid/essay/form-feed-is-text.yaml": "invalid-xml-character",
}
#: A short answer or a blank with no `accept` pattern that QTI can express: no response could be
#: correct. The patterns are a manual question, a reject list only, or a regex with the `n` flag and an escape that it strips.
_NO_ACCEPT = """
fill-in/open-blank-between-definitions fill-in/open-blank fill-in/reject-only-blank
fill-in/short-answer-blank-lints fill-in/short-answer-blank-unmatchable-regex-escape
short-answer/accept-tag-without-pattern
short-answer/bare-accept-with-reject short-answer/bare-tag-detached-list-epilogue
short-answer/manual short-answer/no-correct-answer short-answer/reject-block-only
short-answer/reject-only
""".split()
EXPECTED_ERRORS |= {f"valid/{name}.yaml": "no-accept" for name in _NO_ACCEPT}


def test_the_corpus_has_each_type() -> None:
    assert {q.type for _, q in SUPPORTED} == QTI_TYPES


@pytest.mark.parametrize(("name", "question"), SUPPORTED, ids=[n for n, _ in SUPPORTED])
def test_every_valid_question_exports_and_validates(name: str, question: Question) -> None:
    converted = dump_question(question, format="qti-2.1")
    if name in EXPECTED_ERRORS:
        assert converted.value is None
        assert [d.code for d in converted.diagnostics if d.severity == "error"] == [
            EXPECTED_ERRORS[name]
        ]
        return
    assert converted.value is not None, converted.diagnostics
    assert [d for d in converted.diagnostics if d.severity == "error"] == []
    assert validation_errors(converted.value) == []
    ET.fromstring(converted.value)


@pytest.mark.parametrize(("name", "question"), SUPPORTED, ids=[n for n, _ in SUPPORTED])
def test_every_modal_feedback_has_its_own_single_identifier_outcome(
    name: str, question: Question
) -> None:
    """TAO shows no feedback of a `multiple` outcome: each has a single identifier one."""
    converted = dump_question(question, format="qti-2.1")
    if converted.value is None:
        return
    item = _root(converted.value)
    outcomes = {o.get("identifier"): o for o in item.iter(_tag("outcomeDeclaration"))}
    used = []
    for modal in item.iter(_tag("modalFeedback")):
        used.append(modal.get("outcomeIdentifier"))
        outcome = outcomes[modal.get("outcomeIdentifier")]
        assert (outcome.get("cardinality"), outcome.get("baseType")) == ("single", "identifier")
        assert modal.get("showHide") == "show"
    assert len(used) == len(set(used)), "two feedbacks share an outcome"
    assert [o for o in outcomes.values() if o.get("cardinality") == "multiple"] == []


def test_snapshot() -> None:
    actual: dict[str, Any] = {}
    for name, question in QUESTIONS:
        converted = dump_question(question, format="qti-2.1")
        entry: dict[str, Any] = {}
        if converted.diagnostics:
            entry["diagnostics"] = [
                " ".join([d.severity, d.code, "/".join(str(p) for p in d.path)]).strip()
                for d in converted.diagnostics
            ]
        if converted.value is not None:
            entry["export"] = converted.value
        actual[name] = entry
    if UPDATE:
        SNAPSHOT.write_text(
            json.dumps(actual, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert sorted(actual) == sorted(expected), "the corpus changed: update the snapshot"
    for name in expected:
        assert actual[name] == expected[name], name


# ---------------------------------------------------------------------
# Grading: the score of `responseProcessing` is the one of mdq-py
# ---------------------------------------------------------------------
GRADING_ROOT = EXAMPLES_ROOT / "grading"
WEIGHTS = (1.0, 2.5)


def _number(value: Any) -> float:
    return float(Fraction(str(value)))


def _cases(name: str) -> list[dict[str, Any]]:
    data = yaml.safe_load((GRADING_ROOT / f"{name}.yaml").read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = data["questions"]
    return cases


def _case_question(type_: str, case: dict[str, Any], weight: float) -> Question:
    key = "score" if type_ == "multiple-choice" else "correct"
    feedback = case.get("feedback", {})
    choices = [
        {
            "id": cid,
            "text": cid,
            **({} if value is None else {key: value}),
            **({"feedback": feedback[cid]} if cid in feedback else {}),
        }
        for cid, value in case["choices"].items()
    ]
    return _question(
        type=type_, id="caso", stem=case["name"], grading=case["grading"], choices=choices,
        weight=weight,
    )  # fmt: skip


def _check(
    question: Question, response: Any, qti_response: Any, expected: float, texts: list[str] | None
) -> None:
    weight = question.weight
    xml, _ = _export(question)
    evaluator = Evaluator(xml)
    score, shown = evaluator.run(qti_response)
    assert score == pytest.approx(expected * weight), (response, xml)
    if texts is not None:
        assert evaluator.feedback_texts(shown) == texts


def _params(name: str) -> list[Any]:
    return [
        pytest.param(case, weight, id=f"{case['grading']}/{case['name']}/w{weight}")
        for case in _cases(name)
        for weight in WEIGHTS
    ]


@pytest.mark.parametrize(("case", "weight"), _params("multiple-choice"))
def test_multiple_choice_score_is_exact(case: dict[str, Any], weight: float) -> None:
    question = _case_question("multiple-choice", case, weight)
    xml, _ = _export(question)
    assert validation_errors(xml) == []
    for response, expected in case["examples"].items():
        if expected == "malformed":
            continue
        texts = None
        if isinstance(expected, dict):
            texts = expected["feedback"]
            expected = expected["score"]
        _check(question, response, str(response), _number(expected), texts)


@pytest.mark.parametrize(("case", "weight"), _params("multiple-selection"))
def test_multiple_selection_score_is_exact(case: dict[str, Any], weight: float) -> None:
    question = _case_question("multiple-selection", case, weight)
    xml, _ = _export(question)
    assert validation_errors(xml) == []
    for example in case["examples"]:
        if example["score"] == "malformed" or "ticks" not in example:
            continue
        ticks = [str(t) for t in example["ticks"]]
        _check(question, ticks, ticks, _number(example["score"]), example.get("feedback"))


@pytest.mark.parametrize(("case", "weight"), _params("true-false"))
def test_true_false_score_is_exact(case: dict[str, Any], weight: float) -> None:
    question = _case_question("true-false", case, weight)
    xml, _ = _export(question)
    assert validation_errors(xml) == []
    sets = _root(xml).find(f".//{_tag('matchInteraction')}")
    assert sets is not None
    true_id, false_id = [c.get("identifier") for c in sets[1]]
    for example in case["examples"]:
        marks = example["marks"]
        if example["score"] == "malformed" or not all(
            v is None or isinstance(v, bool) for v in marks.values()
        ):
            continue
        pairs = [f"{k} {true_id if v else false_id}" for k, v in marks.items() if v is not None]
        _check(question, marks, pairs, _number(example["score"]), example.get("feedback"))


#: The longest `pattern` of the corpus export. A letter takes about 70 characters (a class
#: of the letter and its Latin variants, and the one of the removable code points between
#: letters). The longest literal of the corpus has a phrase of 28 letters and takes 2000, so
#: 3000 leaves room and still fails for a pattern with the compatibility variants or an astral
#: range, which takes 4 KB for one word.
PATTERN_BOUND = 3000


def test_corpus_patterns_are_bmp_only_and_short() -> None:
    patterns: list[tuple[str, str]] = []
    for name, question in SUPPORTED:
        value = dump_question(question, format="qti-2.1").value
        if value is None:
            continue
        for element in ET.fromstring(value.encode("utf-8")).iter():
            if "pattern" in element.attrib:
                patterns.append((name, element.attrib["pattern"]))
    assert patterns
    for name, pattern in patterns:
        assert max(map(ord, pattern)) < 0x10000, name
        assert len(pattern) < PATTERN_BOUND, (name, len(pattern))
