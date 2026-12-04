"""The dialogs: quick add (Enter creates), add section, history (versions with the old bodies, and their
diff), the report."""
from datetime import datetime

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLineEdit, QListWidget, QMessageBox, QPlainTextEdit, QPushButton,
                               QSpinBox, QSplitter, QTextEdit, QVBoxLayout)

from cli import CliError, TYPES
from diff import render_diff


class QuickAddDialog(QDialog):
    """Type, title, subject, optional body and "put it first"; Enter in the title creates it."""

    def __init__(self, parent, subjects, default_type="feature"):
        super().__init__(parent)
        self.setWindowTitle("New item")
        self.setMinimumWidth(520)
        form = QFormLayout(self)
        self.type = QComboBox()
        self.type.addItems(TYPES)
        self.type.setCurrentText(default_type)
        self.title = QLineEdit(placeholderText="What is it?")
        self.subject = QComboBox(editable=True)
        self.subject.addItems([""] + subjects)
        self.draft = QCheckBox("Draft (still being defined)")
        self.first = QCheckBox("Put it first in the next order")
        self.body = QPlainTextEdit(placeholderText="Body (markdown), optional: empty gives the type's sections, and any body must keep them")
        self.body.setMaximumHeight(140)
        form.addRow("Type", self.type)
        form.addRow("Title", self.title)
        form.addRow("Subject", self.subject)
        form.addRow("", self.draft)
        form.addRow("", self.first)
        form.addRow("Body", self.body)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.title.returnPressed.connect(self.accept)
        self.title.setFocus()

    def accept(self):
        if self.title.text().strip():
            super().accept()

    def values(self):
        return {"type_": self.type.currentText(), "title": self.title.text().strip(),
                "subject": self.subject.currentText().strip(),
                "status": "draft" if self.draft.isChecked() else "open",
                "body": self.body.toPlainText(), "rank": 1 if self.first.isChecked() else None}


# The heading level of an item's fixed sections; only deeper subsections can be added (the CLI
# refuses the rest).
SECTION_LEVEL = 2
# The deepest markdown heading.
MAX_LEVEL = 6


class AddSectionDialog(QDialog):
    """Title, level, where (at the end / at the end of one of the sections), optional content. Only
    subsections: an item's sections are fixed by its type."""

    def __init__(self, parent, existing):
        super().__init__(parent)
        self.setWindowTitle("Add subsection")
        self.setMinimumWidth(460)
        form = QFormLayout(self)
        self.title = QLineEdit(placeholderText="Subsection title")
        self.level = QSpinBox()
        self.level.setRange(SECTION_LEVEL + 1, MAX_LEVEL)
        self.level.setValue(SECTION_LEVEL + 1)
        self.where = QComboBox()
        self.where.addItems(["At the end"] + [f"In: {title}" for title in existing])
        self.body = QPlainTextEdit(placeholderText="Content (markdown), optional")
        self.body.setMaximumHeight(140)
        form.addRow("Title", self.title)
        form.addRow("Level", self.level)
        form.addRow("Where", self.where)
        form.addRow("Content", self.body)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.title.returnPressed.connect(self.accept)
        self.title.setFocus()

    def accept(self):
        if self.title.text().strip():
            super().accept()

    def values(self):
        where = self.where.currentIndex()
        return {"title": self.title.text().strip(), "level": self.level.value(),
                "body": self.body.toPlainText(),
                "after": self.where.currentText().removeprefix("In: ") if where > 0 else None}


class HistoryDialog(QDialog):
    """Every version of an item in a list, the selected one shown rendered. With Diff, a second list: the panel then
    compares the older and the newer of the two versions picked (whichever list each is in), Only changes keeping just
    the changes and a little text around them, Trim long lines cutting a changed line's long unchanged parts. The three
    choices are remembered; never made: Diff off, the other two on. The window nearly fills the screen."""

    def __init__(self, parent, tracker, item_id):
        super().__init__(parent)
        self.tracker = tracker
        self.item_id = item_id
        self.settings = QSettings("trackertron2000", "TrackerGui")
        self.cache = {}
        self.setWindowTitle(f"History of #{item_id}")
        # Nearly the whole screen: only a small margin around it.
        screen = (parent.screen() if parent else self.screen()).availableGeometry()
        self.setGeometry(screen.adjusted(16, 16, -16, -16))
        layout = QVBoxLayout(self)
        checks = QHBoxLayout()
        checks.addStretch()
        self.diff = QCheckBox("Diff", toolTip="Compare two versions: pick one in each list")
        self.only = QCheckBox("Only changes", toolTip="Only the changes, with a little unchanged text around each")
        self.trim = QCheckBox("Trim long lines", toolTip="In a changed line, only 100 characters of unchanged text "
                                                         "on each side of its changes (with Only changes)")
        for box, key, default in ((self.diff, "history_diff", False), (self.only, "history_only", True),
                                  (self.trim, "history_trim", True)):
            box.setChecked(self.settings.value(key, default, type=bool))
            box.toggled.connect(lambda on, key=key: (self.settings.setValue(key, on), self._apply_mode(), self._show()))
            checks.addWidget(box)
        layout.addLayout(checks)
        split = QSplitter(Qt.Horizontal)
        self.lists = [QListWidget(), QListWidget()]
        for versions_list in self.lists:
            versions_list.setFont(QFont("Consolas", 10))
            split.addWidget(versions_list)
        self.view = QTextEdit(readOnly=True)
        split.addWidget(self.view)
        split.setSizes([400, 400, 1000])
        layout.addWidget(split)
        try:
            versions = tracker.history(item_id)
            # Who made each version, after its date; `?` when unknown (written before users existed).
            users = [version["changed_by"] or "?" for version in versions]
            width = max((len(user) for user in users), default=0)
            for versions_list in self.lists:
                for version, user in zip(versions, users):
                    flag = "  DELETED" if version["deleted"] else ""
                    versions_list.addItem(f"v{version['version']:<3} {version['changed']}  {user:<{width}}  "
                                          f"{version['type']:<8} {version['status']:<7} {version['title']}{flag}")
                    versions_list.item(versions_list.count() - 1).setData(Qt.UserRole, version["version"])
        except CliError as error:
            self.view.setPlainText(str(error))
        self._apply_mode()
        # The latest version picked; the second list on the one before it, so Diff opens on the latest change.
        count = self.lists[0].count()
        self.lists[0].setCurrentRow(count - 1)
        self.lists[1].setCurrentRow(max(0, count - 2))
        for versions_list in self.lists:
            versions_list.currentItemChanged.connect(lambda *_: self._show())
        self._show()

    # The second list and the diff's checks show with Diff only; Trim long lines is greyed out without Only changes.
    def _apply_mode(self):
        diff = self.diff.isChecked()
        self.lists[1].setVisible(diff)
        self.only.setVisible(diff)
        self.trim.setVisible(diff)
        self.trim.setEnabled(diff and self.only.isChecked())

    # A version of the item, asked once per window.
    def _version(self, number):
        if number not in self.cache:
            self.cache[number] = self.tracker.show(self.item_id, version=number, deleted=True)
        return self.cache[number]

    # The panel: the picked version rendered, or (with Diff) the comparison of the two picks.
    def _show(self):
        picks = [versions_list.currentItem() for versions_list in self.lists]
        if picks[0] is None:
            return
        try:
            if self.diff.isChecked() and picks[1] is not None:
                a, b = (pick.data(Qt.UserRole) for pick in picks)
                older, newer = self._version(min(a, b)), self._version(max(a, b))
                self.view.setHtml(render_diff(older, newer, self.only.isChecked(), self.trim.isChecked()))
                return
            item = self._version(picks[0].data(Qt.UserRole))
        except CliError as error:
            self.view.setPlainText(str(error))
            return
        head = (f"**#{item['item_id']} v{item['version']}** — {item['type']} / {item['status']} / "
                f"{item['subject'] or '(no subject)'}  \n*{item['changed']}"
                f"{' by ' + item['changed_by'] if item['changed_by'] else ''}*\n\n# {item['title']}\n\n")
        self.view.setMarkdown(head + item["expanded_body"])


class ReportDialog(QDialog):
    """The statistics of `track report` as plain text, one section after another; its own window, with a button that
    saves the report as a markdown file."""

    def __init__(self, parent, tracker):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("Report")
        self.resize(900, 750)
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addStretch()
        self.download = QPushButton("Download", toolTip="Save the report as a markdown file", enabled=False)
        self.download.clicked.connect(self._save)
        top.addWidget(self.download)
        layout.addLayout(top)
        self.view = QPlainTextEdit(readOnly=True, objectName="monospace")  # fixed columns: the stylesheet sets the font
        self.view.setLineWrapMode(QPlainTextEdit.NoWrap)
        layout.addWidget(self.view)
        try:
            self.view.setPlainText(report_text(tracker.report()))
            self.download.setEnabled(True)
        except CliError as error:
            self.view.setPlainText(str(error))

    # Save the report shown as markdown: a heading and the time, then the text as shown. The file name carries the date
    # and time; the folder is the last one used.
    def _save(self):
        settings = QSettings("trackertron2000", "TrackerGui")
        now = datetime.now()
        name = f"tracker_report_{now.strftime('%Y%m%d_%H%M%S')}.md"
        folder = settings.value("report_dir", "")
        path, _ = QFileDialog.getSaveFileName(self, "Save the report", f"{folder}/{name}" if folder else name,
                                              "Markdown (*.md)")
        if not path:
            return
        fence = "```"
        text = f"# Report\n\n{now.strftime('%Y-%m-%d %H:%M:%S')}\n\n{fence}text\n{self.view.toPlainText()}\n{fence}\n"
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        except OSError as error:
            QMessageBox.warning(self, "Report", f"Could not save the report: {error}")
            return
        settings.setValue("report_dir", path.rsplit("/", 1)[0])


# A table: the header cells (and `tail_header` over the tails) over rows of (label, cells, tail);
# labels left-aligned as wide as the widest, cells right-aligned in columns of `width`, tails after them.
def table(header, rows, width=9, tail_header=""):
    label_width = max([8] + [len(label) for label, _, _ in rows])
    line = lambda label, cells, tail: (f"  {label:<{label_width}}" + "".join(f"{cell:>{width}}" for cell in cells)
                                       + (f"   {tail}" if tail else "")).rstrip()
    return [line("", header, tail_header)] + [line(label, cells, tail) for label, cells, tail in rows]


# The units a duration is shown in, (symbol, minutes in one), largest first; below a minute, seconds.
DURATION_UNITS = (("d", 24 * 60), ("h", 60), ("m", 1))


# A duration given in minutes, in the largest unit it fills at least once, with up to one decimal: 25 m, 1.7 h, 3 d.
def duration_text(minutes):
    symbol, size = next(((symbol, size) for symbol, size in DURATION_UNITS if minutes >= size),
                        ("s", 1 / 60) if minutes > 0 else ("m", 1))
    return f"{minutes / size:.1f}".removesuffix(".0") + " " + symbol


# One row of a duration figure: count, imported, mean, median, min, max, then the mode.
def duration_row(label, stats):
    if not stats["count"]:
        return (label, (0,), "")
    # With no value occurring twice, every value is a mode: nothing to show.
    if stats["mode_count"] == 1:
        mode = "no value repeats"
    else:
        often = f"{stats['mode_count']} of {stats['count']}" if len(stats["mode"]) == 1 else f"{stats['mode_count']} each"
        mode = ", ".join(duration_text(value) for value in stats["mode"]) + f" ({often})"
    return (label, (stats["count"], stats["imported"]) + tuple(duration_text(stats[key]) for key in ("mean", "median", "min", "max")), mode)


# A duration figure's table: all, each type, then each subject.
def duration_table(figure):
    rows = [duration_row("all", figure["all"])] + [duration_row(type_, stats) for type_, stats in figure["by_type"].items()]
    if figure["by_subject"]:
        rows += [("by subject:", (), "")] + [duration_row(subject or "(none)", stats) for subject, stats in figure["by_subject"].items()]
    return table(("count", "imported", "mean", "median", "min", "max"), rows, tail_header="mode")


# A table of counts by status: the totals, then one row per key of `groups`.
def status_table(totals, groups):
    statuses = list(totals["by_status"])
    rows = [("all", [totals["total"]] + list(totals["by_status"].values()), "")]
    rows += [(name or "(none)", [counts["total"]] + list(counts["by_status"].values()), "") for name, counts in groups.items()]
    return table(["total"] + statuses, rows)


# An item of a list: its id, type and status, `detail`, then its title and subject.
def item_line(entry, detail):
    subject = f"  [{entry['subject']}]" if entry["subject"] else ""
    return f"  #{entry['item_id']:<5} {entry['type']:<8} {entry['status']:<8} {detail}  {entry['title']}{subject}"


# The lines of a list of items, or "none".
def item_lines(entries, detail):
    return [item_line(entry, detail(entry)) for entry in entries] or ["  none"]


# A list overall and by type (`all`, `by_type`), each under its own heading.
def typed_item_lines(lists, detail):
    lines = ["  All"] + item_lines(lists["all"], detail)
    for type_, entries in lists["by_type"].items():
        lines += ["", f"  {type_.capitalize()}"] + item_lines(entries, detail)
    return lines


# The report as text: a heading per section, tables in fixed columns, durations in readable units.
def report_text(report):
    lines = [f"Generated {report['generated']}"]
    section = lambda title: lines.extend(["", title, "-" * len(title)])

    section("IMPORT")
    found = report["import"]
    if found["detected"]:
        lines += [f"  Items brought in by the import that started the database, until {found['ended']}: {found['items']}",
                  f"  Already closed: {found['closed']} (in the totals, not in the times)",
                  f"  Open or draft: {found['open']} (their times run from the import)",
                  f"  Busiest minute of closings: {found['closings_peak']} in the import, {found['later_closings_peak']} since"]
    else:
        lines.append("  None detected")

    section("ITEMS")
    items = report["items"]
    lines += status_table(items, items["by_type"]) + ["", "  By subject"] + status_table(items, items["by_subject"])
    lines += ["", f"  Deleted: {items['deleted']}   Reopened after closing: {items['reopened']}",
              f"  Open or doing in the ranked list: {items['ranked']}, out of it: {items['unranked']}"]

    section("COMPLETION TIMES (from first open or doing to closed)")
    for status, figure in report["completion"].items():
        lines += ["", f"  {status.capitalize()}"] + duration_table(figure["time"])
        lines.append(f"  Not timed: {figure['imported_closed']} imported closed, {figure['recorded_closed']} recorded closed "
                     f"(closed right after being added), {figure['never_opened']} never opened")

    section("STATUS TIMES")
    steps = {"draft_to_open": "Draft to open (or doing)", "open_to_doing": "Open to doing", "doing_to_done": "Doing to done"}
    for name, step in report["status_times"].items():
        lines += ["", f"  {steps[name]}"] + duration_table(step["time"])
        lines.append(f"  Finished inside the import, not timed: {step['in_import']}")

    section("QUESTIONS")
    questions = report["questions"]
    keys = ("total", "open", "answered")
    lines += table(keys, [("all", [questions[key] for key in keys], "")]
                   + [(type_, [counts[key] for key in keys], "") for type_, counts in questions["by_type"].items()])
    lines.append(f"  Answered inside the import, not timed: {questions['answered_in_import']}")
    lines += ["", "  Time to answer"] + duration_table(questions["time_to_answer"])
    lines += ["", "  Open questions by item, oldest first"]
    lines += item_lines(questions["open_by_item"], lambda entry: f"{entry['open_questions']:>2} open, oldest note "
                        f"{entry['oldest_note_id']} asked {entry['oldest_asked']} ({duration_text(entry['minutes'])} ago)")

    section("OLDEST ITEMS NOT CLOSED (by creation; imported ones are older still)")
    lines += typed_item_lines(report["oldest_open"], lambda entry: f"created {entry['created']} "
                              f"{duration_text(entry['minutes']) + ' ago':>9}{' (imported)' if entry['imported'] else ''}")

    section("STALE ITEMS (not closed, by their last change or note)")
    lines += typed_item_lines(report["stale"], lambda entry: f"last change {entry['last_change']} {duration_text(entry['minutes']) + ' ago':>9}")

    section("MOST VERSIONS")
    lines += item_lines(report["most_versions"], lambda entry: f"{entry['versions']:>4} versions")

    section("MOST NOTES")
    lines += item_lines(report["most_notes"], lambda entry: f"{entry['notes']:>4} notes")

    section("DOING")
    lines += item_lines(report["doing"], lambda entry: f"since {entry['since']} ({duration_text(entry['minutes'])})")

    section("ACTIVITY BY DAY (not closed: drafts, open and doing at the end of the day)")
    fields = ("created", "closed", "asked", "answered", "not_closed")
    lines += table([field.replace("_", " ") for field in fields],
                   [(day["date"], [day[field] for field in fields], "") for day in report["activity"]], width=11)
    return "\n".join(lines)
