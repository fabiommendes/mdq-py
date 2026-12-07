"""
The QTI 2.1 package (`dump_package`, `export_package`, `mdq export` to a zip):
the manifest against the IMS Content Packaging 1.1 XSD, each item against the
QTI 2.1 XSD, the resources, the metadata and the command line.
"""

from __future__ import annotations

import io
import warnings
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

import pytest
from _corpus import EXAMPLES_ROOT
from _qti_support import manifest_errors, validation_errors
from test_convert_qti import EXPECTED_ERRORS, SUPPORTED
from typer.testing import CliRunner

import mdq
from mdq.cli import app
from mdq.convert import PACKAGE_FORMATS, dump_package, dump_question, export_package
from mdq.errors import ConversionError, ConversionWarning
from mdq.models import Question

runner = CliRunner()
CP = "{http://www.imsglobal.org/xsd/imscp_v1p1}"
LOM = "{http://ltsc.ieee.org/xsd/LOM}"


def _question(**fields: Any) -> Question:
    fields.setdefault("type", "multiple-choice")
    fields.setdefault("stem", "Qual é o maior rio do Brasil?")
    fields.setdefault(
        "choices",
        [{"id": "a", "text": "Amazonas", "score": 1}, {"id": "b", "text": "Tietê", "score": 0}],
    )
    loaded = mdq.load(fields, kind="question")
    assert not [d for d in loaded.diagnostics if d.severity == "error"], loaded.diagnostics
    assert loaded.document is not None
    return loaded.document


def _zip(data: bytes | None) -> zipfile.ZipFile:
    assert data is not None
    return zipfile.ZipFile(io.BytesIO(data))


def _package(*questions: Question, **kwargs: Any) -> zipfile.ZipFile:
    converted = dump_package(list(questions), format="qti-2.1", **kwargs)
    assert converted.value is not None, converted.diagnostics
    return _zip(converted.value)


def _manifest(archive: zipfile.ZipFile) -> ET.Element:
    return ET.fromstring(archive.read("imsmanifest.xml"))


def _resource(archive: zipfile.ZipFile, identifier: str) -> ET.Element:
    for resource in _manifest(archive).iter(f"{CP}resource"):
        if resource.get("identifier") == identifier:
            return resource
    raise AssertionError(identifier)


def _hrefs(resource: ET.Element) -> list[str]:
    return [f.get("href", "") for f in resource.findall(f"{CP}file")]


# ---------------------------------------------------------------------
# Layout and validity
# ---------------------------------------------------------------------
def test_layout_and_validity() -> None:
    archive = _package(_question(id="rio"), _question(id="lago"))
    assert archive.namelist() == ["imsmanifest.xml", "items/lago.xml", "items/rio.xml"]
    assert manifest_errors(archive.read("imsmanifest.xml")) == []
    for name in ("items/lago.xml", "items/rio.xml"):
        assert validation_errors(archive.read(name).decode()) == []
    resource = _resource(archive, "rio")
    assert resource.get("type") == "imsqti_item_xmlv2p1"
    assert resource.get("href") == "items/rio.xml"
    assert _hrefs(resource) == ["items/rio.xml"]


def test_the_zip_is_deterministic() -> None:
    questions = [_question(id="rio", tags=["geo"], author="Ana"), _question(id="lago")]
    first = export_package(questions, format="qti-2.1")
    assert export_package(questions, format="qti") == first
    assert all(i.date_time == (1980, 1, 1, 0, 0, 0) for i in _zip(first).infolist())


def test_duplicate_identifiers_get_a_suffix() -> None:
    archive = _package(_question(id="rio"), _question(id="rio"), _question(id="Rio"))
    assert sorted(archive.namelist()) == [
        "imsmanifest.xml", "items/Rio-3.xml", "items/rio-2.xml", "items/rio.xml",
    ]  # fmt: skip
    root = ET.fromstring(archive.read("items/rio-2.xml"))
    assert root.get("identifier") == "rio-2"
    assert manifest_errors(archive.read("imsmanifest.xml")) == []


# ---------------------------------------------------------------------
# Formats and arguments
# ---------------------------------------------------------------------
def test_package_formats() -> None:
    assert PACKAGE_FORMATS == ("qti-2.1",)


@pytest.mark.parametrize("format", ["gift", "aiken", "moodle-xml", "nope"])
def test_a_format_without_package_is_a_value_error(format: str) -> None:
    with pytest.raises(ValueError):
        dump_package([_question()], format=format)
    with pytest.raises(ValueError):
        export_package([_question()], format=format)


def test_no_question_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="at least one"):
        dump_package([], format="qti-2.1")


def test_base_dir_sequence_must_match() -> None:
    with pytest.raises(ValueError, match="base_dir"):
        dump_package([_question()], format="qti-2.1", base_dir=[Path("."), Path(".")])


# ---------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------
def _bad() -> Question:
    return _question(id="bad", stem="a\x0bb")


def test_an_error_fails_the_whole_package_and_names_the_question() -> None:
    converted = dump_package(
        [_question(id="ok"), _bad(), _bad()], format="qti-2.1"
    )
    assert converted.value is None
    errors = [d for d in converted.diagnostics if d.severity == "error"]
    assert [(d.code, d.path[0]) for d in errors] == [
        ("invalid-xml-character", 1),
        ("invalid-xml-character", 2),
    ]
    with pytest.raises(ConversionError):
        export_package([_bad()], format="qti-2.1")


def test_a_warning_is_emitted_and_strict_raises(tmp_path: Path) -> None:
    question = _question(stem="![x](missing.png)")
    with pytest.warns(ConversionWarning, match="resource-missing|missing.png"):
        export_package([question], format="qti-2.1", base_dir=tmp_path)
    with pytest.raises(ConversionError):
        export_package([question], format="qti-2.1", strict=True, base_dir=tmp_path)


# ---------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------
def test_a_local_image_is_copied_and_rewritten(tmp_path: Path) -> None:
    (tmp_path / "img").mkdir()
    (tmp_path / "img" / "mapa bacia.png").write_bytes(b"PNG")
    question = _question(id="rio", stem="Veja ![mapa](img/mapa%20bacia.png) e ![r](https://x.org/r.png).")
    converted = dump_package([question], format="qti-2.1", base_dir=tmp_path)
    assert converted.diagnostics == []
    archive = _zip(converted.value)
    resources = [n for n in archive.namelist() if n.startswith("resources/")]
    assert len(resources) == 1 and resources[0].endswith("/mapa bacia.png")
    assert archive.read(resources[0]) == b"PNG"
    item = archive.read("items/rio.xml").decode()
    assert 'src="../' + resources[0].replace(" ", "%20") + '"' in item
    assert 'src="https://x.org/r.png"' in item
    assert _hrefs(_resource(archive, "rio")) == ["items/rio.xml", resources[0]]
    assert validation_errors(item) == []
    assert manifest_errors(archive.read("imsmanifest.xml")) == []


def test_the_same_file_is_packaged_once(tmp_path: Path) -> None:
    (tmp_path / "a.png").write_bytes(b"A")
    questions = [_question(id=f"q{i}", stem="![x](a.png)") for i in range(2)]
    archive = _package(*questions, base_dir=tmp_path)
    assert len([n for n in archive.namelist() if n.startswith("resources/")]) == 1


def test_base_dir_per_question(tmp_path: Path) -> None:
    for name, content in (("one", b"1"), ("two", b"2")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.png").write_bytes(content)
    questions = [_question(id="q1", stem="![x](a.png)"), _question(id="q2", stem="![x](a.png)")]
    archive = _package(*questions, base_dir=[tmp_path / "one", tmp_path / "two"])
    contents = sorted(archive.read(n) for n in archive.namelist() if n.startswith("resources/"))
    assert contents == [b"1", b"2"]


def test_a_missing_image_is_a_warning_and_keeps_its_src(tmp_path: Path) -> None:
    converted = dump_package(
        [_question(id="ok"), _question(id="rio", stem="![x](nao-existe.png)")],
        format="qti-2.1",
        base_dir=tmp_path,
    )
    assert [(d.severity, d.code, d.path) for d in converted.diagnostics] == [
        ("warning", "resource-missing", (1, "stem"))
    ]
    assert 'src="nao-existe.png"' in _zip(converted.value).read("items/rio.xml").decode()


def test_a_file_outside_the_base_dir_is_not_packaged(tmp_path: Path) -> None:
    (tmp_path / "secret.png").write_bytes(b"S")
    inner = tmp_path / "inner"
    inner.mkdir()
    for src in ("../secret.png", str(tmp_path / "secret.png")):
        question = _question(stem=f"![x]({src})")
        converted = dump_package([question], format="qti-2.1", base_dir=inner)
        assert [d.code for d in converted.diagnostics] == ["resource-missing"]
        assert [n for n in _zip(converted.value).namelist() if n.startswith("resources/")] == []


def test_a_directory_is_not_a_resource(tmp_path: Path) -> None:
    (tmp_path / "pasta.png").mkdir()
    converted = dump_package([_question(stem="![x](pasta.png)")], format="qti-2.1", base_dir=tmp_path)
    assert [d.code for d in converted.diagnostics] == ["resource-missing"]


def test_a_single_item_still_reports_a_local_image() -> None:
    question = _question(stem="![x](a.png)", tags=["geo"], author="Ana")
    converted = dump_question(question, format="qti-2.1")
    codes = {(d.code, d.path) for d in converted.diagnostics}
    assert ("resource-not-packaged", ("stem",)) in codes
    assert ("metadata-dropped", ("tags",)) in codes
    assert ("metadata-dropped", ("author",)) in codes
    package = dump_package([question], format="qti-2.1")
    assert "resource-not-packaged" not in {d.code for d in package.diagnostics}
    assert "metadata-dropped" not in {d.code for d in package.diagnostics}


# ---------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------
def _with_attachments(**extra: Any) -> Question:
    return _question(
        id="rio",
        attachments=[
            {"name": "dados.csv", "format": "csv", "text": "a,b\n1,2\n"},
            {
                "name": "chuvas.pdf",
                "format": "pdf",
                "origin": "docs/chuvas.pdf",
                "label": "Tabela de chuvas",
            },
        ],
        **extra,
    )


def test_attachments_are_files_and_links(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "chuvas.pdf").write_bytes(b"%PDF")
    converted = dump_package([_with_attachments()], format="qti-2.1", base_dir=tmp_path)
    assert converted.diagnostics == []
    archive = _zip(converted.value)
    files = {n.rsplit("/", 1)[1]: archive.read(n) for n in archive.namelist() if n.startswith("resources/")}
    assert files == {"dados.csv": b"a,b\n1,2\n", "chuvas.pdf": b"%PDF"}
    item = archive.read("items/rio.xml").decode()
    assert validation_errors(item) == []
    links = [
        (a.get("href", ""), a.text)
        for a in ET.fromstring(item).iter("{http://www.imsglobal.org/xsd/imsqti_v2p1}a")
    ]
    assert [t for _, t in links] == ["dados.csv", "Tabela de chuvas"]
    assert all(h.startswith("../resources/") for h, _ in links)
    assert len(_hrefs(_resource(archive, "rio"))) == 3
    assert manifest_errors(archive.read("imsmanifest.xml")) == []


def test_a_missing_attachment_has_no_link(tmp_path: Path) -> None:
    converted = dump_package([_with_attachments()], format="qti-2.1", base_dir=tmp_path)
    assert [(d.code, d.path) for d in converted.diagnostics] == [
        ("resource-missing", (0, "attachments", 1, "origin"))
    ]
    item = _zip(converted.value).read("items/rio.xml").decode()
    assert "chuvas.pdf" not in item and "dados.csv" in item


def test_a_single_item_drops_the_attachments() -> None:
    converted = dump_question(_with_attachments(), format="qti-2.1")
    assert ("field-dropped", ("attachments",)) in {(d.code, d.path) for d in converted.diagnostics}
    assert "<a " not in (converted.value or "")


def test_attachments_on_a_manual_question(tmp_path: Path) -> None:
    question = _question(
        id="ensaio", type="essay", choices=None,
        attachments=[{"name": "d.csv", "format": "csv", "text": "x\n"}],
    )  # fmt: skip
    archive = _package(question, base_dir=tmp_path)
    assert validation_errors(archive.read("items/ensaio.xml").decode()) == []


# ---------------------------------------------------------------------
# LOM metadata
# ---------------------------------------------------------------------
def test_lom_metadata() -> None:
    question = _question(
        id="rio", title="Rios do Brasil", tags=["geografia", "hidrografia"],
        author="Silva, Ana", locale="pt-BR",
    )  # fmt: skip
    archive = _package(question)
    lom = _resource(archive, "rio").find(f"{CP}metadata/{LOM}lom")
    assert lom is not None
    general = lom.find(f"{LOM}general")
    assert general is not None
    title = general.find(f"{LOM}title/{LOM}string")
    assert title is not None and title.text == "Rios do Brasil"
    assert title.get("language") == "pt-BR"
    language = general.find(f"{LOM}language")
    assert language is not None and language.text == "pt-BR"
    assert [k.text for k in general.findall(f"{LOM}keyword/{LOM}string")] == [
        "geografia", "hidrografia",
    ]  # fmt: skip
    entity = lom.find(f"{LOM}lifeCycle/{LOM}contribute/{LOM}entity")
    assert entity is not None and "FN:Silva\\, Ana" in (entity.text or "")
    role = lom.find(f"{LOM}lifeCycle/{LOM}contribute/{LOM}role/{LOM}value")
    assert role is not None and role.text == "author"
    assert manifest_errors(archive.read("imsmanifest.xml")) == []


def test_lom_without_optional_fields() -> None:
    lom = _resource(_package(_question(id="rio")), "rio").find(f"{CP}metadata/{LOM}lom")
    assert lom is not None
    assert lom.find(f"{LOM}lifeCycle") is None
    assert lom.find(f"{LOM}general/{LOM}language") is None
    assert lom.find(f"{LOM}general/{LOM}keyword") is None


# ---------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------
def test_the_corpus_in_one_package() -> None:
    valid = [(n, q) for n, q in SUPPORTED if n not in EXPECTED_ERRORS]
    questions = [q for _, q in valid]
    dirs = [(EXAMPLES_ROOT / n).parent for n, _ in valid]
    converted = dump_package(questions, format="qti-2.1", base_dir=dirs)
    assert converted.value is not None, [d for d in converted.diagnostics if d.severity == "error"]
    archive = _zip(converted.value)
    assert manifest_errors(archive.read("imsmanifest.xml")) == []
    items = [n for n in archive.namelist() if n.startswith("items/")]
    assert len(items) == len(questions)
    for name in items:
        assert validation_errors(archive.read(name).decode()) == []
    listed = {f.get("href") for f in _manifest(archive).iter(f"{CP}file")}
    assert listed == set(archive.namelist()) - {"imsmanifest.xml"}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ConversionWarning)
        assert export_package(questions, format="qti-2.1", base_dir=dirs) == converted.value


def test_a_corpus_question_with_an_error_fails_the_package() -> None:
    errors = [q for n, q in SUPPORTED if n in EXPECTED_ERRORS]
    assert dump_package(errors, format="qti-2.1").value is None


# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------
def _source(tmp_path: Path, name: str, body: str = "") -> Path:
    path = tmp_path / name
    path.write_text(
        f"---\nid: {name.split('.')[0]}\n---\n\nQual é o maior rio? {body}\n\n"
        "* [*] Amazonas\n* [ ] Tietê\n",
        encoding="utf-8",
    )
    return path


def test_cli_several_files_to_a_zip(tmp_path: Path) -> None:
    (tmp_path / "um").mkdir()
    (tmp_path / "dois").mkdir()
    (tmp_path / "um" / "a.png").write_bytes(b"1")
    (tmp_path / "dois" / "a.png").write_bytes(b"2")
    first = _source(tmp_path / "um", "q1.mdq.md", "![x](a.png)")
    second = _source(tmp_path / "dois", "q2.mdq.md", "![x](a.png)")
    out = tmp_path / "banco.zip"
    result = runner.invoke(app, ["export", str(first), str(second), "-o", str(out)])
    assert result.exit_code == 0, result.output
    archive = zipfile.ZipFile(out)
    assert sorted(n for n in archive.namelist() if n.startswith("items/")) == [
        "items/q1.xml", "items/q2.xml",
    ]  # fmt: skip
    contents = sorted(archive.read(n) for n in archive.namelist() if n.startswith("resources/"))
    assert contents == [b"1", b"2"]


def test_cli_one_file_to_a_zip_infers_qti(tmp_path: Path) -> None:
    out = tmp_path / "um.zip"
    result = runner.invoke(app, ["export", str(_source(tmp_path, "q1.mdq.md")), "-o", str(out)])
    assert result.exit_code == 0, result.output
    assert zipfile.ZipFile(out).namelist() == ["imsmanifest.xml", "items/q1.xml"]


def test_cli_diagnostics_name_the_file(tmp_path: Path) -> None:
    first = _source(tmp_path, "q1.mdq.md")
    second = _source(tmp_path, "q2.mdq.md", "![x](falta.png)")
    out = tmp_path / "banco.zip"
    result = runner.invoke(app, ["export", str(first), str(second), "-o", str(out)])
    assert result.exit_code == 0
    assert "[resource-missing]" in result.output and f"{second}/stem" in result.output
    strict = runner.invoke(app, ["export", str(first), str(second), "-o", str(out), "--strict"])
    assert strict.exit_code == 1


def test_cli_one_file_without_output_prints_the_item(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["export", str(_source(tmp_path, "q1.mdq.md")), "--format", "qti-2.1"]
    )
    assert result.exit_code == 0
    assert result.output.startswith('<?xml version="1.0"')
    assert "<assessmentItem" in result.output


def test_cli_several_files_without_output_is_a_usage_error(tmp_path: Path) -> None:
    files = [str(_source(tmp_path, f"q{i}.mdq.md")) for i in (1, 2)]
    for extra in ([], ["--format", "qti-2.1"]):
        result = runner.invoke(app, ["export", *files, *extra])
        assert result.exit_code == 2
        assert "-o" in result.output


def test_cli_several_files_with_a_format_without_package(tmp_path: Path) -> None:
    files = [str(_source(tmp_path, f"q{i}.mdq.md")) for i in (1, 2)]
    result = runner.invoke(app, ["export", *files, "--format", "gift", "-o", str(tmp_path / "x.txt")])
    assert result.exit_code == 2
    assert "package" in result.output
    assert not (tmp_path / "x.txt").exists()


def test_cli_a_package_with_an_error_writes_nothing(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mdq.md"
    bad.write_text("---\nid: bad\n---\n\nUm\x0bdois?\n\n* [*] a\n* [ ] b\n", encoding="utf-8")
    out = tmp_path / "x.zip"
    result = runner.invoke(app, ["export", str(_source(tmp_path, "q1.mdq.md")), str(bad), "-o", str(out)])
    assert result.exit_code == 1
    assert "invalid-xml-character" in result.output
    assert not out.exists()


def test_cli_an_unwritable_output_is_a_usage_error(tmp_path: Path) -> None:
    out = tmp_path / "nao" / "existe" / "x.zip"
    result = runner.invoke(app, ["export", str(_source(tmp_path, "q1.mdq.md")), "-o", str(out)])
    assert result.exit_code == 2


def test_cli_uses_the_file_stem_when_the_question_has_no_id(tmp_path: Path) -> None:
    body = "Qual é a capital?\n\n* [ ] Rio\n* [*] Brasília\n"
    first = tmp_path / "capital.mdq.md"
    second = tmp_path / "2 rio.mdq.md"
    named = tmp_path / "named.mdq.md"
    first.write_text(body, encoding="utf-8")
    second.write_text(body, encoding="utf-8")
    named.write_text("---\nid: dado\n---\n\n" + body, encoding="utf-8")
    result = runner.invoke(app, ["export", str(first), "--format", "qti-2.1"])
    assert result.exit_code == 0, result.output
    assert 'identifier="capital"' in result.output
    out = tmp_path / "banco.zip"
    result = runner.invoke(app, ["export", str(first), str(second), str(named), "-o", str(out)])
    assert result.exit_code == 0, result.output
    items = sorted(n for n in zipfile.ZipFile(out).namelist() if n.startswith("items/"))
    assert items == ["items/capital.xml", "items/dado.xml", "items/q-2-rio.xml"]
