"""The right pane: one item, in one of two modes (Ctrl+E switches). View mode, the default, only
reads: the body and the notes rendered, with every reference carrying its title, and every field and
writing action locked in its place. Edit mode writes: header fields save as soon as they are
committed, the body is a plain editor that saves on Ctrl+S (or when leaving the item or the mode,
after asking), notes are added with Ctrl+Enter, and the actions (done, drop, delete...) are one
click each. In both, the sections outline jumps to a heading, every reference (`#12`) in the rendered
body and the notes is a link that opens its item, the parent is a link in view mode, and the
references pane (toggled) lists what the item mentions and what mentions it."""
import html
import re
import threading

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtGui import QDesktopServices, QFont, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
                               QSplitter, QTextBrowser, QToolButton, QVBoxLayout, QWidget)

from cli import CLOSED, CliError, STATUSES, TYPES, rankable
from dialogs import AddSectionDialog, HistoryDialog


def heading(text):
    return QLabel(text, objectName="heading")


# The marks of the notes pane: a coloured emoji for each state, so a question and its answer stand out.
OPEN_QUESTION = "\u2753"  # red question mark
ANSWERED_QUESTION = "\u2705"  # green check mark
ANSWER = "\U0001F4AC"  # speech balloon


# One note as the notes pane shows it: the date, the mark of a question or an answer, the text with
# its references expanded.
def note_markdown(note):
    if note["question"] and note["answered_by"]:
        mark = f"{ANSWERED_QUESTION} *Question {note['id']}, answered in {note['answered_by']}* — "
    elif note["question"]:
        mark = f"{OPEN_QUESTION} *Question {note['id']}, open* — "
    elif note["answers"]:
        mark = f"{ANSWER} *Answer {note['id']} to {', '.join(str(i) for i in note['answers'])}* — "
    else:
        mark = ""
    return f"**{note['date']}**{by(note['user'], ' · *', '*')} — {mark}{note['expanded_text']}"


# Who wrote something, after its date: `prefix + name + suffix` (` by NAME` by default); nothing when the
# CLI does not know (written before users existed).
def by(name, prefix=" by ", suffix=""):
    return f"{prefix}{name}{suffix}" if name else ""



# A reference to an item, the CLI's rule (track.py REFERENCE), and the code in a markdown text (a fence
# or a span), where a link would show as its raw text.
REFERENCE = re.compile(r"(?<![\w#&])#(\d+)\b")
CODE = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)


# A markdown text with each reference outside code made a link (`item:12`) that the views open.
def linked_markdown(text):
    parts = CODE.split(text or "")
    for i in range(0, len(parts), 2):  # the even parts are outside code
        parts[i] = REFERENCE.sub(lambda m: f"[{m.group(0)}](item:{m.group(1)})", parts[i])
    return "".join(parts)


# A read-only rendered text whose item links (`item:12`) ask to open the item; a web link opens in the
# browser, and nothing is followed inside the view.
def item_browser(open_requested):
    browser = QTextBrowser(openLinks=False)

    def clicked(url):
        if url.scheme() == "item" and url.path().isdigit():
            open_requested.emit(int(url.path()))
        elif url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)
    browser.anchorClicked.connect(clicked)
    return browser


# The parent and children line of an item, as rich text with each one a link (its id): the parent with its
# title, then the children in the next order, each with its rank and status. Empty when it has neither.
def family_text(item):
    link = lambda item_id, text: f'<a href="{item_id}">{html.escape(text)}</a>'
    parts = []
    if item.get("parent") is not None:
        parts.append("parent " + link(item["parent"], item.get("expanded_parent") or f"#{item['parent']}"))
    kids = item.get("children") or []
    if kids:
        rank = lambda kid: f"{kid['rank']}. " if kid["rank"] is not None else ""
        parts.append("children: " + ", ".join(
            rank(kid) + link(kid["item_id"], f"#{kid['item_id']} {kid['title']}") + f" ({kid['status']})" for kid in kids))
    return "<br>".join(parts)


class ItemView(QWidget):
    """Shows and edits one item through the tracker. Emits `changed()` after any write so the list
    can refresh, and `error(message)` for the status bar."""

    changed = Signal()
    error = Signal(str)
    # An item to open, from a link in the parent and children line.
    open_requested = Signal(int)
    # The project's items changed in number: one deleted or restored.
    count_changed = Signal()
    # The references of an item, loaded on a background thread: (request number, item id, the refs or a CliError).
    _refs_loaded = Signal(int, int, object)

    def __init__(self, tracker):
        super().__init__()
        self.tracker = tracker
        self.item = None
        self.editing = False
        self._loading = False
        self._refs_loaded.connect(self._fill_refs)
        self._build()
        self.show_item(None)

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # Title line: id, title, actions.
        top = QHBoxLayout()
        self.id_label = QLabel(objectName="muted")
        self.id_label.setFont(QFont("Consolas", 14))
        top.addWidget(self.id_label)
        self.title = QLineEdit(objectName="title", placeholderText="Title")
        self.title.editingFinished.connect(lambda: self._set_field("title", self.title.text().strip()))
        top.addWidget(self.title, 1)
        self.edit_toggle = QToolButton(text="Edit  Ctrl+E", checkable=True,
                                       toolTip="Switch between viewing the item (rendered) and editing it")
        self.edit_toggle.toggled.connect(self._toggle_mode)
        top.addWidget(self.edit_toggle)
        self.done_button = QPushButton("Done", objectName="primary", toolTip="Close as done (Ctrl+Shift+D)")
        self.done_button.clicked.connect(lambda: self._close("done"))
        self.drop_button = QPushButton("Drop", toolTip="Close as dropped")
        self.drop_button.clicked.connect(lambda: self._close("dropped"))
        self.delete_button = QPushButton("Delete", objectName="danger", toolTip="Logical delete: hidden, history kept")
        self.delete_button.clicked.connect(self._delete)
        self.restore_button = QPushButton("Restore")
        self.restore_button.clicked.connect(self._restore)
        self.history_button = QPushButton("History")
        self.history_button.clicked.connect(self._history)
        # Reload only the item shown (one read, not the whole list as F5 does); a pending body is offered first.
        self.reload_button = QPushButton("Reload", toolTip="Reload this item (Ctrl+R)")
        self.reload_button.clicked.connect(self.reload)
        QShortcut(QKeySequence("Ctrl+R"), self, activated=self.reload)
        self.settings = QSettings("trackertron2000", "TrackerGui")
        self.refs_toggle = QToolButton(text="References", checkable=True,
                                       checked=self.settings.value("refs_visible", False, type=bool),
                                       toolTip="Show what this item mentions and what mentions it")
        self.refs_toggle.toggled.connect(self._toggle_refs)
        for button in (self.done_button, self.drop_button, self.restore_button, self.delete_button, self.history_button,
                       self.reload_button, self.refs_toggle):
            top.addWidget(button)
        layout.addLayout(top)

        # Field line: type, status, subject, rank, dates.
        fields = QHBoxLayout()
        fields.setSpacing(8)
        self.type = QComboBox()
        self.type.addItems(TYPES)
        self.type.currentTextChanged.connect(lambda value: self._set_field("type", value))
        self.status = QComboBox()
        self.status.addItems(STATUSES)
        self.status.currentTextChanged.connect(lambda value: self._set_field("status", value))
        self.subject = QLineEdit(placeholderText="subject")
        self.subject.setMaximumWidth(140)
        self.subject.editingFinished.connect(lambda: self._set_field("subject", self.subject.text().strip()))
        self.rank = QSpinBox(toolTip="Position in the next order; 0 = backlog", specialValueText="backlog")
        self.rank.setRange(0, 999)
        self.rank.editingFinished.connect(self._set_rank)
        self.parent_id = QSpinBox(toolTip="The parent item's id; 0 = none", specialValueText="none")
        self.parent_id.setRange(0, 999999)
        self.parent_id.editingFinished.connect(self._set_parent)
        # In view mode the parent is a link that opens it, in place of the spin box.
        self.parent_link = QLabel(textFormat=Qt.RichText, toolTip="Open the parent")
        self.parent_link.linkActivated.connect(lambda link: self.open_requested.emit(int(link)))
        self.dates = QLabel(objectName="muted")
        for label, widget in (("type", self.type), ("status", self.status), ("subject", self.subject), ("rank", self.rank),
                              ("parent", self.parent_id)):
            fields.addWidget(heading(label.upper()))
            fields.addWidget(widget)
        fields.addWidget(self.parent_link)
        fields.addStretch()
        fields.addWidget(self.dates)
        layout.addLayout(fields)

        # The parent and the children, as links that open them.
        self.family = QLabel(objectName="muted", wordWrap=True, textFormat=Qt.RichText)
        self.family.linkActivated.connect(lambda link: self.open_requested.emit(int(link)))
        layout.addWidget(self.family)

        # Body: outline | editor | preview, then notes below.
        body_split = QSplitter(Qt.Horizontal)
        outline_box = QWidget()
        outline_layout = QVBoxLayout(outline_box)
        outline_layout.setContentsMargins(0, 0, 0, 0)
        outline_layout.setSpacing(4)
        outline_head = QHBoxLayout()
        outline_head.addWidget(heading("SECTIONS"))
        outline_head.addStretch()
        self.add_section_button = QToolButton(text="+", toolTip="Add a subsection")
        self.add_section_button.clicked.connect(self._add_section)
        outline_head.addWidget(self.add_section_button)
        outline_layout.addLayout(outline_head)
        self.outline = QListWidget()
        self.outline.itemClicked.connect(self._jump_to_section)
        outline_layout.addWidget(self.outline)
        body_split.addWidget(outline_box)

        self.editor_box = QWidget()
        editor_layout = QVBoxLayout(self.editor_box)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(4)
        editor_head = QHBoxLayout()
        editor_head.addWidget(heading("BODY"))
        self.dirty_label = QLabel("unsaved", objectName="muted")
        editor_head.addWidget(self.dirty_label)
        editor_head.addStretch()
        self.save_button = QPushButton("Save  Ctrl+S", objectName="primary")
        self.save_button.clicked.connect(self.save_body)
        editor_head.addWidget(self.save_button)
        editor_layout.addLayout(editor_head)
        self.editor = QPlainTextEdit()
        self.editor.setFont(QFont("Consolas", 11))
        self.editor.setTabStopDistance(28)
        self.editor.textChanged.connect(self._on_body_edited)
        editor_layout.addWidget(self.editor)
        body_split.addWidget(self.editor_box)

        # The rendered body, in view mode; the editor takes its place in edit mode.
        self.preview = item_browser(self.open_requested)
        body_split.addWidget(self.preview)

        # The references pane: what the item mentions, then what mentions it; a click opens one.
        self.refs_box = QWidget()
        refs_layout = QVBoxLayout(self.refs_box)
        refs_layout.setContentsMargins(0, 0, 0, 0)
        refs_layout.setSpacing(4)
        refs_layout.addWidget(heading("REFERENCES"))
        self.refs = QListWidget()
        self.refs.itemClicked.connect(self._open_ref)
        self.refs.itemActivated.connect(self._open_ref)
        refs_layout.addWidget(self.refs)
        body_split.addWidget(self.refs_box)
        body_split.setStretchFactor(0, 0)
        body_split.setStretchFactor(1, 1)
        body_split.setStretchFactor(2, 1)
        body_split.setStretchFactor(3, 0)
        body_split.setSizes([160, 900, 900, 300])

        notes_box = QWidget()
        notes_layout = QVBoxLayout(notes_box)
        notes_layout.setContentsMargins(0, 0, 0, 0)
        notes_layout.setSpacing(4)
        notes_layout.addWidget(heading("NOTES"))
        self.notes = item_browser(self.open_requested)
        notes_layout.addWidget(self.notes, 1)
        self.note_row = QWidget()
        note_row = QHBoxLayout(self.note_row)
        note_row.setContentsMargins(0, 0, 0, 0)
        self.note_input = QPlainTextEdit(placeholderText="Add a note...  Ctrl+Enter")
        self.note_input.setMaximumHeight(60)
        note_row.addWidget(self.note_input, 1)
        add_note = QPushButton("Add note")
        add_note.clicked.connect(self.add_note)
        note_row.addWidget(add_note)
        notes_layout.addWidget(self.note_row)

        main_split = QSplitter(Qt.Vertical)
        main_split.addWidget(body_split)
        main_split.addWidget(notes_box)
        main_split.setStretchFactor(0, 3)
        main_split.setStretchFactor(1, 1)
        layout.addWidget(main_split, 1)

        QShortcut(QKeySequence.Save, self, activated=self.save_body)
        QShortcut(QKeySequence("Ctrl+Return"), self.note_input, activated=self.add_note)
        QShortcut(QKeySequence("Ctrl+Shift+D"), self, activated=lambda: self._close("done"))
        QShortcut(QKeySequence("Ctrl+E"), self, activated=self.edit_toggle.toggle)

    # --- loading ---

    # Show an item (None clears the pane); the pending body is offered for saving first.
    def show_item(self, item_id, deleted=False):
        if not self.confirm_leave():
            return False
        self.item = None
        if item_id is not None:
            try:
                self.item = self.tracker.show(item_id, deleted=deleted)
            except CliError as error:
                self.error.emit(str(error))
        self._fill()
        return True

    def reload(self):
        if self.item:
            self.show_item(self.item["item_id"], deleted=bool(self.item["deleted"]))

    def _fill(self):
        self._loading = True
        item = self.item
        self.setEnabled(item is not None)
        if item is None:
            self.id_label.setText("")
            self.title.setText("")
            self.editor.setPlainText("")
            self.preview.setMarkdown("")
            self.notes.setMarkdown("")
            self.outline.clear()
            self.dates.setText("")
            self.family.setText("")
            self.family.setVisible(False)
            self.parent_link.setText("")
            self.refs.clear()
            self._apply_mode()
            self._loading = False
            self._set_dirty(False)
            return
        self.id_label.setText(f"#{item['item_id']}")
        self.title.setText(item["title"])
        self.type.setCurrentText(item["type"])
        self.status.setCurrentText(item["status"])
        self.subject.setText(item["subject"])
        self.rank.setValue(item["rank"] or 0)
        self.parent_id.setValue(item["parent"] or 0)
        parent = item["parent"]
        self.parent_link.setText(f'<a href="{parent}">#{parent}</a>' if parent is not None else "none")
        self.family.setText(family_text(item))
        self.family.setVisible(bool(self.family.text()))
        closed = f"   closed {item['closed']}" if item["closed"] else ""
        deleted = "   DELETED" if item["deleted"] else ""
        self.dates.setText(f"created {item['created']}{by(item['created_by'])}{closed}   "
                           f"v{item['version']} {item['changed']}{by(item['changed_by'])}{deleted}")
        self.editor.setPlainText(item["body"])
        self.preview.setMarkdown(linked_markdown(item["expanded_body"]))
        self.notes.setMarkdown(linked_markdown("\n\n".join(note_markdown(n) for n in item["notes"])) or "*No notes yet.*")
        self.notes.moveCursor(QTextCursor.End)
        self._refresh_outline()
        self._refresh_refs()
        self.restore_button.setVisible(bool(item["deleted"]))
        for button in (self.done_button, self.drop_button, self.delete_button):
            button.setVisible(not item["deleted"])
        self._apply_mode()
        self._loading = False
        self._set_dirty(False)

    # Show and enable what the mode allows: in view mode the rendered body and the notes, every
    # field and writing action locked in its place; in edit mode the editor instead of the rendered
    # body, the note input, and every field and action the item's state allows.
    def _apply_mode(self):
        self.editor_box.setVisible(self.editing)
        self.preview.setVisible(not self.editing)
        self.note_row.setVisible(self.editing)
        self.parent_id.setVisible(self.editing)
        self.parent_link.setVisible(not self.editing)
        self.refs_box.setVisible(self.refs_toggle.isChecked())
        item = self.item
        editing = self.editing and item is not None
        self.title.setReadOnly(not editing)
        for widget in (self.type, self.status, self.subject, self.parent_id, self.add_section_button, self.delete_button,
                       self.restore_button):
            widget.setEnabled(editing)
        self.rank.setEnabled(editing and rankable(item))
        self.done_button.setEnabled(editing and item["status"] not in CLOSED)
        self.drop_button.setEnabled(editing and item["status"] not in CLOSED)

    # Switch modes; leaving edit mode with an unsaved body asks first, and cancelling stays.
    def _toggle_mode(self, editing):
        if not editing and not self.confirm_leave():
            self.edit_toggle.blockSignals(True)
            self.edit_toggle.setChecked(True)
            self.edit_toggle.blockSignals(False)
            return
        self.editing = editing
        self._fill()

    # The outline from the item's own `sections` (in what `show` gave); a tracker too old to give them is asked apart.
    def _refresh_outline(self):
        self.outline.clear()
        sections = self.item.get("sections")
        if sections is None:
            try:
                sections = self.tracker.sections(self.item["item_id"])
            except CliError as error:
                self.error.emit(str(error))
                return
        for section in sections:
            self.outline.addItem("    " * (section["level"] - 1) + section["title"])
            self.outline.item(self.outline.count() - 1).setData(Qt.UserRole, section)

    # Show or hide the references pane, remembered between sessions; read only while it shows.
    def _toggle_refs(self, visible):
        self.settings.setValue("refs_visible", visible)
        self.refs_box.setVisible(visible)
        self._refresh_refs()

    # The references pane, loaded on a background thread: `refs` scans every item, the slowest call, and the window
    # would freeze while it runs. The item shows at once; the pane fills when the answer comes. Only the latest
    # request fills it: an answer for an item already left (or a pane already refreshed) is dropped.
    def _refresh_refs(self):
        self.refs.clear()
        self._refs_request = getattr(self, "_refs_request", 0) + 1
        if not self.item or not self.refs_toggle.isChecked():
            return
        request, item_id = self._refs_request, self.item["item_id"]

        def load():
            try:
                refs = self.tracker.refs(item_id)
            except CliError as error:
                refs = error
            self._refs_loaded.emit(request, item_id, refs)  # handled on the window's thread
        threading.Thread(target=load, daemon=True).start()

    # The references pane's lines, once loaded: a heading for each direction, then one line per item (a missing or
    # deleted one greyed, not openable), each with where it is when that is only in the notes.
    def _fill_refs(self, request, item_id, refs):
        if request != self._refs_request or not self.item or self.item["item_id"] != item_id:
            return
        if isinstance(refs, CliError):
            self.error.emit(str(refs))
            return

        def add(text, item_id=None, enabled=True):
            entry = QListWidgetItem(text)
            entry.setData(Qt.UserRole, item_id)
            if item_id is None:
                entry.setFlags(Qt.ItemIsEnabled if enabled else Qt.NoItemFlags)
            self.refs.addItem(entry)

        where = lambda row: "" if "body" in row["in"] else "  (in notes)"
        line = lambda row: f"#{row['item_id']}  {row['status']}  {row['title']}{where(row)}"
        add(f"MENTIONS ({len(refs['mentions']) + len(refs['missing'])})")
        for row in refs["mentions"]:
            add(line(row), row["item_id"])
        for row in refs["missing"]:
            add(f"#{row['item_id']}  ({row['state']}){where(row)}", enabled=False)
        add("")
        add(f"MENTIONED BY ({len(refs['mentioned_by'])})")
        for row in refs["mentioned_by"]:
            add(line(row), row["item_id"])

    def _open_ref(self, entry):
        item_id = entry.data(Qt.UserRole)
        if item_id is not None:
            self.open_requested.emit(item_id)

    # --- body ---

    def _on_body_edited(self):
        if self._loading:
            return
        self._set_dirty(self.editor.toPlainText() != self.item["body"])

    def _set_dirty(self, dirty):
        self.dirty = dirty
        self.dirty_label.setVisible(dirty)
        self.save_button.setEnabled(dirty)

    def save_body(self):
        if not self.item or not self.dirty:
            return True
        return self._write(lambda: self.tracker.set(self.item["item_id"], body=self.editor.toPlainText()))

    # Ask about an unsaved body before leaving the item; False when the user cancels.
    def confirm_leave(self):
        if not self.item or not getattr(self, "dirty", False):
            return True
        answer = QMessageBox.question(self, "Unsaved body", f"Save the body of #{self.item['item_id']}?",
                                      QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if answer == QMessageBox.Cancel:
            return False
        if answer == QMessageBox.Save:
            return self.save_body()
        self.dirty = False
        return True

    def _jump_to_section(self, entry):
        section = entry.data(Qt.UserRole)
        if not self.editing:
            self._scroll_preview_to(section)
            return
        needle = "#" * section["level"] + " " + section["title"]
        text = self.editor.toPlainText()
        position = text.find(needle)
        if position < 0:
            return
        cursor = self.editor.textCursor()
        cursor.setPosition(position)
        self.editor.setTextCursor(cursor)
        self.editor.centerCursor()
        self.editor.setFocus()

    # Scroll the rendered body so that a section's heading is at the top.
    def _scroll_preview_to(self, section):
        block = self.preview.document().begin()
        while block.isValid():
            if block.blockFormat().headingLevel() == section["level"] and block.text().strip() == section["title"]:
                self.preview.setTextCursor(QTextCursor(block))
                bar = self.preview.verticalScrollBar()
                bar.setValue(bar.value() + self.preview.cursorRect().top())
                return
            block = block.next()

    def _add_section(self):
        if not self.item or not self.confirm_leave():
            return
        existing = [self.outline.item(i).data(Qt.UserRole)["title"] for i in range(self.outline.count())]
        dialog = AddSectionDialog(self, existing)
        if dialog.exec():
            values = dialog.values()
            self._write(lambda: self.tracker.add_section(self.item["item_id"], **values))

    # --- fields, notes, actions ---

    def _set_field(self, field, value):
        if self._loading or not self.item or self.item[field] == value:
            return
        self._write(lambda: self.tracker.set(self.item["item_id"], **{field: value}))

    def _set_parent(self):
        if self._loading or not self.item or (self.item["parent"] or 0) == self.parent_id.value():
            return
        self._write(lambda: self.tracker.set(self.item["item_id"], parent=self.parent_id.value()))

    def _set_rank(self):
        if self._loading or not self.item or (self.item["rank"] or 0) == self.rank.value():
            return
        self._write(lambda: self.tracker.rank(self.item["item_id"], self.rank.value()))

    def add_note(self):
        text = self.note_input.toPlainText().strip()
        if not self.item or not text:
            return
        if self._write(lambda: self.tracker.note(self.item["item_id"], text)):
            self.note_input.clear()

    def _close(self, status):
        if not self.editing or not self.item or self.item["status"] in CLOSED:
            return
        note = self.note_input.toPlainText().strip()
        action = self.tracker.close if status == "done" else self.tracker.drop
        if self._write(lambda: action(self.item["item_id"], note or None)):
            self.note_input.clear()

    def _delete(self):
        if self.item and QMessageBox.question(self, "Delete", f"Delete #{self.item['item_id']}? It can be restored.") == QMessageBox.Yes:
            if self._write(lambda: self.tracker.delete(self.item["item_id"])):
                self.count_changed.emit()

    def _restore(self):
        if self.item:
            if self._write(lambda: self.tracker.restore(self.item["item_id"])):
                self.count_changed.emit()

    def _history(self):
        if self.item:
            HistoryDialog(self, self.tracker, self.item["item_id"]).exec()

    # Run one write, reload the item and tell the window; False (and a message) when the CLI refused.
    def _write(self, action):
        try:
            action()
        except CliError as error:
            self.error.emit(str(error))
            QMessageBox.warning(self, "Tracker", str(error))
            self._fill()
            return False
        self.dirty = False
        self.item = self.tracker.show(self.item["item_id"], deleted=True)
        self._fill()
        self.changed.emit()
        return True
