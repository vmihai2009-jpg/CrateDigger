from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QCheckBox, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QVBoxLayout, QWidget

from ..core import library as lib
from ..core import rekordbox
from . import theme
from .common import (Col, DictTableModel, fmt_dur, fmt_size, hbox, is_editing, make_table, open_path, reveal_in_finder,
                     selected_rows, set_rows_keep)

LIB_COLS = [
    Col("Dup", "dup", fmt=lambda r: f"#{r['dup']}" if r.get("dup") else "", color=lambda r: theme.WARN, width=40,
        sort=lambda r: r.get("dup") or 0),
    Col("Genre", "genre_folder", width=100, editable=True),
    Col("Artist", "artist", width=170, editable=True),
    Col("Title", "title", width=220, editable=True),
    Col("Downloaded", "downloaded_at", width=84),
    Col("Album", "album", width=150, editable=True),
    Col("Label", "label", width=110, editable=True),
    Col("Year", "year", width=44, editable=True),
    Col("BPM", "bpm", fmt=lambda r: f"{r['bpm']:.0f}" if r["bpm"] else "", width=44, align="right", editable=True,
        sort=lambda r: r["bpm"] or 0),
    Col("Key", "musical_key", width=40, editable=True),
    Col("Codec", "codec", width=56),
    Col("kbps", "bitrate", align="right", width=48),
    Col("Rate", "sample_rate", fmt=lambda r: f"{r['sample_rate'] / 1000:g}k" if r["sample_rate"] else "", width=44),
    Col("Length", "duration_s", fmt=lambda r: fmt_dur(r["duration_s"]), sort=lambda r: r["duration_s"] or 0, width=50,
        align="right"),
    Col("Size", "size", fmt=lambda r: fmt_size(r["size"]), sort=lambda r: r["size"] or 0, width=66, align="right"),
    Col("Tags", "tags_written", fmt=lambda r: "✓" if r["tags_written"] else "✗",
        color=lambda r: theme.OK if r["tags_written"] else theme.BAD, width=36),
    Col("File", "library_path", fmt=lambda r: Path(r["library_path"]).name, tip=lambda r: r["library_path"],
        color=lambda r: None if r.get("exists") else theme.BAD, width=300),
]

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


def send_to_rekordbox(parent, svc) -> None:
    """Write the one rekordbox file. The steps in rekordbox are explained the first time only."""
    first = not rekordbox.exported_before(svc.settings)
    try:
        res = svc.export_rekordbox()
    except Exception as e:
        QMessageBox.critical(parent, "Export failed", str(e))
        return
    if not res["tracks"]:
        QMessageBox.information(parent, "Nothing to send yet", "Your library is empty. Approve songs on the Review "
                                "page first.")
        return
    where = " → ".join(["rekordbox xml", *svc.settings.rekordbox_folder_path])
    msg = f"{res['tracks']} songs in {res['playlists']} playlists are ready for rekordbox, under {where}.\n\n"
    steps = ("One-time setup in rekordbox:\n"
             "1. Preferences → View → Layout: tick “rekordbox xml”.\n"
             "2. Preferences → Advanced → Database → rekordbox xml → Imported Library: choose the file that opens in "
             "Finder now.\n\n")
    msg += steps if first else ""
    msg += ("In rekordbox, click the refresh arrow next to “rekordbox xml”, then right-click a playlist → Import "
            "Playlist. CrateDigger keeps this file up to date from now on.")
    if res["missing_files"]:
        msg += f"\n\n{res['missing_files']} songs were left out because their file is missing."
    box = QMessageBox(QMessageBox.Information, "Send to rekordbox", msg, QMessageBox.Ok, parent)
    show = None if first else box.addButton("Show setup steps", QMessageBox.HelpRole)
    box.exec()
    if show is not None and box.clickedButton() is show:
        QMessageBox.information(parent, "Rekordbox setup", steps.strip() + "\n\nThe file is:\n" + res["xml"])
        first = True
    if first:
        reveal_in_finder(res["xml"])


class LibraryPage(QWidget):
    changed = Signal()

    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self.svc = svc
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 12)
        lay.setSpacing(8)
        title = QLabel("Library")
        title.setObjectName("h1")
        self.root_label = QLabel()
        self.root_label.setObjectName("muted")
        lay.addWidget(hbox(title, self.root_label, None))

        export = QPushButton("Send to Rekordbox")
        export.setObjectName("primary")
        export.clicked.connect(self.export)
        openf = QPushButton("Open library folder")
        openf.clicked.connect(lambda: self._open_root())
        self.only_dups = QCheckBox("Duplicates only")
        self.only_dups.toggled.connect(self.apply_filter)
        self.text = QLineEdit()
        self.text.setPlaceholderText("Filter…")
        self.text.textChanged.connect(self.apply_filter)
        self.count = QLabel()
        self.count.setObjectName("muted")
        self.sort = QPushButton("Sort into playlist and date folders…")
        self.sort.setToolTip("Songs added before version 0.5.2 are in genre folders. This moves them to where new songs "
                             "go: a folder for the playlist and, in there, one for the day you downloaded them")
        self.sort.clicked.connect(lambda: self.sort_by_date())
        lay.addWidget(hbox(export, openf, self.sort, None, self.only_dups, self.text, self.count))
        hint = QLabel("Double-click a cell to edit it. The change is written into the library file; a file that was "
                      "sent to rekordbox keeps its name, so rekordbox still finds it. Originals are never changed.")
        hint.setObjectName("muted")
        lay.addWidget(hint)

        self.model = DictTableModel(LIB_COLS)
        self.model.edited.connect(self.on_edit)
        self.view, self.proxy = make_table(self.model)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self.menu)
        self.empty = QLabel("Your library is empty. Songs arrive here when you approve them on the Review page.")
        self.empty.setObjectName("muted")
        lay.addWidget(self.empty)
        lay.addWidget(self.view, 1)

    def _open_root(self):
        root = Path(self.svc.settings.library_root).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        open_path(str(root))

    def refresh(self):
        if is_editing(self.view):
            return
        self.root_label.setText(f"  {self.svc.settings.library_root}")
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
        self.sort.setVisible(bool(lib.to_sort(self.svc.db, self.svc.settings)))

    def apply_filter(self):
        t = self.text.text().lower()
        dups = self.only_dups.isChecked()
        self.proxy.predicate = lambda r: (not dups or r.get("dup")) and (
            not t or t in f"{r['artist']} {r['title']} {r['album']} {r['label']} {r['genre_folder']} "
                    f"{r['downloaded_at']}".lower())
        self.proxy.invalidate()
        n_d = len({r["dup"] for r in self.model.rows if r.get("dup")})
        self.count.setText(f"{self.proxy.rowCount()} files" + (f" · {n_d} duplicate groups" if n_d else ""))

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
        send_to_rekordbox(self, self.svc)
        self.refresh()
