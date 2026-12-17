from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser

_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_BLOCK = frozenset("br div li ol p pre ul".split())


@dataclass
class Element:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    content: list[Element | str] = field(default_factory=list)
    closed: bool = False

    def children(self, tag: str | None = None) -> Iterator[Element]:
        return (item for item in self.content if isinstance(item, Element) and (tag is None or item.tag == tag))

    def descendants(self, tag: str) -> Iterator[Element]:
        for child in self.children():
            if child.tag == tag:
                yield child
            yield from child.descendants(tag)

    def has_class(self, name: str) -> bool:
        return name in (self.attrs.get("class") or "").split()

    def text(self) -> str:
        def visible(item: Element | str) -> str:
            if isinstance(item, str):
                return item
            if item.tag in {"script", "style", "template"}:
                return ""
            text = "".join(map(visible, item.content))
            return f" {text} " if item.tag in _BLOCK else text

        return " ".join(visible(self).split())

    def complete(self) -> bool:
        return self.closed and all(child.complete() for child in self.children())

    def has_direct_text(self) -> bool:
        return any(isinstance(item, str) and item.strip() for item in self.content)


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.root = Element("")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        element = Element(tag, dict(attrs), closed=tag in _VOID)
        self.stack[-1].content.append(element)
        if not element.closed:
            self.stack.append(element)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack[-1].content.append(Element(tag, dict(attrs), closed=True))

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                self.stack[i].closed = True
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        self.stack[-1].content.append(data)


def parse(html: str) -> Element:
    parser = _Parser()
    parser.feed(html)
    parser.close()
    return parser.root
