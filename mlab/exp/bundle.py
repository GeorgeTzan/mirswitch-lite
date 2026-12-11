"""The hand-in bundle: docs/results/README.md as one self-contained HTML file.

    python -m mlab.exp.bundle docs/results/README.md -o docs/results/results.html

Uses the `markdown` package if the venv already has it, else the small converter below (headings,
paragraphs, nested lists, tables, fenced code, inline code/bold/italic/links, images). Every <img> is
inlined as data:image/png;base64 (a missing image is an error), and one small stylesheet is embedded:
no fonts, scripts or images are fetched from anywhere, so the file renders offline.
"""
from __future__ import annotations

import argparse
import base64
import html
import re
from pathlib import Path

STYLE = """
body{font:15px/1.5 -apple-system,"Segoe UI",Helvetica,Arial,sans-serif;color:#191919;max-width:1100px;
margin:2em auto;padding:0 1.2em}
h1,h2,h3{line-height:1.25;margin:1.4em 0 .5em}h1{font-size:1.9em}h2{font-size:1.45em;border-bottom:1px solid #ddd;
padding-bottom:.2em}h3{font-size:1.15em}
code{font:13px/1.4 Consolas,Menlo,monospace;background:#f3f3f3;padding:0 .25em;border-radius:3px}
pre{background:#f6f6f6;padding:.8em;overflow:auto;border-radius:4px}pre code{background:none;padding:0}
table{border-collapse:collapse;margin:.8em 0;font-size:13px;display:block;overflow-x:auto}
th,td{border:1px solid #d0d0d0;padding:.25em .5em;vertical-align:top;text-align:left}th{background:#f3f3f3}
img{max-width:100%;height:auto;border:1px solid #eee}figure{margin:1em 0}
figcaption{font-size:13px;color:#666}blockquote{border-left:3px solid #ccc;margin:0;padding:0 1em;color:#555}
"""

_FENCE = re.compile(r"^\s*```")
_HEAD = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_ITEM = re.compile(r"^(\s*)(?:[-*]|\d+\.)\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_IMG_LINE = re.compile(r"^\s*!\[([^\]]*)\]\(([^)\s]+)\)\s*$")


def _inline(text: str) -> str:
    codes: list[str] = []

    def keep(m):
        codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00{len(codes) - 1}\x00"
    text = re.sub(r"`([^`]+)`", keep, text)
    text = html.escape(text, quote=False)
    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)",
                  lambda m: f'<img alt="{html.escape(m.group(1))}" src="{html.escape(m.group(2))}">', text)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", lambda m: f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>', text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    return re.sub("\x00(\\d+)\x00", lambda m: codes[int(m.group(1))], text)


def _cells(line: str) -> list[str]:
    s = line.strip()
    s = s[1:] if s.startswith("|") else s
    s = s[:-1] if s.endswith("|") else s
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def _list(lines: list[str]) -> str:
    """Nested lists by indentation; an indented line that is not an item continues the item."""
    out: list[str] = []
    stack: list[tuple[int, str]] = []  # (indent, tag)
    open_li = False
    for line in lines:
        m = _ITEM.match(line)
        if not m:
            out.append(" " + _inline(line.strip()))
            continue
        ind, body = len(m.group(1).expandtabs(4)), m.group(2)
        tag = "ol" if re.match(r"^\s*\d+\.", line) else "ul"
        while stack and ind < stack[-1][0]:
            out.append(f"</li></{stack.pop()[1]}>")
        if not stack or ind > stack[-1][0]:
            out.append(f"<{tag}>")
            stack.append((ind, tag))
        elif open_li:
            out.append("</li>")
        out.append("<li>" + _inline(body))
        open_li = True
    while stack:
        out.append(f"</li></{stack.pop()[1]}>")
    return "".join(out)


def convert(md: str) -> str:
    """Markdown -> HTML body (the subset this project's write-ups use)."""
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
        elif line.strip().startswith("<!--"):
            while "-->" not in lines[i]:
                i += 1
            i += 1
        elif _FENCE.match(line):
            j = i + 1
            while j < len(lines) and not _FENCE.match(lines[j]):
                j += 1
            out.append("<pre><code>" + html.escape("\n".join(lines[i + 1:j])) + "</code></pre>")
            i = j + 1
        elif _HEAD.match(line):
            m = _HEAD.match(line)
            n = len(m.group(1))
            hid = re.sub(r"[^a-z0-9]+", "-", m.group(2).lower()).strip("-")
            out.append(f'<h{n} id="{hid}">{_inline(m.group(2))}</h{n}>')
            i += 1
        elif line.lstrip().startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            head = _cells(line)
            rows = []
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            t = ["<table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr></thead><tbody>"]
            t += ["<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows]
            out.append("".join(t) + "</tbody></table>")
        elif _ITEM.match(line):
            j = i
            while j < len(lines) and lines[j].strip() and (_ITEM.match(lines[j]) or lines[j].startswith(" ")):
                j += 1
            out.append(_list(lines[i:j]))
            i = j
        elif _IMG_LINE.match(line):
            m = _IMG_LINE.match(line)
            cap = f"<figcaption>{_inline(m.group(1))}</figcaption>" if m.group(1) else ""
            out.append(f'<figure><img alt="{html.escape(m.group(1))}" src="{html.escape(m.group(2))}">{cap}</figure>')
            i += 1
        elif line.startswith(">"):
            j = i
            while j < len(lines) and lines[j].startswith(">"):
                j += 1
            out.append("<blockquote><p>" + _inline(" ".join(l[1:].strip() for l in lines[i:j])) + "</p></blockquote>")
            i = j
        else:
            j = i
            while (j < len(lines) and lines[j].strip() and not _HEAD.match(lines[j]) and not _FENCE.match(lines[j])
                   and not lines[j].lstrip().startswith("|") and not (j > i and _ITEM.match(lines[j]))):
                j += 1
            out.append("<p>" + _inline(" ".join(l.strip() for l in lines[i:j])) + "</p>")
            i = j
    return "\n".join(out)


def _to_html(md: str) -> str:
    try:
        import markdown  # type: ignore  # only if already installed; never downloaded here
    except ImportError:
        return convert(md)
    return markdown.markdown(md, extensions=["tables", "fenced_code"])


def inline_images(body: str, base: Path) -> str:
    def repl(m):
        src = html.unescape(m.group(2))
        if src.startswith("data:"):
            return m.group(0)
        p = (base / src).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"bundle: image {src} not found (looked in {p})")
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml"}.get(
            p.suffix.lower(), "application/octet-stream")
        return f'{m.group(1)}"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"'
    return re.sub(r'(<img [^>]*?src=)"([^"]*)"', repl, body)


def render(md_path: Path | str) -> str:
    md_path = Path(md_path)
    text = md_path.read_text(encoding="utf-8")
    m = re.search(r"^#\s+(.*)$", text, re.M)
    title = html.escape(m.group(1).strip() if m else md_path.stem)
    body = inline_images(_to_html(text), md_path.parent)
    return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{title}</title><style>{STYLE}</style></head>\n<body>\n{body}\n</body></html>\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m mlab.exp.bundle", description=__doc__.splitlines()[0])
    ap.add_argument("markdown", type=Path)
    ap.add_argument("-o", "--out", type=Path, required=True)
    a = ap.parse_args(argv)
    a.out.write_text(render(a.markdown), encoding="utf-8")
    print(a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
