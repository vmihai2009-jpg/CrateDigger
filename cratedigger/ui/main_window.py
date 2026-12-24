from __future__ import annotations

import json
import logging
import time

from PySide6.QtCore import QByteArray, Qt, QTimer
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QMainWindow, QMenu, QSplitter, QStackedWidget, QTableView, QVBoxLayout,
                               QWidget)

from ..core import config
from . import theme
from .common import run_bg
from .connections import av_summary, bridge_summary
from .downloads import DownloadsPage
from .library_view import LibraryPage
from .misc_pages import SettingsPage
from .player import Player, PlayerBar
from .playlist import PlaylistPage
from .review import ReviewPage
from .set_page import SetPage
from .sidebar import Sidebar
from .updates import UpdateController

log = logging.getLogger(__name__)


class Toast(QLabel):
    """A short message over the page that goes away by itself."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setStyleSheet(f"background: {theme.BG4}; border-radius: 10px; padding: 10px 16px;")
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def say(self, text: str, ms: int = 10000) -> None:
        self.setText(text)
        self.adjustSize()
        self.move((self.parent().width() - self.width()) // 2, self.parent().height() - self.height() - 16)
        self.show()
        self.raise_()
        self._timer.start(ms)


class MainWindow(QMainWindow):
    def __init__(self, svc):
        super().__init__()
        self.svc = svc
        self.setWindowTitle("CrateDigger")
        self.resize(1360, 860)
        self.setMinimumSize(1060, 640)
        self.setAcceptDrops(True)
        self.player = Player(svc, self)
        self._volume = svc.settings.volume
        self.playlist = PlaylistPage(svc, self.player)
        self.downloads = DownloadsPage(svc, self.player)
        self.review = ReviewPage(svc, self.player)
        self.library = LibraryPage(svc, self.player)
        self.settings_page = SettingsPage(svc, self.refresh_all)
        self.set_page = SetPage(svc, self.player)  # opened from Add playlist
        self.pages = {"playlist": self.playlist, "downloads": self.downloads, "review": self.review,
                      "library": self.library, "settings": self.settings_page, "set": self.set_page}
        self.stack = QStackedWidget()
        for page in self.pages.values():
            self.stack.addWidget(page)

        add = QMenu(self)
        add.addAction("From Spotify (CSV files)…", self.playlist.import_csv)
        add.addAction("From a DJ set…", lambda: self.goto("set"))
        side = self.sidebar = Sidebar(svc, add)
        self.nav, self.bridge_lbl, self.av_lbl, self.dl_lbl = side.nav, side.bridge_lbl, side.av_lbl, side.dl_lbl
        self.queue_lbl, self.queue_bar = side.queue_lbl, side.queue_bar
        central = QWidget()
        central.setObjectName("central")
        lay = QVBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        top = QHBoxLayout()
        top.setSpacing(0)
        top.addWidget(side)
        top.addWidget(self.stack, 1)
        lay.addLayout(top, 1)
        self.player_bar = PlayerBar(self.player)
        lay.addWidget(self.player_bar)
        self.setCentralWidget(central)
        self.toast = Toast(self.stack)

        side.page.connect(self.goto)
        side.playlist.connect(self.show_playlist)
        for signal, fn in ((side.rename, self.playlist.rename_playlist), (side.delete, self.playlist.delete_playlist),
                           (side.send, self.playlist.send_to_rekordbox)):
            signal.connect(lambda pid, fn=fn: (self.show_playlist(pid), fn()))
        self.playlist.playlists_changed.connect(self._show_playlists)
        self.playlist.open_track.connect(self.open_track)
        self.playlist.navigate.connect(self.goto)
        self.downloads.open_track.connect(self.open_track)
        self.review.show_download.connect(self.open_download)
        self.set_page.playlist_created.connect(self.show_playlist)
        self.set_page.back.connect(lambda: self.goto("playlist"))
        for p in (self.playlist, self.set_page, self.downloads, self.review, self.library):
            p.changed.connect(self._mark_dirty)

        self._dirty = True
        self._rest_until = 0.0  # a list that takes long to load is not loaded again at once
        self._ticks = 0
        self._exporting = False
        self._searches_from = 0  # searches that were pending when the current run started, for the progress bar
        self._analyzing: set[int] = set()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)
        self.inbox_timer = QTimer(self)  # playlists sent from Minapp arrive as CSV files in the inbox folder
        self.inbox_timer.timeout.connect(self.check_inbox)
        self.inbox_timer.start(2000)
        QTimer.singleShot(500, self.check_inbox)
        self._restore_layout()
        # nothing works without the plugin, so a new user starts where it is installed
        self.playlist.show_playlist(svc.db.scalar("SELECT MAX(id) FROM playlists"))
        self.goto("playlist" if svc.bridge.status().installed else "settings")
        self.tick()

        self.updates = UpdateController(svc, self)
        self.settings_page.check_updates_requested.connect(lambda: self.updates.check(manual=True))
        if svc.settings.check_updates:
            QTimer.singleShot(4000, self.updates.check)

    # ------------------------------------------------------------ navigation
    def goto(self, name: str):
        """name: a page, or "review:choose:3" for one of the lists on the Review page, for playlist 3 only."""
        name, part, only = (name.split(":") + ["", ""])[:3]
        if name == "review":
            self.review.playlist_id = int(only) if only else None
        if part:
            self.review.set_scope(part)
        self.stack.setCurrentWidget(self.pages[name])
        self.sidebar.select(name, self.playlist.playlist_id)
        self.refresh_current()

    def open_track(self, track_id: int):
        self.goto("review")
        self.review.show_track(track_id)

    def open_download(self, track_id: int):
        self.goto("downloads")
        self.downloads.show_track(track_id)

    def show_playlist(self, playlist_id: int | None):
        self.playlist.show_playlist(playlist_id)
        self.goto("playlist")

    def _show_playlists(self):
        self.sidebar.reload()
        if self.stack.currentWidget() is self.playlist:
            self.sidebar.select("playlist", self.playlist.playlist_id)

    def refresh_current(self):
        page = self.stack.currentWidget()
        if hasattr(page, "refresh"):
            began = time.monotonic()
            page.refresh()
            now = time.monotonic()
            self._rest_until = now + 10 * (now - began) if now - began > 0.2 else 0.0

    def refresh_all(self):
        self.playlist.reload_playlists()
        self.refresh_current()

    def _mark_dirty(self):
        self._dirty = True

    def check_inbox(self):
        got = self.svc.import_inbox()
        if not got:
            return
        ok = [(n, r) for n, r in got if not isinstance(r, str)]
        bad = [(n, r) for n, r in got if isinstance(r, str)]
        added = sum(r.added for _, r in ok)
        msg = f"Received {len(ok)} playlist{'s' if len(ok) != 1 else ''} from Minapp ({added} new tracks)"
        if bad:
            msg += f"; {len(bad)} could not be read"
        self.toast.say(msg)
        self.playlist.reload_playlists()
        self._mark_dirty()
        self.refresh_current()

    # ------------------------------------------------------------ playlists dropped on the window
    @staticmethod
    def _dropped_csvs(e) -> list[str]:
        return [u.toLocalFile() for u in e.mimeData().urls() if u.toLocalFile().lower().endswith(".csv")]

    def dragEnterEvent(self, e):
        if self._dropped_csvs(e):
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = self._dropped_csvs(e)
        e.acceptProposedAction()
        self.goto("playlist")
        QTimer.singleShot(0, lambda: self.playlist.import_files(paths))  # let the drag finish first

    # ------------------------------------------------------------ window and column sizes
    def _layout_parts(self):
        for name, page in self.pages.items():
            for i, v in enumerate(page.findChildren(QTableView)):
                yield f"{name}.list{i}.{v.model().columnCount() if v.model() else 0}", v
            for i, s in enumerate(page.findChildren(QSplitter)):
                yield f"{name}.split{i}", s

    def _restore_layout(self):
        try:
            data = json.loads((config.APP_DIR / "window.json").read_text("utf-8"))
        except (OSError, ValueError):
            return
        self.restoreGeometry(QByteArray.fromBase64(data.get("window", "").encode()))
        for key, w in self._layout_parts():
            sizes = data.get(key)
            if not sizes:
                continue
            if not isinstance(w, QSplitter) and len(sizes) != w.model().columnCount():
                continue  # saved by a version with other columns
            if isinstance(w, QSplitter):
                w.setSizes(sizes)
            else:
                last = max((i for i, px in enumerate(sizes) if px), default=0)  # it fills what is left by itself
                for i, px in enumerate(sizes):
                    w.setColumnHidden(i, px == 0)
                    if px and i != last:
                        w.setColumnWidth(i, px)

    def _save_layout(self):
        data = {"window": bytes(self.saveGeometry().toBase64()).decode()}
        for key, w in self._layout_parts():
            data[key] = w.sizes() if isinstance(w, QSplitter) else \
                [0 if w.isColumnHidden(i) else w.columnWidth(i) for i in range(w.model().columnCount())]
        try:
            (config.APP_DIR / "window.json").write_text(json.dumps(data), "utf-8")
        except OSError:
            log.exception("could not save the window layout")

    def closeEvent(self, e):
        self._save_layout()
        volume = self.svc.settings.volume
        self.player.close()
        if volume != self._volume:
            self.svc.settings.save()
        super().closeEvent(e)

    # ------------------------------------------------------------ at the side
    def _show_counts(self):
        rows = self.svc.downloads()
        active = sum(r["group"] == "active" for r in rows)
        stopped = sum(r["group"] == "stopped" for r in rows)
        self.dl_lbl.setText(f"<a style='color:{theme.MUTED}' href='#'>{stopped} download{'s' if stopped != 1 else ''} "
                            "stopped</a>" if stopped else "")
        waiting = self.svc.count_pending()
        self.sidebar.set_count("downloads", active)
        self.sidebar.set_count("review", waiting)
        self.sidebar.reload()
        pend = self.svc.db.scalar("SELECT COUNT(*) FROM searches WHERE status IN ('queued','sent','running')") or 0
        self._searches_from = max(self._searches_from, pend) if pend else 0
        self.queue_lbl.setText(f"Searching, {pend} to go" if pend else "")
        for w in (self.queue_lbl, self.queue_bar):
            w.setVisible(bool(pend))
        self.dl_lbl.setVisible(stopped > 0)
        self.queue_bar.setMaximum(max(self._searches_from, 1))
        self.queue_bar.setValue(self._searches_from - pend)

    def _show_connections(self):
        def text(color, name, msg):
            return (f"<span style='color:{color}'>●</span> "
                    f"<a style='color:{theme.MUTED}; text-decoration:none' href='#'>{name}{msg}</a>")
        color, msg = bridge_summary(self.svc)
        self.bridge_lbl.setText(text(color, "" if "Nicotine+" in msg else "Nicotine+: ", msg))
        color, msg = av_summary()
        self.av_lbl.setText("" if color == theme.OK else text(color, "Virus scanner: ", msg))
        self.av_lbl.setVisible(color != theme.OK)

    # ------------------------------------------------------------ polling loop
    def tick(self):
        self._ticks += 1
        try:
            changed = self.svc.process_bridge_events()
            if self._ticks % 10 == 0:
                self.svc.check_timeouts()
        except Exception:
            log.exception("bridge polling failed")
            changed = set()
        # Verify finished downloads automatically
        for cid in self.svc.downloads_to_analyze():
            if cid not in self._analyzing:
                self._analyzing.add(cid)
                run_bg(self.svc.analyze_candidate, cid,
                       on_done=lambda _, c=cid: (self._analyzing.discard(c), self._mark_dirty()),
                       on_fail=lambda msg, c=cid: log.error("analysis of candidate %s failed: %s", c, msg))
        if self._ticks % 5 == 0 and not self._exporting and self.svc.export_is_stale():
            self._exporting = True  # keep the rekordbox file up to date once it exists

            def exported(*_):
                self._exporting = False
            run_bg(self.svc.export_rekordbox, on_done=exported, on_fail=exported)
        self._show_connections()
        self._show_counts()
        page = self.stack.currentWidget()
        if time.monotonic() < self._rest_until:
            self._dirty |= bool(changed)
        elif changed or (self._dirty and self._ticks % 2 == 0):
            self._dirty = False
            if page is self.review and changed and self._ticks % 3:
                self._dirty = True  # catch up with the whole list in a moment
                if page.track_id in changed:
                    page.load_candidates()
            elif page in (self.playlist, self.review, self.library, self.downloads):
                self.refresh_current()
        elif page in (self.downloads, self.settings_page) and self._ticks % 3 == 0:
            self.refresh_current()
