"""標準ライブラリだけで動く軽量 DOM（スクレイピング用）。

ブラウザの DOMParser と完全に同じではない。tbody の自動補完はしない。
"""
from html.parser import HTMLParser

VOID_TAGS = frozenset(
    "img br hr meta link input source area base col embed param track wbr".split())

# 開始タグが来たら、開いたままの兄弟要素を閉じる: 新しいタグ → (閉じる対象, ここより外は見ない)
_IMPLIED_END = {
    "li": ({"li"}, {"ul", "ol", "menu"}),
    "dt": ({"dt", "dd"}, {"dl"}),
    "dd": ({"dt", "dd"}, {"dl"}),
    "tr": ({"tr"}, {"table"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
    "thead": ({"thead", "tbody", "tfoot"}, {"table"}),
    "tbody": ({"thead", "tbody", "tfoot"}, {"table"}),
    "tfoot": ({"thead", "tbody", "tfoot"}, {"table"}),
    "option": ({"option"}, {"select", "optgroup"}),
}
# これらが始まると、開いている <p> は終わる
_CLOSES_P = frozenset(
    "address article aside blockquote div dl fieldset footer form h1 h2 h3 h4 h5 h6 header hr "
    "main nav ol p pre section table ul".split())
_P_SCOPE = frozenset("table td th div li blockquote section article body".split())
_HEADINGS = frozenset(("h1", "h2", "h3", "h4"))
_RAW_TEXT = frozenset(("script", "style"))


class Element:
    """DOM ノード。

    children は子要素だけ。text_parts は文書順の中身（文字列と子要素が混在する）。
    """

    __slots__ = ("tag", "attrs", "children", "parent", "text_parts", "_index")

    def __init__(self, tag, attrs=None, children=None, parent=None, text_parts=None):
        self.tag = tag
        self.attrs = attrs if attrs is not None else {}
        self.children = children if children is not None else []
        self.parent = parent
        self.text_parts = text_parts if text_parts is not None else []
        self._index = 0  # parent.children の中の位置

    def __repr__(self):
        return f"<Element {self.tag} {self.attrs}>"

    def append_child(self, child):
        child.parent = self
        child._index = len(self.children)
        self.children.append(child)
        self.text_parts.append(child)

    @property
    def text(self):
        """子孫を含むテキスト（script / style の中身は、自身がそれでない限り含めない）。"""
        out, stack = [], [self]
        while stack:
            node = stack.pop()
            if isinstance(node, str):
                out.append(node)
            elif node is self or node.tag not in _RAW_TEXT:
                stack.extend(reversed(node.text_parts))
        return "".join(out)

    def attr(self, name, default=""):
        value = self.attrs.get(name)
        return default if value is None else value

    @property
    def classes(self):
        return set(self.attr("class").split())

    def has_class(self, name):
        return name in self.classes

    def _walk(self):
        """子孫要素を文書順に返す（自身は含めない）。深い入れ子でも再帰しない。"""
        stack = list(reversed(self.children))
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.children))

    def _matches(self, tag, cls):
        return (tag is None or self.tag == tag) and (cls is None or self.has_class(cls))

    def find_all(self, tag=None, cls=None):
        return [n for n in self._walk() if n._matches(tag, cls)]

    def find(self, tag=None, cls=None):
        return next((n for n in self._walk() if n._matches(tag, cls)), None)

    def closest(self, tag):
        """自身を含めて祖先をたどり、最初に一致する要素（DOM の closest と同じ）。"""
        node = self
        while node is not None and node.tag != tag:
            node = node.parent
        return node

    def prev_heading(self):
        """前の兄弟・祖先をたどって、直近の h1〜h4 を返す。なければ None。"""
        node = self
        while node.parent is not None:
            if node._index > 0:
                node = node.parent.children[node._index - 1]
            else:
                node = node.parent
            if node.tag in _HEADINGS:
                return node
        return None


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Element("#document")
        self.stack = [self.root]

    def _close_implied(self, targets, scope):
        for i in range(len(self.stack) - 1, 0, -1):
            tag = self.stack[i].tag
            if tag in targets:
                del self.stack[i:]
                return
            if tag in scope:
                return

    def _add(self, tag, attrs):
        if tag in _CLOSES_P:
            self._close_implied({"p"}, _P_SCOPE)
        if tag in _IMPLIED_END:
            self._close_implied(*_IMPLIED_END[tag])
        attributes = {}
        for k, v in attrs:
            attributes.setdefault(k, "" if v is None else v)  # 重複属性は先勝ち
        node = Element(tag, attributes)
        self.stack[-1].append_child(node)
        return node

    def handle_starttag(self, tag, attrs):
        node = self._add(tag, attrs)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self._add(tag, attrs)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, 0, -1):
            current = self.stack[i].tag
            if current == tag:
                del self.stack[i:]
                return
            # 内側の表にある迷子の閉じタグで、外側の表まで閉じない
            if current == "table":
                return

    def handle_data(self, data):
        self.stack[-1].text_parts.append(data)


def parse_html(html_text):
    """HTML 文字列を解析して、ルート要素（tag="#document"）を返す。"""
    builder = _TreeBuilder()
    builder.feed(html_text or "")
    builder.close()
    return builder.root
