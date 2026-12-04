"""The differences between two versions of an item, for the history window: the fields that changed, then the body
line by line (raw markdown, as the editor shows it), each changed line's changed words marked in a stronger tone.
Python's difflib compares the lines, then the words of each changed block. With `only_changes`, unchanged text is shown
only around each change: up to CONTEXT_CHARS characters on each side, at most CONTEXT_LINES lines; with `trim_lines`
too, a changed line keeps only TRIM_CHARS characters of unchanged text on each side of its changes."""
import difflib
import html
import re

from theme import MUTED, PANEL, TYPE_COLORS

CONTEXT_CHARS = 75
CONTEXT_LINES = 3
TRIM_CHARS = 100
FIELDS = ("title", "type", "status", "subject", "parent")
# Words, runs of spaces and single signs: what a changed line's changes are marked by (as jsdiff's words with spaces).
TOKEN = re.compile(r"\s+|\w+|[^\w\s]")


# A colour laid over the panel at an opacity, as #rrggbb: Qt's rich text has no transparent backgrounds.
def over_panel(colour, opacity):
    top = [int(colour[i:i + 2], 16) for i in (1, 3, 5)]
    bottom = [int(PANEL[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(b + (t - b) * opacity):02x}" for t, b in zip(top, bottom))


# Removed lines a red tone, added a green one; each line's changed words a stronger tone of the same colour.
LINE_COLOURS = {"del": over_panel(TYPE_COLORS["bug"], 0.13), "add": over_panel(TYPE_COLORS["spec"], 0.13)}
MARK_COLOURS = {"del": over_panel(TYPE_COLORS["bug"], 0.42), "add": over_panel(TYPE_COLORS["spec"], 0.42)}
SIGNS = {"same": " ", "del": "−", "add": "+", "gap": ""}


def escape(text):
    return html.escape(text, quote=False)


# A text's lines, without the empty one after a final line break.
def lines(text):
    found = text.split("\n")
    if found and found[-1] == "":
        found.pop()
    return found


# The two sides of a changed block's word comparison, each as lines of segments (text, marked).
def segment_lines(old_text, new_text):
    old_tokens, new_tokens = TOKEN.findall(old_text), TOKEN.findall(new_text)
    sides = {"del": [[]], "add": [[]]}

    def put(side, text, marked):
        for i, piece in enumerate(text.split("\n")):
            if i > 0:
                sides[side].append([])
            if piece:
                sides[side][-1].append((piece, marked))
    matcher = difflib.SequenceMatcher(None, old_tokens, new_tokens, autojunk=False)
    for kind, a0, a1, b0, b1 in matcher.get_opcodes():
        if kind == "equal":
            put("del", "".join(old_tokens[a0:a1]), False)
            put("add", "".join(new_tokens[b0:b1]), False)
            continue
        put("del", "".join(old_tokens[a0:a1]), True)
        put("add", "".join(new_tokens[b0:b1]), True)
    for side in sides.values():
        if len(side) > 1 and not side[-1]:
            side.pop()
    return sides["del"], sides["add"]


def cut():
    return f'<span style="color:{MUTED}">…</span>'


# A changed line's segments as HTML, its changed words marked. With `trim`, the unchanged text keeps only TRIM_CHARS
# characters next to each change: before the first, after the last, and on each side of a long one between two. A
# line with no changed words (its words all kept, the change only where it breaks) keeps its first and last TRIM_CHARS.
def line_html(segments, kind, trim):
    marks = [i for i, (_, marked) in enumerate(segments) if marked]
    if trim and not marks:
        text = "".join(piece for piece, _ in segments)
        return escape(text) if len(text) <= 2 * TRIM_CHARS else (
            escape(text[:TRIM_CHARS]) + f" {cut()} " + escape(text[-TRIM_CHARS:]))
    out = []
    for i, (text, marked) in enumerate(segments):
        if marked:
            out.append(f'<span style="background-color:{MARK_COLOURS[kind]}">{escape(text)}</span>')
            continue
        if not trim or not marks or len(text) <= TRIM_CHARS:
            out.append(escape(text))
            continue
        before, after = any(m < i for m in marks), any(m > i for m in marks)
        if before and after:
            out.append(escape(text) if len(text) <= 2 * TRIM_CHARS
                       else escape(text[:TRIM_CHARS]) + f" {cut()} " + escape(text[-TRIM_CHARS:]))
        elif after:
            out.append(cut() + escape(text[-TRIM_CHARS:]))
        else:
            out.append(escape(text[:TRIM_CHARS]) + cut())
    return "".join(out)


# The rows of the body's diff: dicts with kind (same, del, add), old and new line numbers, the raw text of unchanged
# lines, and the HTML.
def rows(old_body, new_body, trim):
    old_lines, new_lines = lines(old_body), lines(new_body)
    out = []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for kind, a0, a1, b0, b1 in matcher.get_opcodes():
        if kind == "equal":
            for offset in range(a1 - a0):
                text = old_lines[a0 + offset]
                out.append({"kind": "same", "old": a0 + offset + 1, "new": b0 + offset + 1, "text": text, "html": escape(text)})
            continue
        if kind == "replace":
            # A changed block: its words compared, the changed ones marked on each side.
            removed, added = segment_lines("\n".join(old_lines[a0:a1]), "\n".join(new_lines[b0:b1]))
            removed = [line_html(segments, "del", trim) for segments in removed]
            added = [line_html(segments, "add", trim) for segments in added]
        else:
            removed = [escape(text) for text in old_lines[a0:a1]]
            added = [escape(text) for text in new_lines[b0:b1]]
        for offset, line in enumerate(removed):
            out.append({"kind": "del", "old": a0 + offset + 1, "new": None, "html": line})
        for offset, line in enumerate(added):
            out.append({"kind": "add", "old": None, "new": b0 + offset + 1, "html": line})
    return out


# The context kept from a run of unchanged lines next to a change: lines taken from the change outwards until
# CONTEXT_CHARS characters or CONTEXT_LINES lines, the farthest one cut to what remains (marked with an ellipsis).
def context(run, from_start):
    kept, budget = [], CONTEXT_CHARS
    for row in (run if from_start else list(reversed(run))):
        if len(kept) == CONTEXT_LINES or budget <= 0:
            break
        if len(row["text"]) <= budget:
            kept.append(row)
            budget -= len(row["text"])
            continue
        text = row["text"]
        short = escape(text[:budget]) + cut() if from_start else cut() + escape(text[len(text) - budget:])
        kept.append(dict(row, html=short, cut=True))
        break
    return kept if from_start else list(reversed(kept))


# Only the changes: each run of unchanged lines reduced to the context after the change before it and before the
# change after it, with the count of the lines left out between; a run short enough to keep whole is kept whole.
def only_changed_rows(all_rows):
    out, i = [], 0
    while i < len(all_rows):
        if all_rows[i]["kind"] != "same":
            out.append(all_rows[i])
            i += 1
            continue
        start = i
        while i < len(all_rows) and all_rows[i]["kind"] == "same":
            i += 1
        run = all_rows[start:i]
        head = context(run, True) if start > 0 else []
        tail = context(run, False) if i < len(all_rows) else []
        if len(head) + len(tail) >= len(run):
            # The two contexts meet: the run shown once, a line both cut shown as its start and its end (or whole if
            # short).
            tail_start = len(run) - len(tail)
            for k, row in enumerate(run):
                from_head = head[k] if k < len(head) else None
                from_tail = tail[k - tail_start] if k >= tail_start else None
                if from_head and from_tail and from_head.get("cut") and from_tail.get("cut"):
                    text = row["text"]
                    out.append(row if len(text) <= 2 * CONTEXT_CHARS else dict(
                        row, html=escape(text[:CONTEXT_CHARS]) + f" {cut()} " + escape(text[-CONTEXT_CHARS:])))
                else:
                    out.append(from_head or from_tail or row)
            continue
        hidden = len(run) - len(head) - len(tail)
        out += head
        if hidden > 0:
            out.append({"kind": "gap", "old": None, "new": None,
                        "html": f"⋯ {hidden} unchanged line{'' if hidden == 1 else 's'}"})
        out += tail
    return out


# The whole comparison of two versions (`older` before `newer`), as HTML for a QTextEdit. `trim_lines` applies with
# `only_changes` only.
def render_diff(older, newer, only_changes, trim_lines=False):
    by = f" by {escape(newer['changed_by'])}" if newer.get("changed_by") else ""
    parts = [f'<p><b>#{older["item_id"]}</b>: v{older["version"]} → v{newer["version"]}'
             f'<span style="color:{MUTED}">  ·  {escape(older["changed"])} → {escape(newer["changed"])}{by}</span></p>']
    value = lambda item, field: escape("(none)" if item[field] in (None, "") else str(item[field]))
    fields = [f'<span style="color:{MUTED}">{field}</span> {value(older, field)} → {value(newer, field)}'
              for field in FIELDS if older[field] != newer[field]]
    if fields:
        parts.append("<p>" + "<br>".join(fields) + "</p>")
    all_rows = rows(older["body"], newer["body"], only_changes and trim_lines)
    changed = any(row["kind"] != "same" for row in all_rows)
    if not changed:
        parts.append(f'<p style="color:{MUTED}">{"No differences." if not fields else "The body is the same."}</p>')
        return "".join(parts)
    shown = only_changed_rows(all_rows) if only_changes else all_rows
    cells = []
    for row in shown:
        colour = LINE_COLOURS.get(row["kind"])
        background = f' bgcolor="{colour}"' if colour else ""
        number = lambda n: (f'<td width="40" align="right" nowrap style="color:{MUTED}">'
                            f'{"" if n is None else n}&nbsp;</td>')
        style = f' style="color:{MUTED}; font-style:italic"' if row["kind"] == "gap" else ""
        cells.append(f"<tr{background}>{number(row['old'])}{number(row['new'])}"
                     f"<td width='16' align='center' nowrap>{SIGNS[row['kind']]}</td>"
                     f'<td width="100%"{style}><span style="white-space:pre-wrap">{row["html"] or "&nbsp;"}</span></td></tr>')
    parts.append('<table cellspacing="0" cellpadding="1" width="100%" style="font-family:Consolas, monospace; font-size:9pt">'
                 + "".join(cells) + "</table>")
    return "".join(parts)
