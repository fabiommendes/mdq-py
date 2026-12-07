"""
Exam-level parsing: splitting an exam document below its H1 title into
question blocks (`_split_exam_blocks`), turning each block into an
inline question, `include` or `includeAll` entry (`_parse_exam_block`),
and applying exam-to-question inheritance (`inherit`).

`parse_exam` is the public entry point; it never resolves `include`s
itself (see `mdq.models.Exam.resolve`) and calls back into
`mdq._parser._question.parse_question` for each inline question block.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

from .. import _schedule
from .._markdown import md, span, split_lines, strip_bom
from .._diagnostics import Diagnostic
from .._include_keys import include_key_hint, misspelled_include_key
from ..errors import IncompleteQuestion, MdqError, MissingField, ParseError
from ..types import AttachmentDict, ExamDict, ExamEntryDict, IncludeAllDict, IncludeDict, QuestionDict
from ._attachments import ATTACHMENTS, parse_attachments, split_sections
from ._blocks import BlockCursor, BlockReader
from ._choices import SLUG_PREFIX_RE
from ._frontmatter import (
    _extract_comment,
    common_frontmatter,
    closing_fence,
    copy_passthrough_fields,
    _load_frontmatter_yaml,
    _split_frontmatter,
)
from ._frontmatter import _invalid_frontmatter_fields
from ._question import BRACKET_ITEM_RE, parse_question
from ._tags import read_body_tag

__all__ = ["parse_exam", "is_exam", "inherit", "INHERITED_FIELDS", "SEPARATOR"]

#: An exam's questions are separated by a line of exactly three equals
#: signs. It must be preceded by a blank line -- without one, CommonMark
#: reads it as a setext underline and turns the paragraph above into an
#: H1, which is the exam-title syntax.
SEPARATOR = "==="

#: A line of only `=`, spaces and tabs with at least three `=` that is not
#: a separator reads as text. `parse_exam` warns about it
#: (`malformed-separator`).
_NEAR_SEPARATOR_RE = re.compile(r"[ \t]*=[ \t]*=[ \t]*=[ \t=]*")

#: A setext underline of CommonMark: `setext-heading` reports it, so it is
#: not a `malformed-separator` right after a text line.
_SETEXT_UNDERLINE_RE = re.compile(r" {0,3}=+[ \t]*")

#: The fields of a question where `Exam.lint` reports `setext-heading`: their
#: text keeps the setext underline. `parse_exam` reports the other fields.
_LINTED_SETEXT_FIELDS = {("stem",), ("epilogue",)}

#: `# Title` or `# [slug] Title`.
H1_RE = re.compile(r"^#(?:[ \t]+(?P<rest>.*?))?[ \t]*$")

#: Fields a question inherits from the exam when it declares none itself.
#: `tags` is deliberately absent -- tags classify a question individually.
INHERITED_FIELDS = ("locale", "author")

#: A block with no `include:`/`includeAll:` is an inline question
#: instead, and its frontmatter is checked like any other question's, by
#: `parse_question`. An include/includeAll block's own frontmatter is
#: passed through verbatim instead (see `_parse_exam_block`): an extra
#: field there is a model error (`unknown-include-field`).


def parse_exam(
    text: str,
    *,
    warnings: list[Diagnostic] | None = None,
) -> ExamDict:
    """
    Parse an exam document.

    `include:` and `includeAll:` blocks are left as they are written, as
    `{"include": id}` and `{"includeAll": query}` entries. See
    `mdq.models.Exam.resolve`.

    Args:
        text: MDQ source text for an exam (i.e. one with an H1 title).
        warnings: When given, an `invalid-frontmatter-field` error
            `Diagnostic` is appended for every frontmatter key that is not
            a field of the frontmatter table -- at the exam's own top
            level (`path=(key,)`) and inside each question block
            (`path=("questions", i, key)`, 0-based) -- with the warnings
            about the source layout. Parsing never fails because of them;
            the caller checks the severity.

    Returns:
        The parsed exam document, in the dict shape of
        `schema/*.yaml`.

    Raises:
        MissingField: If the exam has no title.
        ParseError: If a question block is not valid MDQ.
        IncompleteQuestion: If a question's type cannot be inferred.

    Example:
        >>> exam = parse_exam(
        ...     "# Sample Exam\\n\\n===\\n\\nWhat is 2 + 2?\\n\\n"
        ...     "* [x] 4\\n* [ ] 5\\n"
        ... )
        >>> exam["title"]
        'Sample Exam'
        >>> len(exam["questions"])
        1
    """

    # Move this logic to the MDQParser and reuse its methods. r2: issue/move-exam-parsing-into-mdqparser
    frontmatter_text, body = _split_frontmatter(text)
    front: dict[str, Any] = {}
    if frontmatter_text is not None:
        front = _load_frontmatter_yaml(frontmatter_text)

    if warnings is not None:
        warnings.extend(_invalid_frontmatter_fields(front, "exam"))

    doc: dict[str, Any] = {"type": "exam"}

    lines = split_lines(body)
    heading: str | None = None
    title_index = 0
    code_lines = _code_line_indices(lines)
    for title_index, line in enumerate(lines):
        if title_index in code_lines:
            continue
        if m := H1_RE.match(line):
            heading = m.group("rest") or ""
            break
    if heading is None:
        raise MissingField("title")

    slug_match = SLUG_PREFIX_RE.match(heading)
    if slug_match:
        doc["id"] = slug_match.group("slug")
        heading = heading[slug_match.end() :].strip(" \t")
    if heading:
        doc["title"] = heading

    # The frontmatter wins over the H1 for `id` and `title`.
    comment = _extract_comment(frontmatter_text) if frontmatter_text is not None else None
    doc.update(common_frontmatter(front, comment))
    copy_passthrough_fields(front, doc, "exam")
    if "start" in front:
        try:
            doc["start"] = _schedule.format_start(_schedule.parse_start(front["start"]))
        except ValueError:
            # Kept as written: the model reports `malformed-start`.
            doc["start"] = front["start"]
    if "duration" in front:
        try:
            doc["duration"] = _schedule.format_duration(
                _schedule.parse_duration(front["duration"])
            )
        except ValueError:
            # Kept as written: the model reports `invalid-duration`.
            doc["duration"] = front["duration"]

    below_title = lines[title_index + 1 :]
    instructions, blocks, glued, malformed = _split_exam_blocks(below_title)
    if instructions:
        blank_lines = next(i for i, line in enumerate(below_title) if line.strip(" \t"))
        try:
            instructions, attachments, setext = _exam_attachments(instructions)
        except MdqError as exc:
            head = strip_bom(text)[: len(strip_bom(text)) - len(body)]
            exc.line_offset += (
                len(split_lines(head, keepends=True)) + title_index + 1 + blank_lines
            )
            raise
        if attachments is not None:
            doc["attachments"] = attachments
        if setext and warnings is not None:
            warnings.append(
                Diagnostic(
                    severity="warning",
                    code="setext-heading",
                    path=("attachments",),
                    message=(
                        "the heading of the [attachments] section is a setext "
                        "heading; write it as `## [attachments]`"
                    ),
                )
            )
    if instructions:
        doc["instructions"] = instructions
    if warnings is not None:
        for path, line_number in malformed:
            warnings.append(
                Diagnostic(
                    severity="warning",
                    code="malformed-separator",
                    path=path,
                    message=(
                        f"line {title_index + 1 + line_number}: a line of '=' "
                        "that is not exactly '===' at column 0 is text, not a "
                        "separator"
                    ),
                )
            )
        for block_index, field in glued.items():
            if field in _LINTED_SETEXT_FIELDS:
                # The text keeps the underline, so `Exam.lint` reports it.
                continue
            warnings.append(
                Diagnostic(
                    severity="warning",
                    code="setext-heading",
                    path=("questions", block_index, *field),
                    message=(
                        "a '---' line, or a line of '-', right after text is a "
                        "setext heading, not a block boundary; put a blank line "
                        "before the '---' that opens a block"
                    ),
                )
            )

    questions: list[ExamEntryDict] = []
    for index, block in enumerate(blocks):
        questions.append(_parse_exam_block(block, doc, warnings=warnings, index=index))
    doc["questions"] = questions

    return cast(ExamDict, doc)


def is_exam(text: str) -> bool:
    """
    Report whether `text` is an exam rather than a single question.

    An exam is recognized by its H1 title, which starts the document or
    follows the frontmatter (exam.md, "The title"). An H1 anywhere else
    does not make an exam: it is one of the block elements a question's
    stem rejects (base.md, "Forbidden elements").

    Args:
        text: MDQ source text, with or without YAML frontmatter.

    Returns:
        True if the first non-blank line of `text` after its frontmatter
        is a top-level (H1) heading, False otherwise.

    Example:
        >>> is_exam("# Sample Exam\\n\\nWhat is 2 + 2?")
        True
        >>> is_exam("What is 2 + 2?\\n\\n* [x] 4\\n* [ ] 5")
        False
    """

    _, body = _split_frontmatter(text)
    for line in split_lines(body):
        if line.strip(" \t"):
            return H1_RE.match(line) is not None
    return False


def _code_line_indices(lines: list[str]) -> set[int]:
    """
    Indices of the lines inside a fenced or indented code block.

    Code lines never count as MDQ structure (title, separator, fence, body
    tag). Parses the joined lines with the parser's own markdown-it
    config, so indices match `lines`.
    """
    covered: set[int] = set()
    for token in md.parse("\n".join(lines)):
        if token.type in ("fence", "code_block") and token.map:
            covered.update(range(token.map[0], token.map[1]))
    return covered


#: The underline of a setext section heading.
_SECTION_UNDERLINE_RE = re.compile(r" {0,3}-+")
_SECTION_LINE_RE = re.compile(
    r"^ {0,3}(?:##[ \t]+)?\[(?P<name>answer-key|template|tests|rubric|attachments|extra|accept|reject)\][ \t]*(?:#+[ \t]*)?$"
)

#: The sections of an exam, between the instructions and the first question.
_EXAM_SECTIONS = frozenset({ATTACHMENTS})


def _glued_field(
    lines: list[str],
    index: int,
    body_seen: bool,
    starts: list[int],
    code_lines: set[int],
) -> tuple[str | int, ...]:
    """
    The path, inside its question, of the field that holds the `---`
    line at `lines[index]`, glued to the text line before it.

    When that text line is a type-specific section heading (`[extra]`,
    `[accept]`, `[reject]`, `[answer-key]`, `[template]`, `[tests]`,
    `[rubric]` or `[attachments]`), the path points at the
    section; otherwise it is `stem` before the body tag and `epilogue`
    after it.
    """
    if not body_seen:
        return ("stem",)
    first = starts[-1] if starts else 0
    # The section that holds the line: the nearest section heading above it.
    heading = next(
        (
            i
            for i in range(index - 1, first - 1, -1)
            if i not in code_lines and _SECTION_LINE_RE.match(lines[i].rstrip(" \t"))
        ),
        None,
    )
    if heading is None:
        return ("epilogue",)
    match = _SECTION_LINE_RE.match(lines[heading].rstrip(" \t"))
    assert match is not None
    name = match.group("name")
    if name == "answer-key":
        return ("answerKey",)
    if name in ("extra", "template", "tests", "rubric", "attachments"):
        return (name,)
    position = 0
    for i in range(first, heading):
        if i in code_lines:
            continue
        earlier = _SECTION_LINE_RE.match(lines[i].rstrip(" \t"))
        if earlier is not None and earlier.group("name") == name:
            position += 1
    return (name, position)


def _split_exam_blocks(
    lines: list[str],
) -> tuple[
    str | None,
    list[list[str]],
    dict[int, tuple[str | int, ...]],
    list[tuple[tuple[str | int, ...], int]],
]:
    """
    Split the text below the title into (instructions, question blocks,
    glued fences, malformed separators).

    The fourth item lists the lines that look like a `===` separator and
    are not one, as the path of the text they sit in (`("instructions",)`
    or `("questions", i)`) and the 1-based line number below the title.
    `parse_exam` reports them as `malformed-separator` warnings.

    The third item maps a block index to the path (inside the question)
    of the field in which a `---` line sits right after a text line: `stem`,
    `epilogue`, or the type-specific section the line underlines
    (`answerKey`, `extra`, `accept`/`reject` and the section index). Such
    a line is a setext heading underline in CommonMark, not a fence
    (exam.md, "Questions"), so the block it meant to open was swallowed;
    `parse_exam` reports it as a `setext-heading` warning.

    A block starts at a `===` separator -- always, unconditionally -- or
    at a bare `---` frontmatter fence. Telling a fence-that-opens-a-new-
    question apart from a thematic break sitting in some other question's
    own stem/epilogue prose (which generic.md allows outright) can't
    be done by content alone: an entirely ordinary prose line like "Nota:
    leia com atenção." parses as a YAML mapping just as readily as real
    frontmatter fields do, so a bare `---` only opens a *new* question
    when position says it structurally could:

    * it is the very first one found at all -- there is nothing yet to
      confuse it with, and exam.md's Body rule already forbids ordinary
      instructions prose from using a `---`-fenced block, so whatever
      fence is found first, however much instructions prose precedes it,
      is trustworthy; or
    * nothing but blank lines separates it from the line right after a
      *previous bare fence's own closing* `---` (exam.md's worked example
      chains two bare-frontmatter questions exactly this way, back to
      back, with no `===` between them); or
    * the current question (opened by `===` or a previous fence) has
      already shown a recognizable body -- a body tag (`[essay]`,
      `[short-answer]: ...`, `[numeric]: ...`, a `[^blank]:` line) or the
      first item of a bracket-choice list -- since its own frontmatter
      closed. Once that has happened the question is structurally
      complete (only optional epilogue prose can still follow), so a
      further bare fence safely opens the next question even with
      arbitrary epilogue text in between, no `===` required -- this is
      exactly what lets a duplicate-id check span two bare-frontmatter
      essay questions with real bodies, not just empty `include`s.

    A fence immediately after a `===`, with nothing but blank lines
    before it, is none of those: it is simply that question's own
    frontmatter (any question may have one, `===`-opened or not), not a
    second, separate start -- so it is consumed like normal content, not
    recorded as a new block, though a further fence chaining off *its*
    close is fair game again.

    Before any body tag has appeared for the current question, a bare
    `---` is necessarily still inside its own stem, and no
    signal available from raw lines can tell a thematic break there from
    a genuine fence -- so it is never treated as one.
    """

    starts: list[int] = []
    glued: list[tuple[int, tuple[str | int, ...]]] = []
    near: list[int] = []
    code_lines = _code_line_indices(lines)
    index = 0
    #: Position right after the most recently accepted block boundary.
    boundary = 0
    #: Whether that boundary was a `===` (as opposed to a previous bare
    #: fence's own closing `---`, or the still-unresolved start of the
    #: instructions region).
    boundary_is_separator = False
    #: Whether the current question has shown a recognizable body tag or
    #: bracket-choice list item since its own frontmatter (if any) closed.
    body_seen = False
    while index < len(lines):
        if index in code_lines:
            index += 1
            continue
        line = lines[index].rstrip(" \t")
        stripped = line.strip(" \t")
        blank_before = index == 0 or not lines[index - 1].strip(" \t")

        if not body_seen and (
            read_body_tag(stripped) is not None or BRACKET_ITEM_RE.match(stripped)
        ):
            body_seen = True

        if (
            line != SEPARATOR
            and _NEAR_SEPARATOR_RE.fullmatch(line)
            and (blank_before or not _SETEXT_UNDERLINE_RE.fullmatch(line))
        ):
            near.append(index)

        if line == SEPARATOR and blank_before:
            starts.append(index)
            boundary = index + 1
            boundary_is_separator = True
            body_seen = False
            index += 1
            continue

        # A `---`, or a longer underline of a section heading (`[tests]` over
        # `-------`), right after text is a setext underline.
        if (
            not blank_before
            and lines[index - 1].strip(" \t")
            and (
                line == "---"
                or (
                    _SECTION_UNDERLINE_RE.fullmatch(line)
                    and _SECTION_LINE_RE.match(lines[index - 1].rstrip(" \t"))
                )
            )
        ):
            glued.append(
                (
                    index,
                    _glued_field(lines, index, body_seen, starts, code_lines),
                )
            )

        if line == "---" and blank_before:
            adjacent = all(not gap.strip(" \t") for gap in lines[boundary:index])
            is_own_frontmatter = boundary_is_separator and adjacent
            is_new_start = not is_own_frontmatter and (
                not starts or adjacent or body_seen
            )
            if is_own_frontmatter or is_new_start:
                # Positionally this candidate is allowed to open a fence;
                # still require the enclosed text to actually look like
                # YAML frontmatter (a cheap secondary guard, never the
                # primary test) before committing to it.
                closing = closing_fence(lines, index, code_lines)
                if closing is not None:
                    if is_new_start:
                        starts.append(index)
                    boundary = closing + 1
                    boundary_is_separator = False
                    body_seen = False
                    index = closing + 1
                    continue
            if body_seen:
                # docs/exam.md, "Question and include blocks": after the
                # body, a `---` can only start the next block.
                raise ParseError(
                    f"line {index + 1}: a question's epilogue or section cannot use "
                    "'---' as a thematic break inside an exam; use '***' or '___'"
                )

        index += 1

    if not starts:
        return (
            _clean_block("\n".join(lines)),
            [],
            {},
            [(("instructions",), i + 1) for i in near],
        )

    instructions = _clean_block("\n".join(lines[: starts[0]]))
    bounds = starts + [len(lines)]
    blocks = [lines[bounds[i] : bounds[i + 1]] for i in range(len(starts))]
    glued_by_block: dict[int, tuple[str | int, ...]] = {}
    for line_index, field in glued:
        for block_index in range(len(starts)):
            if bounds[block_index] <= line_index < bounds[block_index + 1]:
                glued_by_block.setdefault(block_index, field)
                break
    malformed: list[tuple[tuple[str | int, ...], int]] = []
    for line_index in near:
        path: tuple[str | int, ...] = ("instructions",)
        for block_index in range(len(starts)):
            if bounds[block_index] <= line_index < bounds[block_index + 1]:
                path = ("questions", block_index)
                break
        malformed.append((path, line_index + 1))
    return instructions, blocks, glued_by_block, malformed


def _exam_attachments(
    instructions: str,
) -> tuple[str | None, list[AttachmentDict] | None, bool]:
    """
    Split the text between the title and the first question block into the
    instructions and the `## [attachments]` section (exam.md, "Attachments").

    Returns:
        The instructions, the attachments, and whether the heading of the
        section is a setext heading.

    Raises:
        ParseError: the section is declared twice, or it holds a block that
            is not an attachment, such as a paragraph of instructions.
    """
    reader = BlockReader(instructions)
    before, sections = split_sections(BlockCursor(reader), _EXAM_SECTIONS)
    if not sections:
        return instructions, None, False
    _, heading, section_blocks = sections[0]
    text = _clean_block("\n".join(reader.lines[: span(heading)[0]])) if before else None
    return (
        text,
        parse_attachments(reader, heading, section_blocks),
        not heading.markup.startswith("#"),
    )


def _clean_block(text: str) -> str | None:
    stripped = text.strip(" \t\n")
    return stripped or None


# r2: adr-0006
def _parse_exam_block(
    lines: list[str],
    exam: dict[str, Any],
    *,
    warnings: list[Diagnostic] | None = None,
    index: int = 0,
) -> ExamEntryDict:
    """
    Turn one question block into an entry of the exam's `questions`.

    `index` is the block's 0-based position, used only to path-prefix any
    `invalid-frontmatter-field` error as `("questions", index, key)`.

    A block with no explicit `id` gets none here -- the implicit,
    position-based id (`q<position>`, exam.md "Question ids") is
    `Exam.with_ids()`'s job, not the parser's.
    """

    # Drop a leading `===`; what follows is ordinary question source.
    has_separator = bool(lines) and lines[0].rstrip(" \t") == SEPARATOR
    if has_separator:
        lines = lines[1:]

    source = "\n".join(lines).strip("\n")
    frontmatter_text, _ = _split_frontmatter(source + "\n")
    front = _load_frontmatter_yaml(frontmatter_text) if frontmatter_text else {}

    is_include = "include" in front or "includeAll" in front
    if has_separator and is_include and warnings is not None:
        warnings.append(
            Diagnostic(
                severity="warning",
                code="separator-before-include",
                path=("questions", index),
                message="an include block needs no '===' separator before it",
            )
        )

    if "includeAll" in front:
        # Every key the block's frontmatter wrote is kept, not just the
        # known ones: an extra field is now an `unknown-include-field`
        # model error (exam.md, "No other field is allowed"), raised by
        # `mdq.models.IncludeAll` once this reaches it -- the same error
        # the dict/YAML path raises directly, so dropping the key here
        # instead would let the Markdown path silently lose it.
        # `includeAll`/`include` take only a string: a number or boolean
        # passes through unconverted, and the model reports it.
        return cast(IncludeAllDict, dict(front))

    if "include" in front:
        return cast(IncludeDict, dict(front))

    # A key that only misspells `include`/`includeAll` leaves the block an
    # inline question; the diagnostic it produces gets the same hint as the
    # YAML/JSON path.
    hint = include_key_hint(front)
    block_warnings: list[Diagnostic] = []

    def report_block_warnings() -> None:
        """Add the block's diagnostics to `warnings`, path-prefixed."""
        if warnings is None:
            return
        misspelled = misspelled_include_key(front)
        for w in block_warnings:
            if (
                misspelled
                and w.code == "invalid-frontmatter-field"
                and w.path == (misspelled[0],)
            ):
                w = replace(w, message=w.message + hint)
            warnings.append(replace(w, path=("questions", index) + w.path))

    try:
        parsed_question: dict[str, Any] = dict(
            parse_question(
                source, warnings=block_warnings if warnings is not None else None
            )
        )
    except MissingField as exc:
        # The frontmatter errors of the block do not depend on its body:
        # report them along with the error that stops the parse.
        report_block_warnings()
        if not hint:
            raise
        raise MissingField(exc.field, exc.node, exc.message + hint) from exc
    except IncompleteQuestion as exc:
        report_block_warnings()
        if not hint:
            raise
        raise IncompleteQuestion(exc.message + hint) from exc
    except MdqError:
        report_block_warnings()
        raise
    report_block_warnings()
    inherit(parsed_question, exam)
    return cast(QuestionDict, parsed_question)


def inherit(question: dict[str, Any], exam: Mapping[str, Any]) -> None:
    """A question takes the exam's locale and author when it names none."""
    for field in INHERITED_FIELDS:
        if field not in question and field in exam:
            question[field] = exam[field]
