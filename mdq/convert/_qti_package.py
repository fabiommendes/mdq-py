"""
The QTI 2.1 package: a zip with an IMS Content Package 1.1 manifest, one
`assessmentItem` file per question and the files the questions use.

Layout:

    imsmanifest.xml
    items/<identifier>.xml
    resources/<digest>/<file name>

A resource is in a folder named by a digest of its content, so two questions
that use the same file share one copy, and two files with the same name do
not collide. The zip is deterministic: fixed timestamps, sorted entries.
"""

from __future__ import annotations

import hashlib
import io
import os
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

from ..errors import ConversionError
from ..models import Question
from ._base import Report
from ._qti import encode_item, item_identifier, render_item
from ._qti_xhtml import is_local_reference

__all__ = ["build_package"]

CP_NS = "http://www.imsglobal.org/xsd/imscp_v1p1"
LOM_NS = "http://ltsc.ieee.org/xsd/LOM"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
CP_SCHEMA_LOCATION = (
    f"{CP_NS} http://www.imsglobal.org/xsd/qti/qtiv2p1/qtiv2p1_imscpv1p2_v1p0.xsd"
)
ITEM_TYPE = "imsqti_item_xmlv2p1"
MANIFEST = "imsmanifest.xml"

#: The timestamp of every zip entry: the first one a zip can hold.
_EPOCH = (1980, 1, 1, 0, 0, 0)

type Path_ = tuple[str | int, ...]


def build_package(
    questions: Sequence[Question], base_dirs: Sequence[Path], report: Report
) -> bytes | None:
    """
    The bytes of the package of `questions`, or `None` if a question has an error.

    Every diagnostic goes to `report`, under the index of its question. An
    error of a question does not stop the others: the report has them all.

    Args:
        questions: The questions, in order.
        base_dirs: The directory that the local files of each question are
            relative to. One for each question.
        report: Where to report.
    """
    files: dict[str, bytes] = {}
    items: list[_Entry] = []
    taken: set[str] = set()
    failed = False
    for index, (question, base_dir) in enumerate(zip(questions, base_dirs, strict=True)):
        with report.under(index):
            try:
                items.append(_pack_question(question, base_dir, report, files, taken))
            except ConversionError:
                failed = True
    if failed:
        return None
    for item in items:
        files[item.path] = item.data
    files[MANIFEST] = _manifest(items)
    return _zip(files)


class _Entry:
    """A question packed: its item file, the resources it uses and its metadata."""

    def __init__(
        self, identifier: str, path: str, data: bytes, question: Question, uses: list[str]
    ) -> None:
        self.identifier = identifier
        self.path = path
        self.data = data
        self.question = question
        self.uses = uses


def _pack_question(
    question: Question, base_dir: Path, report: Report, files: dict[str, bytes], taken: set[str]
) -> _Entry:
    identifier = _unique(item_identifier(question), taken)
    uses: dict[str, None] = {}  # an ordered set

    def pack(name: str, data: bytes) -> str:
        path = _resource_path(name, data)
        files[path] = data
        uses[path] = None
        return path

    def rewrite(src: str, path: Path_) -> str:
        if not is_local_reference(src):
            return src
        found = _read_local(base_dir, unquote(urlsplit(src).path), "image", report, path)
        if found is None:
            return src
        name, data = found
        return "../" + quote(pack(name, data))

    links: list[tuple[str, str]] = []
    for index, attachment in enumerate(question.attachments or ()):
        if attachment.text is not None:
            data = attachment.text.encode("utf-8")
        elif attachment.origin is not None and not is_local_reference(attachment.origin):
            links.append((attachment.origin, str(attachment.label or attachment.name)))
            continue
        else:
            assert attachment.origin is not None
            found = _read_local(
                base_dir, attachment.origin, "attachment", report, ("attachments", index, "origin")
            )
            if found is None:
                continue
            data = found[1]
        links.append(
            ("../" + quote(pack(attachment.name, data)), str(attachment.label or attachment.name))
        )

    root = encode_item(
        question,
        report,
        identifier=identifier,
        rewrite_src=rewrite,
        in_package=True,
        attachment_links=links,
    )
    return _Entry(
        identifier, f"items/{identifier}.xml", render_item(root).encode("utf-8"), question,
        list(uses),
    )  # fmt: skip


def _unique(identifier: str, taken: set[str]) -> str:
    """`identifier`, or the first of `-2`, `-3`... added to it that no other item has.
    File systems that ignore case would merge two names that differ only by case."""
    candidate, number = identifier, 2
    while candidate.casefold() in taken:
        candidate = f"{identifier}-{number}"
        number += 1
    taken.add(candidate.casefold())
    return candidate


def _resource_path(name: str, data: bytes) -> str:
    return f"resources/{hashlib.sha256(data).hexdigest()[:16]}/{name}"


def _read_local(
    base_dir: Path, reference: str, what: str, report: Report, path: Path_
) -> tuple[str, bytes] | None:
    """
    The file name and the content of the local file `reference`, relative to
    `base_dir`; `None`, with the warning `resource-missing`, if there is no
    such file, it cannot be read, or it is outside `base_dir`.
    """
    name = PurePosixPath(reference).name
    root = base_dir.resolve()
    problem = None
    if not name:
        problem = "it has no file name"
    elif os.path.isabs(reference):
        problem = "an absolute path is not packaged"
    else:
        target = (root / reference).resolve()
        if not target.is_relative_to(root):
            problem = f"it is outside {root}"
        elif not target.is_file():
            problem = "there is no such file"
        else:
            try:
                return name, target.read_bytes()
            except OSError as exc:
                problem = f"it cannot be read ({exc.strerror or exc})"
    report.warning(
        "resource-missing",
        f"the {what} {reference!r} is not in the package: {problem}",
        path,
    )
    return None


# ---------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------
def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    element = ET.SubElement(parent, tag, attrs)
    element.text = text
    return element


def _manifest(items: list[_Entry]) -> bytes:
    """
    The `imsmanifest.xml`. ElementTree cannot write a default namespace next to
    attributes with no namespace, so the namespaces are attributes written as
    they are.
    """
    digest = hashlib.sha256("\n".join(i.identifier for i in items).encode()).hexdigest()[:16]
    root = ET.Element(
        "manifest",
        {
            "xmlns": CP_NS,
            "xmlns:xsi": XSI_NS,
            "xsi:schemaLocation": CP_SCHEMA_LOCATION,
            "identifier": f"manifest-{digest}",
        },
    )
    metadata = _sub(root, "metadata")
    _sub(metadata, "schema", "IMS Content")
    _sub(metadata, "schemaversion", "1.1.4")
    _sub(root, "organizations")
    resources = _sub(root, "resources")
    for item in items:
        resource = _sub(resources, "resource", identifier=item.identifier, type=ITEM_TYPE,
                        href=item.path)  # fmt: skip
        _lom(resource, item)
        _sub(resource, "file", href=item.path)
        for path in item.uses:
            _sub(resource, "file", href=path)
    ET.indent(root)
    text = ET.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + text + "\n").encode("utf-8")


def _lom(resource: ET.Element, item: _Entry) -> None:
    """The LOM metadata of an item: title, language and keywords, and the author."""
    question = item.question
    lom = ET.Element("lom", {"xmlns": LOM_NS})
    general = _sub(lom, "general")
    title = _sub(general, "title")
    _sub(title, "string", question.title or question.id or item.identifier,
         **({"language": question.locale} if question.locale else {}))  # fmt: skip
    if question.locale:
        _sub(general, "language", question.locale)
    for tag in question.tags or ():
        _sub(_sub(general, "keyword"), "string", tag)
    if question.author:
        contribute = _sub(_sub(lom, "lifeCycle"), "contribute")
        role = _sub(contribute, "role")
        _sub(role, "source", "LOMv1.0")
        _sub(role, "value", "author")
        name = _vcard_escape(question.author)
        _sub(contribute, "entity", f"BEGIN:VCARD\nVERSION:3.0\nN:{name};;;;\nFN:{name}\nEND:VCARD")
    _sub(resource, "metadata").append(lom)


def _vcard_escape(text: str) -> str:
    """A vCard 3.0 text value: backslash, comma and semicolon escaped, one line."""
    text = text.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
    return " ".join(text.split())


# ---------------------------------------------------------------------
# Zip
# ---------------------------------------------------------------------
def _zip(files: dict[str, bytes]) -> bytes:
    """A zip with the manifest first and the other entries sorted by name."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files, key=lambda n: (n != MANIFEST, n)):
            info = zipfile.ZipInfo(name, _EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            archive.writestr(info, files[name])
    data: bytes = buffer.getvalue()
    return data
