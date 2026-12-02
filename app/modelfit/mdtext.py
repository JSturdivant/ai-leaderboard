"""Render untrusted model text as safe HTML: a small Markdown subset with LaTeX math kept intact.

Everything is HTML-escaped first and only a fixed set of tags is produced, so model output can never inject markup.
Supported: paragraphs (a single newline is a line break, which poems need), # headings, **bold**, *italic*, `code`,
fenced code blocks, - / * / 1. lists, > quotes and --- rules. Not supported (shown as typed): links, images, tables,
raw HTML.

Math is found before Markdown runs, so characters like * and _ inside a formula are never mangled. Each formula
becomes <span class="tex" data-display="0|1" data-tex="...">original text</span>; the page's math.js typesets it with
KaTeX, and if that cannot run the reader still sees the source text.
"""

import re
from html import escape as esc

# $$..$$ and \[..\] are display math; \(..\) and $..$ are inline. A single "$" only starts math when it hugs its
# content and does not end before a digit, so "$5 and $6" stays text.
MATH_RX = re.compile(
    r"\$\$(?P<d1>.+?)\$\$|\\\[(?P<d2>.+?)\\\]|\\\((?P<i1>.+?)\\\)|\$(?![\s$])(?P<i2>(?:[^$\\\n]|\\.)+?)(?<![\s\\])\$(?!\d)",
    re.S)
FENCE_RX = re.compile(r"^```[^\n]*\n(.*?)^```[ \t]*$", re.S | re.M)
OPEN, CLOSE = "", ""           # private-use markers for stashed spans
HOLD_RX = re.compile(OPEN + r"(\d+)" + CLOSE)


def _math_span(m):
    display = m.group("d1") is not None or m.group("d2") is not None
    tex = (m.group("d1") or m.group("d2") or m.group("i1") or m.group("i2")).strip()
    return (f'<span class="tex" data-display="{int(display)}" data-tex="{esc(tex)}">{esc(m.group(0))}</span>', display)


def _inline(s, stash):
    s = esc(s, quote=False)
    s = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])", r"<em>\1</em>", s)
    s = re.sub(r"(?<![\w_])_(?=[^\s_])(.+?)(?<=[^\s_])_(?![\w_])", r"<em>\1</em>", s)
    return HOLD_RX.sub(lambda m: stash[int(m.group(1))], s)


def _blocks(text):
    stash = []

    def hold(html):
        stash.append(html)
        return f"{OPEN}{len(stash) - 1}{CLOSE}"

    text = re.sub(r"`([^`\n]+)`", lambda m: hold(f"<code>{esc(m.group(1), quote=False)}</code>"), text)
    text = MATH_RX.sub(lambda m: hold(_math_span(m)[0]), text)
    out, para, items, kind = [], [], [], None

    def flush_para():
        if para:
            out.append("<p>" + "<br>".join(_inline(x, stash) for x in para) + "</p>")
            para.clear()

    def flush_list():
        nonlocal kind
        if items:
            out.append(f"<{kind}>" + "".join(f"<li>{_inline(x, stash)}</li>" for x in items) + f"</{kind}>")
            items.clear()
        kind = None

    for line in text.split("\n"):
        h = re.match(r"^(#{1,6})\s+(.*\S)\s*$", line)
        ul = re.match(r"^\s*[-*•]\s+(.*)$", line)
        ol = re.match(r"^\s*\d+[.)]\s+(.*)$", line)
        q = re.match(r"^>\s?(.*)$", line)
        if ul or ol:
            flush_para()
            want = "ul" if ul else "ol"
            if kind and kind != want:
                flush_list()
            kind = want
            items.append((ul or ol).group(1))
            continue
        if items and line.startswith((" ", "\t")) and line.strip():  # a wrapped list item
            items[-1] += " " + line.strip()
            continue
        flush_list()
        if h:
            flush_para()
            n = min(len(h.group(1)) + 2, 6)       # page titles are h1/h2: model headings start at h3
            out.append(f"<h{n}>{_inline(h.group(2), stash)}</h{n}>")
        elif re.match(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$", line):
            flush_para()
            out.append("<hr>")
        elif q:
            flush_para()
            out.append(f"<blockquote>{_inline(q.group(1), stash)}</blockquote>")
        elif not line.strip():
            flush_para()
        else:
            para.append(line)
    flush_para()
    flush_list()
    return "".join(out)


def render(text):
    """Safe HTML for a model's Markdown-ish reply. Empty input gives an empty-response note."""
    text = (text or "").replace("\r\n", "\n").strip("\n")
    if not text.strip():
        return '<p class="muted">(empty response)</p>'
    parts, last = [], 0
    for m in FENCE_RX.finditer(text):                # fenced code is shown verbatim: no Markdown, no math
        parts.append(_blocks(text[last:m.start()]))
        parts.append(f"<pre><code>{esc(m.group(1).rstrip(chr(10)), quote=False)}</code></pre>")
        last = m.end()
    parts.append(_blocks(text[last:]))
    return "".join(parts)
