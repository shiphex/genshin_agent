"""Small, offset-preserving WikiText helpers for the roleplay probe.

This is deliberately not a MediaWiki interpreter. Unknown constructs fail closed.
"""

from dataclasses import dataclass
import html
import re


class MarkupError(ValueError):
    pass


@dataclass(frozen=True)
class Parameter:
    key: str
    start: int
    end: int


@dataclass(frozen=True)
class Template:
    name: str
    start: int
    end: int
    params: tuple[Parameter, ...]


_PROTECTED_OPEN = re.compile(r"<!--|<nowiki(?=[\s/>]|\Z)", re.I)
_NOWIKI_OPEN = re.compile(r"<nowiki(?=[\s/>])[^>]*>", re.I)
_NOWIKI_CLOSE = re.compile(r"</nowiki\s*>", re.I)


def protected_end(text, start, limit=None):
    """Return (kind, end, closed) for a comment/nowiki starting here, or None."""
    limit = len(text) if limit is None else limit
    if text.startswith("<!--", start):
        close = text.find("-->", start + 4, limit)
        return "comment", limit if close < 0 else close + 3, close >= 0
    opening = _NOWIKI_OPEN.match(text, start, limit)
    if opening is None:
        if _PROTECTED_OPEN.match(text, start, limit):
            return "nowiki", limit, False
        return None
    if opening[0].rstrip().endswith("/>"):
        return "nowiki", opening.end(), True
    close = _NOWIKI_CLOSE.search(text, opening.end(), limit)
    return "nowiki", limit if close is None else close.end(), close is not None


def protected_spans(text):
    """Yield chronological protected regions; their contents are never rescanned."""
    pos = 0
    while opening := _PROTECTED_OPEN.search(text, pos):
        region = protected_end(text, opening.start())
        if region is None:
            pos = opening.end()
            continue
        kind, end, closed = region
        yield opening.start(), kind, end, closed
        pos = end


def _link_end(text, start, limit):
    pos = start + 2
    while pos < limit:
        region = protected_end(text, pos, limit)
        if region is not None:
            kind, pos, closed = region
            if not closed:
                raise MarkupError("incomplete_" + kind)
        elif text.startswith("]]", pos):
            return pos + 2
        else:
            pos += 1
    raise MarkupError("incomplete_link")


def template_end(text, start, limit=None):
    """Return exclusive end, counting templates outside comments/nowiki."""
    limit = len(text) if limit is None else limit
    if not text.startswith("{{", start) or text.startswith("{{{", start):
        raise MarkupError("unsupported_template_parameter")
    depth, i = 1, start + 2
    while i < limit:
        region = protected_end(text, i, limit)
        if region is not None:
            kind, i, closed = region
            if not closed:
                raise MarkupError("incomplete_" + kind)
        elif text.startswith("{{{", i):
            raise MarkupError("unsupported_template_parameter")
        elif text.startswith("{{", i):
            depth += 1
            i += 2
        elif text.startswith("}}", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    raise MarkupError("incomplete_template")


def top_delimiters(text, start, end, delimiter):
    i = start
    while i < end:
        region = protected_end(text, i, end)
        if region is not None:
            kind, i, closed = region
            if not closed:
                raise MarkupError("incomplete_" + kind)
        elif text.startswith("{{", i):
            i = template_end(text, i, end)
        elif text.startswith("[[", i):
            i = _link_end(text, i, end)
        elif text[i] == delimiter:
            yield i
            i += 1
        else:
            i += 1


def parse_template(text, start=0, limit=None):
    end = template_end(text, start, limit)
    pipes = list(top_delimiters(text, start + 2, end - 2, "|"))
    name_end = pipes[0] if pipes else end - 2
    name = text[start + 2:name_end].strip()
    params = []
    implicit = 1
    bounds = pipes + [end - 2]
    for left, right in zip(bounds, bounds[1:]):
        begin = left + 1
        equals = next(top_delimiters(text, begin, right, "="), None)
        if equals is None:
            key, value_start = str(implicit), begin
            implicit += 1
        else:
            key, value_start = text[begin:equals].strip(), equals + 1
        params.append(Parameter(key, value_start, right))
    return Template(name, start, end, tuple(params))


def values(text, template):
    result = {}
    for p in template.params:
        if p.key in result:
            raise MarkupError("duplicate_template_parameter")
        result[p.key] = text[p.start:p.end]
    return result


_MEDIA = re.compile(r"^(?:file|image|文件|图像):", re.I)
_SAFE_TAGS = {"b", "strong", "i", "em", "u", "s", "small", "big", "span", "font", "sup", "sub", "center"}


def display(text):
    """Render only locally understood display syntax, never a plot container."""
    out, i = [], 0
    while i < len(text):
        region = protected_end(text, i)
        if region is not None:
            kind, i, closed = region
            if not closed:
                raise MarkupError("incomplete_" + kind)
            if kind == "nowiki":
                raise MarkupError("disabled_nowiki")
        elif text.startswith("{{", i):
            t = parse_template(text, i)
            p = values(text, t)
            name = t.name.strip()
            if name == "颜色" and set(p) <= {"1", "2"} and "2" in p:
                out.append(display(p["2"]))
            elif name == "注音" and "1" in p and set(p) <= {"1", "2"}:
                out.append(display(p["1"]))
            elif name == "黑幕" and "1" in p and set(p) <= {"1", "2"}:
                out.append(display(p["1"]))
            elif name == "!" and not p:
                out.append("|")
            elif name.startswith("#info:"):
                # Wiki tooltip text is editorial, not spoken dialogue.
                pass
            elif name in {"玩家名", "玩家昵称"} and not p:
                out.append("{玩家名}")
            else:
                raise MarkupError("unknown_display_template:" + name)
            i = t.end
        elif text.startswith("[[", i):
            end = text.find("]]", i + 2)
            if end < 0:
                raise MarkupError("incomplete_link")
            link = text[i + 2:end]
            if "[[" in link or _MEDIA.match(link):
                raise MarkupError("embedded_media_or_nested_link")
            bits = link.split("|")
            out.append(display(bits[-1]))
            i = end + 2
        elif text[i] == "<":
            m = re.match(r"<\s*(/?)\s*([a-zA-Z]+)\b[^>]*>", text[i:])
            if not m:
                raise MarkupError("unresolved_html")
            tag = m[2].lower()
            if tag == "br":
                out.append("\n")
            elif tag in {"p", "div"}:
                out.append("\n")
            elif tag == "ref":
                if m[1]:
                    raise MarkupError("orphan_ref")
                if m[0].rstrip().endswith("/>"):
                    i += len(m[0]); continue
                close = re.search(r"</ref\s*>", text[i + len(m[0]):], re.I)
                if not close:
                    raise MarkupError("incomplete_ref")
                i += len(m[0]) + close.end(); continue
            elif tag not in _SAFE_TAGS:
                raise MarkupError("unknown_html:" + tag)
            i += len(m[0])
        elif text.startswith(("}}", "]]", "-->"), i):
            raise MarkupError("orphan_markup")
        else:
            out.append(text[i]); i += 1
    rendered = html.unescape("".join(out))
    rendered = re.sub(r"'{2,5}", "", rendered)
    return rendered.strip()
