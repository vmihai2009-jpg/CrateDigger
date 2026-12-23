from __future__ import annotations

import json
import logging

from PySide6.QtCore import QByteArray, QTimer
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QListWidget, QMainWindow, QProgressBar, QSplitter, QStackedWidget,
                               QTableView, QVBoxLayout, QWidget)

from ..core import config
from . import theme
from .common import run_bg
from .connections import av_summary, bridge_summary
from .downloads import DownloadsPage
from .library_view import LibraryPage
from .misc_pages import SettingsPage
from .playlist import PlaylistPage
from .review import ReviewPage
from .set_page import SetPage
from .updates import UpdateController

log = logging.getLogger(__name__)
NAV = ["playlist", "downloads", "review", "library", "settings"]
LABELS = ["Playlists", "Downloads", "Review", "Library", "Settings"]


class MainWindow(QMainWindow):
    def __init__(self, svc):
        super().__init__()
        self.svc = svc
        self.setWindowTitle("CrateDigger")
        self.resize(1440, 860)
        self.setAcceptDrops(True)
        central = QWidget()
        central.setObjectName("central")
        lay = QHBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setFixedWidth(170)
        brand = QLabel("  CRATE<span style='color:%s'>DIGGER</span>" % theme.ACCENT)
        brand.setStyleSheet("font-weight:800; font-size:14px; letter-spacing:1px; padding:14px 6px; background:%s;"
                            % theme.BG2)
        side = QWidget()
        side.setStyleSheet(f"background:{theme.BG2};")
        sl = QVBoxLayout(side)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(0)
        sl.addWidget(brand)
        sl.addWidget(self.nav, 1)
        side.setFixedWidth(170)
        for label in LABELS:
            self.nav.addItem(label)
        self.stack = QStackedWidget()
        lay.addWidget(side)
        lay.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.playlist = PlaylistPage(svc)
        self.downloads = DownloadsPage(svc)
        self.review = ReviewPage(svc)
        self.library = LibraryPage(svc)
        self.settings_page = SettingsPage(svc, self.refresh_all)
        self.set_page = SetPage(svc)  # opened from Playlists → Add
        self.pages = {"playlist": self.playlist, "downloads": self.downloads, "review": self.review,
                      "library": self.library, "settings": self.settings_page, "set": self.set_page}
        for page in self.pages.values():
            self.stack.addWidget(page)
        self.nav.currentRowChanged.connect(self._on_nav)
        self.playlist.open_track.connect(self.open_track)
        self.playlist.navigate.connect(self.goto)
        self.downloads.open_track.connect(self.open_track)
        self.review.show_download.connect(self.open_download)
        self.set_page.playlist_created.connect(self.show_playlist)
        self.set_page.back.connect(lambda: self.goto("playlist"))
        for p in (self.playlist, self.set_page, self.downloads, self.review, self.library):
            p.changed.connect(self._mark_dirty)

        # status bar
        sb = self.statusBar()

        def link(page):
            w = QLabel()
            w.linkActivated.connect(lambda _: self.goto(page))
            return w
        self.bridge_lbl, self.av_lbl, self.dl_lbl = link("settings"), link("settings"), link("downloads")
        self.queue_lbl = QLabel()
        self.queue_bar = QProgressBar()
        self.queue_bar.setFixedWidth(140)
        self.queue_bar.setFixedHeight(6)
        sb.addWidget(self.bridge_lbl)
        sb.addWidget(self.av_lbl)
        sb.addPermanentWidget(self.dl_lbl)
        sb.addPermanentWidget(self.queue_lbl)
        sb.addPermanentWidget(self.queue_bar)

        self._dirty = True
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
        self.nav.setCurrentRow(NAV.index("playlist" if svc.bridge.status().installed else "settings"))
        self.tick()

        self.updates = UpdateController(svc, self)
        self.settings_page.check_updates_requested.connect(lambda: self.updates.check(manual=True))
        if svc.settings.check_updates:
            QTimer.singleShot(4000, self.updates.check)

    # ------------------------------------------------------------ navigation
    def goto(self, name: str):
        """name: a page, or "review:choose" for one of the lists on the Review page."""
        name, _, part = name.partition(":")
        if part:
            self.review.set_scope(part)
        if name in NAV:
            self.nav.setCurrentRow(NAV.index(name))
        else:
            self.nav.setCurrentRow(-1)
            self.stack.setCurrentWidget(self.pages[name])

    def open_track(self, track_id: int):
        self.goto("review")
        self.review.show_track(track_id)

    def open_download(self, track_id: int):
        self.goto("downloads")
        self.downloads.show_track(track_id)

    def show_playlist(self, playlist_id: int):
        self.playlist.show_playlist(playlist_id)
        self.goto("playlist")

    def _on_nav(self, row):
        if row >= 0:
            self.stack.setCurrentWidget(self.pages[NAV[row]])
            self.refresh_current()

    def refresh_current(self):
        page = self.stack.currentWidget()
        if hasattr(page, "refresh"):
            page.refresh()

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
        self.statusBar().showMessage(msg, 15000)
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
                yield f"{name}.table{i}.{v.model().columnCount() if v.model() else 0}", v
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
                for i, px in enumerate(sizes[:-1]):  # the last column fills what is left
                    if px > 0:
                        w.setColumnWidth(i, px)

    def _save_layout(self):
        data = {"window": bytes(self.saveGeometry().toBase64()).decode()}
        for key, w in self._layout_parts():
            data[key] = w.sizes() if isinstance(w, QSplitter) else \
                [w.columnWidth(i) for i in range(w.model().columnCount())]
        try:
            (config.APP_DIR / "window.json").write_text(json.dumps(data), "utf-8")
        except OSError:
            log.exception("could not save the window layout")

    def closeEvent(self, e):
        self._save_layout()
        super().closeEvent(e)

    # ------------------------------------------------------------ status bar
    def _show_counts(self):
        rows = self.svc.downloads()
        active = sum(r["group"] == "active" for r in rows)
        stopped = sum(r["group"] == "stopped" for r in rows)
        parts = ([f"{active} downloading"] if active else []) + ([f"{stopped} stopped"] if stopped else [])
        self.dl_lbl.setText(f"<a style='color:{theme.MUTED}' href='#'>{' · '.join(parts)}</a>" if parts else "")
        waiting = self.svc.count_pending()
        for page, n in (("downloads", active), ("review", waiting)):
            i = NAV.index(page)
            self.nav.item(i).setText(LABELS[i] + (f"  ({n})" if n else ""))
        pend = self.svc.db.scalar("SELECT COUNT(*) FROM searches WHERE status IN ('queued','sent','running')") or 0
        self._searches_from = max(self._searches_from, pend) if pend else 0
        self.queue_lbl.setText(f"Searching, {pend} to go" if pend else "")
        self.queue_bar.setVisible(bool(pend))
        self.queue_bar.setMaximum(max(self._searches_from, 1))
        self.queue_bar.setValue(self._searches_from - pend)

    def _show_connections(self):
        def text(color, name, msg):
            return (f"<span style='color:{color}'>●</span> "
                    f"<a style='color:{theme.TEXT}; text-decoration:none' href='#'>{name}{msg}</a>")
        self.bridge_lbl.setText(text(*(lambda c, m: (c, "Nicotine+: ", m))(*bridge_summary(self.svc))))
        color, msg = av_summary()
        self.av_lbl.setText("" if color == theme.OK else text(color, "Virus scanner: ", msg))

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
        if changed or (self._dirty and self._ticks % 2 == 0):
            self._dirty = False
            if page is self.review and changed and self._ticks % 3:
                self._dirty = True  # catch up with the whole list in a moment
                if page.track_id in changed:
                    page.load_candidates()
            elif page in (self.playlist, self.review, self.library, self.downloads):
                page.refresh()
        elif page in (self.downloads, self.settings_page) and self._ticks % 3 == 0:
            page.refresh()
