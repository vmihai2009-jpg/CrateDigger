from __future__ import annotations

from collections import Counter
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QInputDialog, QLabel, QLineEdit, QMenu,
                               QMessageBox, QProgressDialog, QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from ..core.quality import TIER_LABELS
from ..core.text import camelot, key_name
from . import theme
from .downloads import reason
from .common import (PLAY_COL, Col, DictTableModel, ElidedLabel, button, column_menu, fmt_dur, hbox, is_editing, make_table,
                     needs_fresh_av, open_path, reveal_in_finder, run_bg, score_color, selected_rows, set_look,
                     set_rows_keep, visible_rows)
from .player import add_play_buttons, open_elsewhere, song

TRACK_SQL = """
SELECT t.*, c.best_score, c.best_tier, COALESCE(c.n_results, 0) AS n_results, c.dl_pct, COALESCE(c.ready, 0) AS ready,
  (SELECT COUNT(*) FROM searches s WHERE s.track_id=t.id) AS n_searches,
  CASE WHEN c.abandoned THEN (SELECT dl_status FROM candidates x WHERE x.track_id=t.id AND x.state='abandoned'
     AND COALESCE(x.dl_hidden, 0)=0 ORDER BY x.dl_failed_at DESC, x.id DESC LIMIT 1) END AS dl_error,
  COALESCE((SELECT MAX(downloaded_at) FROM library l WHERE l.track_id=t.id),
     date(c.finished, 'unixepoch', 'localtime')) AS downloaded_at,
  (SELECT group_concat(p.name, ', ') FROM playlist_tracks pt JOIN playlists p ON p.id=pt.playlist_id
     WHERE pt.track_id=t.id) AS playlists
FROM tracks t LEFT JOIN (  -- one pass over the copies: with thousands of songs, asking per song takes seconds
  SELECT track_id, COUNT(*) AS n_results,
    MAX(CASE WHEN state!='rejected' THEN score END) AS best_score,
    MIN(CASE WHEN state!='rejected' AND score>=? THEN quality_tier END) AS best_tier,
    MAX(CASE WHEN state='downloading' THEN dl_percent END) AS dl_pct,
    MAX(CASE WHEN state='downloaded' THEN dl_finished_at END) AS finished,
    MAX(state='abandoned') AS abandoned,
    MAX(source='soulseek' AND (state='selected' OR (state='new' AND score>=85)) AND flags NOT LIKE '%"SECURITY%'
        AND (state='selected' OR (flags NOT LIKE '%"private%' AND flags NOT LIKE '%implies only%')))
      AS ready               -- same rule as Service.best_download_candidate
  FROM candidates {which} GROUP BY track_id) c ON c.track_id=t.id
"""


def track_rows(db, min_score, playlist_id=None):
    sql = TRACK_SQL.replace("{which}", "WHERE track_id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id=?)"
                            if playlist_id else "")
    params = [min_score]
    if playlist_id:
        params.append(playlist_id)
        sql += " JOIN playlist_tracks px ON px.track_id=t.id AND px.playlist_id=? ORDER BY px.position"
        params.append(playlist_id)
    else:
        sql += " ORDER BY t.id"
    return [dict(r, n=i) for i, r in enumerate(db.q(sql, params), 1)]


# A track's situation in plain words, in the order things happen
STATUS_LABELS = {"new": "Not searched", "searching": "Searching", "ready": "Ready to download", "choose": "Choose a copy",
                 "missing": "Not found", "downloading": "Downloading", "dl_failed": "Download failed",
                 "to_review": "To review", "in_library": "In library"}
STATUS_COLORS = {"new": theme.MUTED, "searching": theme.INFO, "ready": theme.READY, "choose": theme.WARN,
                 "missing": theme.BAD, "downloading": theme.INFO, "dl_failed": theme.BAD, "to_review": theme.READY,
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


def status_text(r) -> str:
    """plain_status, with the reason why a download failed."""
    return plain_status(r) + (f": {reason(r['dl_error'])}" if status_key(r) == "dl_failed" else "")


def needs_you(r) -> bool:
    """Nothing more happens with this song until the user does something about it."""
    return status_key(r) in ("choose", "missing") or (status_key(r) == "dl_failed" and not can_download(r))


TRACK_COLS = [
    PLAY_COL,
    Col("#", "n", width=36, align="right"),
    Col("Title", "title", width=260, fill=True),
    Col("Artist", "artists", fmt=lambda r: r["artists"].replace(";", ", "), width=130),
    Col("Status", "status", width=150, dot=lambda r: STATUS_COLORS[status_key(r)], fmt=status_text,
        sort=lambda r: list(STATUS_LABELS).index(status_key(r)),
        tip=lambda r: reason(r["dl_error"]).capitalize() if status_key(r) == "dl_failed" else None),
    Col("BPM", "tempo", fmt=lambda r: f"{r['tempo']:.0f}" if r["tempo"] else "", sort=lambda r: r["tempo"] or 0,
        width=50, align="right"),
    Col("Key", "musical_key", fmt=lambda r: f"{camelot(r['musical_key'], r['mode'])} {key_name(r['musical_key'], r['mode'])}".strip(),
        width=84),
    Col("Length", "duration_ms", fmt=lambda r: fmt_dur((r["duration_ms"] or 0) / 1000), sort=lambda r: r["duration_ms"] or 0,
        width=60, align="right"),
    Col("Downloaded", "downloaded_at", width=104),
    Col("Album", "album", width=150, hidden=True),
    Col("Genre", "genre_folder", width=110, hidden=True),
    Col("Match", "best_score", align="right", width=60, color=lambda r: score_color(r["best_score"]),
        sort=lambda r: r["best_score"] if r["best_score"] is not None else -1, hidden=True),
    Col("Quality", "best_tier", fmt=lambda r: TIER_LABELS.get(r["best_tier"], "") if r["best_tier"] else "", width=90,
        sort=lambda r: r["best_tier"] or 99, hidden=True),
    Col("Copies found", "n_results", align="right", width=90, sort=lambda r: r["n_results"], hidden=True),
    Col("Search words", "search_query", width=200, editable=True, hidden=True),
    Col("Spotify genres", "genres", width=180, hidden=True),
    Col("Label", "label", width=120, hidden=True),
    Col("ISRC", "isrc", width=110, hidden=True),
]

WELCOME = ("<p style='font-size:20px; font-weight:600'>Add your first playlist</p>"
           f"<p style='color:{theme.MUTED}'>CrateDigger reads a Spotify playlist from a CSV file, a small table with the songs "
           "in it.<br>To get one, open <a style='color:{0}' href='https://exportify.net'>exportify.net</a>, log in with "
           "Spotify and press Export next to a playlist.<br>Then drop the file anywhere on this window, or choose it here."
           "</p>").replace("{0}", theme.INFO)


class Step(QPushButton):
    """One step from playlist to rekordbox: its name, how far it is, and a click to do it."""

    def __init__(self, name: str, fn):
        super().__init__()
        self.setObjectName("step")
        self.setFixedHeight(58)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.name = name
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 8, 10, 8)
        lay.setSpacing(1)
        self.head, self.state = QLabel(name), ElidedLabel()
        self.head.setObjectName("small")
        self.state.setStyleSheet("font-weight: 600;")
        for w in (self.head, self.state):
            w.setAttribute(Qt.WA_TransparentForMouseEvents)
            lay.addWidget(w)
        self.clicked.connect(lambda: fn())

    def show_state(self, text: str, look: str = "", enabled: bool = True, tip: str = "", color: str = theme.TEXT) -> None:
        self.state.setText(text)
        self.state.setStyleSheet(f"font-weight: 600; color: {color if enabled or color != theme.TEXT else theme.MUTED};")
        self.setEnabled(enabled)
        self.setToolTip(tip)
        self.setAccessibleName(f"{self.name}: {text}")
        set_look(self, "look", look)


def left_out_text(left_out: dict) -> str:
    """Why some tracks are not in a download, one line per reason."""
    return "\n".join(f"• {n} {reason}" for reason, n in left_out.items() if n)


class PlaylistPage(QWidget):
    open_track = Signal(int)
    changed = Signal()
    navigate = Signal(str)
    playlists_changed = Signal()

    def __init__(self, svc, player, parent=None):
        super().__init__(parent)
        self.svc, self.player = svc, player
        self.playlist_id: int | None = None     # None: all songs
        self._need = False                      # only the songs that need the user
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 22, 26, 8)
        lay.setSpacing(14)
        self.title = ElidedLabel()
        self.title.setObjectName("h1")
        self.summary = QLabel()
        self.summary.setObjectName("muted")
        self.main = QPushButton()
        self.main.setObjectName("primary")
        self.main.clicked.connect(lambda: self._main_fn())
        self._main_fn = lambda: None
        self.b_retry = button("", self.retry, "Look for the songs that were not found again, with other search words")
        more = QPushButton("More")
        self.more = QMenu(more)
        self.more.aboutToShow.connect(self._fill_more)
        more.setMenu(self.more)
        self.b_menu = more
        names = QWidget()
        names.setObjectName("row")
        nl = QVBoxLayout(names)
        nl.setContentsMargins(0, 0, 0, 0)
        nl.setSpacing(2)
        nl.addWidget(self.title)
        nl.addWidget(self.summary)
        head = hbox(names, more, self.b_retry, self.main)
        head.layout().setStretch(0, 1)
        lay.addWidget(head)

        self.steps = {"find": Step("1. Find", self._step_find), "download": Step("2. Download", self._step_download),
                      "review": Step("3. Review", lambda: self._review("files")),
                      "send": Step("4. Send to rekordbox", self.send_to_rekordbox),
                      "you": Step("Needs you", lambda: self.show_needs_you(not self._need))}
        self.strip = hbox(*self.steps.values(), spacing=10)
        lay.addWidget(self.strip)

        self.text = QLineEdit()
        self.text.setPlaceholderText("Search in this list")
        self.text.setClearButtonEnabled(True)
        self.text.setFixedWidth(280)
        self.text.textChanged.connect(self.apply_filter)
        self.b_filter = QPushButton("Filter")
        self.b_filter.setObjectName("ghost")
        self.b_filter.setCheckable(True)
        self.b_columns = button("Columns", lambda: column_menu(self.view, self.model, self.b_columns.mapToGlobal(
            self.b_columns.rect().bottomLeft())), "Choose which columns to see", "ghost")
        self.b_clear = button("Show all songs", self.clear_filter, kind="ghost")
        self.genre = QComboBox()
        self.genre.currentIndexChanged.connect(self.apply_filter)
        self.status = QComboBox()
        self.status.addItem("Any status", None)
        for key, text in STATUS_LABELS.items():
            self.status.addItem(text, key)
        self.status.currentIndexChanged.connect(self.apply_filter)
        self.bpm_lo = QDoubleSpinBox()
        self.bpm_hi = QDoubleSpinBox()
        for b, v in ((self.bpm_lo, 0), (self.bpm_hi, 250)):
            b.setRange(0, 250)
            b.setDecimals(0)
            b.setValue(v)
            b.setFixedWidth(70)
            b.valueChanged.connect(self.apply_filter)
        self.count = QLabel()
        self.count.setObjectName("muted")
        self.tools = hbox(self.text, self.b_filter, self.b_columns, None, self.count, self.b_clear)
        lay.addWidget(self.tools)
        self.panel = hbox(self.status, self.genre, QLabel("BPM from"), self.bpm_lo, QLabel("to"), self.bpm_hi, None)
        self.panel.hide()
        self.b_filter.toggled.connect(self.panel.setVisible)
        lay.addWidget(self.panel)

        self.model = DictTableModel(TRACK_COLS)
        self.model.edited.connect(self.on_edit)
        self.view, self.proxy = make_table(self.model)
        self.view.doubleClicked.connect(self.on_double)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self.menu)
        add_play_buttons(self.view, self.proxy, player, lambda r: song(r["id"], r["artists"], r["title"]))
        lay.addWidget(self.view, 1)

        self.empty = QWidget()
        el = QVBoxLayout(self.empty)
        self.empty_text = QLabel()
        self.empty_text.setAlignment(Qt.AlignCenter)
        self.empty_text.setOpenExternalLinks(True)
        self.empty_buttons = hbox(None, button("Choose CSV files…", self.import_csv, kind="primary"),
                                  button("From a DJ set…", lambda: self.navigate.emit("set")), None)
        el.addStretch(2)
        el.addWidget(self.empty_text)
        el.addWidget(self.empty_buttons)
        el.addStretch(3)
        lay.addWidget(self.empty, 1)

    # ------------------------------------------------------------ data
    def reload_playlists(self):
        """After playlists were added, renamed or deleted."""
        if self.playlist_id is not None and self.playlist_name() is None:
            self.playlist_id = None
        self.playlists_changed.emit()

    def playlist_name(self) -> str | None:
        return self.svc.db.scalar("SELECT name FROM playlists WHERE id=?", (self.playlist_id,))

    def refresh(self):
        if is_editing(self.view):  # never throw away what the user is typing; the next refresh catches up
            return
        rows = track_rows(self.svc.db, self.svc.settings.min_match_score, self.playlist_id)
        self.title.setText(self.playlist_name() or "All songs")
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
            if self._need and not needs_you(r):
                return False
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
        filtered = shown < total or self._need
        self.count.setText(f"{shown} of {total} songs shown" if filtered else "")
        self.b_clear.setVisible(filtered)
        n_set = sum((g is not None, st is not None, lo > 0 or hi < 250))
        self.b_filter.setText(f"Filter ({n_set})" if n_set else "Filter")
        for w in (self.strip, self.tools):
            w.setVisible(total > 0)
        self.b_menu.setVisible(total > 0 or self.playlist_id is not None)
        self.panel.setVisible(total > 0 and self.b_filter.isChecked())
        self.view.setVisible(shown > 0)
        self.empty.setVisible(not shown)
        any_playlist = bool(self.svc.db.scalar("SELECT COUNT(*) FROM playlists"))
        self.empty_text.setText("No song fits what you are looking for." if total else
                                "This playlist is empty." if any_playlist else WELCOME)
        self.empty_buttons.setVisible(not total and not any_playlist)
        self._update_main()

    def clear_filter(self):
        self._need = False
        self.text.clear()
        self.genre.setCurrentIndex(0)
        self.status.setCurrentIndex(0)
        self.bpm_lo.setValue(0)
        self.bpm_hi.setValue(250)
        self.apply_filter()

    def show_needs_you(self, on: bool = True):
        self.clear_filter()
        self._need = on
        self.apply_filter()

    def show_playlist(self, playlist_id: int | None):
        if playlist_id != self.playlist_id:
            self.playlist_id = playlist_id
            self.clear_filter()
            self.view.clearSelection()
            self.view.scrollToTop()
        self.reload_playlists()
        self.refresh()

    # ------------------------------------------------------------ what comes next
    def _update_steps(self):
        rows = self.model.rows
        n, total = Counter(status_key(r) for r in rows), len(rows)
        ready = sum(map(can_download, rows))
        need = sum(map(needs_you, rows))
        lib = n["in_library"]
        secs = sum(r["duration_ms"] or 0 for r in rows) // 1000
        self.summary.setText(f"{total} song{'s' if total != 1 else ''}"
                             + (f", {secs // 3600} h {secs % 3600 // 60} min" if secs >= 3600 else
                                f", {secs // 60} min" if secs else "") if total else "")
        done = theme.OK
        next_ = ("" if self._need else "find" if n["new"] or n["searching"] else "download" if ready else "review" if n["to_review"] else
                 "" if n["choose"] else "download" if n["downloading"] else "send" if lib else "find")
        sent = self.svc.db.scalar(
            "SELECT COUNT(DISTINCT l.track_id) FROM rekordbox_sent s JOIN library l ON l.id=s.library_id "
            + ("JOIN playlist_tracks pt ON pt.track_id=l.track_id AND pt.playlist_id=s.playlist_id WHERE s.playlist_id=?"
               if self.playlist_id else ""), (self.playlist_id,) if self.playlist_id else ()) or 0

        def put(key, *a, **k):
            self.steps[key].show_state(a[0], "next" if key == next_ else "", *a[1:], **k)
        if n["new"]:
            put("find", f"{n['new']} not searched yet", tip="Look for them on Soulseek")
        elif n["searching"]:
            put("find", f"Searching, {n['searching']} to go", False)
        else:
            put("find", f"{total - n['missing']} of {total} found", n["missing"] > 0,
                tip="Search again for the songs that were not found", color=done if not n["missing"] else theme.TEXT)
        if ready:
            put("download", f"{ready} ready", tip="Fetch the best copy of every song that was found")
        elif n["downloading"]:
            put("download", f"{n['downloading']} on the way", tip="See the downloads")
        else:
            have = lib + n["to_review"]
            put("download", f"{have} of {total} downloaded" if have else "Nothing yet", have > 0, tip="See the downloads",
                color=done if have == total else theme.TEXT)
        if n["to_review"]:
            put("review", f"{n['to_review']} to listen to", tip="Listen to the files that arrived and approve them")
        else:
            put("review", f"{lib} approved" if lib else "Nothing yet", False, color=done if lib == total else theme.TEXT)
        put("send", (f"All {lib} sent" if sent >= lib else f"{lib - sent} to send") if lib else "Nothing yet", lib > 0,
            tip="Add this playlist to rekordbox", color=done if lib and sent >= lib else theme.TEXT)
        you = self.steps["you"]
        you.setVisible(need > 0 or self._need)
        you.show_state(f"{need} song{'s' if need != 1 else ''} stuck" if need else "Nothing left", "you", color=theme.WARN,
                       tip="Show all songs again" if self._need else f"{n['choose']} to choose a copy for, {need - n['choose']} not found or failed. Show only these")

    def _step_find(self):
        if any(r["status"] == "new" for r in self.model.rows):
            self.clear_filter()
            self.search_new()
        else:
            self.clear_filter()
            self.status.setCurrentIndex(self.status.findData("missing"))
            self.b_filter.setChecked(True)

    def _step_download(self):
        self.clear_filter()
        if any(map(can_download, self.model.rows)):
            self.download_ready()
        else:
            self.navigate.emit("downloads")

    def _review(self, part: str) -> None:
        """Review, limited to the playlist on screen."""
        self.navigate.emit(f"review:{part}:{self.playlist_id or ''}")

    def _update_main(self):
        """One button for whatever comes next, for the songs on screen."""
        self._update_steps()
        rows = visible_rows(self.proxy)
        n = Counter(status_key(r) for r in rows)
        ready = sum(map(can_download, rows))
        lost = sum(status_key(r) in ("missing", "dl_failed") and not can_download(r) for r in rows)
        whole = self.playlist_id is not None and len(rows) == len(self.model.rows)

        def set_(text, fn, tip="", enabled=True):
            self.main.setText(text)
            self.main.setToolTip(tip)
            self.main.setEnabled(enabled)
            self._main_fn = fn
        self.b_retry.setVisible(self._need and bool(lost and n["choose"]))
        self.b_retry.setText(f"Search again for {lost}")
        self.main.setVisible(bool(rows))
        if n["new"]:
            set_("Find these songs" if whole and n["new"] == len(rows) else f"Find {n['new']} new songs"
                 if n["new"] > 1 else "Find 1 new song", self.search_new,
                 "Look for every song on Soulseek. Nothing is downloaded until you say so")
        elif n["searching"]:
            set_(f"Searching, {n['searching']} to go…", lambda: None, "You can go on when the search is finished", False)
        elif ready:
            set_(f"Download {ready}…", self.download_ready, "Fetch the best copy of every song that was found")
        elif n["to_review"]:
            set_(f"Review {n['to_review']}", lambda: self._review("files"),
                 "Listen to the files that arrived and approve them")
        elif n["choose"]:
            set_(f"Choose copies for {n['choose']}", lambda: self._review("choose"),
                 "No copy matched clearly enough to pick it for you")
        elif n["downloading"]:
            set_("See downloads", lambda: self.navigate.emit("downloads"))
        elif lost and (self._need or not n["in_library"]):
            set_(f"Search again for {lost}", self.retry, "Try other search words")
        elif rows:
            set_("Send to rekordbox…", self.send_to_rekordbox, "Add this playlist to rekordbox")

    def _fill_more(self):
        m = self.more
        m.clear()
        pid = self.playlist_id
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
        act("Send to rekordbox…", self.send_to_rekordbox)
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
            self.navigate.emit("playlist")
            self.changed.emit()
        if trouble or len(said) > 1 or (said and ", " in said[0]):  # one new playlist speaks for itself
            more = f"\n…and {len(trouble) - 10} more" if len(trouble) > 10 else ""
            QMessageBox.information(self, "Playlists added" if said else "Not added", "\n".join(said)
                                    + ("\n\nLeft out:\n" + "\n".join(trouble[:10]) + more if trouble else ""))

    def rename_playlist(self):
        pid = self.playlist_id
        old = self.svc.db.scalar("SELECT name FROM playlists WHERE id=?", (pid,))
        name, ok = QInputDialog.getText(self, "Rename playlist", "Name:", text=old or "")
        if ok and name.strip():
            self.svc.rename_playlist(pid, name.strip())
            self.reload_playlists()
            self.changed.emit()

    def delete_playlist(self):
        pid = self.playlist_id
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
        open_path(str(write_report(self.svc, self.playlist_id)))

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
        pid = self.playlist_id
        if pid is None:
            QMessageBox.information(self, "Choose a playlist", "Pick a playlist on the left first.")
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
        from .send import open_send
        if open_send(self, self.svc, self.playlist_id):
            self.refresh()
            self.changed.emit()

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
        if col.editable or idx.column() == 0:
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
        one = song(rows[0]["id"], rows[0]["artists"], rows[0]["title"])
        m.addAction("Play", lambda: self.player.play(one))
        m.addAction("Look it up online", lambda: open_elsewhere(self.svc, one))
        m.addSeparator()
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
        label = "Remove from this playlist" if self.playlist_id is not None else "Delete from CrateDigger"
        m.addAction(f"{label}{' (' + str(n) + ')' if n > 1 else ''}…", self.remove_selected)
        m.exec(self.view.viewport().mapToGlobal(pos))

    def remove_selected(self):
        rows = selected_rows(self.view, self.proxy)
        if not rows:
            return
        pid = self.playlist_id
        n = len(rows)
        what = f"{n} track{'s' if n != 1 else ''}"
        if pid is not None:
            text = (f"Remove {what} from the playlist ‘{self.playlist_name()}’?\n\n"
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
