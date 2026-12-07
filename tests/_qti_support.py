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

import re
import urllib.request
import xml.etree.ElementTree as ET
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


_schema: Any = None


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


# ---------------------------------------------------------------------
# Response processing
# ---------------------------------------------------------------------
type Value = None | str | float | bool | list[Any]


def _local(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _equal(a: Value, b: Value) -> bool:
    if isinstance(a, list) and isinstance(b, list):
        return sorted(map(str, a)) == sorted(map(str, b))
    return a == b


class Evaluator:
    """
    Evaluates the `responseProcessing` of an item for one response.

    It knows the expressions the exporter writes and the two standard
    templates, and nothing else: another expression is an error, so the
    test fails when the exporter starts to write one.
    """

    def __init__(self, xml: str) -> None:
        self.root = ET.fromstring(xml)
        self.declaration = self._find("responseDeclaration")
        self.correct: Value = self._values(self.declaration, "correctResponse")
        self.mapping: dict[str, float] = {}
        mapping = self.declaration.find(f"{{{QTI_NS}}}mapping")
        self.default = 0.0
        if mapping is not None:
            self.default = float(mapping.get("defaultValue", "0"))
            self.mapping = {
                e.get("mapKey", ""): float(e.get("mappedValue", "0")) for e in mapping
            }
        self.multiple = self.declaration.get("cardinality") == "multiple"
        self.outcomes: dict[str, Value] = {}
        self.response: Value = None

    def _find(self, tag: str) -> ET.Element:
        found = self.root.find(f"{{{QTI_NS}}}{tag}")
        assert found is not None, tag
        return found

    def _values(self, parent: ET.Element, tag: str) -> Value:
        holder = parent.find(f"{{{QTI_NS}}}{tag}")
        if holder is None:
            return None
        values = [v.text or "" for v in holder]
        return values if self.declaration.get("cardinality") == "multiple" else values[0]

    # -- public --
    def run(self, response: Value) -> tuple[float, list[str]]:
        """The `SCORE` and the identifiers in `FEEDBACK` for `response`."""
        self.response = response if response != [] else None
        self.outcomes = {"SCORE": 0.0, "FEEDBACK": None}
        processing = self._find("responseProcessing")
        template = processing.get("template")
        if template is not None:
            self._template(template.rsplit("/", 1)[-1])
        else:
            for statement in processing:
                self._statement(statement)
        score = self.outcomes["SCORE"]
        assert isinstance(score, float)
        feedback = self.outcomes["FEEDBACK"]
        return score, feedback if isinstance(feedback, list) else []

    def feedback_texts(self, identifiers: list[str]) -> list[str]:
        """The text of each `modalFeedback` shown, in the order of the item."""
        texts = []
        for modal in self.root.iter(f"{{{QTI_NS}}}modalFeedback"):
            if modal.get("identifier") in identifiers:
                texts.append("".join(modal.itertext()).strip())
        return texts

    # -- internals --
    def _template(self, name: str) -> None:
        if name == "match_correct":
            self.outcomes["SCORE"] = 1.0 if _equal(self.response, self.correct) else 0.0
        elif name == "map_response":
            self.outcomes["SCORE"] = self._map_response()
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

    def _map_response(self) -> float:
        # QTI 2.1 leaves `mapResponse` of a null response to the engine: read it as 0.
        if self.response is None:
            return 0.0
        values = self.response if isinstance(self.response, list) else [self.response]
        return sum(self.mapping.get(str(v), self.default) for v in dict.fromkeys(values))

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
                    case _:
                        return text
            case "variable":
                identifier = element.get("identifier")
                if identifier == "RESPONSE":
                    return self.response
                return self.outcomes[identifier or ""]
            case "correct":
                return self.correct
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
            case "mapResponse":
                return self._map_response()
            case other:
                raise AssertionError(f"unknown expression {other}")
