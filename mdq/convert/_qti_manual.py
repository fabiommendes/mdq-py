"""
The questions that QTI 2.1 leaves to a human to score: essay, upload and code.

Each is an interaction with no scoring response processing. The answer key
and the rubric go in a `rubricBlock` that only the scorer sees. A code
question is an `extendedTextInteraction`: QTI has no code runner, so its tests
are dropped (`automation-dropped`).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Final

from .. import _parser
from ..models import CodeQuestion, EssayQuestion, Question, UploadQuestion, max_size_bytes
from ._base import Report
from ._common import format_num
from ._moodle import report_dropped_fields
from ._qti_parts import _el, _Item, _Parts, _response_declaration

__all__ = ["code_parts", "essay_parts", "upload_parts"]

#: The MIME type of the extensions an author is likely to ask for. The table is
#: here, not in `mimetypes`, because that one reads the files of the machine.
_MIME_TYPES: Final = {
    ".pdf": "application/pdf",
    ".zip": "application/zip",
    ".json": "application/json",
    ".xml": "application/xml",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".mp3": "audio/mpeg",
    ".mp4": "video/mp4",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
}

#: The `format` of the text box of an essay, by its `content`.
_ESSAY_FORMAT: Final = {"text": "plain", "plain": "plain", "code": "preformatted"}


def _scorer_block(
    item: _Item, answer_key: str | None, rubric: list[str] | None = None
) -> ET.Element | None:
    """The `rubricBlock` of the scorer: the answer key and the rubric, or `None` if both are empty."""
    if not answer_key and not rubric:
        return None
    block = _el(None, "rubricBlock", view="scorer")
    if answer_key:
        item.writer.append(block, answer_key, ("answerKey",))
    if rubric:
        item.writer.append(block, "\n".join(rubric), ("rubric",))
    return block


def _declaration(base_type: str) -> ET.Element:
    return _response_declaration("single", base_type, [], None)


def essay_parts(question: EssayQuestion, item: _Item, report: Report) -> _Parts:
    """
    An `extendedTextInteraction` and no response processing. `text` and `plain` are
    a plain text box: the rich text of `text` depends on the host in MDQ, and
    QTI engines do not agree on `xhtml`. `code` is `preformatted`.
    """
    report_dropped_fields(question, report, frozenset({"highlight"}), meta_keys=False)
    interaction = _el(None, "extendedTextInteraction", responseIdentifier="RESPONSE",
                      format=_ESSAY_FORMAT[question.content])  # fmt: skip
    parts = _Parts([_declaration("string")], interaction, None, [])
    parts.rubric = _scorer_block(item, question.answer_key)
    return parts


def _mime_type(question: UploadQuestion, report: Report) -> str | None:
    """The one MIME type that `extensions` stand for, or `None` (and a warning) if it is not one."""
    if not question.extensions:
        return None
    types = {_MIME_TYPES.get(extension) for extension in question.extensions}
    if len(types) == 1 and None not in types:
        return types.pop()
    report.warning(
        "field-dropped",
        f"`extensions` {question.extensions!r} are not one MIME type, which is all that "
        f"the `type` of an upload interaction of {report.format} holds: any file is accepted",
        ("extensions",),
    )
    return None


def upload_parts(question: UploadQuestion, item: _Item, report: Report) -> _Parts:
    """
    An `uploadInteraction`, one file. `max_files` above 1 and `max_size` have no
    place in QTI 2.1: they are reported, and the stem is where the author can say them.
    """
    if question.max_files > 1:
        report.warning(
            "field-dropped",
            f"`maxFiles` is {question.max_files}: an upload interaction of {report.format} "
            "takes one file",
            ("maxFiles",),
        )
    if max_size_bytes(question) is not None:
        report.warning(
            "field-dropped",
            f"`maxSize` ({question.max_size!r}) has no place in an upload interaction of "
            f"{report.format}: the size of a file is not limited",
            ("maxSize",),
        )
    interaction = _el(None, "uploadInteraction", responseIdentifier="RESPONSE")
    mime = _mime_type(question, report)
    if mime is not None:
        interaction.set("type", mime)
    parts = _Parts([_declaration("file")], interaction, None, [])
    parts.rubric = _scorer_block(item, question.answer_key)
    return parts


def _rubric(question: CodeQuestion, report: Report) -> list[str]:
    """The manual items of the rubric, as the lines of a Markdown list."""
    lines = []
    for index, entry in enumerate(question.rubric or []):
        points = 1 if entry.value is None else entry.value
        first, *rest = f"[{'+' if points >= 0 else ''}{format_num(points)}] {entry.text}".split("\n")
        lines.append(f"* {first}")
        lines.extend(f"  {line}".rstrip() for line in rest)
        if entry.feedback:
            report.warning(
                "field-dropped",
                f"{report.format} has no place for the `feedback` of a rubric item: it is dropped",
                ("rubric", index, "feedback"),
            )
    return lines


def _placeholder(question: CodeQuestion) -> str | None:
    """The template as a `placeholderText`, if it is one line of plain text."""
    code = _parser.first_fenced_code(question.template or "")
    if code is None:
        return None
    lines = code.splitlines()
    if len(lines) != 1 or not lines[0].strip() or any(ord(c) < 0x20 for c in lines[0]):
        return None
    return lines[0]


def code_parts(question: CodeQuestion, item: _Item, report: Report) -> _Parts:
    """
    A preformatted `extendedTextInteraction`. A template of one line is its
    `placeholderText`; a longer one cannot be, so it follows the stem. The tests
    are dropped, and the rubric and the answer key are for the scorer.
    """
    report_dropped_fields(question, report, frozenset({"language", "file"}), meta_keys=False)
    if question.tests:
        report.warning(
            "automation-dropped",
            f"{report.format} cannot run the {len(question.tests)} test source(s) of the "
            "question, nor the rubric items they hold: the question is graded by hand",
            ("tests",),
        )
    interaction = _el(None, "extendedTextInteraction", responseIdentifier="RESPONSE",
                      format="preformatted")  # fmt: skip
    parts = _Parts([_declaration("string")], interaction, None, [])
    template = question.template
    if template:
        placeholder = _placeholder(question)
        if placeholder is not None:
            interaction.set("placeholderText", placeholder)
        else:
            report.warning(
                "field-dropped",
                f"{report.format} cannot start the response with the `template`, and the "
                "`placeholderText` of the box holds one line: the template follows the stem",
                ("template",),
            )

            def write_stem(body: ET.Element, question: Question = question, text: str = template) -> None:
                item.writer.append(body, question.stem, ("stem",))
                item.writer.append(body, text, ("template",))

            parts.write_stem = write_stem
    parts.rubric = _scorer_block(item, question.answer_key, _rubric(question, report))
    return parts
