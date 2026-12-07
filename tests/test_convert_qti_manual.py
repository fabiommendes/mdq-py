"""
The QTI 2.1 export of the questions that a human scores (essay, upload and
code): the interaction, the `rubricBlock` of the scorer and each diagnostic.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

import mdq
from _qti_support import QTI_NS, validation_errors
from mdq.convert import dump_question
from mdq.models import Question


def _tag(name: str) -> str:
    return f"{{{QTI_NS}}}{name}"


def _question(type_: str, **fields: Any) -> Question:
    loaded = mdq.load({"type": type_, "id": "q", "stem": "Responda.", **fields}, kind="question")
    assert not [d for d in loaded.diagnostics if d.severity == "error"], loaded.diagnostics
    assert loaded.document is not None
    return loaded.document


def _export(question: Question) -> tuple[ET.Element, list[str]]:
    converted = dump_question(question, format="qti-2.1")
    assert converted.value is not None, converted.diagnostics
    assert validation_errors(converted.value) == []
    return ET.fromstring(converted.value), [d.code for d in converted.diagnostics]


def _one(root: ET.Element, name: str) -> ET.Element:
    found = root.find(f".//{_tag(name)}")
    assert found is not None, name
    return found


def test_essay_has_no_score_and_a_scorer_key() -> None:
    root, codes = _export(_question("essay", answerKey="A fotossíntese converte luz em açúcar."))
    assert _one(root, "extendedTextInteraction").get("format") == "plain"
    assert root.find(_tag("responseProcessing")) is None
    rubric = _one(root, "rubricBlock")
    assert rubric.get("view") == "scorer"
    assert "".join(rubric.itertext()) .strip() == "A fotossíntese converte luz em açúcar."
    assert codes == []


def test_essay_content_is_the_format_of_the_box() -> None:
    formats = {
        content: _one(_export(_question("essay", content=content))[0], "extendedTextInteraction").get("format")
        for content in ("text", "plain", "code")
    }
    assert formats == {"text": "plain", "plain": "plain", "code": "preformatted"}


def test_essay_highlight_is_dropped() -> None:
    _, codes = _export(_question("essay", content="code", highlight="python"))
    assert codes == ["field-dropped"]


def test_upload_one_extension_is_a_mime_type() -> None:
    root, codes = _export(_question("upload", extensions=[".pdf"]))
    interaction = _one(root, "uploadInteraction")
    assert interaction.get("type") == "application/pdf"
    assert _one(root, "responseDeclaration").get("baseType") == "file"
    assert codes == []


def test_upload_extensions_of_the_same_type_are_one_type() -> None:
    root, codes = _export(_question("upload", extensions=[".jpg", ".jpeg"]))
    assert _one(root, "uploadInteraction").get("type") == "image/jpeg"
    assert codes == []


def test_upload_ambiguous_extensions_are_dropped() -> None:
    for extensions in ([".pdf", ".png"], [".py"]):
        root, codes = _export(_question("upload", extensions=extensions))
        assert _one(root, "uploadInteraction").get("type") is None
        assert codes == ["field-dropped"]


def test_upload_files_and_size_are_reported() -> None:
    _, codes = _export(_question("upload", maxFiles=3, maxSize="2MB"))
    assert codes == ["field-dropped", "field-dropped"]


def test_code_has_no_tests_and_a_scorer_rubric() -> None:
    question = _question(
        "code",
        language="python",
        tests=[{"format": "py", "text": "def test_a():\n    assert True\n"}],
        rubric=[
            {"value": 2, "binding": "manual", "text": "Nomes claros"},
            {"value": -1, "binding": "manual", "text": "Sem comentários"},
        ],
        answerKey="```python\nx = 1\n```",
    )
    root, codes = _export(question)
    assert _one(root, "extendedTextInteraction").get("format") == "preformatted"
    assert root.find(_tag("responseProcessing")) is None
    rubric = _one(root, "rubricBlock")
    text = " ".join("".join(rubric.itertext()).split())
    assert "x = 1" in text and "[+2] Nomes claros" in text and "[-1] Sem comentários" in text
    assert codes == ["field-dropped", "automation-dropped"]


def test_code_template_of_one_line_is_the_placeholder() -> None:
    root, codes = _export(_question("code", template="```python\n# escreva aqui\n```"))
    assert _one(root, "extendedTextInteraction").get("placeholderText") == "# escreva aqui"
    assert codes == []


def test_code_template_of_many_lines_follows_the_stem() -> None:
    root, codes = _export(_question("code", template="```python\ndef f(x):\n    ...\n```"))
    interaction = _one(root, "extendedTextInteraction")
    assert interaction.get("placeholderText") is None
    body = _one(root, "itemBody")
    assert [child.tag for child in body] == [_tag("p"), _tag("pre"), _tag("extendedTextInteraction")]
    assert "def f(x):\n    ..." in "".join(_one(body, "pre").itertext())
    assert codes == ["field-dropped"]


def test_code_rubric_feedback_is_dropped() -> None:
    _, codes = _export(
        _question("code", rubric=[{"value": 1, "binding": "manual", "text": "Claro", "feedback": "Bom."}])
    )
    assert codes == ["field-dropped"]
