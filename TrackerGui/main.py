"""The tracker GUI: a window over Tracker/track.py for the user. Left, the items with instant
filters; right, the selected item. Everything goes through the CLI (cli.py). A project launches it
with its tracker folder's tracker_gui.bat, which passes `--dir` (the folder; without it, the
TRACKER_DIR variable). Back and forward walk the items visited, as in a web browser."""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QEvent, QSettings, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QShortcut  # noqa: E402
from PySide6.QtWidgets import (QApplication, QFileDialog, QMainWindow, QMessageBox, QSplitter,  # noqa: E402
                               QWidget, QVBoxLayout)

from cli import CliError, Tracker, rankable  # noqa: E402
from icon import project_icon  # noqa: E402
from dialogs import QuickAddDialog, ReportDialog  # noqa: E402
from item_list import ItemList  # noqa: E402
from item_view import ItemView  # noqa: E402
from theme import STYLESHEET  # noqa: E402

# The least time between two redraws of the project's icon, in seconds: it follows items added and removed, not each.
ICON_SECONDS = 10 * 60

# The tracker's name, in the window's title.
APP_NAME = "Trackertron2000"

SHORTCUTS = ("Ctrl+N new   Ctrl+F search   Ctrl+S save body   Ctrl+Enter note   Ctrl+Shift+D done   "
             "Alt+Up/Down move rank   Alt+Left/Right back/forward   F5 refresh   Ctrl+R reload item")


class MainWindow(QMainWindow):

    def __init__(self, tracker):
        super().__init__()
        self.tracker = tracker
        # Who the window writes as, in its title; without one the CLI takes TRACK_USER or refuses writes.
        self.setWindowTitle(f"{APP_NAME} — {tracker.user}" if tracker.user else APP_NAME)
        self.settings = QSettings("trackertron2000", "TrackerGui")

        self.items = ItemList(tracker)
        self.view = ItemView(tracker)
        self.split = QSplitter(Qt.Horizontal)
        for pane in (self.items, self.view):
            box = QWidget()
            layout = QVBoxLayout(box)
            layout.setContentsMargins(10, 10, 10, 10)
            layout.addWidget(pane)
            self.split.addWidget(box)
        self.split.setStretchFactor(0, 2)
        self.split.setStretchFactor(1, 3)
        self.setCentralWidget(self.split)
        self.statusBar().showMessage(SHORTCUTS)

        # The items visited: back and forward, as in a web browser (also the mouse's side buttons).
        self.back_stack, self.forward_stack = [], []
        self._last = None  # the last item shown, the one a new visit pushes onto back
        self._navigating = False
        bar = self.addToolBar("Navigation")
        bar.setMovable(False)
        self.back_action = QAction("\u25c0 Back", self, shortcut=QKeySequence("Alt+Left"), triggered=self.go_back)
        self.forward_action = QAction("Forward \u25b6", self, shortcut=QKeySequence("Alt+Right"), triggered=self.go_forward)
        bar.addAction(self.back_action)
        bar.addAction(self.forward_action)
        self._update_navigation()
        QApplication.instance().installEventFilter(self)

        self.items.selected.connect(self._on_selected)
        self.items.move_requested.connect(self._move_rank)
        self.items.new_requested.connect(self.new_item)
        self.items.export_requested.connect(self.export)
        self.items.report_requested.connect(lambda: ReportDialog(self, self.tracker).show())
        self.view.changed.connect(self.items.refresh)
        self.view.count_changed.connect(self._refresh_icon)
        self.view.open_requested.connect(self._open_item)
        self.view.error.connect(lambda message: self.statusBar().showMessage(message, 6000))

        QShortcut(QKeySequence.New, self, activated=self.new_item)
        QShortcut(QKeySequence.Find, self, activated=self.items.focus_search)
        QShortcut(QKeySequence.Refresh, self, activated=self.items.refresh)

        self.restoreGeometry(self.settings.value("geometry", b""))
        self.split.restoreState(self.settings.value("split", b""))
        if not self.settings.contains("split"):
            self.split.setSizes([560, 840])
        self.items.refresh()
        self._icon_drawn = None
        self._refresh_icon()

    # The window's icon drawn from the project's items (its report): at the start, and after items are added or removed,
    # at most every ICON_SECONDS. With no items, or no report, the window keeps the default icon.
    def _refresh_icon(self):
        if self._icon_drawn is not None and time.monotonic() - self._icon_drawn < ICON_SECONDS:
            return
        self._icon_drawn = time.monotonic()
        try:
            icon = project_icon(self.tracker.report()["items"]["by_type"])
        except (CliError, KeyError, ValueError):
            return
        if icon is not None:
            self.setWindowIcon(icon)

    # Open an item named by a link (a parent, a child): selected in the list, or shown alone when the
    # filters hide it.
    def _open_item(self, item_id):
        if not self.items.select(item_id):
            self._on_selected(item_id)

    def _on_selected(self, item_id):
        if not self.view.show_item(item_id, deleted=self.items.show_deleted.isChecked()):
            self.items.select(self.view.item["item_id"])  # the user cancelled leaving
            return
        self._visited(self.view.item["item_id"] if self.view.item else None)

    # Record a visit: a new item pushes the last one onto back and clears forward (a back or forward
    # step moves the stacks itself). Nothing shown (None) is not a visit.
    def _visited(self, item_id):
        if item_id is None or item_id == self._last:
            return
        if not self._navigating and self._last is not None:
            self.back_stack.append(self._last)
            self.forward_stack.clear()
        self._last = item_id
        self._update_navigation()

    def go_back(self):
        self._step(self.back_stack, self.forward_stack)

    def go_forward(self):
        self._step(self.forward_stack, self.back_stack)

    # One step through the visits: open the top of `source`, the item left going onto `target`. A step
    # the user cancels (an unsaved body kept) leaves both as they were.
    def _step(self, source, target):
        if not source:
            return
        item_id, left = source[-1], self._last
        self._navigating = True
        try:
            self._open_item(item_id)
        finally:
            self._navigating = False
        if self._last == item_id:
            source.pop()
            if left is not None:
                target.append(left)
        self._update_navigation()

    def _update_navigation(self):
        self.back_action.setEnabled(bool(self.back_stack))
        self.forward_action.setEnabled(bool(self.forward_stack))
        self.back_action.setToolTip(f"Back to #{self.back_stack[-1]}  (Alt+Left)" if self.back_stack else "Back  (Alt+Left)")
        self.forward_action.setToolTip(
            f"Forward to #{self.forward_stack[-1]}  (Alt+Right)" if self.forward_stack else "Forward  (Alt+Right)")

    # The mouse's back and forward buttons, anywhere in this window.
    def eventFilter(self, watched, event):
        if (event.type() == QEvent.MouseButtonPress and event.button() in (Qt.BackButton, Qt.ForwardButton)
                and isinstance(watched, QWidget) and watched.window() is self):
            (self.go_back if event.button() == Qt.BackButton else self.go_forward)()
            return True
        return super().eventFilter(watched, event)

    def new_item(self):
        subjects = [self.items.subject.itemText(i) for i in range(1, self.items.subject.count())]
        dialog = QuickAddDialog(self, subjects, default_type=self.view.item["type"] if self.view.item else "feature")
        if not dialog.exec():
            return
        try:
            item_id = self.tracker.add(**dialog.values())
            self._refresh_icon()
        except CliError as error:
            QMessageBox.warning(self, "Tracker", str(error))
            return
        self.items.refresh()
        if not self.items.select(item_id):
            self.items.search.clear()
            for chip in list(self.items.type_chips.values()) + list(self.items.status_chips.values()):
                chip.setChecked(False)
            self.items.select(item_id)

    # Pick a folder, export into a new tracker_export_<timestamp> under it, offer to open it.
    def export(self):
        parent = QFileDialog.getExistingDirectory(self, "Export into...", self.settings.value("export_dir", ""))
        if not parent:
            return
        self.settings.setValue("export_dir", parent)
        try:
            folder = self.tracker.export(parent)
        except CliError as error:
            QMessageBox.warning(self, "Export", str(error))
            return
        self.statusBar().showMessage(f"Exported to {folder}", 8000)
        box = QMessageBox(QMessageBox.Information, "Export", f"Exported to\n{folder}", QMessageBox.Ok, self)
        open_button = box.addButton("Open folder", QMessageBox.ActionRole)
        box.exec()
        if box.clickedButton() is open_button:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    # Alt+Up/Down: one step in the item's ranked list (an unranked item enters it at the end).
    def _move_rank(self, item_id, delta):
        row = next((r for r in self.items.model.rows if r["item_id"] == item_id), None)
        if row is None or not rankable(row):
            return
        # Its list: the children of its parent, or the top level.
        ranked = [r for r in self.items.all_rows if r["rank"] is not None and r["parent"] == row["parent"]]
        position = row["rank"] if row["rank"] is not None else len(ranked) + 1
        target = max(1, position + delta)
        try:
            self.tracker.rank(item_id, target)
        except CliError as error:
            self.statusBar().showMessage(str(error), 6000)
            return
        self.items.refresh()
        self.items.select(item_id)
        self.view.reload()

    def closeEvent(self, event):
        if not self.view.confirm_leave():
            event.ignore()
            return
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("split", self.split.saveState())
        event.accept()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", help="the project's tracker folder (default: the TRACKER_DIR variable)")
    parser.add_argument("--user", help="who writes, a plain name (default: the TRACK_USER variable)")
    parser.add_argument("--cli", metavar="PATH", help="a script run in place of Tracker/track.py, "
                        "with the same arguments and the same output (a wrapper of the CLI)")
    args = parser.parse_args()
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLESHEET)
    # A tracker that refuses the very first reads (no tracker folder, a refused user...) says why in a message: started
    # without a console, the window would otherwise just never appear.
    try:
        window = MainWindow(Tracker(args.dir, (args.user or "").strip() or None, args.cli))
    except CliError as error:
        QMessageBox.critical(None, APP_NAME, f"The tracker could not be opened:\n\n{error}")
        return 1
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
