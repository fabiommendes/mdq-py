"""
`mdq import`/`mdq export`: convert a question between MDQ Markdown and an
external question format.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Annotated, Literal, cast

import typer

from .._diagnostics import Diagnostic
from .._loading import InvalidDocument, parse
from ..convert import (
    EXPORT_FORMATS,
    FORMATS,
    IMPORT_FORMATS,
    PACKAGE_FORMATS,
    dump_package,
    dump_question,
    load_question,
)
from ..convert._base import FORMAT_ALIASES, canonical_format
from ..models import Question
from ._app import app
from ._io import (
    EXIT_INVALID,
    display_name,
    fail,
    invalid_document,
    is_stdin,
    read_source,
    read_text,
    reading,
    writing,
)

FORMAT_SUFFIX_ALIASES = {"xml": "moodle-xml", "moodlexml": "moodle-xml", **FORMAT_ALIASES}
HTML_MODES = ("block", "markdown")


@app.command("import")
def import_(
    file: Path = typer.Argument(
        ...,
        help=(
            "Path to a question file in an external format (e.g. Aiken, GIFT), "
            "or - for stdin (needs --format)."
        ),
    ),
    output: Annotated[
        Path | None,
        typer.Option(
            "-o",
            "--output",
            help="Where to write the imported MDQ document (default: print to stdout).",
        ),
    ] = None,
    format: str | None = typer.Option(
        None,
        "--format",
        help=(
            f"External format to import from ({', '.join(IMPORT_FORMATS)}; "
            "default: inferred from FILE's extension)."
        ),
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Treat a warning as an error: write nothing and exit 1."
    ),
    verbose: bool = typer.Option(
        False, "-v", "--verbose", help="Also print the info diagnostics (data that only a note or an id held)."
    ),
    html: str = typer.Option(
        "block",
        "--html",
        help=(
            "How to convert HTML text: 'block' (one HTML block, the default) or "
            "'markdown' (needs the optional markdownify package: install mdq[html])."
        ),
    ),
) -> None:
    """
    Import a question from an external format into MDQ Markdown.
    """

    source = read_text(file)
    fmt = _check_format(
        format or _format_from_suffix(file),
        f"cannot infer a format from {display_name(file)}; pass --format",
        IMPORT_FORMATS,
    )
    if html not in HTML_MODES:
        fail(f"Unknown --html value: {html} (expected one of {', '.join(HTML_MODES)})")
    try:
        converted = load_question(source, format=fmt, html=cast(Literal["block", "markdown"], html))
    except ImportError as exc:
        fail(str(exc))
    except (ValueError, NotImplementedError) as exc:
        fail(str(exc), EXIT_INVALID)

    _report(converted.diagnostics, strict, verbose)
    assert converted.value is not None
    _write_output(str(converted.value), output)


@app.command()
def export(
    files: list[Path] = typer.Argument(
        ...,
        metavar="FILE...",
        help=(
            "Paths to MDQ question documents (.mdq.md, .md, .mdq, .yaml, "
            ".yml, or .json), or - for stdin. Several files need a format "
            f"with packages ({', '.join(PACKAGE_FORMATS)}) and -o."
        ),
    ),
    output: Annotated[
        Path | None,
        typer.Option(
            "-o",
            "--output",
            help=(
                "Where to write the exported document (default: print to stdout). "
                "A .zip file is a package: it infers the format qti-2.1."
            ),
        ),
    ] = None,
    format: str | None = typer.Option(
        None,
        "--format",
        help=(
            f"External format to export to ({', '.join(EXPORT_FORMATS)}; "
            "default: inferred from -o's extension, falling back to 'aiken', "
            "or to 'qti-2.1' for several files)."
        ),
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Treat a warning as an error: write nothing and exit 1."
    ),
    verbose: bool = typer.Option(
        False, "-v", "--verbose", help="Also print the info diagnostics (data that only a note or an id held)."
    ),
) -> None:
    """
    Export MDQ question documents to an external format.

    A package (a zip with the questions and the files they use) is written for
    several files, or for one file with `-o` to a .zip file.
    """

    fallback = PACKAGE_FORMATS[0] if len(files) > 1 else "aiken"
    fmt = _check_format(
        format or (output and _export_format_from_suffix(output)) or fallback, "", EXPORT_FORMATS
    )
    package = len(files) > 1 or (
        fmt in PACKAGE_FORMATS and output is not None and output.suffix.lower() == ".zip"
    )
    if package:
        if fmt not in PACKAGE_FORMATS:
            fail(
                f"Format {fmt} has no package, so it cannot export {len(files)} files "
                f"(expected one of {', '.join(PACKAGE_FORMATS)})"
            )
        if output is None:
            fail("A package is a binary file: pass -o with the path of a .zip file")

    questions = []
    for file in files:
        source = read_source(file)
        try:
            with reading(file):
                question = parse(source, kind="question", ids="fill")
            if canonical_format(fmt) == "qti-2.1" and not is_stdin(file):
                question = _named_by_file(question, file)
            questions.append(question)
        except InvalidDocument as exc:
            invalid_document(exc)

    if package:
        assert output is not None
        base_dirs = [Path.cwd() if is_stdin(f) else f.parent for f in files]
        try:
            packaged = dump_package(questions, format=fmt, base_dir=base_dirs)
        except (ValueError, NotImplementedError) as exc:
            fail(str(exc), EXIT_INVALID)
        # The path of a diagnostic starts with the index of its question: say the file.
        diagnostics = [
            replace(d, path=_without_index(d.path, files))
            for d in packaged.diagnostics
        ]
        _report(diagnostics, strict, verbose)
        assert packaged.value is not None
        with writing(output):
            output.write_bytes(packaged.value)
        typer.echo(f"wrote {output}")
        return

    try:
        converted = dump_question(questions[0], format=fmt)
    except (ValueError, NotImplementedError) as exc:
        fail(str(exc), EXIT_INVALID)

    _report(converted.diagnostics, strict, verbose)
    assert converted.value is not None
    _write_output(converted.value, output)


def _named_by_file(question: Question, file: Path) -> Question:
    """`question`, with the stem of `file` (minus `.mdq`) as its `id` if it has no `id` or `uuid`."""
    if question.id or question.uuid:
        return question
    stem = file.stem
    if stem.lower().endswith(".mdq"):
        stem = stem[:-4]
    return question.model_copy(update={"id": stem}) if stem else question


def _without_index(path: tuple[str | int, ...], files: list[Path]) -> tuple[str | int, ...]:
    """`path` with the index of its question replaced by the file name, if there are several."""
    index, rest = path[0], path[1:]
    assert isinstance(index, int)
    return (display_name(files[index]), *rest) if len(files) > 1 else rest


def _report(diagnostics: list[Diagnostic], strict: bool, verbose: bool) -> None:
    """
    Print every diagnostic on stderr as `<severity>: <message> [<code>]`,
    followed by ` at <path>` if it has one; an info only with `verbose`.
    Exit with code 1 if one is an error, or a warning under `strict`: there
    is nothing to write.
    """
    for d in diagnostics:
        if d.severity == "info" and not verbose:
            continue
        line = f"{d.severity}: {d.message} [{d.code}]"
        if d.path:
            line += " at " + "/".join(str(part) for part in d.path)
        typer.echo(line, err=True)
    levels = ("error", "warning") if strict else ("error",)
    if any(d.severity in levels for d in diagnostics):
        raise typer.Exit(code=EXIT_INVALID)


def _format_from_suffix(file: Path) -> str | None:
    """
    Infer a converter format name from a file's extension, e.g. `.aiken`
    -> "aiken". Returns None if the file has no extension.
    """
    suffix = file.suffix.lstrip(".")
    if not suffix:
        return None
    return FORMAT_SUFFIX_ALIASES.get(suffix, suffix)


def _export_format_from_suffix(file: Path) -> str | None:
    """`_format_from_suffix`, and `.zip` is a package of QTI 2.1."""
    if file.suffix.lower() == ".zip":
        return "qti-2.1"
    return _format_from_suffix(file)


def _check_format(fmt: str | None, missing_message: str, allowed: tuple[str, ...]) -> str:
    """
    The name in `FORMATS` of `fmt` if it is one of `allowed`, else end the command
    with exit code 2: `missing_message` when there is no format, or an
    unknown-format error.
    """
    if fmt is None:
        fail(missing_message)
    try:
        canonical = canonical_format(fmt)
    except ValueError:
        canonical = fmt.lower()
    if canonical in FORMATS and canonical not in allowed:
        fail(f"Format {canonical} is not available for this command (expected one of {', '.join(allowed)})")
    if canonical not in allowed:
        fail(f"Unknown format: {fmt} (expected one of {', '.join(allowed)})")
    return canonical


def _write_output(content: str, output: Path | None) -> None:
    if output is None:
        typer.echo(content)
    else:
        with writing(output):
            output.write_text(content, encoding="utf-8")
        typer.echo(f"wrote {output}")
