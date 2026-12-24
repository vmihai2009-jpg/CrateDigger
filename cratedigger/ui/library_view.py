from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QCheckBox, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QVBoxLayout, QWidget

from ..core import library as lib
from ..core import rekordbox
from . import theme
from .common import (PLAY_COL, Col, DictTableModel, button, column_menu, fmt_dur, fmt_size, hbox, is_editing, make_table,
                     open_path, reveal_in_finder, selected_rows, set_rows_keep)
from .player import add_play_buttons, song

LIB_COLS = [
    PLAY_COL,
    Col("Title", "title", width=260, fill=True, editable=True),
    Col("Artist", "artist", width=180, editable=True),
    Col("Genre", "genre_folder", width=130, editable=True),
    Col("BPM", "bpm", fmt=lambda r: f"{r['bpm']:.0f}" if r["bpm"] else "", width=56, align="right", editable=True,
        sort=lambda r: r["bpm"] or 0),
    Col("Key", "musical_key", width=60, editable=True),
    Col("Length", "duration_s", fmt=lambda r: fmt_dur(r["duration_s"]), sort=lambda r: r["duration_s"] or 0, width=64,
        align="right"),
    Col("Downloaded", "downloaded_at", width=100),
    Col("Album", "album", width=170, editable=True),
    Col("Duplicate", "dup", fmt=lambda r: f"#{r['dup']}" if r.get("dup") else "", color=lambda r: theme.WARN, width=80,
        sort=lambda r: r.get("dup") or 0, hidden=True),
    Col("Label", "label", width=110, editable=True, hidden=True),
    Col("Year", "year", width=60, editable=True, hidden=True),
    Col("Codec", "codec", width=66, hidden=True),
    Col("kbps", "bitrate", align="right", width=60, hidden=True),
    Col("Rate", "sample_rate", fmt=lambda r: f"{r['sample_rate'] / 1000:g}k" if r["sample_rate"] else "", width=60,
        hidden=True),
    Col("Size", "size", fmt=lambda r: fmt_size(r["size"]), sort=lambda r: r["size"] or 0, width=80, align="right",
        hidden=True),
    Col("Tags", "tags_written", fmt=lambda r: "✓" if r["tags_written"] else "✗",
        color=lambda r: theme.OK if r["tags_written"] else theme.BAD, width=50, hidden=True),
    Col("File", "library_path", fmt=lambda r: Path(r["library_path"]).name, tip=lambda r: r["library_path"],
        color=lambda r: None if r.get("exists") else theme.BAD, width=300, hidden=True),
]
DUP_COL = next(i for i, c in enumerate(LIB_COLS) if c.key == "dup")


def folder_names(svc) -> list[str]:
    """Genres to choose from: those with a rule, and any others in use."""
    names = [r[0] for r in svc.settings.genre_rules]
    used = [r[0] for r in svc.db.q("SELECT DISTINCT genre_folder FROM library ORDER BY 1") if r[0]]
    return list(dict.fromkeys([*names, *used, "Unsorted"]))


def confirm_move(parent, svc, library_ids: list[int]) -> bool:
    """Another genre moves a file that is still in a genre folder. Rekordbox finds songs by where the file is, so ask
    before moving files it knows."""
    moving = {r["id"] for r in lib.to_sort(svc.db, svc.settings)}
    known = rekordbox.files_rekordbox_knows(svc.db, [i for i in library_ids if i in moving])
    return not known or QMessageBox.question(
        parent, "Rekordbox uses these files",
        f"{len(known)} of these songs {'was' if len(known) == 1 else 'were'} sent to rekordbox. Moving the file means "
        "that rekordbox shows the old entry as missing (use its Relocate command, or import the song again).\n\n"
        "Move anyway?") == QMessageBox.Yes


class LibraryPage(QWidget):
    changed = Signal()

    def __init__(self, svc, player, parent=None):
        super().__init__(parent)
        self.svc = svc
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 22, 26, 8)
        lay.setSpacing(12)
        title = QLabel("Library")
        title.setObjectName("h1")
        self.root_label = QLabel()
        self.root_label.setObjectName("muted")
        export = QPushButton("Send to rekordbox…")
        export.setObjectName("primary")
        export.setToolTip("Choose playlists and add them to rekordbox")
        export.clicked.connect(self.export)
        openf = QPushButton("Open folder")
        openf.clicked.connect(lambda: self._open_root())
        lay.addWidget(hbox(title, None, openf, export))
        lay.addWidget(self.root_label)
        self.only_dups = QCheckBox("Only duplicates")
        self.only_dups.toggled.connect(self._show_dups)
        self.text = QLineEdit()
        self.text.setPlaceholderText("Search in your library")
        self.text.setClearButtonEnabled(True)
        self.text.setFixedWidth(280)
        self.text.textChanged.connect(self.apply_filter)
        self.count = QLabel()
        self.count.setObjectName("muted")
        self.sort = QPushButton("Sort into playlist and date folders…")
        self.sort.setToolTip("Songs added before version 0.5.2 are in genre folders. This moves them to where new songs "
                             "go: a folder for the playlist and, in there, one for the day you downloaded them")
        self.sort.clicked.connect(lambda: self.sort_by_date())
        self.b_columns = button("Columns", lambda: column_menu(self.view, self.model, self.b_columns.mapToGlobal(
            self.b_columns.rect().bottomLeft())), "Choose which columns to see", "ghost")
        self.tools = hbox(self.text, self.b_columns, self.only_dups, self.count, None, self.sort)
        lay.addWidget(self.tools)

        self.model = DictTableModel(LIB_COLS)
        self.model.edited.connect(self.on_edit)
        self.view, self.proxy = make_table(self.model)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self.menu)
        add_play_buttons(self.view, self.proxy, player,
                         lambda r: song(r["track_id"], r["artist"], r["title"], r["library_path"]))
        self.empty = QLabel("Your library is empty.\n\nSongs arrive here when you approve them on the Review page.")
        self.empty.setObjectName("muted")
        self.empty.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.empty, 1)
        lay.addWidget(self.view, 1)
        self.hint = QLabel("Double-click a cell to correct it. The change is written into the library file, never into the "
                           "original download.")
        self.hint.setObjectName("small")
        lay.addWidget(self.hint)

    def _open_root(self):
        root = Path(self.svc.settings.library_root).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        open_path(str(root))

    def refresh(self):
        if is_editing(self.view):
            return
        self.root_label.setText(f"Your finished songs, in {self.svc.settings.library_root}")
        groups = lib.duplicate_groups(self.svc.db)
        rows = []
        for r in self.svc.db.q("SELECT * FROM library ORDER BY genre_folder, artist, title"):
            d = dict(r)
            d["dup"] = groups.get(r["id"])
            d["exists"] = Path(r["library_path"]).exists()
            rows.append(d)
        set_rows_keep(self.view, self.proxy, rows)
        self.apply_filter()
        self.empty.setVisible(not rows)
        for w in (self.view, self.tools, self.hint):
            w.setVisible(bool(rows))
        self.sort.setVisible(bool(lib.to_sort(self.svc.db, self.svc.settings)))

    def _show_dups(self, on: bool):
        self.view.setColumnHidden(DUP_COL, not on)
        self.view.setColumnWidth(DUP_COL, LIB_COLS[DUP_COL].width)
        self.apply_filter()

    def apply_filter(self):
        t = self.text.text().lower()
        dups = self.only_dups.isChecked()
        self.proxy.predicate = lambda r: (not dups or r.get("dup")) and (
            not t or t in f"{r['artist']} {r['title']} {r['album']} {r['label']} {r['genre_folder']} "
                    f"{r['downloaded_at']}".lower())
        self.proxy.invalidate()
        n_d = len({r["dup"] for r in self.model.rows if r.get("dup")})
        self.only_dups.setVisible(n_d > 0 or dups)
        self.only_dups.setText(f"Only duplicates ({n_d})")
        n = self.proxy.rowCount()
        self.count.setText(f"{n} song{'s' if n != 1 else ''}")

    def on_edit(self, row, key, value):
        v = value.strip()
        if key == "bpm":
            try:
                v = float(v) if v else None
            except ValueError:
                QMessageBox.warning(self, "Invalid BPM", "BPM must be a number")
                return
        if key == "genre_folder":
            v = v or "Unsorted"
            if v not in folder_names(self.svc) and QMessageBox.question(
                    self, "New genre", f"There is no genre called “{v}” yet. Add it?") != QMessageBox.Yes:
                return self.refresh_later()
            QTimer.singleShot(0, lambda: self._move([row], v))
            return
        try:
            lib.update_entry(self.svc.db, self.svc.settings, row["id"], {key: v})
        except Exception as e:
            QMessageBox.critical(self, "Update failed", str(e))
        self.refresh_later()

    def refresh_later(self):
        QTimer.singleShot(0, self.refresh)  # the cell editor is still open while its value is being saved

    def menu(self, pos):
        rows = selected_rows(self.view, self.proxy)
        if not rows:
            return
        m = QMenu(self)
        m.addAction("Open folder", lambda: reveal_in_finder(rows[0]["library_path"]))
        if rows[0]["source_path"]:
            m.addAction("Show the original download", lambda: reveal_in_finder(rows[0]["source_path"]))
        fm = m.addMenu("Set genre")
        for f in folder_names(self.svc):
            fm.addAction(f, lambda f=f: self._move(rows, f))
        m.addAction("Write the tags again", lambda: self._retag(rows))
        m.addSeparator()
        m.addAction(f"Remove from library{f' ({len(rows)})' if len(rows) > 1 else ''}…", lambda: self._remove(rows))
        m.exec(self.view.viewport().mapToGlobal(pos))

    def _move(self, rows, folder):
        rows = [r for r in rows if r["genre_folder"] != folder]
        if not rows or not confirm_move(self, self.svc, [r["id"] for r in rows]):
            self.refresh()
            return
        for r in rows:
            try:
                lib.update_entry(self.svc.db, self.svc.settings, r["id"], {"genre_folder": folder})
            except Exception as e:
                QMessageBox.critical(self, "Move failed", str(e))
                break
        self.refresh()
        self.changed.emit()

    def sort_by_date(self):
        """Move songs from their genre folder to <playlist>/<day>. Those rekordbox knows only move if the user says so."""
        ids = [r["id"] for r in lib.to_sort(self.svc.db, self.svc.settings)]
        known = set(rekordbox.files_rekordbox_knows(self.svc.db, ids))
        rest = [i for i in ids if i not in known]
        box = QMessageBox(QMessageBox.Question, "Sort your library", f"{len(ids)} songs are still in genre folders.",
                          QMessageBox.Cancel, self)
        text = "They move to a folder for their playlist and, in there, one for the day you downloaded them."
        some = None
        if known:
            text += (f"\n\n{len(known)} of them were sent to rekordbox. If those move, rekordbox shows them as missing "
                     "until you use its Relocate command.")
            if rest:
                some = box.addButton(f"Move the other {len(rest)}", QMessageBox.AcceptRole)
        every = box.addButton("Move all" if known else f"Move {len(ids)}", QMessageBox.AcceptRole)
        box.setInformativeText(text)
        box.exec()
        if box.clickedButton() not in (every, some) or box.clickedButton() is None:
            return
        try:
            lib.sort_by_date(self.svc.db, self.svc.settings, ids if box.clickedButton() is every else rest)
        except Exception as e:
            QMessageBox.critical(self, "Sorting stopped", str(e))
        self.refresh()
        self.changed.emit()

    def _retag(self, rows):
        for r in rows:
            try:
                lib.update_entry(self.svc.db, self.svc.settings, r["id"], {"artist": r["artist"]})
            except Exception as e:
                QMessageBox.critical(self, "Tagging failed", str(e))
                break
        self.refresh()

    def _remove(self, rows):
        n = len(rows)
        known = rekordbox.files_rekordbox_knows(self.svc.db, [r["id"] for r in rows])
        text = (f"Remove {n} song{'s' if n != 1 else ''} from your library?\n\nThe library copy goes to the Trash. "
                "The original download stays where it is, and the song waits on the Review page again.")
        if known:
            text += (f"\n\n{len(known)} of them may be in your rekordbox collection. Rekordbox will show "
                     "them as missing.")
        if QMessageBox.question(self, "Remove from library", text) != QMessageBox.Yes:
            return
        try:
            self.svc.remove_from_library([r["id"] for r in rows])
        except Exception as e:
            QMessageBox.critical(self, "Not removed", str(e))
        self.refresh()
        self.changed.emit()

    def export(self):
        from .send import open_send
        if open_send(self, self.svc):
            self.changed.emit()
        self.refresh()
