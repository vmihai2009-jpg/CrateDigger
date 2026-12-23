from __future__ import annotations

from collections import Counter
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QInputDialog, QLabel, QLineEdit, QMenu,
                               QMessageBox, QProgressDialog, QPushButton, QVBoxLayout, QWidget)

from ..core.quality import TIER_LABELS
from ..core.text import camelot, key_name
from . import theme
from .downloads import reason
from .common import (Col, DictTableModel, fmt_dur, hbox, is_editing, make_table, needs_fresh_av, open_path,
                     reveal_in_finder, run_bg, score_color, selected_rows, set_rows_keep, visible_rows)

TRACK_SQL = """
SELECT t.*,
  (SELECT MAX(score) FROM candidates c WHERE c.track_id=t.id AND c.state!='rejected') AS best_score,
  (SELECT MIN(quality_tier) FROM candidates c WHERE c.track_id=t.id AND c.state!='rejected' AND c.score>=?) AS best_tier,
  (SELECT COUNT(*) FROM candidates c WHERE c.track_id=t.id) AS n_results,
  (SELECT COUNT(*) FROM searches s WHERE s.track_id=t.id) AS n_searches,
  (SELECT MAX(dl_percent) FROM candidates c WHERE c.track_id=t.id AND c.state='downloading') AS dl_pct,
  (SELECT dl_status FROM candidates c WHERE c.track_id=t.id AND c.state='abandoned' AND COALESCE(c.dl_hidden, 0)=0
     ORDER BY c.dl_failed_at DESC, c.id DESC LIMIT 1) AS dl_error,
  EXISTS (SELECT 1 FROM candidates c WHERE c.track_id=t.id AND c.source='soulseek' AND c.flags NOT LIKE '%"SECURITY%'
     AND (c.state='selected' OR (c.state='new' AND c.score>=85 AND c.flags NOT LIKE '%"private%'
          AND c.flags NOT LIKE '%implies only%'))) AS ready,  -- same rule as Service.best_download_candidate
  COALESCE((SELECT MAX(downloaded_at) FROM library l WHERE l.track_id=t.id),
     (SELECT date(MAX(dl_finished_at), 'unixepoch', 'localtime') FROM candidates c WHERE c.track_id=t.id
        AND c.state='downloaded')) AS downloaded_at,
  (SELECT group_concat(p.name, ', ') FROM playlist_tracks pt JOIN playlists p ON p.id=pt.playlist_id
     WHERE pt.track_id=t.id) AS playlists
FROM tracks t
"""


def track_rows(db, min_score, playlist_id=None):
    sql = TRACK_SQL
    params = [min_score]
    if playlist_id:
        sql += " JOIN playlist_tracks px ON px.track_id=t.id AND px.playlist_id=? ORDER BY px.position"
        params.append(playlist_id)
    else:
        sql += " ORDER BY t.id"
    return [dict(r, n=i) for i, r in enumerate(db.q(sql, params), 1)]


# A track's situation in plain words, in the order things happen
STATUS_LABELS = {"new": "Not searched", "searching": "Searching", "ready": "Ready to download", "choose": "Choose a copy",
                 "missing": "Not found", "downloading": "Downloading", "dl_failed": "Download failed",
                 "to_review": "To review", "in_library": "In library"}
STATUS_COLORS = {"new": theme.MUTED, "searching": theme.INFO, "ready": "#C99BF2", "choose": theme.WARN,
                 "missing": theme.BAD, "downloading": theme.INFO, "dl_failed": theme.BAD, "to_review": "#C99BF2",
                 "in_library": theme.OK}


def status_key(r) -> str:
    st = r["status"]
    if st in ("review", "selected", "missing", "failed"):
        return "dl_failed" if r["dl_error"] else "ready" if r["ready"] else \
            "missing" if st in ("missing", "failed") else "choose"
    return {"queued": "searching", "downloaded": "to_review"}.get(st, st)


def can_download(r) -> bool:
    return bool(r["ready"]) and status_key(r) in ("ready", "dl_failed")


def plain_status(r) -> str:
    key = status_key(r)
    return STATUS_LABELS[key] + (f" {r['dl_pct']}%" if key == "downloading" and r["dl_pct"] else "")


def summary_text(counts: dict) -> str:
    """12 in library · 3 to review · …"""
    order = ["in_library", "to_review", "downloading", "ready", "choose", "dl_failed", "missing", "searching", "new"]
    words = {"choose": "need you to choose a copy"}
    return " · ".join(f"<span style='color:{STATUS_COLORS[k]}'>{counts[k]} {words.get(k, STATUS_LABELS[k].lower())}</span>"
                      for k in order if counts.get(k))


TRACK_COLS = [
    Col("#", "n", width=40, align="right"),
    Col("Status", "status", width=140, color=lambda r: STATUS_COLORS[status_key(r)], fmt=plain_status,
        sort=lambda r: list(STATUS_LABELS).index(status_key(r)),
        tip=lambda r: reason(r["dl_error"]).capitalize() if status_key(r) == "dl_failed" else None),
    Col("Artist", "artists", fmt=lambda r: r["artists"].replace(";", ", "), width=170),
    Col("Title", "title", width=220),
    Col("Album", "album", width=150),
    Col("Time", "duration_ms", fmt=lambda r: fmt_dur((r["duration_ms"] or 0) / 1000), sort=lambda r: r["duration_ms"] or 0,
        width=48, align="right"),
    Col("BPM", "tempo", fmt=lambda r: f"{r['tempo']:.0f}" if r["tempo"] else "", sort=lambda r: r["tempo"] or 0,
        width=44, align="right"),
    Col("Key", "musical_key", fmt=lambda r: f"{camelot(r['musical_key'], r['mode'])} {key_name(r['musical_key'], r['mode'])}".strip(),
        width=64),
    Col("Downloaded", "downloaded_at", width=84),
    Col("Genre", "genre_folder", width=100),
    Col("Match", "best_score", align="right", width=44, color=lambda r: score_color(r["best_score"]),
        sort=lambda r: r["best_score"] if r["best_score"] is not None else -1),
    Col("Quality", "best_tier", fmt=lambda r: TIER_LABELS.get(r["best_tier"], "") if r["best_tier"] else "", width=74,
        sort=lambda r: r["best_tier"] or 99),
    Col("Copies", "n_results", align="right", width=56, sort=lambda r: r["n_results"]),
    Col("Search words", "search_query", width=200, editable=True),
    Col("Spotify genres", "genres", width=180),
    Col("Label", "label", width=120),
    Col("ISRC", "isrc", width=104),
]


def left_out_text(left_out: dict) -> str:
    """Why some tracks are not in a download, one line per reason."""
    return "\n".join(f"• {n} {reason}" for reason, n in left_out.items() if n)


class PlaylistPage(QWidget):
    open_track = Signal(int)
    changed = Signal()
    navigate = Signal(str)

    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self.svc = svc
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 12)
        lay.setSpacing(8)
        title = QLabel("Playlists")
        title.setObjectName("h1")
        self.playlist_box = QComboBox()
        self.playlist_box.setMinimumWidth(260)
        self.playlist_box.currentIndexChanged.connect(self.refresh)
        add = QPushButton("Add playlist")
        m = QMenu(add)
        m.addAction("From Spotify (CSV files)…", self.import_csv)
        m.addAction("From a DJ set…", lambda: self.navigate.emit("set"))
        add.setMenu(m)
        add.setToolTip("You can also drop CSV files anywhere on this window")
        more = QPushButton("More")
        self.more = QMenu(more)
        self.more.aboutToShow.connect(self._fill_more)
        more.setMenu(self.more)
        lay.addWidget(hbox(title, self.playlist_box, add, more, None))

        self.main = QPushButton()
        self.main.setObjectName("primary")
        self.main.clicked.connect(lambda: self._main_fn())
        self._main_fn = lambda: None
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.RichText)
        lay.addWidget(hbox(self.main, self.summary, None, spacing=12))

        self.text = QLineEdit()
        self.text.setPlaceholderText("Filter artist / title / label…")
        self.text.textChanged.connect(self.apply_filter)
        self.genre = QComboBox()
        self.genre.currentIndexChanged.connect(self.apply_filter)
        self.status = QComboBox()
        self.status.addItem("All statuses", None)
        for key, text in STATUS_LABELS.items():
            self.status.addItem(text, key)
        self.status.currentIndexChanged.connect(self.apply_filter)
        self.bpm_lo = QDoubleSpinBox()
        self.bpm_hi = QDoubleSpinBox()
        for b, v in ((self.bpm_lo, 0), (self.bpm_hi, 250)):
            b.setRange(0, 250)
            b.setDecimals(0)
            b.setValue(v)
            b.setFixedWidth(60)
            b.valueChanged.connect(self.apply_filter)
        self.count = QLabel()
        self.count.setObjectName("muted")
        lay.addWidget(hbox(self.text, self.genre, self.status, QLabel("BPM"), self.bpm_lo, QLabel("–"), self.bpm_hi, self.count))

        self.model = DictTableModel(TRACK_COLS)
        self.model.edited.connect(self.on_edit)
        self.view, self.proxy = make_table(self.model)
        self.view.sortByColumn(0, Qt.AscendingOrder)
        self.view.doubleClicked.connect(self.on_double)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self.menu)
        lay.addWidget(self.view, 1)
        self.reload_playlists()

    # ------------------------------------------------------------ data
    def reload_playlists(self):
        cur = self.playlist_box.currentData()
        self.playlist_box.blockSignals(True)
        self.playlist_box.clear()
        self.playlist_box.addItem("All tracks", None)
        for p in self.svc.db.q("SELECT p.*, (SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id=p.id) n "
                               "FROM playlists p ORDER BY id DESC"):
            self.playlist_box.addItem(f"{p['name']} ({p['n']})", p["id"])
        i = self.playlist_box.findData(cur)
        self.playlist_box.setCurrentIndex(max(i, 0))
        self.playlist_box.blockSignals(False)

    def refresh(self):
        if is_editing(self.view):  # never throw away what the user is typing; the next refresh catches up
            return
        rows = track_rows(self.svc.db, self.svc.settings.min_match_score, self.playlist_box.currentData())
        set_rows_keep(self.view, self.proxy, rows)
        folders = sorted({r["genre_folder"] or "Unsorted" for r in rows})
        cur = self.genre.currentData()
        self.genre.blockSignals(True)
        self.genre.clear()
        self.genre.addItem("All genres", None)
        for f in folders:
            self.genre.addItem(f, f)
        self.genre.setCurrentIndex(max(0, self.genre.findData(cur)))
        self.genre.blockSignals(False)
        self.apply_filter()

    def apply_filter(self):
        txt = self.text.text().lower().strip()
        g = self.genre.currentData()
        st = self.status.currentData()
        lo, hi = self.bpm_lo.value(), self.bpm_hi.value()

        def pred(r):
            if txt and txt not in f"{r['artists']} {r['title']} {r['album']} {r['label']} {r['genres']} " \
                                  f"{r['downloaded_at'] or ''}".lower():
                return False
            if g and (r["genre_folder"] or "Unsorted") != g:
                return False
            if st and status_key(r) != st:
                return False
            t = r["tempo"] or 0
            if (lo > 0 or hi < 250) and not (lo <= t <= hi):
                return False
            return True

        self.proxy.predicate = pred
        self.proxy.invalidate()
        shown, total = self.proxy.rowCount(), self.model.rowCount()
        self.count.setText(f"{shown} of {total} shown" if shown < total else "")
        self._update_main()

    def show_playlist(self, playlist_id: int):
        self.reload_playlists()
        self.playlist_box.setCurrentIndex(max(0, self.playlist_box.findData(playlist_id)))
        self.refresh()

    def _update_main(self):
        """One button for whatever comes next, for the tracks on screen."""
        rows = visible_rows(self.proxy)
        n = Counter(status_key(r) for r in rows)
        ready = sum(map(can_download, rows))
        lost = sum(status_key(r) in ("missing", "dl_failed") and not can_download(r) for r in rows)
        self.summary.setText(f"{len(rows)} song{'s' if len(rows) != 1 else ''}: {summary_text(n)}" if rows else
                             "Add a playlist to begin." if not self.model.rows else "No song matches the filter.")
        whole = self.playlist_box.currentData() is not None and len(rows) == len(self.model.rows)

        def set_(text, fn, tip, enabled=True):
            self.main.setText(text)
            self.main.setToolTip(tip)
            self.main.setEnabled(enabled)
            self._main_fn = fn
        if not self.model.rows:
            set_("Add a playlist…", self.import_csv, "Choose one or more Spotify CSV files")
        elif n["new"]:
            set_("Get this playlist" if whole and n["new"] == len(rows) else f"Search for {n['new']} new songs"
                 if n["new"] > 1 else "Search for 1 new song", self.search_new,
                 "Look for every song on Soulseek. Nothing is downloaded until you say so")
        elif n["searching"]:
            set_(f"Searching, {n['searching']} to go…", lambda: None, "You can go on when the search is finished", False)
        elif ready:
            set_(f"Download {ready}…", self.download_ready, "Fetch the best copy of every song that was found")
        elif n["to_review"]:
            set_(f"Review {n['to_review']}", lambda: self.navigate.emit("review:files"),
                 "Listen to the files that arrived and approve them")
        elif n["choose"]:
            set_(f"Choose copies for {n['choose']}", lambda: self.navigate.emit("review:choose"),
                 "No copy matched clearly enough to pick it for you")
        elif n["downloading"]:
            set_("See downloads", lambda: self.navigate.emit("downloads"), "")
        elif lost:
            set_(f"Search again for {lost}", self.retry, "Try other search words")
        elif rows:
            set_("Send to Rekordbox", self.send_to_rekordbox, "Everything is in your library")
        else:
            set_("Get this playlist", lambda: None, "", False)

    def _fill_more(self):
        m = self.more
        m.clear()
        pid = self.playlist_box.currentData()
        rows = visible_rows(self.proxy)
        n = Counter(status_key(r) for r in rows)

        ready = sum(map(can_download, rows))

        def act(text, fn, enabled=True):
            m.addAction(text, fn).setEnabled(bool(enabled))
        act(f"Download what was found ({ready})…", self.download_ready, ready)
        act("Search again for songs not found", self.retry, n["missing"] or n["dl_failed"])
        act("Stop searching", self.cancel, n["searching"])
        act("Copy the search words", self.copy_queries, rows)
        m.addSeparator()
        act("Send to Rekordbox", self.send_to_rekordbox)
        act("Copy playlist to a folder or USB stick…", self.copy_to_folder, pid)
        act("Save a report of what was found…", self.save_report, pid)
        m.addSeparator()
        act("Rename playlist…", self.rename_playlist, pid)
        act("Delete playlist…", self.delete_playlist, pid)

    # ------------------------------------------------------------ actions
    def import_csv(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Add playlists", "", "Spotify playlists (*.csv)")
        self.import_files(paths)

    def import_files(self, paths: list[str]):
        said, last, trouble = [], None, []
        for path in paths:
            name = Path(path).stem
            reuse = True
            if self.svc.playlist_named(name) is not None:
                box = QMessageBox(QMessageBox.Question, "Playlist exists", f"You already have a playlist called “{name}”.",
                                  QMessageBox.NoButton, self)
                box.setInformativeText("Update it adds the new songs and leaves the rest as it is.")
                box.addButton("Update it", QMessageBox.AcceptRole)
                both = box.addButton("Keep both", QMessageBox.ActionRole)
                skip = box.addButton("Skip", QMessageBox.RejectRole)
                box.exec()
                if box.clickedButton() is skip:
                    continue
                reuse = box.clickedButton() is not both
            try:
                res = self.svc.import_csv(path, reuse_playlist=reuse)
            except Exception as e:
                trouble.append(f"{name}: {e}")
                continue
            last = res.playlist_id
            said.append(f"{name}: {res.added} new songs" + (f", {res.updated} you had already" if res.updated else ""))
            trouble += [f"{name}, {e}" for e in res.errors]
        if last is not None:
            self.show_playlist(last)
            self.changed.emit()
        if trouble or len(said) > 1 or (said and ", " in said[0]):  # one new playlist speaks for itself
            more = f"\n…and {len(trouble) - 10} more" if len(trouble) > 10 else ""
            QMessageBox.information(self, "Playlists added" if said else "Not added", "\n".join(said)
                                    + ("\n\nLeft out:\n" + "\n".join(trouble[:10]) + more if trouble else ""))

    def rename_playlist(self):
        pid = self.playlist_box.currentData()
        old = self.svc.db.scalar("SELECT name FROM playlists WHERE id=?", (pid,))
        name, ok = QInputDialog.getText(self, "Rename playlist", "Name:", text=old or "")
        if ok and name.strip():
            self.svc.rename_playlist(pid, name.strip())
            self.reload_playlists()
            self.changed.emit()

    def delete_playlist(self):
        pid = self.playlist_box.currentData()
        name = self.svc.db.scalar("SELECT name FROM playlists WHERE id=?", (pid,))
        if QMessageBox.question(self, "Delete playlist", f"Delete the playlist “{name}”?\n\nIts songs that are in no "
                                "other playlist go too, and their searches and downloads stop. Music files are not "
                                "touched: songs in your library stay there.") != QMessageBox.Yes:
            return
        self.svc.delete_playlist(pid)
        self.reload_playlists()
        self.refresh()
        self.changed.emit()

    def save_report(self):
        from ..core.review import write_report
        open_path(str(write_report(self.svc, self.playlist_box.currentData())))

    def _queue(self, ids, **kw):
        n = self.svc.queue_search(ids, **kw)
        st = self.svc.bridge.status()
        if n and not st.logged_in:
            QMessageBox.information(self, "Searches queued",
                                    f"{n} searches are waiting. They start by themselves once Nicotine+ is connected."
                                    f"\n\nRight now: {st.message}")
        self.refresh()
        self.changed.emit()

    @needs_fresh_av
    def search_selected(self):
        if not selected_rows(self.view, self.proxy):
            QMessageBox.information(self, "Nothing selected", "Click one or more tracks in the list first.")
            return
        self._queue([r["id"] for r in selected_rows(self.view, self.proxy)])

    @needs_fresh_av
    def search_new(self):
        shown = visible_rows(self.proxy)
        ids = [r["id"] for r in shown if r["status"] == "new"]
        if not ids:
            hidden = sum(r["status"] == "new" for r in self.model.rows)
            QMessageBox.information(self, "Nothing to search", f"None of the {len(shown)} tracks shown is new, but the "
                                    f"filter is hiding {hidden} that are. Clear the filter to search them." if hidden else
                                    "All tracks have been searched already. "
                                    "Right-click a track to search for it again.")
            return
        self._queue(ids)

    @needs_fresh_av
    def retry(self):
        ids = [r["id"] for r in visible_rows(self.proxy) if status_key(r) in ("missing", "dl_failed")]
        n = self.svc.queue_search(ids, fallback=True)
        rest = [i for i in ids if not self.svc.db.scalar(
            "SELECT COUNT(*) FROM searches WHERE track_id=? AND status IN ('sent','running')", (i,))]
        if rest:  # all generated queries used: repeat the primary query (results change over time)
            n += self.svc.queue_search(rest)
        self.refresh()
        self.changed.emit()

    def cancel(self):
        n = self.svc.cancel_pending()
        self.refresh()
        self.changed.emit()
        QMessageBox.information(self, "Cancelled", f"{n} pending searches cancelled.")

    # ------------------------------------------------------------ review / bulk / export
    def _playlist_id(self):
        pid = self.playlist_box.currentData()
        if pid is None:
            QMessageBox.information(self, "Choose a playlist", "Pick a playlist in the ‘Playlist’ menu first.")
        return pid

    def download_ready(self):
        self.bulk_download([r["id"] for r in visible_rows(self.proxy) if can_download(r)])

    @needs_fresh_av
    def bulk_download(self, tids: list[int]):
        plan, left_out = self.svc.download_plan(tids)
        if not plan:
            QMessageBox.information(self, "Nothing to download", "None of these tracks can be downloaded now:\n\n"
                                    + left_out_text(left_out))
            return
        st = self.svc.bridge.status()
        if not st.logged_in:
            QMessageBox.warning(self, "Nicotine+ not connected", st.message)
            return
        from .review import BulkAuthorizeDialog
        dlg = BulkAuthorizeDialog(self.svc, plan, self, left_out_text(left_out))
        if dlg.exec() != QDialog.Accepted:
            return
        self.svc.bulk_authorize_download([t for t, _ in plan], *dlg.answer())
        self.refresh()
        self.changed.emit()
        self.navigate.emit("downloads")

    def send_to_rekordbox(self):
        from .library_view import send_to_rekordbox
        send_to_rekordbox(self, self.svc)

    def copy_to_folder(self):
        pid = self._playlist_id()
        if pid is None:
            return
        from ..core.rekordbox import copy_playlist
        dest = QFileDialog.getExistingDirectory(self, "Copy this playlist to (for example a USB stick)")
        if not dest:
            return
        dlg = QProgressDialog("Copying…", "Stop", 0, 0, self)
        dlg.setWindowTitle("Copy playlist")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setAutoReset(False)
        stopped = []
        dlg.canceled.connect(lambda: stopped.append(1))
        dlg.show()

        def prog(i, n, name):
            if not stopped:
                dlg.setMaximum(n)
                dlg.setValue(i)
                dlg.setLabelText(name)

        def done(res):
            dlg.close()
            text = f"{res['copied']} songs copied"
            if res["already"]:
                text += f", {res['already']} were there already"
            text += f".\n\n{res['folder']}"
            if res["total"] > res["approved"]:
                text += f"\n\n{res['total'] - res['approved']} songs of this playlist are not in your library yet."
            if res["missing"]:
                text += f"\n\n{res['missing']} library files are missing."
            QMessageBox.information(self, "Stopped" if stopped else "Playlist copied", text)

        def fail(msg):
            dlg.close()
            QMessageBox.critical(self, "Copy failed", msg)

        self._copy = run_bg(copy_playlist, self.svc.db, pid, dest, on_done=done, on_fail=fail, on_progress=prog,
                            cancelled=lambda: bool(stopped))

    def copy_queries(self):
        rows = selected_rows(self.view, self.proxy) or visible_rows(self.proxy)
        QGuiApplication.clipboard().setText("\n".join(r["search_query"] or "" for r in rows))

    def on_edit(self, row, key, value):
        if key == "search_query":
            self.svc.db.exec("UPDATE tracks SET search_query=? WHERE id=?", (value.strip() or None, row["id"]))
            row["search_query"] = value.strip()

    def on_double(self, idx):
        col = self.model.cols[idx.column()]
        if col.editable:
            return
        self.open_track.emit(self.model.rows[self.proxy.mapToSource(idx).row()]["id"])

    def menu(self, pos):
        rows = selected_rows(self.view, self.proxy)
        if not rows:
            return
        from .library_view import folder_names
        m = QMenu(self)
        n = len(rows)
        many = f" {n} tracks" if n > 1 else ""
        m.addAction(f"Download{many}…", lambda: self.bulk_download([r["id"] for r in rows]))
        path = self.svc.file_for_track(rows[0]["id"])
        a = m.addAction("Open folder", lambda: reveal_in_finder(path))
        if not path:
            a.setEnabled(False)
            a.setText("Open folder (no file yet)")
        m.addAction("Show all copies", lambda: self.open_track.emit(rows[0]["id"]))
        m.addAction(f"Search for{many or ' it'} again", self.search_selected)
        m.addAction("Search with other words…", lambda: self.custom_search(rows[0]))
        m.addAction("Copy the search words", lambda: QGuiApplication.clipboard().setText(rows[0]["search_query"] or ""))
        m.addSeparator()
        fm = m.addMenu("Set genre")
        for f in folder_names(self.svc):
            fm.addAction(f, lambda f=f: self.set_folder(rows, f))
        m.addSeparator()
        label = "Remove from this playlist" if self.playlist_box.currentData() is not None else "Delete from CrateDigger"
        m.addAction(f"{label}{' (' + str(n) + ')' if n > 1 else ''}…", self.remove_selected)
        m.exec(self.view.viewport().mapToGlobal(pos))

    def remove_selected(self):
        rows = selected_rows(self.view, self.proxy)
        if not rows:
            return
        pid = self.playlist_box.currentData()
        n = len(rows)
        what = f"{n} track{'s' if n != 1 else ''}"
        if pid is not None:
            text = (f"Remove {what} from the playlist ‘{self.playlist_box.currentText().rsplit(' (', 1)[0]}’?\n\n"
                    "Tracks that are in no other playlist are deleted from CrateDigger with their search results, and "
                    "their searches and downloads stop. Files already downloaded or in your library are not touched.")
        else:
            text = (f"Delete {what} from CrateDigger?\n\nThey are taken off every playlist, their search results are "
                    "deleted and their downloads stop. Files already downloaded or in your library are not touched.")
        if QMessageBox.question(self, "Remove tracks", text) != QMessageBox.Yes:
            return
        self.svc.remove_tracks([r["id"] for r in rows], pid)
        self.view.clearSelection()
        self.reload_playlists()
        self.refresh()
        self.changed.emit()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace) and self.view.hasFocus():
            self.remove_selected()
            return
        super().keyPressEvent(e)

    @needs_fresh_av
    def custom_search(self, row):
        q, ok = QInputDialog.getText(self, "Search with other words", "Search Soulseek for:", text=row["search_query"] or "")
        if ok and q.strip():
            self._queue([row["id"]], query=q.strip())

    def set_folder(self, rows, folder):
        from .library_view import confirm_move
        tids = [r["id"] for r in rows if r["genre_folder"] != folder]
        if not confirm_move(self, self.svc, self.svc.library_ids(tids)):
            return
        try:
            self.svc.set_genre_folder(tids, folder)
        except Exception as e:
            QMessageBox.critical(self, "Move failed", str(e))
        self.refresh()
        self.changed.emit()
