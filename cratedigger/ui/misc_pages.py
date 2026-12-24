from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox,
                               QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
                               QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .. import __version__
from ..core.config import APP_DIR, DEFAULT_GENRE_RULES, LOG_DIR
from ..core.logging_setup import LOG_FILE
from ..core.service import AUTH_BASES
from .common import hbox, open_path, run_bg
from .connections import ConnectionsBox


class ActivityLog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Activity log")
        self.resize(900, 600)
        lay = QVBoxLayout(self)
        openb = QPushButton("Open logs folder")
        openb.clicked.connect(lambda: open_path(str(LOG_DIR)))
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setFont(QFont("Menlo", 11))
        lay.addWidget(self.text, 1)
        lay.addWidget(hbox(refresh, openb, None))
        self.refresh()

    def refresh(self):
        try:
            with open(LOG_FILE, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 200_000))
                data = fh.read().decode("utf-8", "replace")
        except OSError:
            data = "(no log yet)"
        self.text.setPlainText(data)
        self.text.verticalScrollBar().setValue(self.text.verticalScrollBar().maximum())


class RulesTable(QWidget):
    """Genre ← Spotify genres, first match wins."""

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["Genre", "Spotify genres that go there (separated by commas)"])
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setColumnWidth(0, 170)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setMinimumHeight(300)
        lay.addWidget(self.table)

        def button(text, fn):
            b = QPushButton(text)
            b.clicked.connect(lambda: fn())
            return b
        lay.addWidget(hbox(button("Add genre", self.add), button("Remove", self.remove),
                           button("Move up", lambda: self.move_row(-1)), button("Move down", lambda: self.move_row(1)),
                           button("Reset to defaults", lambda: self.set_rules(DEFAULT_GENRE_RULES)), None))

    def set_rules(self, rules: list[list]):
        self.table.setRowCount(0)
        for folder, words in rules:
            self._append(folder, ", ".join(words))

    def _append(self, folder: str, words: str):
        i = self.table.rowCount()
        self.table.insertRow(i)
        self.table.setItem(i, 0, QTableWidgetItem(folder))
        self.table.setItem(i, 1, QTableWidgetItem(words))

    def rules(self) -> list[list]:
        """Rows without a folder name are left out."""
        out = []
        for i in range(self.table.rowCount()):
            folder, words = (self.table.item(i, c).text().strip() if self.table.item(i, c) else "" for c in (0, 1))
            if folder:
                out.append([folder, [w.strip().lower() for w in words.split(",") if w.strip()]])
        return out

    def add(self):
        self._append("", "")
        self.table.setCurrentCell(self.table.rowCount() - 1, 0)
        self.table.editItem(self.table.item(self.table.rowCount() - 1, 0))

    def remove(self):
        if self.table.currentRow() >= 0:
            self.table.removeRow(self.table.currentRow())

    def move_row(self, by: int):
        i = self.table.currentRow()
        if i < 0 or not 0 <= i + by < self.table.rowCount():
            return
        for c in (0, 1):
            a, b = self.table.takeItem(i, c), self.table.takeItem(i + by, c)
            self.table.setItem(i, c, b)
            self.table.setItem(i + by, c, a)
        self.table.setCurrentCell(i + by, 0)


class SettingsPage(QWidget):
    check_updates_requested = Signal()

    def __init__(self, svc, on_saved, parent=None):
        super().__init__(parent)
        self.svc = svc
        self.on_saved = on_saved
        outer = QVBoxLayout(self)
        outer.setContentsMargins(26, 22, 26, 12)
        title = QLabel("Settings")
        title.setObjectName("h1")
        outer.addWidget(title)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 12, 0)
        body.setMaximumWidth(860)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        def muted(text):
            w = QLabel(text)
            w.setObjectName("muted")
            w.setWordWrap(True)
            return w

        def number(kind, lo, hi, suffix=""):
            w = kind()
            w.setRange(lo, hi)
            w.setSuffix(suffix)
            return w

        self.connections = ConnectionsBox(svc)
        lay.addWidget(self.connections)

        g1 = QGroupBox("Folders")
        f1 = QFormLayout(g1)
        self.library_root = QLineEdit()
        pick = QPushButton("Choose…")
        pick.clicked.connect(lambda: self._pick(self.library_root))
        f1.addRow("Music folder", hbox(self.library_root, pick))
        f1.addRow("", muted("Every approved song is copied here, in a folder for its playlist and, in there, one for the day "
                            "you downloaded it. This is the only place "
                            "CrateDigger puts music. If you change it, songs you already have stay where they are and "
                            "keep working."))
        self.rb_path = QLineEdit()
        self.rb_path.setToolTip("Only for the rekordbox xml file: where your playlists appear under “rekordbox xml”. "
                                "Use / for a folder inside a folder")
        f1.addRow("Folder in rekordbox xml", self.rb_path)
        self.watch = QPlainTextEdit()
        self.watch.setFixedHeight(60)
        f1.addRow("Downloads folders\n(one per line)", self.watch)
        self.existing = QPlainTextEdit()
        self.existing.setFixedHeight(60)
        f1.addRow("Music you already have\n(only read, never changed)", self.existing)
        self.pattern = QLineEdit()
        f1.addRow("File names", self.pattern)
        lay.addWidget(g1)

        g6 = QGroupBox("Listening")
        v6 = QVBoxLayout(g6)
        self.previews = QCheckBox("Play official 30-second previews of songs you have no file of yet")
        v6.addWidget(self.previews)
        v6.addWidget(muted("When you press Play on such a song, its artist and title are sent to Deezer, and to Apple if Deezer "
                           "does not have it. Nothing is sent before you press Play, and nothing is kept."))
        lay.addWidget(g6)

        g2 = QGroupBox("Searching and matching")
        f2 = QFormLayout(g2)
        self.interval = number(QDoubleSpinBox, 3, 120, " s")
        self.window_s = number(QDoubleSpinBox, 5, 300, " s")
        self.maxres = number(QSpinBox, 10, 2000)
        self.tol = number(QDoubleSpinBox, 1, 60, " s")
        self.minscore = number(QSpinBox, 0, 100)
        f2.addRow("Gap between searches", self.interval)
        f2.addRow("Collect results for", self.window_s)
        f2.addRow("Most results per search", self.maxres)
        f2.addRow("Length may differ by", self.tol)
        f2.addRow("Hide copies that match less than", self.minscore)
        lay.addWidget(g2)

        g4 = QGroupBox("Automatic mode")
        f4 = QFormLayout(g4)
        self.auto_on = QCheckBox("Automatically download and approve the best match for every song")
        self.auto_basis = QComboBox()
        self.auto_basis.addItem("— choose —", "")
        for b in AUTH_BASES:
            self.auto_basis.addItem(b, b)
        self.auto_note = QLineEdit()
        self.auto_note.setPlaceholderText("Licence link, permission… (stored with every file)")
        self.auto_min = number(QSpinBox, 85, 100)
        self.auto_confirm = QCheckBox("I confirm I have permission to obtain every recording this downloads")
        f4.addRow(self.auto_on)
        f4.addRow("Why you may have them", self.auto_basis)
        f4.addRow("Note", self.auto_note)
        f4.addRow("Lowest match", self.auto_min)
        f4.addRow(self.auto_confirm)
        f4.addRow(muted("After each search the best match is downloaded under this permission. A file goes into your "
                        "library only if it is virus-free, has no quality warnings and still matches this well. "
                        "Everything else waits for you on the Review page."))
        lay.addWidget(g4)

        g3 = QGroupBox("Genres")
        v3 = QVBoxLayout(g3)
        v3.addWidget(muted("These are the lists under “By genre” in rekordbox. The first one that fits a song's Spotify "
                           "genre is used; songs that fit none go to “Unsorted”. Songs already in your library keep "
                           "their genre."))
        self.rules = RulesTable()
        v3.addWidget(self.rules)
        lay.addWidget(g3)

        g5 = QGroupBox("Updates and activity")
        f5 = QFormLayout(g5)
        self.check_updates = QCheckBox("Check for updates when CrateDigger starts")
        check_now = QPushButton("Check now")
        check_now.clicked.connect(self.check_updates_requested.emit)
        logb = QPushButton("Show activity log")
        logb.clicked.connect(lambda: ActivityLog(self).exec())
        f5.addRow(self.check_updates)
        f5.addRow(f"Installed version {__version__}", hbox(check_now, logb, None))
        f5.addRow(muted(f"Database and logs are in {APP_DIR}"))
        lay.addWidget(g5)
        lay.addStretch(1)

        self.unsaved = QLabel("Not saved yet")
        self.unsaved.setObjectName("muted")
        save = QPushButton("Save settings")
        save.setObjectName("primary")
        save.clicked.connect(self.save)
        outer.addWidget(hbox(None, self.unsaved, save))
        self.load()

    # ------------------------------------------------------------ values
    def load(self):
        s = self.svc.settings
        self.library_root.setText(s.library_root)
        self.rb_path.setText(" / ".join(s.rekordbox_folder_path))
        self.watch.setPlainText("\n".join(s.watch_folders))
        self.existing.setPlainText("\n".join(s.existing_collection))
        self.pattern.setText(s.filename_pattern)
        self.interval.setValue(s.search_interval_s)
        self.window_s.setValue(s.search_window_s)
        self.maxres.setValue(s.max_results_per_track)
        self.tol.setValue(s.duration_tolerance_s)
        self.minscore.setValue(s.min_match_score)
        self.auto_on.setChecked(s.auto_approve_best)
        self.auto_basis.setCurrentIndex(max(0, self.auto_basis.findData(s.auto_basis)))
        self.auto_note.setText(s.auto_note)
        self.auto_min.setValue(s.auto_min_score)
        self.auto_confirm.setChecked(s.auto_approve_best)
        self.check_updates.setChecked(s.check_updates)
        self.previews.setChecked(s.online_previews)
        self.rules.set_rules(s.genre_rules)
        self._loaded, self._seen = self._values(), asdict(s)
        self.unsaved.hide()

    def _values(self) -> tuple:
        return (self.library_root.text(), self.rb_path.text(), self.watch.toPlainText(), self.existing.toPlainText(),
                self.pattern.text(), self.interval.value(), self.window_s.value(), self.maxres.value(), self.tol.value(),
                self.minscore.value(), self.auto_on.isChecked(), self.auto_basis.currentData(), self.auto_note.text(),
                self.auto_min.value(), self.auto_confirm.isChecked(), self.check_updates.isChecked(), self.previews.isChecked(),
                self.rules.rules())

    def refresh(self):
        self.connections.refresh()
        edited = self._values() != self._loaded
        if not edited and asdict(self.svc.settings) != self._seen:  # changed elsewhere, for example by the updater
            self.load()
        self.unsaved.setVisible(edited)  # what was typed stays until it is saved

    def _pick(self, edit):
        d = QFileDialog.getExistingDirectory(self, "Choose folder", edit.text())
        if d:
            edit.setText(d)

    def save(self):
        s = self.svc.settings
        try:
            self.pattern.text().format(artist="a", title="t")
        except (KeyError, IndexError, ValueError):
            QMessageBox.critical(self, "File names", "Only {artist} and {title} can be used in file names.")
            return
        root = self.library_root.text().strip()
        if not root or not Path(root).expanduser().is_absolute():
            QMessageBox.critical(self, "Choose a music folder", "The music folder can't be empty. Press “Choose…” "
                                 "and pick the folder where finished songs should go.")
            return
        if self.auto_on.isChecked():
            if not self.auto_basis.currentData():
                QMessageBox.critical(self, "Automatic mode", "Choose why you may have these recordings.")
                return
            if not self.auto_confirm.isChecked():
                QMessageBox.critical(self, "Automatic mode", "Tick the confirmation to turn automatic mode on.")
                return
        watch = [x.strip() for x in self.watch.toPlainText().splitlines() if x.strip()]
        gone = [x for x in watch if not Path(x).expanduser().is_dir()]
        if gone and QMessageBox.question(self, "Folder not found", "These downloads folders don't exist right now:\n\n"
                                         + "\n".join(gone) + "\n\nSave anyway?") != QMessageBox.Yes:
            return
        old = Path(s.library_root).expanduser()
        if Path(root).expanduser() != old:
            if self.svc.db.scalar("SELECT COUNT(*) FROM library") and QMessageBox.question(
                    self, "New music folder", f"New songs will go to:\n{root}\n\nThe songs you already have stay in "
                    f"{s.library_root} and keep working, also in rekordbox. The rekordbox file moves with the new folder, "
                    "so if you use the rekordbox xml file, choose it again in rekordbox's preferences.\n\n"
                    "Change the folder?") != QMessageBox.Yes:
                return
            s.previous_library_roots = [r for r in dict.fromkeys([str(old), *s.previous_library_roots]) if r != root]
        s.library_root = root
        s.rekordbox_folder_path = [x.strip() for x in self.rb_path.text().split("/") if x.strip()] or ["CrateDigger"]
        s.watch_folders = watch
        s.existing_collection = [x.strip() for x in self.existing.toPlainText().splitlines() if x.strip()]
        s.filename_pattern = self.pattern.text().strip() or "{artist} - {title}"
        s.search_interval_s = self.interval.value()
        s.search_window_s = self.window_s.value()
        s.max_results_per_track = self.maxres.value()
        s.duration_tolerance_s = self.tol.value()
        s.min_match_score = self.minscore.value()
        rules = self.rules.rules()
        sort = rules != s.genre_rules
        s.genre_rules = rules
        turning_on = self.auto_on.isChecked() and not s.auto_approve_best
        s.auto_approve_best = self.auto_on.isChecked()
        s.auto_basis = self.auto_basis.currentData() or ""
        s.auto_note = self.auto_note.text().strip()
        s.auto_min_score = self.auto_min.value()
        s.check_updates = self.check_updates.isChecked()
        s.online_previews = self.previews.isChecked()
        s.save()
        moved = self.svc.sort_unsorted() if sort else 0
        if turning_on:
            self._sweep = run_bg(self.svc.run_auto_sweep, on_done=lambda n: QMessageBox.information(
                self, "Automatic mode is on", f"{n} songs that were found already are downloading now."))
        self.load()
        self.on_saved()
        QMessageBox.information(self, "Saved", "Settings saved."
                                + (f"\n\n{moved} unsorted songs got a genre." if moved else ""))
