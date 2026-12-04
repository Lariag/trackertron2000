"""The left pane: the items as a table with filters (search, type and status chips, subject,
open questions, closed/deleted) and its orders: the "next" order with rank moves, where each child follows its parent,
indented, or a column's order (a click on its header; again, reversed). The search is the CLI's (`list --search`),
asked a moment after typing stops, cleared by the red cross at its end; the other filters are instant."""
import functools
import re

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QHeaderView, QLineEdit,
                               QTableView, QToolButton, QVBoxLayout, QWidget)

from cli import STATUSES, TYPES
from theme import MUTED, STATUS_COLORS, TYPE_COLORS, color

COLUMNS = ("rank", "id", "type", "status", "subject", "title")


class ItemModel(QAbstractTableModel):
    """The rows shown, already filtered; one dict per item as the CLI's JSON gives it."""

    def __init__(self):
        super().__init__()
        self.rows = []

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return "#" if COLUMNS[section] == "id" else COLUMNS[section]
        return None

    def data(self, index, role=Qt.DisplayRole):
        row = self.rows[index.row()]
        column = COLUMNS[index.column()]
        if role == Qt.DisplayRole:
            if column == "rank":
                return "" if row["rank"] is None else str(row["rank"])
            if column == "id":
                return str(row["item_id"])
            if column == "title" and row.get("depth"):
                return "    " * (row["depth"] - 1) + "\u21b3 " + row["title"]
            return row[column]
        if role == Qt.ForegroundRole:
            if column == "type":
                return color(row["type"], TYPE_COLORS)
            if column == "status":
                return color(row["status"], STATUS_COLORS)
            if column in ("id", "rank", "subject"):
                return QColor(MUTED)
            if row["status"] in ("done", "dropped"):
                return QColor(MUTED)
        if role == Qt.TextAlignmentRole and column in ("rank", "id"):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None

    def item_id_at(self, row_index):
        return self.rows[row_index]["item_id"] if 0 <= row_index < len(self.rows) else None


# The next order of one list's items: doing first, then by rank, the unranked last, by id.
def next_key(row):
    return row["status"] != "doing", row["rank"] is None, row["rank"] or 0, row["item_id"]


# `rows` in the next order as a tree: each child right after its parent (ranked among its siblings),
# each row a copy with its `depth` (0 at the top level). The chain of parents comes from `by_id`, every
# loaded row, so a child keeps its place even when its parent is filtered out.
def next_tree_order(rows, by_id, reverse=False):
    # Reversed: each level's key negated, so siblings come in the opposite order, a parent (a shorter chain) still
    # before its children.
    level_key = (lambda row: tuple(-value for value in next_key(row))) if reverse else next_key

    def chain(row):
        keys = []
        while row is not None:
            keys.append(level_key(row))
            row = by_id.get(row["parent"])
        return keys[::-1]
    keyed = [(chain(row), row) for row in rows]
    keyed.sort(key=lambda pair: pair[0])
    return [dict(row, depth=len(keys) - 1) for keys, row in keyed]


# An item id in the search box: `#` and a whole number (`#12`, not `#12abc`).
NAMED_ID = re.compile(r"#(\d+)\b")

# The orders a column header sorts by, first click; a second click reverses it. Ties go by id, ascending.
TYPE_ORDER = ("feature", "bug", "debt", "problem", "spec")
STATUS_ORDER = ("doing", "open", "postponed", "draft", "done", "dropped")
SORT_KEYS = {
    "id": lambda row: -row["item_id"],  # the newest first
    "type": lambda row: TYPE_ORDER.index(row["type"]) if row["type"] in TYPE_ORDER else len(TYPE_ORDER),
    "status": lambda row: STATUS_ORDER.index(row["status"]) if row["status"] in STATUS_ORDER else len(STATUS_ORDER),
    "subject": lambda row: (row["subject"] or "").casefold(),
    "title": lambda row: row["title"].casefold(),
}


# `rows` sorted by a column, reversed or not. Rank keeps the ranked items first either way, as the next order's tree
# (children indented under their parent; reversed: each level's order backwards, a parent still above its children),
# and the unranked after them by id.
# With `tree`, children stay under their parent (indented), each level sorted by the column; without, all flat.
def sort_rows(rows, column, reverse, by_id, tree=True):
    flat = (lambda rows: rows) if tree else (lambda rows: [dict(row, depth=0) for row in rows])
    if column == "rank":
        ranked = next_tree_order([r for r in rows if r["rank"] is not None], by_id, reverse)
        unranked = sorted((r for r in rows if r["rank"] is None), key=lambda row: row["item_id"])
        return flat(ranked) + flat(unranked)
    key = SORT_KEYS[column]

    def compare(a, b):
        ka, kb = key(a), key(b)
        if ka != kb:
            return (1 if ka > kb else -1) * (-1 if reverse else 1)
        return a["item_id"] - b["item_id"]
    if not tree:
        return flat(sorted(rows, key=functools.cmp_to_key(compare)))

    # Each row with its chain of ancestors (from every loaded row, so a child keeps its place under a parent the
    # filters hide): compared level by level, a parent (a shorter chain) before its children.
    def chain(row):
        ancestors = []
        while row is not None:
            ancestors.append(row)
            row = by_id.get(row["parent"])
        return ancestors[::-1]

    def compare_chains(a, b):
        for x, y in zip(a[0], b[0]):
            order = 0 if x is y else compare(x, y)
            if order:
                return order
        return len(a[0]) - len(b[0])
    keyed = sorted(((chain(row), row) for row in rows), key=functools.cmp_to_key(compare_chains))
    return [dict(row, depth=len(ancestors) - 1) for ancestors, row in keyed]


# A red cross, the search box's clear button.
def clear_icon(colour):
    pixmap = QPixmap(16, 16)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QPen(QColor(colour), 2.2, Qt.SolidLine, Qt.RoundCap))
    painter.drawLine(4, 4, 12, 12)
    painter.drawLine(12, 4, 4, 12)
    painter.end()
    return QIcon(pixmap)


class ItemList(QWidget):
    """Filters + table. Emits `selected(item_id)` (None when nothing) and `move_requested(item_id,
    delta)` for Alt+Up/Down in the next order. Call `refresh()` after any write."""

    selected = Signal(object)
    move_requested = Signal(int, int)
    new_requested = Signal()
    export_requested = Signal()
    report_requested = Signal()

    def __init__(self, tracker):
        super().__init__()
        self.tracker = tracker
        self.all_rows = []
        # Ids of the items with an unanswered question, from the CLI.
        self.question_ids = set()
        # Ids matching the search text, from the CLI; None while the search box is empty.
        self.search_ids = None
        # Ids named in the search box (`#12`): always listed.
        self.named_ids = set()
        self.model = ItemModel()
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.search = QLineEdit(placeholderText="Search: every word must appear in title, subject, body or notes  (Ctrl+F)")
        # One CLI call once typing pauses, not one per keystroke.
        self.search_timer = QTimer(self, singleShot=True, interval=250)
        self.search_timer.timeout.connect(self._run_search)
        self.search.textChanged.connect(self.search_timer.start)
        # The red cross at its end: clears it (shown only while there is text).
        self.search_clear = QAction(clear_icon(TYPE_COLORS["bug"]), "Clear the search", self.search)
        self.search_clear.triggered.connect(self.search.clear)
        self.search.addAction(self.search_clear, QLineEdit.TrailingPosition)
        self.search_clear.setVisible(False)
        self.search.textChanged.connect(lambda text: self.search_clear.setVisible(bool(text)))
        layout.addWidget(self.search)

        chips = QHBoxLayout()
        chips.setSpacing(4)
        self.type_chips = {name: self._chip(chips, name, TYPE_COLORS[name]) for name in TYPES}
        chips.addSpacing(10)
        self.status_chips = {name: self._chip(chips, name, STATUS_COLORS[name]) for name in STATUSES}
        chips.addStretch()
        layout.addLayout(chips)

        row = QHBoxLayout()
        row.setSpacing(4)
        self.subject = QComboBox()
        self.subject.setMinimumWidth(120)
        self.subject.currentIndexChanged.connect(self.apply_filters)
        row.addWidget(self.subject)
        self.order = QToolButton(text="Next order", checkable=True, checked=True,
                                 toolTip="Doing first, then the ranked items by rank; the rest after, by id. Children follow their parent")
        self.order.toggled.connect(self._order_toggled)
        row.addWidget(self.order)
        # Children under their parent in a column's order too (the Next order always is); remembered.
        self.tree = QCheckBox("Tree", toolTip="Children under their parent, indented, in a column's order too "
                                              "(the Next order always is)")
        self.tree.setChecked(QSettings("trackertron2000", "TrackerGui").value("tree", True, type=bool))
        self.tree.toggled.connect(lambda on: (QSettings("trackertron2000", "TrackerGui").setValue("tree", on),
                                              self.apply_filters()))
        row.addWidget(self.tree)
        self.only_questions = QToolButton(text="\u2753 Questions", checkable=True,
                                          toolTip="Only the items with an unanswered question, closed ones included")
        self.only_questions.toggled.connect(self.apply_filters)
        row.addWidget(self.only_questions)
        self.show_closed = QToolButton(text="Closed", checkable=True, toolTip="Include done and dropped items")
        self.show_closed.toggled.connect(self.apply_filters)
        row.addWidget(self.show_closed)
        self.show_deleted = QToolButton(text="Deleted", checkable=True, toolTip="The deleted items instead")
        self.show_deleted.toggled.connect(self.refresh)
        row.addWidget(self.show_deleted)
        row.addStretch()
        new = QToolButton(text="+ New", toolTip="New item (Ctrl+N)")
        new.clicked.connect(self.new_requested)
        row.addWidget(new)
        export = QToolButton(text="Export", toolTip="Write every item as markdown files into a folder you pick")
        export.clicked.connect(self.export_requested)
        row.addWidget(export)
        report = QToolButton(text="Report", toolTip="The statistics: totals, completion times, questions, top lists")
        report.clicked.connect(self.report_requested)
        row.addWidget(report)
        layout.addLayout(row)

        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setSectionResizeMode(COLUMNS.index("title"), QHeaderView.Stretch)
        header.setHighlightSections(False)
        # A click on a header sorts by its column (again: reversed); remembered between sessions.
        self.settings = QSettings("trackertron2000", "TrackerGui")
        saved = self.settings.value("sort", "")
        self.sort = (saved.split(":")[0], saved.endswith(":reverse")) if saved else None
        header.setSectionsClickable(True)
        header.sectionClicked.connect(self._sort_by)
        if self.sort:
            self.order.blockSignals(True)
            self.order.setChecked(False)
            self.order.blockSignals(False)
        self.table.selectionModel().currentRowChanged.connect(self._on_current_changed)
        layout.addWidget(self.table, 1)

        QShortcut(QKeySequence("Alt+Up"), self.table, activated=lambda: self._move(-1))
        QShortcut(QKeySequence("Alt+Down"), self.table, activated=lambda: self._move(1))

    def _chip(self, layout, name, colour):
        chip = QToolButton(text=name, checkable=True, objectName="chip")
        chip.setStyleSheet(f"QToolButton#chip:checked {{ background: {colour}; border-color: {colour}; color: #14161a; }}")
        chip.toggled.connect(self.apply_filters)
        layout.addWidget(chip)
        return chip

    # Reload everything from the CLI, keep the selection when the item is still shown.
    def refresh(self):
        keep = self.current_id()
        self.all_rows = self.tracker.list(deleted=self.show_deleted.isChecked())
        self.question_ids = self.tracker.open_question_ids()
        subjects = sorted({row["subject"] for row in self.all_rows if row["subject"]}, key=str.casefold)
        current = self.subject.currentText()
        self.subject.blockSignals(True)
        self.subject.clear()
        self.subject.addItems(["All subjects"] + subjects)
        if current in subjects:
            self.subject.setCurrentText(current)
        self.subject.blockSignals(False)
        self._run_search()
        if keep is not None:
            self.select(keep)

    # Ask the CLI which items match the search text, then filter.
    # An item named in the search box (`#12`) is always listed, whatever the other filters: searching the texts for
    # its id would only find what its references already show. The rest of the text is searched as usual.
    def _run_search(self):
        text = self.search.text()
        self.named_ids = {int(match) for match in NAMED_ID.findall(text)}
        query = NAMED_ID.sub(" ", text).strip()
        if query:
            self.search_ids = self.tracker.search_ids(query, deleted=self.show_deleted.isChecked())
        else:
            self.search_ids = set() if self.named_ids else None  # only ids: nothing else is listed
        self.apply_filters()

    # Filter and order the loaded rows; the search part uses the ids the CLI last returned.
    def apply_filters(self):
        types = {name for name, chip in self.type_chips.items() if chip.isChecked()}
        statuses = {name for name, chip in self.status_chips.items() if chip.isChecked()}
        subject = self.subject.currentText() if self.subject.currentIndex() > 0 else None
        rows = []
        for row in self.all_rows:
            if row["item_id"] in self.named_ids:
                rows.append(row)
                continue
            if types and row["type"] not in types:
                continue
            if statuses and row["status"] not in statuses:
                continue
            if self.only_questions.isChecked() and row["item_id"] not in self.question_ids:
                continue
            # An open question is worth seeing even on a closed item.
            hide_closed = not statuses and not self.show_closed.isChecked() and not self.only_questions.isChecked()
            if hide_closed and row["status"] in ("done", "dropped"):
                continue
            if subject and row["subject"] != subject:
                continue
            if self.search_ids is not None and row["item_id"] not in self.search_ids:
                continue
            rows.append(row)
        by_id = {row["item_id"]: row for row in self.all_rows}
        if self.order.isChecked():
            rows = next_tree_order(rows, by_id)
        elif self.sort:
            rows = sort_rows(rows, self.sort[0], self.sort[1], by_id, self.tree.isChecked())
        self._show_sort()
        keep = self.current_id()
        self.model.set_rows(rows)
        if keep is not None and not self.select(keep):
            self.selected.emit(None)

    # A header clicked: sort by its column, or reverse it when it is already the one; the next order steps aside.
    def _sort_by(self, section):
        column = COLUMNS[section]
        reverse = bool(self.sort and self.sort[0] == column and not self.sort[1])
        self.sort = (column, reverse)
        self.settings.setValue("sort", column + (":reverse" if reverse else ""))
        self.order.blockSignals(True)
        self.order.setChecked(False)
        self.order.blockSignals(False)
        self.apply_filters()

    # The next order switched on: the column sort is dropped (and forgotten).
    def _order_toggled(self, checked):
        if checked:
            self.sort = None
            self.settings.remove("sort")
        self.apply_filters()

    # The header's arrow on the sorted column: up for the first order, down reversed; none in the next order.
    def _show_sort(self):
        header = self.table.horizontalHeader()
        sorted_now = self.sort and not self.order.isChecked()
        header.setSortIndicatorShown(bool(sorted_now))
        if sorted_now:
            header.setSortIndicator(COLUMNS.index(self.sort[0]), Qt.DescendingOrder if self.sort[1] else Qt.AscendingOrder)

    def current_id(self):
        return self.model.item_id_at(self.table.currentIndex().row())

    # Select an item by id; False when it is not in the shown rows.
    def select(self, item_id):
        for index, row in enumerate(self.model.rows):
            if row["item_id"] == item_id:
                self.table.selectRow(index)
                return True
        return False

    def _on_current_changed(self, current, previous):
        self.selected.emit(self.model.item_id_at(current.row()))

    def _move(self, delta):
        item_id = self.current_id()
        if item_id is not None and self.order.isChecked():
            self.move_requested.emit(item_id, delta)

    def focus_search(self):
        self.search.setFocus()
        self.search.selectAll()
