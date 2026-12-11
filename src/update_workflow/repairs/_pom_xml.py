"""Find POM elements and their source ranges without reformatting the file."""

from xml.dom import Node, minidom
from xml.parsers import expat


def children(node: minidom.Element | None, name: str) -> list[minidom.Element]:
    if node is None:
        return []
    return [child for child in node.childNodes if child.nodeType == Node.ELEMENT_NODE
            and child.localName == name and child.namespaceURI == node.namespaceURI]


def child(node: minidom.Element | None, name: str) -> minidom.Element | None:
    return next(iter(children(node, name)), None)


def element_ranges(source: bytes, document: minidom.Document) -> dict[minidom.Element, tuple[int, int]]:
    """Locate the original text for each DOM element so edits preserve formatting."""
    parser = expat.ParserCreate(encoding="utf-8")
    elements = iter(document.getElementsByTagName("*"))
    stack: list[tuple[minidom.Element, int]] = []
    ranges: dict[minidom.Element, tuple[int, int]] = {}

    def start(_name: str, _attributes: dict[str, str]) -> None:
        stack.append((next(elements), parser.CurrentByteIndex))

    def end(name: str) -> None:
        element, begin = stack.pop()
        closing = parser.CurrentByteIndex
        tag = f"</{name}".encode()
        after_tag = closing + len(tag)
        if source[closing:after_tag] == tag and source[after_tag:after_tag + 1] in (
            b">", b" ", b"\t", b"\r", b"\n",
        ):
            closing = source.index(b">", closing) + 1
        ranges[element] = begin, closing

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(source, True)
    return ranges
