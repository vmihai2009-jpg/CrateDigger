"""“Analyse a set” page: paste a link to a DJ set (or pick an audio file) and get the tracks played in it."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QLabel, QLineEdit, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QVBoxLayout, QWidget)

from ..core import set_analysis as sa
from . import theme
from .common import PLAY_COL, Col, DictTableModel, hbox, make_table, run_bg, selected_rows
from .player import add_play_buttons, song


def fmt_time(s: float | None) -> str:
    if s is None:
        return "–"
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


SOURCE_LABELS = {"both": "Tracklist + listening", "listening": "Listening", "tracklist": "Tracklist"}

SET_COLS = [
    PLAY_COL,
    Col("Time", "start_s", width=84, align="right",
        fmt=lambda r: fmt_time(r["start_s"]),
        sort=lambda r: r["start_s"] if r["start_s"] is not None else 1e9),
    Col("Title", "title", width=260, fill=True),
    Col("Artist", "artist", width=200),
    Col("Label", "label", width=140),
    Col("Genre", "genre", width=100),
    Col("Found by", "source", width=140, fmt=lambda r: SOURCE_LABELS.get(r["source"], r["source"]),
        color=lambda r: theme.OK if r["source"] == "both" else None,
        tip=lambda r: "Heard in the audio and also listed in the tracklist" if r["source"] == "both" else None),
    Col("Heard", "hits", width=70, align="right", fmt=lambda r: r["hits"] or "",
        tip=lambda r: "How many listening samples matched this track (more = more certain)"),
]


class SetPage(QWidget):
    changed = Signal()
    playlist_created = Signal(int)
    back = Signal()
    partial = Signal(object)  # tracks found so far, sent from the analysis thread

    def __init__(self, svc, player, parent=None):
        super().__init__(parent)
        self.svc = svc
        self._stop: threading.Event | None = None
        self._result: sa.SetResult | None = None
        self._removed: set[tuple] = set()  # rows the user removed, kept out of later live updates
        self.partial.connect(self._show_partial)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 22, 26, 12)
        lay.setSpacing(12)
        title = QLabel("Playlist from a DJ set")
        title.setObjectName("h1")
        intro = QLabel("Paste a link to a DJ set or mix (YouTube, SoundCloud, Mixcloud…) or pick an audio file. "
                       "CrateDigger reads any tracklist in the description and comments, and listens to the set "
                       "to recognise the tracks. Then add the ones you want to a playlist and download them as usual.")
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        back = QPushButton("Back")
        back.clicked.connect(self.back.emit)
        lay.addWidget(hbox(title, None, back))
        lay.addWidget(intro)

        self.url = QLineEdit()
        self.url.setPlaceholderText("https://www.youtube.com/watch?v=…   or   https://soundcloud.com/…")
        self.url.returnPressed.connect(self.start)
        self.go = QPushButton("Analyse")
        self.go.setObjectName("primary")
        self.go.clicked.connect(self.start)
        pick = QPushButton("Choose audio file…")
        pick.clicked.connect(self.pick_file)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop)
        lay.addWidget(hbox(self.url, self.go, pick, self.stop_btn, stretch_at=0))

        self.listen = QCheckBox("Listen to the audio")
        self.listen.setChecked(True)
        self.listen.setToolTip("Recognise tracks from the sound itself (uses Shazam's recognition, no account). "
                               "The set's audio is kept only in a temporary folder while it is analysed.")
        self.read_text = QCheckBox("Read tracklist from description and comments")
        self.read_text.setChecked(True)
        self.step = QComboBox()
        self.step.addItem("every 60 s (quicker)", 60)
        self.step.addItem("every 30 s (finds more, slower)", 30)
        self.step.addItem("every 20 s (thorough)", 20)
        self.step.setToolTip("How often a short sample of the set is identified. Shorter catches quick mixing; a "
                             "2-hour set at 60 s takes about 4 minutes.")
        lay.addWidget(hbox(self.listen, QLabel("  sample"), self.step, QLabel("   "), self.read_text, None))

        self.bar = QProgressBar()
        self.bar.setFixedHeight(6)
        self.bar.setTextVisible(False)
        self.bar.hide()
        self.status = QLabel()
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        lay.addWidget(self.bar)
        lay.addWidget(self.status)

        self.model = DictTableModel(SET_COLS)
        self.view, self.proxy = make_table(self.model)
        self.view.sortByColumn(1, Qt.AscendingOrder)
        add_play_buttons(self.view, self.proxy, player, lambda r: song(None, r["artist"], r["title"], isrc=r["isrc"]))
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self.menu)
        lay.addWidget(self.view, 1)

        self.name = QLineEdit()
        self.name.setPlaceholderText("Playlist name")
        self.name.setMinimumWidth(260)
        add_sel = QPushButton("Add selected to playlist")
        add_sel.clicked.connect(lambda: self.add(selected_only=True))
        add_all = QPushButton("Add all to playlist")
        add_all.setObjectName("primary")
        add_all.clicked.connect(lambda: self.add(selected_only=False))
        self.count = QLabel()
        self.count.setObjectName("muted")
        self.add_bar = hbox(self.count, None, QLabel("Playlist"), self.name, add_sel, add_all)
        self.add_bar.hide()
        lay.addWidget(self.add_bar)

    # ------------------------------------------------------------ running
    def pick_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose a recording of the set", str(Path.home()),
                                              "Audio (*.mp3 *.m4a *.aac *.wav *.aiff *.aif *.flac *.ogg *.opus *.webm)")
        if path:
            self.url.setText(path)
            self.start()

    def start(self):
        src = self.url.text().strip()
        if not src:
            return
        is_file = Path(src).expanduser().exists()
        if not is_file and not src.lower().startswith(("http://", "https://")):
            QMessageBox.information(self, "Not a link", "Paste a full web link (starting with https://) or choose "
                                    "an audio file.")
            return
        if not self.listen.isChecked() and (is_file or not self.read_text.isChecked()):
            QMessageBox.information(self, "Nothing to do", "Tick ‘Listen to the audio’ (or, for a link, ‘Read "
                                    "tracklist’).")
            return
        self._stop = threading.Event()
        self._busy(True)
        self.model.set_rows([])
        self._removed = set()
        self.status.setText("Starting…")
        run_bg(sa.analyse_set, src, listen=self.listen.isChecked(),
               read_text=self.read_text.isChecked() and not is_file, step_s=self.step.currentData(),
               stop=self._stop, on_tracks=self.partial.emit, on_done=self._done, on_fail=self._failed, on_progress=self._progress)

    def stop(self):
        if self._stop is not None:
            self._stop.set()
            self.status.setText("Stopping… the tracks found so far are kept.")

    def _busy(self, busy: bool):
        self.go.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)
        self.bar.setVisible(busy)

    def _progress(self, i, n, msg):
        self.bar.setMaximum(n or 0)  # 0 = "busy" animation when the total is unknown
        if n:
            self.bar.setValue(i)
        self.status.setText(msg)

    def _failed(self, msg):
        self._busy(False)
        if "Cancelled" in msg or (self._stop is not None and self._stop.is_set()):
            self.status.setText("Stopped.")
            return
        self.status.setText(f"<span style='color:{theme.BAD}'>Analysis failed:</span> {msg}")

    @staticmethod
    def _row_key(r: dict) -> tuple:
        return (r["artist"].lower(), r["title"].lower(), r["start_s"])

    def _set_rows(self, tracks):
        rows = [dict(vars(t)) for t in tracks]
        self.model.set_rows([r for r in rows if self._row_key(r) not in self._removed])
        self._count()

    def _show_partial(self, tracks):
        if self._stop is not None and not self.go.isEnabled():  # still running
            self._set_rows(tracks)

    def _done(self, res: sa.SetResult):
        self._busy(False)
        self._result = res
        self._set_rows(res.tracks)
        self.name.setText(res.name[:80])
        dur = f" · {fmt_time(res.duration_s)} long" if res.duration_s else ""
        self.status.setText(f"<b>{len(res.tracks)} tracks found</b> in “{res.name}”{dur}. "
                            + " · ".join(res.notes)
                            + ("<br>Right-click to remove wrong matches before adding them to a playlist."
                               if res.tracks else ""))
        self._count()

    def _count(self):
        self.count.setText(f"{self.model.rowCount()} tracks")
        self.add_bar.setVisible(self.model.rowCount() > 0)

    # ------------------------------------------------------------ editing the result
    def menu(self, pos):
        rows = selected_rows(self.view, self.proxy)
        if not rows:
            return
        m = QMenu(self)
        n = len(rows)
        m.addAction(f"Add {'these ' + str(n) + ' tracks' if n > 1 else 'this track'} to playlist",
                    lambda: self.add(selected_only=True))
        if n == 1 and rows[0].get("link"):
            from PySide6.QtGui import QDesktopServices
            from PySide6.QtCore import QUrl
            m.addAction("Open on Shazam", lambda: QDesktopServices.openUrl(QUrl(rows[0]["link"])))
        m.addSeparator()
        m.addAction(f"Remove from list{' (' + str(n) + ')' if n > 1 else ''}", self.remove_selected)
        m.exec(self.view.viewport().mapToGlobal(pos))

    def remove_selected(self):
        sel = selected_rows(self.view, self.proxy)
        drop = {id(r) for r in sel}
        self._removed |= {self._row_key(r) for r in sel}
        self.model.set_rows([r for r in self.model.rows if id(r) not in drop])
        self._count()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace) and self.view.hasFocus():
            self.remove_selected()
            return
        super().keyPressEvent(e)

    def add(self, selected_only: bool):
        rows = selected_rows(self.view, self.proxy) if selected_only else list(self.model.rows)
        if not rows:
            QMessageBox.information(self, "Nothing to add", "Select some tracks first." if selected_only else
                                    "Analyse a set first.")
            return
        rows.sort(key=lambda r: (r["start_s"] is None, r["start_s"] or 0))
        name = self.name.text().strip() or (self._result.name if self._result else "DJ set")
        tracks = [sa.SetTrack(**{k: r[k] for k in sa.SetTrack.__dataclass_fields__}) for r in rows]
        pid, added, reused = sa.add_to_playlist(self.svc.db, self.svc.settings, name, tracks)
        self.changed.emit()
        QMessageBox.information(self, "Added to your playlists",
                                f"The playlist ‘{name}’ has these {len(tracks)} tracks ({added} new, {reused} you "
                                "already had).\n\nIt opens now: press “Find these songs” to look for them "
                                "on Soulseek.")
        self.playlist_created.emit(pid)
