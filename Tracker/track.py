#!/usr/bin/env python3
"""The tracker CLI: specs, features, bugs, debt and potential problems in one SQLite database,
asked through short commands that print a few lines each. Everything a project's tracker needs
lives in its tracker folder (--dir or TRACKER_DIR); this code never writes outside it. tracker.md
is the reference; this file is the only thing that touches the database.

Nothing is ever overwritten or physically deleted: every change to an item inserts a new row in
`versions` (the latest is the item), a delete is a version flagged `deleted`; a note's edits and its
delete or restore are rows of `note_changes` (the note as it stands is `current_notes`).
Only the rank order lives outside the versions (it is a position, not part of the document). An item
may have a parent (one item, any type): its rank is then a position among its parent's children."""
import argparse
import functools
import json
import os
import re
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta

TYPES = ("spec", "feature", "bug", "debt", "problem")
STATUSES = ("draft", "open", "doing", "postponed", "done", "dropped")
CLOSED = ("done", "dropped")
RANKABLE = ("open", "doing")
# The items that can hold a rank, as SQL over `latest`: open/doing ones, and a draft spec (ranked, a spec
# to finish; open, a system whose children are to work on).
RANKABLE_SQL = "(status IN ('open', 'doing') OR (type = 'spec' AND status = 'draft'))"
# The statuses a spec cannot have: a spec is an idea (draft) or validated (open), never put off.
NOT_FOR_SPECS = ("postponed",)
FIELDS = ("title", "type", "status", "subject", "rank", "parent", "body")
# The columns a version row carries; an update copies the latest row and changes some of these.
VERSIONED = ("type", "status", "subject", "title", "body", "closed", "deleted", "parent")
# What a version row says of its item, every column but the row's own id (which names no item).
VERSION_COLUMNS = ("item_id", "version", "changed") + VERSIONED

# The environment variable that names the tracker folder when --dir is not given.
DIR_VARIABLE = "TRACKER_DIR"
# The environment variable that names the user writing when --user is not given.
USER_VARIABLE = "TRACK_USER"
# The kinds of data a user changes, each with the date of their last change in `users` (`last_<kind>`).
USER_KINDS = ("item", "note", "rank")
# The database's file inside the tracker folder; the dump and the sections file are named after it.
DB_NAME = "tracker.db"
# The tracker repository (Tracker/track.py: two levels up) and the templates `init` copies from it.
TOOL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATES = os.path.join(TOOL_ROOT, "Templates")
# The languages a tracker folder can be made in: its starting sections are Templates/sections.<language>.json.
LANGUAGES = ("en", "es")
# The files `init` copies into a tracker folder as they are: the launchers (`track` for POSIX shells,
# the .bat ones for cmd), the .gitattributes and .gitignore, and the project's log of the tracker's problems.
TEMPLATE_FILES = (".gitattributes", ".gitignore", "find-tracker.bat", "track", "track.bat", "track.init.bat",
                  "tracker_gui.bat", "known-issues.md")
# The project's configuration (its language), and the local file that says where the tracker
# repository is on this machine (read by find-tracker.bat).
CONFIG_NAME = "tracker.json"
TOOL_PATH_NAME = "tool-path.txt"
# The reference: how the tracker works and how to use it, printed by `guide`.
GUIDE = os.path.join(TOOL_ROOT, "tracker.md")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    version INTEGER NOT NULL,
    changed TEXT NOT NULL,
    type TEXT NOT NULL,
    status TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    closed TEXT,
    deleted INTEGER NOT NULL DEFAULT 0,
    parent INTEGER,
    user_id INTEGER REFERENCES users(id),
    UNIQUE (item_id, version)
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    date TEXT NOT NULL,
    text TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id)
);
-- Every change of a note after it was written, oldest first: an edit (`text`, the note's new text) or
-- a delete or restore (`deleted`, 1 or 0). The note row keeps the text it was written with.
CREATE TABLE IF NOT EXISTS note_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id INTEGER NOT NULL REFERENCES notes(id),
    text TEXT,
    deleted INTEGER,
    date TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS note_changes_note ON note_changes (note_id);
-- The users who wrote, a row made on a name's first write: a user is only a name (no password), and
-- this table only keeps it out of every row. The dates are each kind's last change (an item's version,
-- a note, a rank). A user_id left empty elsewhere is unknown: written before users existed.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    first_use TEXT NOT NULL,
    last_item TEXT,
    last_note TEXT,
    last_rank TEXT
);
-- Every change of an item's own rank, for the record (never shown by the reading commands): the rank it
-- had and the one it got (empty: out of the list). The renumbering of its siblings is not logged.
CREATE TABLE IF NOT EXISTS rank_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES items(id),
    old_rank INTEGER,
    new_rank INTEGER,
    date TEXT NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id)
);
-- A note that is a question: open until a note answers it.
CREATE TABLE IF NOT EXISTS questions (
    note_id INTEGER PRIMARY KEY REFERENCES notes(id)
);
-- The note that answers a question note: a question has one answer, and one note can answer
-- several questions.
CREATE TABLE IF NOT EXISTS answers (
    question_id INTEGER PRIMARY KEY REFERENCES notes(id),
    note_id INTEGER NOT NULL REFERENCES notes(id)
);
CREATE TABLE IF NOT EXISTS ranks (
    item_id INTEGER PRIMARY KEY REFERENCES items(id),
    rank INTEGER NOT NULL
);
"""

# The latest version of every item, deleted or not, with its creation date and rank, and the names of who
# created it (its first version's user) and who made this version (null: unknown). Its columns are named: no
# row id is one of them, so no item row carries an `id` that is not the item's.
# The users of a version row `v` (joined with USERS_JOIN): who created its item and who made it.
USERS_COLUMNS = ("(SELECT cu.name FROM versions first JOIN users cu ON cu.id = first.user_id\n"
                 "         WHERE first.item_id = v.item_id AND first.version = 1) AS created_by,\n"
                 "        u.name AS changed_by")
USERS_JOIN = "LEFT JOIN users u ON u.id = v.user_id"
LATEST_VIEW = (
    "CREATE VIEW latest AS\n"
    f"    SELECT {', '.join('v.' + column for column in VERSION_COLUMNS)}, i.created, r.rank,\n"
    f"        {USERS_COLUMNS}\n"
    "    FROM versions v\n"
    "    JOIN items i ON i.id = v.item_id\n"
    "    LEFT JOIN ranks r ON r.item_id = v.item_id\n"
    f"    {USERS_JOIN}\n"
    "    WHERE v.version = (SELECT MAX(version) FROM versions WHERE item_id = v.item_id)")

# Every note as it stands: its text after its last edit, whether it is deleted (its last delete or restore), and
# when and by whom it was last edited (null: never). Readers use this view, never the notes table's own text.
NOTES_VIEW = (
    "CREATE VIEW current_notes AS\n"
    "    SELECT n.id, n.item_id, n.date, n.user_id,\n"
    "        COALESCE(e.text, n.text) AS text,\n"
    "        COALESCE((SELECT c.deleted FROM note_changes c WHERE c.note_id = n.id AND c.deleted IS NOT NULL\n"
    "                  ORDER BY c.id DESC LIMIT 1), 0) AS deleted,\n"
    "        e.date AS edited, e.user_id AS edited_by_id\n"
    "    FROM notes n\n"
    "    LEFT JOIN note_changes e ON e.id = (SELECT MAX(c.id) FROM note_changes c WHERE c.note_id = n.id AND c.text IS NOT NULL)")
# The views, each made when missing and remade when its definition changed.
VIEWS = (("latest", LATEST_VIEW), ("current_notes", NOTES_VIEW))
# The answers that count, as a table to join (question_id, note_id): a deleted answer leaves its questions open.
LIVE_ANSWERS = ("(SELECT a.question_id, a.note_id FROM answers a JOIN current_notes an ON an.id = a.note_id "
                "WHERE an.deleted = 0)")

# The columns a database made before them gets when opened: (table, column, its declaration).
ADDED_COLUMNS = (("versions", "parent", "INTEGER"),
                 ("versions", "user_id", "INTEGER REFERENCES users(id)"),
                 ("notes", "user_id", "INTEGER REFERENCES users(id)"))


class TrackError(Exception):
    """A user-facing error: one line on stderr, exit code 1."""


# Dump path next to the database: the text copy that shows every change in git.
def dump_path(db_path):
    base, _ = os.path.splitext(db_path)
    return base + ".dump.sql"


# Open the database, rebuilding it from the dump when the db is missing and creating the schema
# when there is nothing at all.
def connect(db_path):
    fresh = not os.path.exists(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if fresh and os.path.exists(dump_path(db_path)):
        with open(dump_path(db_path), encoding="utf-8") as f:
            conn.executescript(f.read())
    conn.executescript(SCHEMA)
    ensure_columns(conn)
    ensure_views(conn)
    return conn


# Give a database made before them the columns added since (empty: no item had a parent, no row a known
# user), once each.
def ensure_columns(conn):
    for table, column, declaration in ADDED_COLUMNS:
        columns = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            conn.commit()


# Create each view, or replace one of another definition (a database made when `latest` was `v.*`, which put the
# version row's id in every item row); a current one is left alone, so a reading command writes nothing.
def ensure_views(conn):
    for name, sql in VIEWS:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'view' AND name = ?", (name,)).fetchone()
        if row is None or row["sql"] != sql:
            conn.executescript(f"DROP VIEW IF EXISTS {name};\n{sql};")


# How many times the dump is tried before giving up, and the wait between tries: a dump briefly
# locked by another program (an antivirus, the search indexer, the GUI reading it) frees up soon.
DUMP_ATTEMPTS = 5
DUMP_RETRY_SECONDS = 0.2


# Write `text` to `path` all at once: into a temporary file next to it, then swapped in, so the
# file is always either the old one or the new one, never half written. The temporary file never
# outlives a failure.
def write_atomically(path, text):
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)),
                                prefix=os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(temp, path)
    except OSError:
        if os.path.exists(temp):
            os.remove(temp)
        raise


# Rewrite the SQL dump after every change, so git history shows the ledger as text. Retried a few
# times; the last error is raised when every try failed.
def write_dump(conn, db_path):
    text = "".join(line + "\n" for line in conn.iterdump())
    for attempt in range(DUMP_ATTEMPTS):
        try:
            write_atomically(dump_path(db_path), text)
            return
        except OSError:
            if attempt == DUMP_ATTEMPTS - 1:
                raise
            time.sleep(DUMP_RETRY_SECONDS)


def today():
    return datetime.now().strftime("%Y-%m-%d")


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


# The latest version of an item; deleted ones only when asked for.
def get_item(conn, item_id, include_deleted=False):
    row = conn.execute("SELECT * FROM latest WHERE item_id = ?", (item_id,)).fetchone()
    if row is None or (row["deleted"] and not include_deleted):
        raise TrackError(f"no item #{item_id}")
    return row


# The name of the user running this command (--user, else TRACK_USER), trimmed; None when not given.
USER = None


# The id of the user writing, their row made on their first write, with today's write of `kind` (item,
# note or rank) dated in it. Only a write asks for it, so a read needs no user; a write without one fails.
def writer(conn, kind):
    if not USER:
        raise TrackError(f"a write needs a user: pass --user NAME or set {USER_VARIABLE}")
    date = now()
    conn.execute("INSERT OR IGNORE INTO users (name, first_use) VALUES (?, ?)", (USER, date))
    conn.execute(f"UPDATE users SET last_{kind} = ? WHERE name = ?", (date, USER))
    return conn.execute("SELECT id FROM users WHERE name = ?", (USER,)).fetchone()["id"]


# Append a new version of an item: the latest row with `changes` applied, and say so (`#ID vN`), so
# every write that makes a version names what it wrote. A column given the value it already has is
# no change, and with no change left nothing is written: no empty versions. Returns whether a
# version was written.
def new_version(conn, item_id, changes):
    row = get_item(conn, item_id, include_deleted=True)
    changes = {column: value for column, value in changes.items() if row[column] != value}
    if not changes:
        return False
    values = {column: row[column] for column in VERSIONED}
    values.update(changes)
    if "status" in changes or "type" in changes:
        check_type_status(values["type"], values["status"])
    if "body" in changes or "type" in changes:
        check_template(values["type"], values["body"])
    if "parent" in changes:
        check_parent(conn, item_id, values["parent"])
        # A rank is a position among the parent's children: another parent, another list.
        log_rank(conn, item_id, row["rank"], None)
        conn.execute("DELETE FROM ranks WHERE item_id = ?", (item_id,))
    columns = ", ".join(VERSIONED)
    marks = ", ".join("?" for _ in VERSIONED)
    conn.execute(
        f"INSERT INTO versions (item_id, version, changed, {columns}, user_id) VALUES (?, ?, ?, {marks}, ?)",
        (item_id, row["version"] + 1, now(), *(values[column] for column in VERSIONED), writer(conn, "item")))
    if "body" in changes:
        warn_references(conn, changes["body"], "body")
    print(f"#{item_id} v{row['version'] + 1}")
    return True


# Refuse a text write that leaves the body as it is: writing a text means wanting a change, so none
# is nearly always a mistake. When the text was given in the command (`inline`), the likeliest one is
# named: cmd, which runs the launchers, keeps only the first line of an argument.
def check_body_changes(row, body, inline):
    if body == row["body"]:
        cause = ("; a text given in the command keeps only its first line (cmd cuts it there): pass a "
                 "multi-line text through stdin" if inline else "")
        raise TrackError(f"#{row['item_id']}'s body would not change{cause}")


# Whether a text option's text was given in the command itself, not by a file or stdin.
def given_inline(text, path):
    return path is None and text is not None and text != STDIN


# An item id as the CLI receives it: bare (`42`) or as `add` prints it and a reference writes it
# (`#42`), so the output of one command is the input of the next.
ITEM_ID = re.compile(r"#?(\d+)")


# The argparse type of a list of note ids: `139` or `139,140`, without repeats.
def note_ids(text):
    parts = [part.strip() for part in text.split(",")]
    if not all(part.isdigit() for part in parts):
        raise argparse.ArgumentTypeError(f"invalid note ids '{text}' (expected 139 or 139,140)")
    return list(dict.fromkeys(int(part) for part in parts))


# The argparse type of every id argument: `42` or `#42` to 42, anything else refused.
def item_id(text):
    match = ITEM_ID.fullmatch(text.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"invalid item id '{text}' (expected 42 or #42)")
    return int(match.group(1))


def check_type(value):
    if value not in TYPES:
        raise TrackError(f"unknown type '{value}' (one of {', '.join(TYPES)})")
    return value


def check_status(value):
    if value not in STATUSES:
        raise TrackError(f"unknown status '{value}' (one of {', '.join(STATUSES)})")
    return value


# Refuse a status the item's type cannot have.
def check_type_status(item_type, status):
    if item_type == "spec" and status in NOT_FOR_SPECS:
        raise TrackError(f"a spec cannot be {status}")


# A parent as `set` receives it: an id (`12`, `#12`), or 0 / none for no parent.
def parent_value(text):
    if text.strip().lower() in ("0", "none", ""):
        return None
    match = ITEM_ID.fullmatch(text.strip())
    if not match:
        raise TrackError(f"invalid parent '{text}' (expected an id, or 0 for none)")
    return int(match.group(1))


# Refuse a parent that is missing or deleted, the item itself, or one of its descendants (a loop).
def check_parent(conn, item_id, parent):
    if parent is None:
        return
    if parent == item_id:
        raise TrackError(f"#{item_id} cannot be its own parent")
    get_item(conn, parent)
    # Walk up from the new parent: meeting the item means the parent is under it.
    current = parent
    while current is not None:
        if current == item_id:
            raise TrackError(f"#{parent} is under #{item_id}: an item cannot be the child of its own descendant")
        current = conn.execute("SELECT parent FROM latest WHERE item_id = ?", (current,)).fetchone()["parent"]


# The live children of an item, by id.
def children(conn, item_id):
    return conn.execute("SELECT * FROM latest WHERE deleted = 0 AND parent = ? ORDER BY item_id", (item_id,)).fetchall()


# The status column's width for a set of rows: 7, wider only when a longer status is among them.
def status_width(rows):
    return max([7] + [len(row["status"]) for row in rows])


# The subject column's width for a set of rows: at least 12, and always wide enough to leave two
# spaces between the longest subject and the title, so a subject with spaces never runs into it.
def subject_width(rows):
    return max([12] + [len(row["subject"]) + 1 for row in rows])


# One item, one line: id, type, status, subject, title.
def format_line(row, prefix="", width=12, status=7):
    return (f"{prefix}#{row['item_id']:<4} {row['type']:<8} {row['status']:<{status}} "
            f"{row['subject']:<{width}} {row['title']}")


# Every live note of every item joined into one text per item: {item_id: text}.
def notes_texts(conn):
    rows = conn.execute("SELECT item_id, group_concat(text, char(10)) AS notes_text FROM current_notes "
                        "WHERE deleted = 0 GROUP BY item_id").fetchall()
    return {row["item_id"]: row["notes_text"] for row in rows}


# The search rule, shared by the CLI and the GUI (which asks the CLI): every word of the query must
# appear, in any order and ignoring case, in the item's title, subject, body or notes.
def matches_search(row, notes_text, query):
    haystack = f"{row['title']} {row['subject']} {row['body']} {notes_text}".casefold()
    return all(word in haystack for word in query.casefold().split())


# An item reference is `#<digits>` not glued to a word or to another `#` (so `## Heading` and `C#1`
# are not references).
REFERENCE = re.compile(r"(?<![\w#&])#(\d+)\b")


# The ids a body mentions, in order of first appearance, without repeats.
def mentioned_ids(body):
    return list(dict.fromkeys(int(match) for match in REFERENCE.findall(body or "")))


# A warning on stderr: the command still succeeds.
def warn(text):
    print(f"track: warning: {text}", file=sys.stderr)


# Where an item mentions each id: {id: ["body"], ["notes"] or both}, in order of first mention.
def reference_places(row, notes_text):
    places = {}
    for place, text in (("body", row["body"]), ("notes", notes_text)):
        for item_id in mentioned_ids(text):
            places.setdefault(item_id, []).append(place)
    return places


# The references of a text with the fixed section each one sits in (None outside them, as in a
# note), in order, without repeats inside a section.
def located_references(text):
    lines, sections = parse_sections(text)
    top = [section for section in sections if section["level"] <= SECTION_LEVEL]
    found = []
    for index, line in enumerate(lines):
        # The section of a line is the last fixed section whose heading comes before it.
        section = next((s["title"] for s in reversed(top) if s["heading"] <= index), None)
        for item_id in mentioned_ids(line):
            if (section, item_id) not in found:
                found.append((section, item_id))
    return found


# What is wrong with each reference of a text, as (section, id, problem, about_section): a
# reference must be a live item, and one in the Specs section must be a spec (`about_section`
# says the problem comes from the section the reference sits in).
def reference_problems(conn, text):
    problems = []
    for section, item_id in located_references(text):
        row = conn.execute("SELECT type, deleted FROM latest WHERE item_id = ?", (item_id,)).fetchone()
        if row is None:
            problems.append((section, item_id, "does not exist", False))
        elif row["deleted"]:
            problems.append((section, item_id, "is deleted", False))
        elif section is not None and section == specs_section() and row["type"] != "spec":
            problems.append((section, item_id, f"is a {row['type']}, not a spec", True))
    return problems


# A text with each reference followed by what it names, `#12 «Title»`, `#12 (deleted)` or
# `#12 (missing)`, so a reader sees the item without looking it up. The title goes in «» so that a
# reference already in parentheses does not nest them.
def expand_references(conn, text):
    def expanded(match):
        row = conn.execute("SELECT title, deleted FROM latest WHERE item_id = ?", (int(match.group(1)),)).fetchone()
        if row is None or row["deleted"]:
            return f"{match.group(0)} ({'missing' if row is None else 'deleted'})"
        return f"{match.group(0)} «{row['title']}»"
    return REFERENCE.sub(expanded, text or "")


# A warning for each wrong reference in a text being written (`what`: "body" or "note").
def warn_references(conn, text, what):
    for section, item_id, problem, about_section in reference_problems(conn, text):
        where = f" in {section}" if about_section else ""
        warn(f"the {what} mentions #{item_id}{where}, which {problem}")


# With --json, print `data` (rows become dicts) as JSON instead of lines; tells the caller so.
def emit_json(args, data):
    if not args.json:
        return False
    if isinstance(data, list):
        data = [dict(row) if isinstance(row, sqlite3.Row) else row for row in data]
    elif isinstance(data, sqlite3.Row):
        data = dict(data)
    print(json.dumps(data, ensure_ascii=False))
    return True


# Whether an item can hold a rank: the same rule as RANKABLE_SQL.
def rankable(row):
    return row["status"] in RANKABLE or (row["type"] == "spec" and row["status"] == "draft")


# Give the ranked open/doing items (and draft specs) consecutive ranks 1..k in their current order, one list per
# parent (the top level is the list of the items without one), dropping the rank of anything that
# can no longer hold one (closed, postponed, deleted).
def renumber(conn):
    unrankable = ("FROM ranks WHERE item_id NOT IN "
                  "(SELECT item_id FROM latest WHERE deleted = 0 AND " + RANKABLE_SQL + ")")
    # A rank lost by a change of the item (closed, postponed, deleted) is that item's rank change.
    for row in conn.execute("SELECT item_id, rank " + unrankable).fetchall():
        log_rank(conn, row["item_id"], row["rank"], None)
    conn.execute("DELETE " + unrankable)
    rows = conn.execute("SELECT r.item_id, l.parent FROM ranks r JOIN latest l ON l.item_id = r.item_id "
                        "ORDER BY r.rank, r.item_id").fetchall()
    positions = Counter()
    for row in rows:
        positions[row["parent"]] += 1
        conn.execute("UPDATE ranks SET rank = ? WHERE item_id = ?", (positions[row["parent"]], row["item_id"]))


# Log a change of an item's own rank (`None`: out of the list), with who made it; nothing when it is the same.
def log_rank(conn, item_id, old, new):
    if old != new:
        conn.execute("INSERT INTO rank_changes (item_id, old_rank, new_rank, date, user_id) VALUES (?, ?, ?, ?, ?)",
                     (item_id, old, new, now(), writer(conn, "rank")))


# An item's rank now; None out of the list.
def current_rank(conn, item_id):
    row = conn.execute("SELECT rank FROM ranks WHERE item_id = ?", (item_id,)).fetchone()
    return row["rank"] if row else None


# What a rank write says it wrote: the item's position, or the backlog for 0.
def rank_line(item_id, position):
    return f"#{item_id} rank {position}" if position else f"#{item_id} backlog"


# Put the item at position `position` of its ranked list, its parent's or the top level's (0 = out
# of the list), shifting the rest.
def set_rank(conn, item_id, position):
    row = get_item(conn, item_id)
    if position < 0:
        raise TrackError("rank must be 0 (backlog) or a position from 1")
    old = current_rank(conn, item_id)
    conn.execute("DELETE FROM ranks WHERE item_id = ?", (item_id,))
    renumber(conn)
    if position != 0:
        if not rankable(row):
            raise TrackError(f"#{item_id} is {row['status']}; only open/doing items and draft specs can be ranked")
        # Shift everything of the same list at or after the target position, then drop it in.
        conn.execute("UPDATE ranks SET rank = rank + 1 WHERE rank >= ? AND item_id IN "
                     "(SELECT item_id FROM latest WHERE parent IS ?)", (position, row["parent"]))
        conn.execute("INSERT INTO ranks (item_id, rank) VALUES (?, ?)", (item_id, position))
        renumber(conn)
    # The rank it ended with: a position past the end of its list becomes the last one.
    log_rank(conn, item_id, old, current_rank(conn, item_id))


# Move an item to done/dropped: closed date set, rank cleared, optional final note; warns when
# questions are left unanswered or children open (a parent closes only by hand, and alone).
def close_item(conn, item_id, status, final_note):
    row = get_item(conn, item_id)
    if row["status"] == status:
        # Already so: no version, and the closing date stays; a final note is still a change.
        warn(f"#{item_id} is already {status}: " + ("only the note is written" if final_note else "nothing written"))
    else:
        new_version(conn, item_id, {"status": status, "closed": today()})
        renumber(conn)
    if final_note:
        print(f"note {add_note(conn, item_id, final_note)} on #{item_id}")
    still_open = [f"note {row['note_id']}" for row in open_questions(conn, item_id)]
    if still_open:
        count = "an open question" if len(still_open) == 1 else f"{len(still_open)} open questions"
        warn(f"#{item_id} is closed with {count}: {', '.join(still_open)}")
    open_children = [f"#{child['item_id']}" for child in children(conn, item_id) if child["status"] not in CLOSED]
    if open_children:
        warn(f"#{item_id} is closed with open children: {', '.join(open_children)}")


# Append a note and return its id; its references are checked like a body's, as a warning.
def add_note(conn, item_id, text):
    cur = conn.execute("INSERT INTO notes (item_id, date, text, user_id) VALUES (?, ?, ?, ?)",
                       (item_id, now(), text, writer(conn, "note")))
    warn_references(conn, text, "note")
    return cur.lastrowid


# A note's text from the command line, a file or stdin; never empty.
def note_text(args):
    text = read_text(args.text, args.file)
    if not text:
        raise TrackError("empty note")
    return text


# An item's live notes (and its deleted ones, flagged `deleted`, with `include_deleted`), oldest first, as dicts saying
# whether each is a question (`question`), which note answers it (`answered_by`), which live questions it answers
# (`answers`, a list), and when and by whom it was last edited (`edited`, `edited_by`: null when never).
def item_notes(conn, item_id, include_deleted=False):
    rows = conn.execute(
        "SELECT n.id, n.item_id, n.date, n.text, u.name AS user, q.note_id IS NOT NULL AS question, "
        "a.note_id AS answered_by, (SELECT group_concat(b.question_id) FROM answers b JOIN current_notes bq "
        "ON bq.id = b.question_id WHERE b.note_id = n.id AND bq.deleted = 0) AS answers, "
        "n.edited, eu.name AS edited_by, n.deleted "
        "FROM current_notes n LEFT JOIN users u ON u.id = n.user_id LEFT JOIN users eu ON eu.id = n.edited_by_id "
        f"LEFT JOIN questions q ON q.note_id = n.id LEFT JOIN {LIVE_ANSWERS} a ON a.question_id = n.id "
        "WHERE n.item_id = ? AND (? OR n.deleted = 0) ORDER BY n.id", (item_id, include_deleted)).fetchall()
    return [dict(row, answers=sorted(int(i) for i in row["answers"].split(",")) if row["answers"] else [])
            for row in rows]


# The mark a question or an answer carries when a note is printed; nothing for a plain note.
def note_label(note):
    if note["question"]:
        state = f"answered in {note['answered_by']}" if note["answered_by"] else "open"
        return f" [question {note['id']}, {state}]"
    if note["answers"]:
        return f" [answer {note['id']} to {', '.join(str(i) for i in note['answers'])}]"
    return ""


# The unanswered questions of the live items (of one item, when given), oldest first, each with
# its item's fields.
def open_questions(conn, item_id=None):
    sql = ("SELECT l.*, n.id AS note_id, n.date AS asked, n.text FROM current_notes n "
           "JOIN questions q ON q.note_id = n.id JOIN latest l ON l.item_id = n.item_id "
           f"WHERE l.deleted = 0 AND n.deleted = 0 AND n.id NOT IN (SELECT question_id FROM {LIVE_ANSWERS})")
    params = ()
    if item_id is not None:
        sql, params = sql + " AND n.item_id = ?", (item_id,)
    return conn.execute(sql + " ORDER BY n.id", params).fetchall()


# Every line break as `\n`, wherever the text came from (Windows `\r\n`, old Mac `\r`).
def normalize_newlines(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


# The name that means "standard input" wherever a text or a text's file is expected.
STDIN = "-"


# Whether a text given inline (`text`) or by file (`path`) comes from stdin: a file `-`, or an
# inline text that is exactly `-` (never meant literally, so it must not be stored as one).
def reads_stdin(text, path):
    return path == STDIN or (path is None and text == STDIN)


# A body/note from the command line, from a file (`path`), or from stdin when either is `-`, so
# multi-line text needs no temporary file. Line breaks normalized; text from a file or stdin also
# loses a leading byte-order mark (Windows PowerShell 5.1 puts one in front of what it pipes) and its
# trailing line breaks. Empty stdin is refused: it means the pipe failed, and storing it would
# silently empty the text. A file that cannot be read (missing, a folder, not UTF-8) is refused by name.
def read_text(text, path):
    if reads_stdin(text, path):
        text = sys.stdin.read()
        if not text.strip():
            raise TrackError("empty stdin: nothing was written")
        path = STDIN
    elif path:
        try:
            with open(path, encoding="utf-8", newline="") as f:
                text = f.read()
        except FileNotFoundError:
            raise TrackError(f"no such file: {path} (nothing was written)")
        except (OSError, UnicodeDecodeError) as error:
            raise TrackError(f"cannot read {path}: {error} (nothing was written)")
    if not path:
        return normalize_newlines(text or "")
    return normalize_newlines(text.removeprefix("﻿")).rstrip("\n")


# Refuse a write when the item changed since the caller read it (`--if-version N`), so an edit
# made meanwhile (in the GUI, say) is never overwritten unseen.
def check_version(row, expected):
    if expected is not None and row["version"] != expected:
        raise TrackError(f"#{row['item_id']} is at v{row['version']}, not v{expected}: read it again")


# --- body sections: the markdown headings of a body ------------------------------------------

# A heading line split into (level, title); None for any other line.
def parse_heading(line):
    stripped = line.lstrip("#")
    level = len(line) - len(stripped)
    if 0 < level <= 6 and (stripped == "" or stripped[0] in " \t"):
        return level, stripped.strip()
    return None


# A title as the user typed it, with or without its `#`s, reduced to what is compared.
def normalize_title(title):
    heading = parse_heading(title.strip())
    return (heading[1] if heading else title.strip()).casefold()


# The markers that open and close a fenced code block, and how far a marker may be indented.
FENCES = ("```", "~~~")
FENCE_MAX_INDENT = 3


# The fence a line opens or closes (``` or ~~~), or None for any other line.
def fence_marker(line):
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > FENCE_MAX_INDENT:
        return None
    return next((fence for fence in FENCES if stripped.startswith(fence)), None)


# The sections of a body as dicts: level, title, heading line index, and the [start, end) line
# range of the content, which runs to the next heading of the same or a higher level (so a
# section's subsections are part of its content). A line inside a fenced code block is never a
# heading, so a code example may have a `#` comment at column 0; a fence never closed runs to the end.
def parse_sections(body):
    lines = body.split("\n") if body else []
    sections = []
    fence = None
    for index, line in enumerate(lines):
        marker = fence_marker(line)
        if fence:
            # Inside a block: only the same kind of fence closes it.
            fence = None if marker == fence else fence
            continue
        if marker:
            fence = marker
            continue
        heading = parse_heading(line)
        if heading:
            sections.append({"level": heading[0], "title": heading[1], "heading": index,
                             "start": index + 1, "end": len(lines)})
    for position, section in enumerate(sections):
        for later in sections[position + 1:]:
            if later["level"] <= section["level"]:
                section["end"] = later["heading"]
                break
    return lines, sections


# The first section whose title matches, `#`s and case ignored; an error when there is none.
def find_section(sections, title):
    wanted = normalize_title(title)
    for section in sections:
        if section["title"].casefold() == wanted:
            return section
    raise TrackError(f"no section '{title}'")


# The content lines of a section, without the heading and without surrounding blank lines.
def section_content(lines, section):
    content = lines[section["start"]:section["end"]]
    while content and content[-1].strip() == "":
        content.pop()
    while content and content[0].strip() == "":
        content.pop(0)
    return content


# The body with one section's content replaced (heading kept); the new text stands alone with a
# blank line after it when another section follows.
def replace_section(lines, section, text):
    new_lines = text.split("\n") if text else []
    if section["end"] < len(lines):
        new_lines.append("")
    return "\n".join(lines[:section["start"]] + new_lines + lines[section["end"]:])


# The body with a section inserted at line `at`: `#`s to the level, the title, the content.
def insert_section(lines, at, level, title, text):
    new_lines = ["#" * level + " " + title] + (text.split("\n") if text else [])
    if at < len(lines):
        new_lines.append("")
    if at > 0 and lines[at - 1].strip() != "":
        new_lines.insert(0, "")
    return "\n".join(lines[:at] + new_lines + lines[at:])


# --- fixed sections: every type's body is the same sections, in the same order ----------------

# The heading level of the fixed sections; a deeper heading is a free subsection.
SECTION_LEVEL = 2
# The sections file of the database in use, set when the command starts (see `sections_path`).
SECTIONS_FILE = None


# The sections file next to the database: the sections of each type's body, in order, and the
# section whose references must be specs. They belong to the project (their titles are in its
# language), not to the tracker. A body has exactly its type's sections as its top-level sections
# (`##`), and nothing else before or at their level; only subsections (`###` and deeper) are free.
def sections_path(db_path):
    base, _ = os.path.splitext(db_path)
    return base + ".sections.json"


# The project's sections, read once and only when something needs them: {type: titles} and the
# Specs section's title (None when the project has none). A missing or broken file is an error.
@functools.lru_cache(maxsize=None)
def project_sections(path):
    if not os.path.exists(path):
        raise TrackError(f"no sections file {path}: it lists each type's sections (see 'Fixed sections' in tracker.md)")
    try:
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
        sections, specs = config["sections"], config["specs_section"]
        # Every type with at least one title, every title a non-empty text and none repeated.
        valid = (set(sections) == set(TYPES)
                 and all(titles and all(isinstance(t, str) and t.strip() for t in titles)
                         and len(set(titles)) == len(titles) for titles in sections.values())
                 and (specs is None or isinstance(specs, str)))
        if not valid:
            raise ValueError(f"expected every type ({', '.join(TYPES)}) with its titles, and specs_section")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise TrackError(f"bad sections file {path}: {error}")
    return {type_: tuple(titles) for type_, titles in sections.items()}, specs


# The fixed sections of a type, in order.
def type_sections(type_):
    return project_sections(SECTIONS_FILE)[0][type_]


# The section whose references must all be specs (what an item implements or is about), or None.
def specs_section():
    return project_sections(SECTIONS_FILE)[1]


# The body of a new item with no text: its type's sections, empty.
def template_body(type_):
    return "\n\n".join("#" * SECTION_LEVEL + " " + title for title in type_sections(type_))


# Why a body does not follow its type's sections, or None when it does.
def template_problem(type_, body):
    lines, sections = parse_sections(body)
    top = [section for section in sections if section["level"] <= SECTION_LEVEL]
    # Anything but blank lines before the first fixed section (text, a subsection) is outside them.
    first = top[0]["heading"] if top else len(lines)
    if any(line.strip() for line in lines[:first]):
        return "text before the first section"
    expected = ["#" * SECTION_LEVEL + " " + title for title in type_sections(type_)]
    found = ["#" * section["level"] + " " + section["title"] for section in top]
    if found != expected:
        return f"expected: {', '.join(expected)}; found: {', '.join(found) or 'no sections'}"
    return None


# Refuse a body that does not follow its type's sections.
def check_template(type_, body):
    problem = template_problem(type_, body)
    if problem:
        raise TrackError(f"the body does not follow the {type_} sections ({problem})")


# A section title as the user typed it, as the sections spell it; an error when no type has it.
def fixed_title(title):
    wanted = normalize_title(title)
    for titles in project_sections(SECTIONS_FILE)[0].values():
        for fixed in titles:
            if fixed.casefold() == wanted:
                return fixed
    raise TrackError(f"no type has a section '{title}'")


# One section of an item as text, or None when the item has no such section (its type has not,
# or its body is an old one that does not follow the sections).
def item_section(row, title):
    if title not in type_sections(row["type"]):
        return None
    lines, sections = parse_sections(row["body"])
    for section in sections:
        if section["level"] == SECTION_LEVEL and section["title"] == title:
            return "\n".join(section_content(lines, section))
    return None


# Print rows one line each, each followed by the content of section `title` when one is asked
# (with a blank line between items), or the rows with that section as JSON.
def print_rows(args, rows, prefix=lambda row: ""):
    title = fixed_title(args.section) if args.section else None
    if args.json:
        extra = (lambda row: {"section": item_section(row, title)}) if title else (lambda row: {})
        emit_json(args, [dict(row, **extra(row)) for row in rows])
        return
    width, status = subject_width(rows), status_width(rows)
    for position, row in enumerate(rows):
        if title and position > 0:
            print()
        print(format_line(row, prefix(row), width, status))
        if not title:
            continue
        content = item_section(row, title)
        if title not in type_sections(row["type"]):
            print(f"(a {row['type']} has no section '{title}')")
        elif content is None:
            print(f"(no section '{title}')")
        elif content:
            print(content)


# --- commands ---------------------------------------------------------------------------------

# The next order of one list (the children of `parent`, None for the top level): doing first, then
# the ranked items (open, or a draft spec) by rank.
def next_list(conn, parent):
    return conn.execute(
        "SELECT * FROM latest WHERE deleted = 0 AND parent IS ? AND "
        "(status = 'doing' OR (rank IS NOT NULL AND " + RANKABLE_SQL + ")) "
        "ORDER BY status = 'doing' DESC, rank IS NULL, rank, item_id", (parent,)).fetchall()


# The rows `next` shows, each with its `depth`: the first `limit` items of a list, each followed by
# what comes next inside it (its doing children, then its first ranked one), down every level.
def next_rows(conn, parent, limit=None, depth=0):
    rows = next_list(conn, parent)
    if limit is not None:
        rows = rows[:limit]
    else:
        # Inside an item: the started children, then the one to start next.
        doing = [row for row in rows if row["status"] == "doing"]
        rows = doing + [row for row in rows if row["status"] != "doing"][:1]
    shown = []
    for row in rows:
        shown.append(dict(row, depth=depth))
        shown += next_rows(conn, row["item_id"], depth=depth + 1)
    return shown


def cmd_next(conn, args):
    if args.id is not None:
        get_item(conn, args.id)
    rows = next_rows(conn, args.id, args.n)
    rank = lambda row: f"{row['rank']:>2}. " if row["rank"] is not None else " -. "
    print_rows(args, rows, lambda row: "    " * row["depth"] + rank(row))
    return False


def cmd_list(conn, args):
    where, params = ["deleted = ?"], [1 if args.deleted else 0]
    if args.type:
        where.append("type = ?")
        params.append(check_type(args.type))
    if args.status:
        where.append("status = ?")
        params.append(check_status(args.status))
    elif not args.all:
        where.append("status NOT IN ('done', 'dropped')")
    if args.subject:
        where.append("subject = ? COLLATE NOCASE")
        params.append(args.subject)
    if args.parent is not None:
        where.append("parent = ?")
        params.append(args.parent)
    sql = "SELECT * FROM latest WHERE " + " AND ".join(where) + " ORDER BY item_id"
    rows = conn.execute(sql, params).fetchall()
    notes = notes_texts(conn)
    if args.search:
        rows = [row for row in rows if matches_search(row, notes.get(row["item_id"], ""), args.search)]
    if args.mentions is not None:
        rows = [row for row in rows if args.mentions in mentioned_ids(row["body"])]
    prefix = lambda row: ""
    if args.sort == "mentions":
        # How many other live items each body mentions, most first: the items that gather others.
        live = {row["item_id"] for row in conn.execute("SELECT item_id FROM latest WHERE deleted = 0")}
        counts = {row["item_id"]: len(set(mentioned_ids(row["body"])) & live - {row["item_id"]}) for row in rows}
        rows = sorted(rows, key=lambda row: (-counts[row["item_id"]], row["item_id"]))
        rows = [dict(row, mentions_count=counts[row["item_id"]]) for row in rows]
        prefix = lambda row: f"{row['mentions_count']:>3} "
    if args.json:
        # The notes' text rides along so a client can read it without one `show` per item.
        rows = [dict(row, notes_text=notes.get(row["item_id"], "")) for row in rows]
    print_rows(args, rows, prefix)
    return False


# Who wrote something, as the text output says it after its date (` by NAME`); nothing when unknown.
def by(name):
    return f" by {name}" if name else ""


def cmd_show(conn, args):
    row = get_item(conn, args.id, include_deleted=args.deleted)
    if args.version is not None:
        old = conn.execute(
            f"SELECT {', '.join('v.' + column for column in VERSION_COLUMNS)}, i.created, NULL AS rank, {USERS_COLUMNS} "
            f"FROM versions v JOIN items i ON i.id = v.item_id {USERS_JOIN} "
            "WHERE v.item_id = ? AND v.version = ?", (args.id, args.version)).fetchone()
        if old is None:
            raise TrackError(f"#{args.id} has no version {args.version}")
        row = old
    notes = [dict(note) for note in item_notes(conn, args.id, include_deleted=args.deleted_notes)]
    if args.expand:
        # Text output shows the expanded texts; JSON adds them beside the raw ones, which an editor needs.
        expanded_body = expand_references(conn, row["body"])
        for note in notes:
            note["expanded_text"] = expand_references(conn, note["text"])
        if args.json:
            parent = expand_references(conn, f"#{row['parent']}") if row["parent"] is not None else None
            row = dict(row, expanded_body=expanded_body, expanded_parent=parent)
        else:
            row = dict(row, body=expanded_body)
            notes = [dict(note, text=note["expanded_text"]) for note in notes]
    kids = sorted((dict(kid) for kid in children(conn, args.id)), key=next_order)
    # The body's headings ride along (as `sections` prints them), so a client shows an item's outline without a second call.
    sections = [{"level": s["level"], "title": s["title"]} for s in parse_sections(row["body"])[1]]
    if emit_json(args, dict(row, notes=notes, children=kids, sections=sections)):
        return False
    rank = f"  rank {row['rank']}" if row["rank"] is not None else ""
    closed = f"  closed {row['closed']}" if row["closed"] else ""
    deleted = "  DELETED" if row["deleted"] else ""
    print(f"#{row['item_id']} {row['type']} {row['status']}{rank}  [{row['subject']}]  {row['title']}{deleted}")
    print(f"created {row['created']}{by(row['created_by'])}{closed}  v{row['version']} {row['changed']}{by(row['changed_by'])}")
    if row["parent"] is not None:
        print(f"parent {expand_references(conn, '#' + str(row['parent']))}")
    if kids:
        print("children:")
        width, status = subject_width(kids), status_width(kids)
        for kid in kids:
            print(format_line(kid, f"  {kid['rank']:>2}. " if kid["rank"] is not None else "   -. ", width, status))
    if row["body"]:
        print()
        print(row["body"])
    if notes:
        print()
        for note in notes:
            edited = f" (edited {note['edited']}{by(note['edited_by'])})" if note["edited"] else ""
            deleted = " DELETED" if note["deleted"] else ""
            # Every note's id shows, so it can be edited or deleted: a question's and an answer's in their mark.
            label = note_label(note) or f" [note {note['id']}]"
            print(f"- {note['date']}{by(note['user'])}{label}{edited}{deleted}: {note['text']}")
    return False


def cmd_history(conn, args):
    get_item(conn, args.id, include_deleted=True)
    rows = conn.execute(
        f"SELECT {', '.join('v.' + column for column in VERSION_COLUMNS)}, u.name AS changed_by FROM versions v {USERS_JOIN} "
        "WHERE v.item_id = ? ORDER BY v.version", (args.id,)).fetchall()
    if emit_json(args, rows):
        return False
    width, status = subject_width(rows), status_width(rows)
    # Who made each version, after its date; `?` when unknown (written before users existed).
    users = [row["changed_by"] or "?" for row in rows]
    user_width = max(len(user) for user in users)
    for row, user in zip(rows, users):
        deleted = "  DELETED" if row["deleted"] else ""
        parent = f"  parent #{row['parent']}" if row["parent"] is not None else ""
        print(f"v{row['version']:<3} {row['changed']}  {user:<{user_width}}  {row['type']:<8} {row['status']:<{status}} "
              f"{row['subject']:<{width}} {row['title']}{deleted}{parent}")
    return False


# Both directions of an item's references: the items its body and notes mention, and the items
# whose body or notes mention it, each saying where (`in`). A mentioned id that is not a live item
# is listed as missing or deleted.
def cmd_refs(conn, args):
    if args.check:
        return check_references(conn, args)
    if args.id is None:
        raise TrackError("refs needs an id or --check")
    row = get_item(conn, args.id)
    notes = notes_texts(conn)
    mentions, missing = [], []
    for item_id, places in reference_places(row, notes.get(args.id, "")).items():
        target = conn.execute("SELECT * FROM latest WHERE item_id = ?", (item_id,)).fetchone()
        if target is None or target["deleted"]:
            missing.append({"item_id": item_id, "state": "missing" if target is None else "deleted", "in": places})
        else:
            mentions.append(dict(target, **{"in": places}))
    others = conn.execute("SELECT * FROM latest WHERE deleted = 0 AND item_id != ? ORDER BY item_id", (args.id,)).fetchall()
    mentioned_by = []
    for other in others:
        places = reference_places(other, notes.get(other["item_id"], "")).get(args.id)
        if places:
            mentioned_by.append(dict(other, **{"in": places}))
    if args.type:
        check_type(args.type)
        mentions = [r for r in mentions if r["type"] == args.type]
        mentioned_by = [r for r in mentioned_by if r["type"] == args.type]
    if emit_json(args, {"mentions": mentions, "missing": missing, "mentioned_by": mentioned_by}):
        return False
    # Only a reference that is not in the body says where it is: the body is the usual place.
    in_notes = lambda places: "" if "body" in places else "  (in notes)"
    width = subject_width(mentions + mentioned_by)
    print(f"#{args.id} mentions:")
    for target in mentions:
        print(format_line(target, "  ", width) + in_notes(target["in"]))
    for target in missing:
        where = "" if "body" in target["in"] else ", in notes"
        print(f"  #{target['item_id']:<4} ({target['state']}{where})")
    print(f"#{args.id} is mentioned by:")
    for other in mentioned_by:
        print(format_line(other, "  ", width) + in_notes(other["in"]))
    return False


# Every wrong reference in the bodies of the live items: missing, deleted, or not a spec in the
# Specs section. The notes are history and are never checked: a note that names an item deleted
# afterwards is not wrong.
def check_references(conn, args):
    rows = conn.execute("SELECT * FROM latest WHERE deleted = 0 ORDER BY item_id").fetchall()
    found = [(row, reference_problems(conn, row["body"])) for row in rows]
    found = [(row, problems) for row, problems in found if problems]
    if emit_json(args, [{"item_id": row["item_id"], "section": section, "ref": item_id, "problem": problem}
                        for row, problems in found for section, item_id, problem, _ in problems]):
        return False
    width = subject_width([row for row, _ in found])
    for row, problems in found:
        print(format_line(row, width=width))
        for section, item_id, problem, _ in problems:
            print(f"  {section or 'body'}: #{item_id} {problem}")
    return False


def cmd_add(conn, args):
    check_type(args.type)
    status = check_status(args.status)
    if status in CLOSED:
        raise TrackError("a new item cannot be done or dropped")
    check_type_status(args.type, status)
    if args.parent is not None:
        get_item(conn, args.parent)
    body = read_text(args.body, args.body_file) or template_body(args.type)
    check_template(args.type, body)
    cur = conn.execute("INSERT INTO items (created) VALUES (?)", (today(),))
    item_id = cur.lastrowid
    conn.execute(
        "INSERT INTO versions (item_id, version, changed, type, status, subject, title, body, parent, user_id) "
        "VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
        (item_id, now(), args.type, status, args.subject or "", args.title, body, args.parent, writer(conn, "item")))
    if args.rank:
        set_rank(conn, item_id, args.rank)
    warn_references(conn, body, "body")
    print(f"#{item_id}")
    return True


def cmd_sections(conn, args):
    if args.check:
        return check_sections(conn, args)
    if args.types:
        return list_type_sections(args)
    if args.id is None:
        raise TrackError("sections needs an id, --check or --types")
    _, sections = parse_sections(get_item(conn, args.id)["body"])
    if emit_json(args, [{"level": s["level"], "title": s["title"]} for s in sections]):
        return False
    for section in sections:
        print("#" * section["level"] + " " + section["title"])
    return False


# Every type's fixed sections, in order: what a new item's body starts as (its template), for a form to show.
def list_type_sections(args):
    if emit_json(args, {type_: list(type_sections(type_)) for type_ in TYPES}):
        return False
    for type_ in TYPES:
        print(f"{type_}: " + ", ".join("#" * SECTION_LEVEL + " " + title for title in type_sections(type_)))
    return False


# Every live item whose body does not follow its type's sections, with why; nothing when all do.
def check_sections(conn, args):
    rows = conn.execute("SELECT * FROM latest WHERE deleted = 0 ORDER BY item_id").fetchall()
    found = [(row, template_problem(row["type"], row["body"])) for row in rows]
    found = [(row, problem) for row, problem in found if problem]
    if emit_json(args, [{"item_id": row["item_id"], "type": row["type"], "title": row["title"],
                         "problem": problem} for row, problem in found]):
        return False
    width = subject_width([row for row, _ in found])
    for row, problem in found:
        print(format_line(row, width=width))
        print(f"  {problem}")
    return False


def cmd_section(conn, args):
    row = get_item(conn, args.id)
    lines, sections = parse_sections(row["body"])
    section = find_section(sections, args.title)
    if args.set is None and args.set_file is None:
        content = section_content(lines, section)
        if not emit_json(args, "\n".join(content)):
            for line in content:
                print(line)
        return False
    check_version(row, args.if_version)
    text = read_text(args.set, args.set_file)
    # Compared as `section` reads it: the same content is no change, whatever blank lines around it.
    same = text == "\n".join(section_content(lines, section))
    body = row["body"] if same else replace_section(lines, section, text)
    check_body_changes(row, body, given_inline(args.set, args.set_file))
    new_version(conn, args.id, {"body": body})
    return True


def cmd_add_section(conn, args):
    row = get_item(conn, args.id)
    check_version(row, args.if_version)
    lines, sections = parse_sections(row["body"])
    heading = parse_heading(args.title.strip())
    level, title = heading if heading else (args.level, args.title.strip())
    if not title:
        raise TrackError("empty section title")
    if level <= SECTION_LEVEL:
        raise TrackError(f"only subsections ({'#' * (SECTION_LEVEL + 1)} or deeper) can be added: "
                         f"the sections of a {row['type']} are fixed")
    if any(section["title"].casefold() == title.casefold() for section in sections):
        raise TrackError(f"section '{title}' already exists")
    if args.after:
        at = find_section(sections, args.after)["end"]
    else:
        at = len(lines)
    body = insert_section(lines, at, level, title, read_text(args.body, args.body_file))
    new_version(conn, args.id, {"body": body})
    return True


# Replace one exact piece of an item's body (optionally only inside one section). It must appear
# exactly once there: zero or several matches change nothing, so a short text that happens to
# repeat elsewhere is never replaced by accident.
def cmd_replace(conn, args):
    row = get_item(conn, args.id)
    check_version(row, args.if_version)
    if reads_stdin(args.old, args.old_file) and reads_stdin(args.new, args.new_file):
        raise TrackError("only one of the texts can read stdin (old or new, inline or by file)")
    old = read_text(args.old, args.old_file)
    new = read_text(args.new, args.new_file)
    if not old:
        raise TrackError("empty text to replace")
    body = row["body"] or ""
    start, end, where = 0, len(body), ""
    if args.section:
        lines, sections = parse_sections(body)
        section = find_section(sections, args.section)
        # Character offsets of the section's content lines (heading excluded).
        end = len("\n".join(lines[:section["end"]]))
        start = min(len("\n".join(lines[:section["start"]])) + 1, end)
        where = f" in section '{section['title']}'"
    count = body[start:end].count(old)
    if count != 1:
        found = "not found" if count == 0 else f"found {count} times"
        raise TrackError(f"text {found}{where} in #{args.id}; it must appear exactly once (add context)")
    position = body.index(old, start, end)
    new_body = body[:position] + new + body[position + len(old):]
    # The new text is the one written: whether it came inline says whether cmd could have cut it.
    check_body_changes(row, new_body, given_inline(args.new, args.new_file))
    new_version(conn, args.id, {"body": new_body})
    return True


def cmd_note(conn, args):
    get_item(conn, args.id)
    print(f"note {add_note(conn, args.id, note_text(args))} on #{args.id}")
    return True


def is_question(conn, note_id):
    return conn.execute("SELECT 1 FROM questions WHERE note_id = ?", (note_id,)).fetchone() is not None


# A note as it stands (`current_notes`); an error when there is none, or when it is deleted (with `deleted`, when it
# is not: what a restore needs).
def find_note(conn, note_id, deleted=False):
    note = conn.execute("SELECT * FROM current_notes WHERE id = ?", (note_id,)).fetchone()
    if note is None:
        raise TrackError(f"no note {note_id}")
    if bool(note["deleted"]) != deleted:
        raise TrackError(f"note {note_id} is {'not ' if deleted else ''}deleted")
    return note


# Log one change of a note of a live item: its new text, or its delete (1) or restore (0).
def change_note(conn, note, text=None, deleted=None):
    get_item(conn, note["item_id"])
    conn.execute("INSERT INTO note_changes (note_id, text, deleted, date, user_id) VALUES (?, ?, ?, ?, ?)",
                 (note["id"], text, deleted, now(), writer(conn, "note")))
    print(f"note {note['id']} on #{note['item_id']}")


# A note's new text, its references checked like a new note's; the text it had stays in its history. The same text
# writes nothing.
def cmd_edit_note(conn, args):
    note = find_note(conn, args.note)
    text = note_text(args)
    if text == note["text"]:
        warn(f"note {args.note} already says that: nothing written")
        return False
    change_note(conn, note, text=text)
    warn_references(conn, text, "note")
    return True


# Hide a note, which `restore-note` brings back: a deleted question is no longer open, a deleted answer leaves its
# questions open (until restored, or answered again).
def cmd_delete_note(conn, args):
    change_note(conn, find_note(conn, args.note), deleted=1)
    return True


def cmd_restore_note(conn, args):
    change_note(conn, find_note(conn, args.note, deleted=True), deleted=0)
    return True


# An existing live note of an item, as `ask --note` and `answer --note` mark it; an error when the note
# does not exist, is deleted or belongs to another item.
def existing_note(conn, note_id, item_id):
    note = find_note(conn, note_id)
    if note["item_id"] != item_id:
        raise TrackError(f"note {note_id} is not a note of #{item_id}")
    return note


# The note `ask` or `answer` marks: an existing one (`--note`) or a new one with the text given. Marking
# an existing note is a note write too: it needs a user and dates their last note change.
def marked_note(conn, args, item_id):
    if args.note is None:
        return add_note(conn, item_id, note_text(args))
    if args.text is not None or args.file is not None:
        raise TrackError("a text or --note, not both")
    note_id = existing_note(conn, args.note, item_id)["id"]
    writer(conn, "note")
    return note_id


# A question note, open until `answer`: a new note, or an existing one with --note (how the notes
# written before questions existed become questions); prints its note id.
def cmd_ask(conn, args):
    get_item(conn, args.id)
    if args.note is not None and is_question(conn, args.note):
        existing_note(conn, args.note, args.id)
        raise TrackError(f"note {args.note} is already a question")
    note_id = marked_note(conn, args, args.id)
    conn.execute("INSERT INTO questions (note_id) VALUES (?)", (note_id,))
    print(f"note {note_id}")
    return True


# The note that answers one or more open questions of an item, which closes them: a new note, or an
# existing one with --note, later than every question and not a question itself; prints its id.
def cmd_answer(conn, args):
    questions = []
    for note_id in args.notes:
        question = find_note(conn, note_id)
        if not is_question(conn, note_id):
            raise TrackError(f"note {note_id} is not a question")
        answer = conn.execute(f"SELECT note_id FROM {LIVE_ANSWERS} WHERE question_id = ?", (note_id,)).fetchone()
        if answer is not None:
            raise TrackError(f"note {note_id} is already answered (note {answer['note_id']})")
        questions.append(question)
    if len({question["item_id"] for question in questions}) > 1:
        raise TrackError("questions of different items: an answer is a note of one item")
    item_id = questions[0]["item_id"]
    get_item(conn, item_id)
    note_id = marked_note(conn, args, item_id)
    # A new note is always the newest and never a question; an existing one is checked.
    for question in questions:
        if note_id < question["id"]:
            raise TrackError(f"note {note_id} is older than question {question['id']}")
    if is_question(conn, note_id):
        raise TrackError(f"note {note_id} is a question")
    # A question whose answer was deleted takes the new one in its place.
    conn.executemany("INSERT OR REPLACE INTO answers (question_id, note_id) VALUES (?, ?)",
                     [(question["id"], note_id) for question in questions])
    print(f"note {note_id}")
    return True


# Every unanswered question of the live items: its note and item on one line, its text below.
def cmd_questions(conn, args):
    rows = open_questions(conn)
    if emit_json(args, rows):
        return False
    width = subject_width(rows)
    for row in rows:
        print(format_line(row, f"note {row['note_id']:<4} ", width))
        for line in row["text"].split("\n"):
            print(f"  {line}")
    return False


# Change some fields of an item in one version. A field given the value it already has is no change:
# with nothing else changing, nothing is written and a line says so; a body that would not change
# with nothing else changing is refused, like any text write (see `check_body_changes`).
def cmd_set(conn, args):
    row = get_item(conn, args.id)
    check_version(row, args.if_version)
    changes, rank, body_inline = {}, None, False
    for assignment in args.assignments:
        if "=" not in assignment:
            raise TrackError(f"expected field=value, got '{assignment}'")
        field, value = assignment.split("=", 1)
        if field not in FIELDS:
            raise TrackError(f"unknown field '{field}' (one of {', '.join(FIELDS)})")
        if field == "type":
            check_type(value)
        elif field == "status":
            check_status(value)
            # Closing sets the date, reopening clears it; the same status leaves it as it is.
            if value != row["status"]:
                changes["closed"] = today() if value in CLOSED else None
        elif field == "rank":
            rank = int(value)
            continue
        elif field == "parent":
            value = parent_value(value)
        elif field == "body":
            # `body=@PATH` reads a file (`@-` stdin); `body=-` reads stdin as well.
            body_inline = not value.startswith("@") and value != STDIN
            value = read_text(None, value[1:]) if value.startswith("@") else read_text(value, None)
        changes[field] = value
    changed = {field: value for field, value in changes.items() if row[field] != value}
    if changes and not changed:
        if "body" in changes:
            check_body_changes(row, changes["body"], body_inline)
        already = [f"{field}={value}" for field, value in changes.items()]
        warn(f"#{args.id} already has {', '.join(already)}: nothing written")
    # All the field changes make one version; the rank is a position, kept outside it.
    if changed:
        new_version(conn, args.id, changed)
    renumber(conn)
    if rank is not None:
        set_rank(conn, args.id, rank)
        print(rank_line(args.id, rank))
    return bool(changed) or rank is not None


def cmd_close(conn, args):
    close_item(conn, args.id, "done", args.note)
    return True


def cmd_drop(conn, args):
    close_item(conn, args.id, "dropped", args.note)
    return True


# Delete an item, warning about the live bodies that still mention it: their reference now points
# at a deleted item (`refs --check` lists them).
def cmd_delete(conn, args):
    get_item(conn, args.id)
    new_version(conn, args.id, {"deleted": 1})
    renumber(conn)
    rows = conn.execute("SELECT item_id, body FROM latest WHERE deleted = 0 ORDER BY item_id").fetchall()
    mentioned_by = [f"#{row['item_id']}" for row in rows if args.id in mentioned_ids(row["body"])]
    if mentioned_by:
        warn(f"#{args.id} is still mentioned by {', '.join(mentioned_by)}")
    kids = [f"#{kid['item_id']}" for kid in children(conn, args.id)]
    if kids:
        warn(f"#{args.id} still has children, now out of `next`: {', '.join(kids)}")
    return True


def cmd_restore(conn, args):
    row = get_item(conn, args.id, include_deleted=True)
    if not row["deleted"]:
        raise TrackError(f"#{args.id} is not deleted")
    new_version(conn, args.id, {"deleted": 0})
    return True


def cmd_rank(conn, args):
    set_rank(conn, args.id, args.position)
    print(rank_line(args.id, args.position))
    return True


# Every user who has written, in the order they first did: their first write and the last change of each kind.
def cmd_users(conn, args):
    rows = conn.execute("SELECT name, first_use, last_item, last_note, last_rank FROM users ORDER BY id").fetchall()
    if emit_json(args, rows):
        return False
    width = max((len(row["name"]) for row in rows), default=0)
    for row in rows:
        lasts = "  ".join(f"{kind} {row['last_' + kind] or '-'}" for kind in USER_KINDS)
        print(f"{row['name']:<{width}}  first {row['first_use']}  last: {lasts}")
    return False


def cmd_subjects(conn, args):
    rows = conn.execute(
        "SELECT subject, SUM(status NOT IN ('done', 'dropped')) AS open_count, COUNT(*) AS total "
        "FROM latest WHERE deleted = 0 GROUP BY subject ORDER BY subject").fetchall()
    if emit_json(args, rows):
        return False
    for row in rows:
        print(f"{row['subject'] or '(none)':<12} {row['open_count']} open / {row['total']} total")
    return False


# --- report: the tracker's statistics, as JSON ------------------------------------------------

# The opening burst of writes ends at the first pause at least this long between two of them.
IMPORT_PAUSE = timedelta(minutes=30)
# How many items each list of the report names.
REPORT_TOP = 10
# The statuses an item is worked from: its completion time runs from the first of them to its closing.
STARTED = ("open", "doing")


# A write's moment: versions and notes are written to the minute, the oldest closing dates to the day.
def parse_moment(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M" if len(text) > 10 else "%Y-%m-%d")


# Every item's versions, oldest first, as {item_id: [rows]}.
def item_histories(conn):
    histories = {}
    for row in conn.execute("SELECT item_id, version, changed, type, status, subject, title, deleted FROM versions "
                            "ORDER BY item_id, version"):
        histories.setdefault(row["item_id"], []).append(row)
    return histories


# The versions that closed an item: a closed status after one that was not.
def closing_versions(history):
    return [row for previous, row in zip([None] + history, history)
            if row["status"] in CLOSED and (previous is None or previous["status"] not in CLOSED)]


# The version from which an item has had its current status: the first of its last run of versions with it.
def status_since(history):
    since = history[-1]
    for row in reversed(history):
        if row["status"] != since["status"]:
            break
        since = row
    return since


# The import the database started with, or None. The candidate is the opening burst of writes
# (versions and notes, each less than IMPORT_PAUSE after the one before); it is an import when its
# busiest minute of closings beats the busiest minute of closings since: brought-in items arrive
# closed in bulk, work closes them a few at a time. With no closings after the burst there is
# nothing to compare with, so no import. Returns the burst's last write and both peaks.
def detect_import(conn, histories):
    moments = sorted({parse_moment(row[0]) for row in conn.execute("SELECT changed FROM versions UNION SELECT date FROM notes")})
    end = next((previous for previous, current in zip(moments, moments[1:]) if current - previous >= IMPORT_PAUSE), None)
    if end is None:
        return None
    per_minute = Counter(parse_moment(row["changed"]) for history in histories.values() for row in closing_versions(history))
    inside = max((count for moment, count in per_minute.items() if moment <= end), default=0)
    after = max((count for moment, count in per_minute.items() if moment > end), default=0)
    if after == 0 or inside <= after:
        return None
    return {"end": end, "closings_peak": inside, "later_closings_peak": after}


# A duration figure over `values`, (minutes, whether it comes from an imported item) pairs: mean, median,
# mode, range and how many of the values are imported ones. Writes are dated to the minute, so every
# value is whole minutes; the mode lists every value tied for it, with how often it occurs.
def duration_stats(values):
    if not values:
        return {"unit": "minutes", "count": 0}
    amounts = sorted(amount for amount, _ in values)
    counts = Counter(amounts)
    top = max(counts.values())
    return {"unit": "minutes", "count": len(amounts), "imported": sum(imported for _, imported in values),
            "mean": round(statistics.mean(amounts), 2), "median": statistics.median(amounts),
            "mode": sorted(value for value, count in counts.items() if count == top), "mode_count": top,
            "min": amounts[0], "max": amounts[-1]}


# A duration sample: (minutes, whether it comes from an imported item, its item's type, its item's
# subject). A duration figure over samples: for all of them, for each type and for each subject that has any.
def grouped_stats(samples):
    by_type, by_subject = {}, {}
    for minutes, imported, type_, subject in samples:
        by_type.setdefault(type_, []).append((minutes, imported))
        by_subject.setdefault(subject, []).append((minutes, imported))
    return {"all": duration_stats([(minutes, imported) for minutes, imported, _, _ in samples]),
            "by_type": {type_: duration_stats(by_type[type_]) for type_ in TYPES if type_ in by_type},
            "by_subject": {subject: duration_stats(by_subject[subject]) for subject in sorted(by_subject)}}


# Whether an item was written down when its work was already over: closed by the version right after
# its creation (`closing`, the version that closed it), with no note before it. The tracker never saw
# that work start, so its time says nothing. A note written with the closing (`close ID "note"`) is
# not one before it.
def recorded_closed(closing, note_moments):
    closed_at = parse_moment(closing["changed"])
    return closing["version"] == 2 and not any(moment < closed_at for moment in note_moments)


def minutes_between(start, end):
    return int((end - start) / timedelta(minutes=1))


def moment_text(moment):
    return moment.strftime("%Y-%m-%d %H:%M")


class ReportData:
    """What the report's sections read, gathered once: the live items' versions (oldest first), how
    many are deleted, each item's notes' moments (oldest first), the import if any, the present minute."""

    def __init__(self, conn):
        histories = item_histories(conn)
        self.found = detect_import(conn, histories)
        self.end = self.found["end"] if self.found else None
        self.items = {item_id: history for item_id, history in histories.items() if not history[-1]["deleted"]}
        self.deleted = len(histories) - len(self.items)
        self.notes = {}
        for row in conn.execute("SELECT item_id, date FROM notes ORDER BY id"):
            self.notes.setdefault(row["item_id"], []).append(parse_moment(row["date"]))
        self.now = parse_moment(now())

    # Whether a moment is inside the import (never, without one).
    def inside(self, moment):
        return self.end is not None and moment <= self.end

    # Whether the import brought the item in: its first version is inside it.
    def brought_in(self, history):
        return self.inside(parse_moment(history[0]["changed"]))

    # The sample of an item's time from `start` to `end` (see `grouped_stats`).
    def sample(self, history, start, end):
        return (minutes_between(start, end), self.inside(start), history[-1]["type"], history[-1]["subject"])

    # An item as every list of the report names it, with `extra` fields after its own.
    def entry(self, history, **extra):
        latest = history[-1]
        return {"item_id": latest["item_id"], "title": latest["title"], "type": latest["type"],
                "status": latest["status"], "subject": latest["subject"], **extra}


# Every question of the live items, oldest first: its note, its item, when it was asked and when it
# was answered (None while open).
def question_rows(conn, data):
    rows = conn.execute(
        "SELECT n.id AS note_id, n.item_id, n.date AS asked, a.date AS answered FROM current_notes n "
        f"JOIN questions q ON q.note_id = n.id LEFT JOIN {LIVE_ANSWERS} x ON x.question_id = n.id "
        "LEFT JOIN notes a ON a.id = x.note_id WHERE n.deleted = 0 ORDER BY n.id").fetchall()
    return [row for row in rows if row["item_id"] in data.items]


# The import: whether one was detected, the live items it brought in and their state when it ended
# (`open` includes drafts and doing), and both peaks of closings.
def report_import(data):
    if not data.found:
        return {"detected": False}
    state = Counter()
    for history in data.items.values():
        if data.brought_in(history):
            at_end = [row for row in history if data.inside(parse_moment(row["changed"]))][-1]
            state["closed" if at_end["status"] in CLOSED else "open"] += 1
    return {"detected": True, "ended": moment_text(data.end), "items": state["closed"] + state["open"],
            "closed": state["closed"], "open": state["open"],
            "closings_peak": data.found["closings_peak"], "later_closings_peak": data.found["later_closings_peak"]}


# A count of items by status: the total and every status.
def status_counts(counts):
    return {"total": sum(counts.values()), "by_status": {status: counts[status] for status in STATUSES}}


# The items: totals by status, type and subject; the deleted ones; those reopened after being closed;
# and how many of the open/doing items are in the ranked list and how many are not.
def report_items(conn, data):
    by_status, by_type, by_subject = Counter(), {type_: Counter() for type_ in TYPES}, {}
    reopened = 0
    for history in data.items.values():
        latest = history[-1]
        by_status[latest["status"]] += 1
        by_type[latest["type"]][latest["status"]] += 1
        by_subject.setdefault(latest["subject"], Counter())[latest["status"]] += 1
        reopened += any(previous["status"] in CLOSED and row["status"] not in CLOSED
                        for previous, row in zip(history, history[1:]))
    ranks = {row[0] for row in conn.execute("SELECT item_id FROM ranks")}
    working = [item_id for item_id, history in data.items.items() if history[-1]["status"] in RANKABLE]
    ranked = sum(item_id in ranks for item_id in working)
    totals = status_counts(by_status)
    return {"total": totals["total"], "deleted": data.deleted, "by_status": totals["by_status"],
            "by_type": {type_: status_counts(counts) for type_, counts in by_type.items()},
            "by_subject": {subject: status_counts(by_subject[subject]) for subject in sorted(by_subject)},
            "reopened": reopened, "ranked": ranked, "unranked": len(working) - ranked}


# The completion times, done and dropped apart: from an item's first open/doing version to the version
# that closed it. Not timed, only counted: the items closed inside the import, those never open or
# doing, and those recorded closed (see `recorded_closed`).
def report_completion(data):
    figures = {status: {"samples": [], "imported_closed": 0, "recorded_closed": 0, "never_opened": 0} for status in CLOSED}
    for item_id, history in data.items.items():
        if history[-1]["status"] not in CLOSED:
            continue
        figure = figures[history[-1]["status"]]
        closing = closing_versions(history)[-1]
        closed_at = parse_moment(closing["changed"])
        if data.inside(closed_at):
            figure["imported_closed"] += 1
            continue
        start = next((parse_moment(row["changed"]) for row in history if row["status"] in STARTED), None)
        if start is None or start > closed_at:
            figure["never_opened"] += 1
            continue
        # An item the import brought in was not written down after its work: its first version is the import.
        if not data.brought_in(history) and recorded_closed(closing, data.notes.get(item_id, [])):
            figure["recorded_closed"] += 1
            continue
        figure["samples"].append(data.sample(history, start, closed_at))
    return {status: {"time": grouped_stats(figure.pop("samples")), **figure} for status, figure in figures.items()}


# The steps between statuses the report times: from an item's first version with one of the first
# statuses to its first later version with one of the second.
STATUS_STEPS = {"draft_to_open": (("draft",), STARTED), "open_to_doing": (("open",), ("doing",)),
                "doing_to_done": (("doing",), ("done",))}


# The index of the first version of `history` from `start` on whose status is in `statuses`, or None.
def first_with(history, statuses, start=0):
    return next((index for index in range(start, len(history)) if history[index]["status"] in statuses), None)


# The time of each step of STATUS_STEPS, over the items that took it; a step finished inside the
# import is counted (`in_import`) but not timed.
def report_status_times(data):
    steps = {name: {"samples": [], "in_import": 0} for name in STATUS_STEPS}
    for history in data.items.values():
        for name, (left, reached) in STATUS_STEPS.items():
            start = first_with(history, left)
            end = None if start is None else first_with(history, reached, start + 1)
            if end is None:
                continue
            began, finished = parse_moment(history[start]["changed"]), parse_moment(history[end]["changed"])
            if data.inside(finished):
                steps[name]["in_import"] += 1
            else:
                steps[name]["samples"].append(data.sample(history, began, finished))
    return {name: {"time": grouped_stats(step["samples"]), "in_import": step["in_import"]} for name, step in steps.items()}


# The questions: open and answered, overall and by type; the time to answer (a question answered
# inside the import is counted but not timed); and the items with open questions, the one asked
# longest ago first, each with how many it has and its oldest.
def report_questions(conn, data):
    counts, by_type = Counter(), {}
    samples, in_import = [], 0
    open_by_item = {}
    for row in question_rows(conn, data):
        history = data.items[row["item_id"]]
        state = "answered" if row["answered"] else "open"
        for tally in (counts, by_type.setdefault(history[-1]["type"], Counter())):
            tally["total"] += 1
            tally[state] += 1
        if not row["answered"]:
            open_by_item.setdefault(row["item_id"], []).append(row)
            continue
        asked, answered = parse_moment(row["asked"]), parse_moment(row["answered"])
        if data.inside(answered):
            in_import += 1
        else:
            samples.append(data.sample(history, asked, answered))
    keys = ("total", "open", "answered")
    return {**{key: counts[key] for key in keys}, "answered_in_import": in_import,
            "by_type": {type_: {key: by_type[type_][key] for key in keys} for type_ in TYPES if type_ in by_type},
            "time_to_answer": grouped_stats(samples),
            "open_by_item": [data.entry(data.items[item_id], open_questions=len(rows), oldest_note_id=rows[0]["note_id"],
                                        oldest_asked=rows[0]["asked"],
                                        minutes=minutes_between(parse_moment(rows[0]["asked"]), data.now))
                             for item_id, rows in list(open_by_item.items())[:REPORT_TOP]]}


# The first REPORT_TOP entries in `key` order, overall and for each type that has any.
def top_lists(entries, key):
    entries = sorted(entries, key=key)
    by_type = {}
    for entry in entries:
        by_type.setdefault(entry["type"], []).append(entry)
    return {"all": entries[:REPORT_TOP], "by_type": {type_: by_type[type_][:REPORT_TOP] for type_ in TYPES if type_ in by_type}}


# The lists: the items not closed that are oldest (by their first version; `imported` when the import
# brought them in, so they are older still) and stalest (by their last version or note), each overall
# and by type; the items with the most versions and the most notes; the items in progress.
def report_lists(data):
    oldest, stale, doing = [], [], []
    for item_id, history in data.items.items():
        if history[-1]["status"] in CLOSED:
            continue
        created = parse_moment(history[0]["changed"])
        last = max([parse_moment(history[-1]["changed"])] + data.notes.get(item_id, []))
        oldest.append(data.entry(history, created=moment_text(created), minutes=minutes_between(created, data.now),
                                 imported=data.brought_in(history)))
        stale.append(data.entry(history, last_change=moment_text(last), minutes=minutes_between(last, data.now)))
        if history[-1]["status"] == "doing":
            since = status_since(history)["changed"]
            doing.append(data.entry(history, since=since, minutes=minutes_between(parse_moment(since), data.now)))
    longest = lambda entry: (-entry["minutes"], entry["item_id"])
    most_versions = sorted((data.entry(history, versions=history[-1]["version"]) for history in data.items.values()),
                           key=lambda entry: (-entry["versions"], entry["item_id"]))
    most_notes = sorted((data.entry(data.items[item_id], notes=len(moments)) for item_id, moments in data.notes.items()
                         if item_id in data.items), key=lambda entry: (-entry["notes"], entry["item_id"]))
    return {"oldest_open": top_lists(oldest, longest), "stale": top_lists(stale, longest),
            "most_versions": most_versions[:REPORT_TOP], "most_notes": most_notes[:REPORT_TOP],
            "doing": sorted(doing, key=longest)}


# The activity, one entry per day from the first write to today: the items created and closed, the
# questions asked and answered, and how many items were not closed (draft, open or doing) at its end.
def report_activity(conn, data):
    counts = Counter()  # (field, day): how many
    for history in data.items.values():
        counts["created", history[0]["changed"][:10]] += 1
        for previous, row in zip([None] + history, history):
            was_open = previous is not None and previous["status"] not in CLOSED
            is_open = row["status"] not in CLOSED
            if is_open != was_open:  # made or reopened (+1), closed (-1)
                counts["not_closed", row["changed"][:10]] += 1 if is_open else -1
                if not is_open:
                    counts["closed", row["changed"][:10]] += 1
    for row in question_rows(conn, data):
        counts["asked", row["asked"][:10]] += 1
        if row["answered"]:
            counts["answered", row["answered"][:10]] += 1
    if not counts:
        return []
    day, today = parse_moment(min(day for _, day in counts)).date(), data.now.date()
    activity, not_closed = [], 0
    while day <= today:
        key = day.isoformat()
        not_closed += counts["not_closed", key]
        activity.append({"date": key, **{field: counts[field, key] for field in ("created", "closed", "asked", "answered")},
                         "not_closed": not_closed})
        day += timedelta(days=1)
    return activity


# The statistics of the live items, always as JSON, one section per function above. Items an import
# brought in already closed count in every total but in no time; the times of the other imported
# items run from the import and each figure says how many of its values they are.
def cmd_report(conn, args):
    data = ReportData(conn)
    report = {"generated": now(), "import": report_import(data), "items": report_items(conn, data),
              "completion": report_completion(data), "status_times": report_status_times(data),
              "questions": report_questions(conn, data), **report_lists(data), "activity": report_activity(conn, data)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return False


# --- export: the latest, non-deleted items as markdown files --------------------------------

EXPORT_PREFIX = "tracker_export_"
EXPORT_FOLDERS = {"spec": "Specs", "feature": "Features", "bug": "Bugs", "debt": "Debt", "problem": "Problems"}


# A title as a file name: Windows-safe characters only, shortened.
def safe_name(title):
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", title).strip(" .")
    return re.sub(r"\s+", " ", cleaned)[:60] or "untitled"


# One line of an index file: the item's title as a link to its file (`path`, relative to the index),
# with its status and subject.
def export_line(row, path, rank=None):
    prefix = f"{rank}. " if rank else "- "
    subject = f" *{row['subject']}*" if row["subject"] else ""
    return f"{prefix}[#{row['item_id']} {row['title']}]({path}) - {row['status']}{subject}"


# Each item's file in the export, {item_id: path}: an item without a parent in its type's folder, a
# child inside a folder named like its parent's file, next to it (whatever the child's type).
def export_paths(rows):
    by_id = {row["item_id"]: row for row in rows}
    paths = {}

    def path(row):
        if row["item_id"] not in paths:
            parent = by_id.get(row["parent"])
            folder = path(parent)[:-len(".md")] if parent else EXPORT_FOLDERS[row["type"]]
            paths[row["item_id"]] = f"{folder}/{row['item_id']:04d} {safe_name(row['title'])}.md"
        return paths[row["item_id"]]
    for row in rows:
        path(row)
    return paths


# The next order of items of one list: doing first, then by rank, the unranked last, by id.
def next_order(row):
    return row["status"] != "doing", row["rank"] is None, row["rank"] or 0, row["item_id"]


# The lines of a Next steps file for `rows` (one list): the ranked and doing items in order, then the
# backlog; the links are relative to `base`, the folder the file is in ("" for the export's root).
def next_steps_lines(rows, paths, base=""):
    link = lambda row: paths[row["item_id"]][len(base) + 1:] if base else paths[row["item_id"]]
    listed = sorted((r for r in rows if r["status"] == "doing" or (r["rank"] is not None and rankable(r))), key=next_order)
    backlog = [r for r in rows if r["status"] == "open" and r["rank"] is None]
    return ([export_line(r, link(r), r["rank"]) for r in listed]
            + [""] + ["## Backlog"] + [export_line(r, link(r)) for r in backlog])


# One item's file: a header with its fields, the body, the notes.
def export_item(row, notes):
    fields = [f"**{row['type']}** - {row['status']}", f"subject: {row['subject'] or '-'}",
              f"created: {row['created']}"]
    if row["rank"] is not None:
        fields.append(f"rank: {row['rank']}")
    if row["closed"]:
        fields.append(f"closed: {row['closed']}")
    fields.append(f"v{row['version']} {row['changed']}")
    text = f"# #{row['item_id']} {row['title']}\n\n" + "  \n".join(fields) + "\n"
    if row["body"]:
        text += "\n" + row["body"].rstrip("\n") + "\n"
    if notes:
        text += "\n## Notes\n\n" + "".join(f"- **{n['date']}**{note_label(n)} {n['text']}\n" for n in notes)
    return text


# Write every latest, non-deleted item under a new `tracker_export_<timestamp>` folder in `parent`:
# one file per item by type (a child inside its parent's folder), plus the index files shaped like the
# spec lists (Next steps, Done, Potential problems, Debt, Drafts, Postponed) and, in each parent's
# folder, the Next steps of its children. Returns the folder.
def export_all(conn, parent):
    folder = os.path.join(parent, EXPORT_PREFIX + datetime.now().strftime("%Y-%m-%d_%H%M%S"))
    rows = conn.execute("SELECT * FROM latest WHERE deleted = 0 ORDER BY item_id").fetchall()
    paths = export_paths(rows)
    for name in EXPORT_FOLDERS.values():
        os.makedirs(os.path.join(folder, name), exist_ok=True)

    def write(path, text):
        os.makedirs(os.path.dirname(os.path.join(folder, path)), exist_ok=True)
        with open(os.path.join(folder, path), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    for row in rows:
        write(paths[row["item_id"]], export_item(row, item_notes(conn, row["item_id"])))
    line = lambda row: export_line(row, paths[row["item_id"]])
    # An item whose parent is not exported (deleted) is at the top level, as its file is.
    top = [r for r in rows if r["parent"] not in paths]
    indexes = {
        "Next steps.md": ("# Next steps", next_steps_lines(top, paths)),
        "Drafts.md": ("# Drafts", [line(r) for r in rows if r["status"] == "draft"]),
        "Postponed.md": ("# Postponed", [line(r) for r in rows if r["status"] == "postponed"]),
        "Potential problems.md": ("# Potential problems", [line(r) for r in rows if r["type"] == "problem" and r["status"] not in CLOSED]),
        "Debt.md": ("# Debt", [line(r) for r in rows if r["type"] == "debt" and r["status"] not in CLOSED]),
        "Done.md": ("# Done", [line(r) + f" ({r['closed']})" for r in rows if r["status"] in CLOSED]),
    }
    for row in rows:
        kids = [r for r in rows if r["parent"] == row["item_id"]]
        if kids:
            base = paths[row["item_id"]][:-len(".md")]
            indexes[f"{base}/Next steps.md"] = (f"# #{row['item_id']} {row['title']}: next steps",
                                                next_steps_lines(kids, paths, base))
    for name, (title, lines) in indexes.items():
        write(name, title + "\n\n" + "\n".join(lines) + "\n")
    return folder


def cmd_export(conn, args):
    if not os.path.isdir(args.dir):
        raise TrackError(f"not a folder: {args.dir}")
    print(export_all(conn, args.dir))
    return False


def cmd_dump(conn, args):
    return True


def build_parser():
    # No shortened options (`--use` for `--user`): an option is read only by its full name, so whoever reads a
    # command line before handing it over (a wrapper looking for `--user` and `--dir`) reads it as the CLI does.
    parser = argparse.ArgumentParser(prog="track", description="Specs, features, bugs, debt and problems.",
                                     allow_abbrev=False)
    parser.add_argument("--dir", dest="tracker_dir", metavar="PATH",
                        help=f"the tracker folder: database, dump and sections file (default: ${DIR_VARIABLE})")
    parser.add_argument("--json", action="store_true", help="machine-readable output for the reading commands")
    parser.add_argument("--user", metavar="NAME",
                        help=f"who is writing, a plain name (default: ${USER_VARIABLE}); needed by every write, ignored by reads")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("guide", help="print the reference: how the tracker works and how to use it")
    p.set_defaults(func=cmd_guide)

    p = sub.add_parser("init", help="make a project's tracker folder (--dir), with the starting sections of its language")
    p.add_argument("--language", required=True, choices=LANGUAGES, help="the language of the project's content")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("next", help="the ranked list: doing first, then open by rank; each item followed by its doing "
                                    "children and its first ranked one; with an id, that item's children")
    p.add_argument("id", type=item_id, nargs="?", help="list this item's children instead of the top level")
    p.add_argument("-n", type=int, default=10)
    p.add_argument("--section", metavar="TITLE", help="each item followed by that section's content")
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("list", help="items, one line each (closed ones only with --all/--status)")
    p.add_argument("--type")
    p.add_argument("--status")
    p.add_argument("--subject")
    p.add_argument("--all", action="store_true")
    p.add_argument("--deleted", action="store_true", help="the deleted items instead")
    p.add_argument("--search", metavar="TEXT", help="every word must appear in title, subject, body or notes")
    p.add_argument("--mentions", type=item_id, metavar="ID", help="only items whose body mentions #ID")
    p.add_argument("--parent", type=item_id, metavar="ID", help="only the children of #ID")
    p.add_argument("--sort", choices=("id", "mentions"), default="id",
                   help="mentions: by how many other live items the body mentions, most first, the count before each line")
    p.add_argument("--section", metavar="TITLE", help="each item followed by that section's content")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("refs", help="what an item's body and notes mention, and which items mention it; --check: every broken reference")
    p.add_argument("id", type=item_id, nargs="?")
    p.add_argument("--check", action="store_true", help="every wrong reference in the bodies of the live items")
    p.add_argument("--type", help="only references of this type")
    p.set_defaults(func=cmd_refs)

    p = sub.add_parser("show", help="one item in full: header, body, notes")
    p.add_argument("id", type=item_id)
    p.add_argument("--version", type=int, help="an older version instead of the latest")
    p.add_argument("--deleted", action="store_true", help="allow a deleted item")
    p.add_argument("--deleted-notes", action="store_true", help="the deleted notes too, marked")
    p.add_argument("--expand", action="store_true", help="each reference followed by the title it names")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("history", help="every version of an item, one line each")
    p.add_argument("id", type=item_id)
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("add", help="new item; prints its id")
    p.add_argument("type")
    p.add_argument("title")
    p.add_argument("--subject")
    p.add_argument("--status", default="open")
    p.add_argument("--body")
    p.add_argument("--body-file", help="'-' reads stdin")
    p.add_argument("--rank", type=int, help="position among its parent's children, or in the top level")
    p.add_argument("--parent", type=item_id, metavar="ID")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("sections", help="the body's markdown headings, one per line; --check: the items off their type's "
                                        "sections; --types: every type's sections")
    p.add_argument("id", type=item_id, nargs="?")
    p.add_argument("--check", action="store_true", help="every item whose body does not follow its type's sections")
    p.add_argument("--types", action="store_true", help="every type's fixed sections, in order")
    p.set_defaults(func=cmd_sections)

    p = sub.add_parser("section", help="one section's content; --set/--set-file replaces it")
    p.add_argument("id", type=item_id)
    p.add_argument("title", help="the heading, with or without its #s, case ignored")
    p.add_argument("--set", metavar="TEXT")
    p.add_argument("--set-file", metavar="PATH", help="'-' reads stdin")
    p.add_argument("--if-version", type=int, metavar="N", help="refuse unless the item is at version N")
    p.set_defaults(func=cmd_section)

    p = sub.add_parser("add-section", help="insert a subsection: at the end, or at the end of --after's section")
    p.add_argument("id", type=item_id)
    p.add_argument("title", help="the heading; its #s set the level, else --level")
    p.add_argument("--body", metavar="TEXT")
    p.add_argument("--body-file", metavar="PATH", help="'-' reads stdin")
    p.add_argument("--level", type=int, default=SECTION_LEVEL + 1, choices=range(1, 7))
    p.add_argument("--after", metavar="TITLE")
    p.add_argument("--if-version", type=int, metavar="N", help="refuse unless the item is at version N")
    p.set_defaults(func=cmd_add_section)

    p = sub.add_parser("replace", help="replace text that appears exactly once in the body")
    p.add_argument("id", type=item_id)
    p.add_argument("old", nargs="?", help="the exact text to replace")
    p.add_argument("new", nargs="?", default="", help="what to put instead (empty deletes it)")
    p.add_argument("--old-file", metavar="PATH", help="the old text from a file; '-' reads stdin")
    p.add_argument("--new-file", metavar="PATH", help="the new text from a file; '-' reads stdin")
    p.add_argument("--section", metavar="TITLE", help="look only inside this section")
    p.add_argument("--if-version", type=int, metavar="N", help="refuse unless the item is at version N")
    p.set_defaults(func=cmd_replace)

    p = sub.add_parser("note", help="append a dated note")
    p.add_argument("id", type=item_id)
    p.add_argument("text", nargs="?")
    p.add_argument("--file", help="'-' reads stdin")
    p.set_defaults(func=cmd_note)

    p = sub.add_parser("edit-note", help="replace a note's text (its earlier texts kept in its history)")
    p.add_argument("note", type=int, metavar="NOTE")
    p.add_argument("text", nargs="?")
    p.add_argument("--file", help="'-' reads stdin")
    p.set_defaults(func=cmd_edit_note)

    p = sub.add_parser("delete-note", help="hide a note (logical: restore-note brings it back)")
    p.add_argument("note", type=int, metavar="NOTE")
    p.set_defaults(func=cmd_delete_note)

    p = sub.add_parser("restore-note", help="bring a deleted note back")
    p.add_argument("note", type=int, metavar="NOTE")
    p.set_defaults(func=cmd_restore_note)

    p = sub.add_parser("ask", help="append a question note (or mark one with --note), open until answered; prints its note id")
    p.add_argument("id", type=item_id)
    p.add_argument("text", nargs="?")
    p.add_argument("--file", help="'-' reads stdin")
    p.add_argument("--note", type=int, metavar="N", help="mark the item's existing note N as a question instead")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser("answer", help="append the note that answers question notes (or mark one with --note); prints its note id")
    p.add_argument("notes", type=note_ids, help="the questions' note ids: 139 or 139,140")
    p.add_argument("text", nargs="?")
    p.add_argument("--file", help="'-' reads stdin")
    p.add_argument("--note", type=int, metavar="M", help="mark the existing note M as the answer instead")
    p.set_defaults(func=cmd_answer)

    p = sub.add_parser("questions", help="every unanswered question of the live items")
    p.set_defaults(func=cmd_questions)

    p = sub.add_parser("set", help="change fields: title type status subject rank parent body (parent=0: none; body=@file, body=@- reads stdin)")
    p.add_argument("id", type=item_id)
    p.add_argument("assignments", nargs="+", metavar="field=value")
    p.add_argument("--if-version", type=int, metavar="N", help="refuse unless the item is at version N")
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("close", help="status done, closed today, rank cleared")
    p.add_argument("id", type=item_id)
    p.add_argument("note", nargs="?")
    p.set_defaults(func=cmd_close)

    p = sub.add_parser("drop", help="status dropped, closed today, rank cleared")
    p.add_argument("id", type=item_id)
    p.add_argument("note", nargs="?")
    p.set_defaults(func=cmd_drop)

    p = sub.add_parser("delete", help="hide an item (logical delete; history kept)")
    p.add_argument("id", type=item_id)
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("restore", help="bring a deleted item back")
    p.add_argument("id", type=item_id)
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("rank", help="insert at position N of its ranked list, its parent's or the top level (0 = backlog)")
    p.add_argument("id", type=item_id)
    p.add_argument("position", type=int)
    p.set_defaults(func=cmd_rank)

    p = sub.add_parser("users", help="every user who has written: first write and last change of items, notes and ranks")
    p.set_defaults(func=cmd_users)

    p = sub.add_parser("subjects", help="distinct subjects with open counts")
    p.set_defaults(func=cmd_subjects)

    p = sub.add_parser("report", help="the statistics as JSON: totals, completion times, questions, top lists")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("export", help="write the items as markdown files in a new tracker_export_<timestamp> folder")
    p.add_argument("dir", help="the folder to create it in")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("dump", help="rewrite the SQL dump")
    p.set_defaults(func=cmd_dump)
    for command in sub.choices.values():
        command.allow_abbrev = False  # each command's options too: `--body-fi` is not `--body-file`
    return parser


# Write the dump after a committed change. If it cannot be written the change still stands (the
# database has it, and the next write rewrites the whole dump), so a write command only warns,
# never fails: failing would make a script repeat a write that was done. `track dump` itself fails.
def save_dump(conn, args):
    try:
        write_dump(conn, args.db)
    except OSError as error:
        if args.func is cmd_dump:
            raise TrackError(f"could not write the dump: {error}")
        warn(f"the change is saved in the database, but the dump could not be written ({error}); "
             f"run `track dump`")


# The tracker folder: --dir, else the TRACKER_DIR variable. It must exist (only `init` makes
# one): the tracker never guesses where a project keeps its files, and never creates the folder by
# accident.
def tracker_folder(args, must_exist=True):
    folder = args.tracker_dir or os.environ.get(DIR_VARIABLE)
    if not folder:
        raise TrackError(f"no tracker folder: pass --dir PATH or set {DIR_VARIABLE}")
    if must_exist and not os.path.isdir(folder):
        raise TrackError(f"not a folder: {folder}")
    return folder


# Make a project's tracker folder (created when missing): the template files, the starting
# sections of its language, its configuration, where the tracker is, and an empty database with its
# dump. Refused, with nothing written, when any of those files is already there.
def cmd_init(folder, args):
    db = os.path.join(folder, DB_NAME)
    made = [os.path.join(folder, name) for name in TEMPLATE_FILES + (CONFIG_NAME, TOOL_PATH_NAME)]
    made += [db, dump_path(db), sections_path(db)]
    existing = [os.path.basename(path) for path in made if os.path.exists(path)]
    if existing:
        raise TrackError(f"already a tracker folder: {folder} has {', '.join(existing)}")
    os.makedirs(folder, exist_ok=True)
    for name in TEMPLATE_FILES:
        shutil.copy(os.path.join(TEMPLATES, name), os.path.join(folder, name))  # keeps the launcher executable
    shutil.copyfile(os.path.join(TEMPLATES, f"sections.{args.language}.json"), sections_path(db))
    with open(os.path.join(folder, CONFIG_NAME), "w", encoding="utf-8", newline="\n") as f:
        json.dump({"language": args.language}, f, ensure_ascii=False)
        f.write("\n")
    with open(os.path.join(folder, TOOL_PATH_NAME), "w", encoding="utf-8") as f:
        f.write(TOOL_ROOT + "\n")
    conn = connect(db)
    try:
        write_dump(conn, db)
    finally:
        conn.close()
    print(f"created {folder}")


# Print the reference as it is, so an agent reads it through its project's launcher without
# knowing where the tracker repository is.
def cmd_guide():
    with open(GUIDE, encoding="utf-8") as f:
        print(f.read(), end="")


def main(argv=None):
    # Bodies and notes are markdown with any character; never let the console code page choke.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    if args.func is cmd_guide:
        cmd_guide()
        return 0
    try:
        folder = tracker_folder(args, must_exist=args.func is not cmd_init)
        if args.func is cmd_init:
            cmd_init(folder, args)
            return 0
        args.db = os.path.join(folder, DB_NAME)
    except TrackError as error:
        print(f"track: {error}", file=sys.stderr)
        return 1
    global SECTIONS_FILE, USER
    SECTIONS_FILE = sections_path(args.db)
    USER = (args.user if args.user is not None else os.environ.get(USER_VARIABLE, "")).strip() or None
    conn = connect(args.db)
    try:
        changed = args.func(conn, args)
        if changed:
            conn.commit()
            save_dump(conn, args)
    except TrackError as error:
        conn.rollback()
        print(f"track: {error}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
