"""
Markdown to the XHTML subset of QTI 2.1.

The text is rendered to HTML with the project's markdown-it instance. Then a
parser based on `html.parser` rewrites it as well-formed XML in the QTI 2.1
namespace. An element or attribute outside the QTI 2.1 content model is
dropped, and its text is kept (`html-dropped`).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Final
from urllib.parse import urlsplit

from .._markdown import md
from ._base import Report

__all__ = [
    "QTI_NS",
    "XML_LANG",
    "XhtmlWriter",
    "qname",
    "local_name",
    "is_local_reference",
]

#: The namespace of QTI 2.1 and of the XHTML it embeds.
QTI_NS: Final = "http://www.imsglobal.org/xsd/imsqti_v2p1"
XML_LANG: Final = "{http://www.w3.org/XML/1998/namespace}lang"


def local_name(element: ET.Element) -> str:
    """The tag of `element` without its namespace."""
    return element.tag.rsplit("}", 1)[-1]


def qname(tag: str) -> str:
    """The qualified name of `tag` in the QTI 2.1 namespace."""
    return f"{{{QTI_NS}}}{tag}"


#: Block elements of the QTI 2.1 content model that an author can write.
_BLOCK = frozenset(
    "p h1 h2 h3 h4 h5 h6 div ul ol li dl dt dd pre blockquote table caption colgroup "
    "col thead tbody tfoot tr th td hr address".split()
)
#: Inline elements of the QTI 2.1 content model.
_INLINE = frozenset(
    "a abbr acronym b big br cite code dfn em i img kbd q samp small span strong sub "
    "sup tt var bdo".split()
)
_ALLOWED = _BLOCK | _INLINE
#: Elements with no end tag.
_VOID = frozenset("br hr img col input meta link area base wbr embed source track param".split())
#: Elements whose content is not text for the student: it is dropped with them.
_DROP_CONTENT = frozenset({"script", "style", "template", "head", "title", "noscript"})
#: Containers that hold blocks and no text of their own.
_BLOCK_ONLY = frozenset(
    "ul ol dl table thead tbody tfoot tr colgroup blockquote".split()
)
#: Containers whose loose inline content is wrapped in a paragraph.
_WRAP = frozenset({"blockquote"})

_TD_ATTRS = frozenset("colspan rowspan scope abbr headers axis align valign".split())
_ATTRS: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "type"}),
    "img": frozenset({"src", "alt", "width", "height", "longdesc"}),
    "td": _TD_ATTRS,
    "th": _TD_ATTRS,
    "blockquote": frozenset({"cite"}),
    "q": frozenset({"cite"}),
    "col": frozenset({"span"}),
    "colgroup": frozenset({"span"}),
    "table": frozenset({"summary"}),
}
_TEXT_ALIGN = re.compile(r"^\s*text-align\s*:\s*(left|right|center|justify)\s*;?\s*$", re.I)


def is_local_reference(src: str) -> bool:
    """
    True if `src` is a path in the file system: no scheme, no host and not an
    inline `data:` URI.
    """
    parts = urlsplit(src)
    return bool(src) and not parts.scheme and not parts.netloc and not src.startswith("#")


class _Builder(HTMLParser):
    """Build the elements of an HTML fragment under `root`, keeping what QTI allows."""

    def __init__(
        self, root: ET.Element, drop: Callable[[str, str], None], image: Callable[[str], str]
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.root = root
        self._drop = drop
        self._image = image
        #: `(html tag, element or None if dropped, hides its content)`.
        self._stack: list[tuple[str, ET.Element | None, bool]] = []
        self._hidden = 0

    def _parent(self) -> ET.Element:
        for _, element, _ in reversed(self._stack):
            if element is not None:
                return element
        return self.root

    def _nearest(self) -> str | None:
        for tag, element, _ in reversed(self._stack):
            if element is not None:
                return tag
        return None

    def _pop(self) -> None:
        _, _, hides = self._stack.pop()
        if hides:
            self._hidden -= 1

    def _close_until(self, tag: str) -> None:
        while self._stack and self._stack[-1][0] != tag:
            self._pop()
        if self._stack:
            self._pop()

    def _attributes(self, tag: str, attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        allowed = _ATTRS.get(tag, frozenset()) | {"class"}
        result: dict[str, str] = {}
        for name, value in attrs:
            value = value or ""
            if name in allowed:
                result[name] = value
            elif name == "style" and tag in ("td", "th") and (m := _TEXT_ALIGN.match(value)):
                result["align"] = m.group(1).lower()
            else:
                self._drop(f"attribute {name}", f"`{name}` of `<{tag}>`")
        return result

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden:
            if tag not in _VOID:
                self._stack.append((tag, None, False))
            return
        if tag in _DROP_CONTENT:
            self._drop(f"element {tag}", f"`<{tag}>` and its content")
            self._stack.append((tag, None, True))
            self._hidden += 1
            return
        if tag not in _ALLOWED:
            self._drop(f"element {tag}", f"`<{tag}>`")
            if tag not in _VOID:
                self._stack.append((tag, None, False))
            return
        if tag in _BLOCK and self._nearest() == "p":
            self._close_until("p")
        if tag == "li" and self._nearest() == "li":
            self._close_until("li")
        attributes = self._attributes(tag, attrs)
        if tag == "img":
            if "src" not in attributes:
                self._drop("element img", "`<img>` without `src`")
                return
            attributes["src"] = self._image(attributes["src"])
            attributes.setdefault("alt", "")
        element = ET.SubElement(self._parent(), qname(tag), attributes)
        if tag not in _VOID:
            self._stack.append((tag, element, False))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if any(entry[0] == tag for entry in self._stack):
            self._close_until(tag)

    def handle_data(self, data: str) -> None:
        if self._hidden:
            return
        parent = self._parent()
        if len(parent):
            last = parent[-1]
            last.tail = (last.tail or "") + data
        else:
            parent.text = (parent.text or "") + data

    def finish(self) -> None:
        """Close the elements still open."""
        self.close()
        while self._stack:
            self._pop()


def _is_blank(text: str | None) -> bool:
    return text is None or not text.strip()


def _tidy(root: ET.Element) -> None:
    """
    Make the blocks of `root` valid XHTML: drop the white space between the blocks
    of a container, and put the loose text and inline elements of `root` and of a
    block quote in a paragraph.
    """
    for element in list(root.iter()):
        tag = local_name(element)
        if tag == "root" or tag in _WRAP:
            _wrap_loose_inline(element)
        elif tag in _BLOCK_ONLY:
            if _is_blank(element.text):
                element.text = None
            for child in element:
                if _is_blank(child.tail):
                    child.tail = None


def _wrap_loose_inline(element: ET.Element) -> None:
    """Put each run of text and inline elements of `element` in a paragraph."""
    nodes: list[str | ET.Element] = [element.text] if element.text else []
    for child in list(element):
        tail, child.tail = child.tail, None
        nodes.append(child)
        if tail:
            nodes.append(tail)
        element.remove(child)
    element.text = None
    run: ET.Element | None = None
    implicit: list[ET.Element] = []
    for node in nodes:
        if isinstance(node, str):
            if run is None:
                if _is_blank(node):
                    continue
                run = ET.SubElement(element, qname("p"))
                implicit.append(run)
            _append_text(run, node)
        elif local_name(node) in _BLOCK:
            run = None
            element.append(node)
        else:
            if run is None:
                run = ET.SubElement(element, qname("p"))
                implicit.append(run)
            run.append(node)
    for paragraph in implicit:
        _strip_edges(paragraph)


def _append_text(element: ET.Element, text: str) -> None:
    if len(element):
        last = element[-1]
        last.tail = (last.tail or "") + text
    else:
        element.text = (element.text or "") + text


def _strip_edges(paragraph: ET.Element) -> None:
    """Remove the white space at the start and at the end of an implicit paragraph."""
    if paragraph.text:
        paragraph.text = paragraph.text.lstrip() or None
    last = paragraph[-1] if len(paragraph) else None
    if last is not None and last.tail:
        last.tail = last.tail.rstrip() or None
    elif last is None and paragraph.text:
        paragraph.text = paragraph.text.rstrip() or None


class XhtmlWriter:
    """
    Writes Markdown as QTI XHTML into elements, reporting what QTI cannot hold.

    `rewrite_src` receives the `src` of each image and its path in the
    question, and returns the `src` to write. A packager gives it to copy a
    local file into the package and point to its place there. Without it, every image keeps its `src`, and a
    local one is reported (`resource-not-packaged`).
    """

    def __init__(
        self,
        report: Report,
        rewrite_src: Callable[[str, tuple[str | int, ...]], str] | None = None,
    ) -> None:
        self.report = report
        self.rewrite_src = rewrite_src

    def append(
        self,
        parent: ET.Element,
        text: str,
        path: tuple[str | int, ...] = (),
        *,
        inline: bool = False,
    ) -> None:
        """
        Append the XHTML of the Markdown `text` to `parent`, after its content.

        With `inline`, a text that is one paragraph gives its content, with no
        `<p>`, for a place that holds inline content, such as a choice.

        Args:
            parent: The element to append to.
            text: The Markdown.
            path: Where `text` is in the question, for the diagnostics.
            inline: Unwrap a single paragraph.
        """
        seen: set[str] = set()

        def drop(key: str, what: str) -> None:
            if key not in seen:
                seen.add(key)
                self.report.warning(
                    "html-dropped",
                    f"{what} is not in the QTI 2.1 content model: it is dropped and "
                    "its text is kept",
                    path,
                )

        def image(src: str) -> str:
            if self.rewrite_src is not None:
                return self.rewrite_src(src, path)
            if is_local_reference(src):
                self.report.warning(
                    "resource-not-packaged",
                    f"the image {src!r} is a local file that a single QTI item does not "
                    "carry: export a package to include it",
                    path,
                )
            return src

        root = ET.Element("root")
        builder = _Builder(root, drop, image)
        builder.feed(md.render(text))
        builder.finish()
        _tidy(root)
        blocks = list(root)
        if inline and len(blocks) == 1 and blocks[0].tag == qname("p") and not blocks[0].tail:
            source = blocks[0]
        else:
            source = root
        if source.text:
            _append_text(parent, source.text)
        for child in list(source):
            parent.append(child)
