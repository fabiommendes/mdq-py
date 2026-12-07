"""
Test support for the QTI 2.1 export: validation against the official XSD and a
minimal evaluator of `responseProcessing`.

The XSD of QTI 2.1 is not vendored: its license lets 1EdTech members and
registered implementers redistribute it, not everyone. The tests download it
once into `tests/.qti-xsd/` (ignored by git) and skip when they cannot.
The schemas it imports for MathML, XInclude and APIP are replaced by stubs
that declare only the elements QTI refers to, so the validation does not
check embedded MathML.
"""

from __future__ import annotations

import json
import math
import re
import urllib.request
import xml.etree.ElementTree as ET
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

QTI_NS = "http://www.imsglobal.org/xsd/imsqti_v2p1"
CACHE = Path(__file__).parent / ".qti-xsd"
SOURCES = {
    "imsqti_v2p1.xsd": "https://www.imsglobal.org/xsd/qti/qtiv2p1/imsqti_v2p1.xsd",
    "xml.xsd": "https://www.imsglobal.org/xsd/w3/2001/xml.xsd",
}
#: Namespace, local file and element declared by each stub.
STUBS = {
    "http://www.w3.org/2001/XInclude": ("xinclude.xsd", "include"),
    "http://www.w3.org/1998/Math/MathML": ("mathml.xsd", "math"),
    "http://www.imsglobal.org/xsd/apip/apipv1p0/imsapip_qtiv1p0": (
        "apip.xsd",
        "apipAccessibility",
    ),
}


def _download() -> Path:
    CACHE.mkdir(exist_ok=True)
    for name, url in SOURCES.items():
        target = CACHE / name
        if not target.exists():
            with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
                target.write_bytes(response.read())
    text = (CACHE / "imsqti_v2p1.xsd").read_text(encoding="utf-8")
    files = {"http://www.w3.org/XML/1998/namespace": "xml.xsd"}
    for namespace, (filename, element) in STUBS.items():
        files[namespace] = filename
        (CACHE / filename).write_text(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
            f'targetNamespace="{namespace}" elementFormDefault="qualified">'
            f'<xs:element name="{element}"/></xs:schema>',
            encoding="utf-8",
        )
    for namespace, filename in files.items():
        text = re.sub(
            rf'(<xs:import namespace\s*=\s*"{re.escape(namespace)}"\s+schemaLocation\s*=\s*)"[^"]*"',
            rf'\1"{filename}"',
            text,
        )
    patched = CACHE / "patched.xsd"
    patched.write_text(text, encoding="utf-8")
    return patched


CP_SOURCE = "https://www.imsglobal.org/xsd/imscp_v1p1.xsd"
_schema: Any = None
_cp_schema: Any = None


def qti_schema() -> Any:
    """The `lxml` XML schema of QTI 2.1, or skip the test if it cannot be had."""
    global _schema
    if _schema is None:
        etree = pytest.importorskip("lxml.etree")
        try:
            path = _download()
        except OSError as exc:
            pytest.skip(f"cannot download the QTI 2.1 XSD: {exc}")
        _schema = etree.XMLSchema(etree.parse(str(path)))
    return _schema


def validation_errors(xml: str) -> list[str]:
    """The XSD errors of the `assessmentItem` in `xml`: empty if it is valid."""
    from lxml import etree

    schema = qti_schema()
    document = etree.fromstring(xml.encode("utf-8"))
    if schema.validate(document):
        return []
    return [f"line {e.line}: {e.message}" for e in schema.error_log]


def cp_schema() -> Any:
    """
    The `lxml` XML schema of IMS Content Packaging 1.1, or skip the test if it
    cannot be had. It is in the cache of the QTI schema. The `metadata` of the
    manifest holds any namespace, so the LOM inside is not validated.
    """
    global _cp_schema
    if _cp_schema is None:
        etree = pytest.importorskip("lxml.etree")
        try:
            qti_schema()  # downloads xml.xsd
            target = CACHE / "imscp_v1p1.xsd"
            if not target.exists():
                with urllib.request.urlopen(CP_SOURCE, timeout=60) as response:  # noqa: S310
                    target.write_bytes(response.read())
        except OSError as exc:
            pytest.skip(f"cannot download the IMS CP 1.1 XSD: {exc}")
        text = target.read_text(encoding="utf-8").replace(
            "http://www.w3.org/2001/xml.xsd", "xml.xsd"
        )
        patched = CACHE / "imscp-patched.xsd"
        patched.write_text(text, encoding="utf-8")
        _cp_schema = etree.XMLSchema(etree.parse(str(patched)))
    return _cp_schema


def manifest_errors(xml: str | bytes) -> list[str]:
    """The XSD errors of the `imsmanifest.xml` in `xml`: empty if it is valid."""
    from lxml import etree

    schema = cp_schema()
    document = etree.fromstring(xml.encode("utf-8") if isinstance(xml, str) else xml)
    if schema.validate(document):
        return []
    return [f"line {e.line}: {e.message}" for e in schema.error_log]


# ---------------------------------------------------------------------
# Response processing
# ---------------------------------------------------------------------
type Value = None | str | float | bool | list[Any]


class Ordered(list[Any]):
    """An ordered container: unlike a multiple one, its order takes part in `match`."""


class _Declaration:
    """A `responseDeclaration`: its correct value and its mapping."""

    def __init__(self, element: ET.Element) -> None:
        self.base_type = element.get("baseType", "")
        self.ordered = element.get("cardinality") == "ordered"
        self.multiple = element.get("cardinality") in ("multiple", "ordered")
        holder = element.find(f"{{{QTI_NS}}}correctResponse")
        self.correct: Value = None
        if holder is not None:
            values: list[Any] = [self._convert(v.text or "") for v in holder]
            self.correct = (
                Ordered(values) if self.ordered else values if self.multiple else values[0]
            )
        self.mapping: dict[str, float] = {}
        self.default = 0.0
        mapping = element.find(f"{{{QTI_NS}}}mapping")
        if mapping is not None:
            self.default = float(mapping.get("defaultValue", "0"))
            self.mapping = {
                e.get("mapKey", ""): float(e.get("mappedValue", "0")) for e in mapping
            }

    def _convert(self, text: str) -> Any:
        return float(text) if self.base_type in ("float", "integer") else text


def _local(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _equal(a: Value, b: Value) -> bool:
    if isinstance(a, Ordered) or isinstance(b, Ordered):
        return list(a) == list(b) if isinstance(a, list) and isinstance(b, list) else False
    if isinstance(a, list) and isinstance(b, list):
        return sorted(map(str, a)) == sorted(map(str, b))
    return a == b


_CATEGORY_RE = re.compile(r"(?<!\\)((?:\\\\)*)\\p\{Mn\}")


@cache
def _marks() -> str:
    """The body of a class with the `nonspacing` table, which is `\\p{Mn}` of Unicode 18."""
    return "".join(
        f"{re.escape(chr(first))}-{re.escape(chr(last))}"
        for first, last in json.loads(
            resources.files("mdq").joinpath("inexact-tables.json").read_text("utf-8")
        )["nonspacing"]
    )


def python_pattern(pattern: str) -> str:
    """
    An XML Schema pattern as a Python one. The exporter writes `\\p{Mn}` only
    inside a class: it becomes the members of `nonspacing`, the table of the same
    Unicode version. (`re` has no categories and the `\\p` of the `regex` module
    would follow the Unicode of the platform.)
    """
    return _CATEGORY_RE.sub(lambda found: found.group(1) + _marks(), pattern)


class Evaluator:
    """
    Evaluates the `responseProcessing` of an item for one response.

    It knows the expressions the exporter writes and the two standard
    templates, and nothing else: another expression is an error, so the
    test fails when the exporter starts to write one.
    """

    def __init__(self, xml: str) -> None:
        self.root = ET.fromstring(xml)
        #: Per response identifier: base type, correct value, mapping and its default.
        self.declarations: dict[str, _Declaration] = {}
        for element in self.root.findall(f"{{{QTI_NS}}}responseDeclaration"):
            self.declarations[element.get("identifier", "")] = _Declaration(element)
        self.defaults: dict[str, float] = {}
        for element in self.root.findall(f"{{{QTI_NS}}}outcomeDeclaration"):
            value = element.find(f".//{{{QTI_NS}}}value")
            if element.get("baseType") == "float" and value is not None:
                self.defaults[element.get("identifier", "")] = float(value.text or "0")
        self.outcomes: dict[str, Value] = {}
        self.responses: dict[str, Value] = {}

    def _find(self, tag: str) -> ET.Element:
        found = self.root.find(f"{{{QTI_NS}}}{tag}")
        assert found is not None, tag
        return found

    # -- public --
    def run(self, response: Value | dict[str, Value]) -> tuple[float, list[str]]:
        """
        The `SCORE` and the identifiers of the `modalFeedback` shown for `response`: the value of
        the only response, or a dict from response identifier to value for an
        item with several. An empty text or list is no response (null).
        """
        if isinstance(response, dict):
            given = response
        else:
            assert len(self.declarations) == 1, "give a response for each identifier"
            given = {next(iter(self.declarations)): response}
        self.responses = {
            name: None
            if value in ([], "")
            else Ordered(value)
            if self.declarations[name].ordered
            else value
            for name, value in given.items()
        }
        self.outcomes = {"SCORE": 0.0, **self.defaults}
        processing = self._find("responseProcessing")
        template = processing.get("template")
        if template is not None:
            self._template(template.rsplit("/", 1)[-1])
        else:
            for statement in processing:
                self._statement(statement)
        score = self.outcomes["SCORE"]
        assert isinstance(score, float)
        shown = [
            modal.get("identifier", "")
            for modal in self.root.iter(f"{{{QTI_NS}}}modalFeedback")
            if self.outcomes.get(modal.get("outcomeIdentifier", "")) == modal.get("identifier")
        ]
        return score, shown

    def feedback_texts(self, identifiers: list[str]) -> list[str]:
        """The text of each `modalFeedback` shown, in the order of the item."""
        texts = []
        for modal in self.root.iter(f"{{{QTI_NS}}}modalFeedback"):
            if modal.get("identifier") in identifiers:
                texts.append("".join(modal.itertext()).strip())
        return texts

    # -- internals --
    def _template(self, name: str) -> None:
        declaration = next(iter(self.declarations.values()))
        response = next(iter(self.responses.values()))
        if name == "match_correct":
            self.outcomes["SCORE"] = 1.0 if _equal(response, declaration.correct) else 0.0
        elif name == "map_response":
            self.outcomes["SCORE"] = self._map_response(next(iter(self.declarations)))
        else:
            raise AssertionError(f"unknown template {name}")

    def _statement(self, element: ET.Element) -> None:
        match _local(element):
            case "setOutcomeValue":
                value = self._expr(element[0])
                identifier = element.get("identifier", "")
                if identifier == "SCORE":
                    assert isinstance(value, float), value
                self.outcomes[identifier] = value
            case "responseCondition":
                for branch in element:
                    if _local(branch) == "responseElse":
                        for statement in branch:
                            self._statement(statement)
                        break
                    if self._expr(branch[0]) is True:
                        for statement in list(branch)[1:]:
                            self._statement(statement)
                        break
            case other:
                raise AssertionError(f"unknown statement {other}")

    def _map_response(self, identifier: str) -> float:
        # QTI 2.1 leaves `mapResponse` of a null response to the engine: read it as 0.
        response = self.responses[identifier]
        if response is None:
            return 0.0
        declaration = self.declarations[identifier]
        values = response if isinstance(response, list) else [response]
        return sum(
            declaration.mapping.get(str(v), declaration.default) for v in dict.fromkeys(values)
        )

    def _expr(self, element: ET.Element) -> Value:
        tag = _local(element)
        args = [self._expr(child) for child in element]
        match tag:
            case "baseValue":
                text = element.text or ""
                match element.get("baseType"):
                    case "float":
                        return float(text)
                    case "boolean":
                        return text == "true"
                    case "integer":
                        return float(int(text))
                    case _:
                        return text
            case "variable":
                identifier = element.get("identifier", "")
                if identifier in self.responses:
                    return self.responses[identifier]
                return self.outcomes[identifier]
            case "correct":
                return self.declarations[element.get("identifier", "")].correct
            case "isNull":
                return args[0] is None
            case "match":
                return None if None in args else _equal(args[0], args[1])
            case "member":
                if None in args:
                    return None
                container = args[1]
                assert isinstance(container, list)
                return args[0] in container
            case "not":
                return None if args[0] is None else not args[0]
            case "and":
                if False in args:
                    return False
                return None if None in args else True
            case "or":
                if True in args:
                    return True
                return None if None in args else False
            case "sum":
                return None if None in args else float(sum(a for a in args if isinstance(a, float)))
            case "multiple":
                items: list[Any] = []
                for arg in args:
                    if isinstance(arg, list):
                        items.extend(arg)
                    elif arg is not None:
                        items.append(arg)
                return items or None
            case "ordered":
                return Ordered(a for a in args if a is not None) or None
            case "index":
                container = args[0]
                position = int(element.get("n", "0"))
                if container is None or not 1 <= position <= len(container):  # type: ignore[arg-type]
                    return None
                return container[position - 1]  # type: ignore[index]
            case "containerSize":
                return float(len(args[0])) if isinstance(args[0], list) else 0.0
            case "mapResponse":
                return self._map_response(element.get("identifier", ""))
            case "gt" | "gte" | "lt" | "lte":
                if None in args:
                    return None
                a, b = float(args[0]), float(args[1])  # type: ignore[arg-type]
                return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[tag]
            case "equal":
                assert element.get("toleranceMode", "exact") == "exact", "only exact is emitted"
                return None if None in args else args[0] == args[1]
            case "stringMatch":
                if None in args:
                    return None
                a, b = str(args[0]), str(args[1])
                assert element.get("substring") == "false"
                if element.get("caseSensitive") == "false":
                    a, b = a.casefold(), b.casefold()
                return a == b
            case "patternMatch":
                return (
                    None
                    if args[0] is None
                    else re.fullmatch(python_pattern(element.get("pattern", "")), str(args[0]))
                    is not None
                )
            case "divide" | "product":
                if None in args:
                    return None
                numbers = [float(a) for a in args]  # type: ignore[arg-type]
                return numbers[0] / numbers[1] if tag == "divide" else math.prod(numbers)
            case other:
                raise AssertionError(f"unknown expression {other}")
